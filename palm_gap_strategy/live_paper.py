# -*- coding: utf-8 -*-
"""TqSim 实时模拟盘运行器（不碰实盘账户）。

功能
----
- 09:00 用首个有效报价作为 09:00 开盘价，比较夜盘收盘价计算 gap。
- 市价开仓 1 手；盘中按实时价格监控初始/追踪止损；09:05 兜底强平。
- 每次开平仓写入 JSONL 日志和 state/live_state.json，重启时先对账。
- 默认交易 DCE.p2705（用户指定 5 月合约）。注意：2026-12-02 天勤按成交量
  的主连是 p2701，p2705 是持仓量最大的 5 月合约；如要跟主连请显式 --symbol。

用法
----
    export TQ_USER='...'
    export TQ_PASS='...'
    python live_paper.py --check          # 登录/行情/账户自检，不下单
    python live_paper.py --once           # 跑到下一个 09:06 后退出
    python live_paper.py --continuous     # 每日循环（建议 tmux/nohup）

安全
----
- 只使用 TqSim，不导入 TqAccount；不会连接实盘。
- 启动发现模拟账户已有持仓，先市价平掉再开始，避免状态不明留仓。
- 订单失败重试 3 次；仍失败则 state=ERROR 并写 CRITICAL 日志，等待人工。
"""
from __future__ import annotations

import argparse
import json
import logging
import os
import sys
import time
from dataclasses import asdict, dataclass, field
from datetime import date, datetime, time as dtime, timedelta
from pathlib import Path
from typing import Dict, List, Optional

_ROOT = Path(__file__).resolve().parents[1]
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from palm_gap_strategy.config import LOG_DIR, PARAM_SETS, STATE_DIR
from palm_gap_strategy.models import Bar, ExitReason, Side
from palm_gap_strategy.strategy import PalmGapStrategy, SkipDay, StrategyState, is_at_limit_price

WINDOW_START = dtime(8, 50)
ENTRY_START = dtime(9, 0)
ENTRY_END = dtime(9, 1)
WINDOW_END = dtime(9, 6)


def setup_logger() -> logging.Logger:
    logger = logging.getLogger("palm_gap.live")
    logger.setLevel(logging.INFO)
    logger.handlers.clear()
    fmt = logging.Formatter("%(asctime)s %(levelname)s %(name)s %(message)s")
    fh = logging.FileHandler(LOG_DIR / "live_paper.log", encoding="utf-8")
    fh.setFormatter(fmt)
    sh = logging.StreamHandler(sys.stdout)
    sh.setFormatter(fmt)
    logger.addHandler(fh)
    logger.addHandler(sh)
    logger.propagate = False
    return logger


class JsonlJournal:
    def __init__(self, path: Path) -> None:
        self.path = path
        self.fh = path.open("a", encoding="utf-8")

    def write(self, event: str, **fields) -> None:
        rec = {"ts": datetime.now().isoformat(timespec="seconds"), "event": event}
        rec.update(fields)
        self.fh.write(json.dumps(rec, ensure_ascii=False, default=str) + "\n")
        self.fh.flush()

    def close(self) -> None:
        self.fh.close()


@dataclass
class PersistedState:
    day: Optional[str] = None
    state: str = "IDLE"
    trade_id: Optional[str] = None
    symbol: Optional[str] = None
    side: Optional[str] = None
    entry: Optional[float] = None
    stop: Optional[float] = None
    exit_reason: Optional[str] = None
    exit_price: Optional[float] = None
    updated_at: Optional[str] = None


class LivePaperTrader:
    def __init__(self, symbol: str, params_name: str, auth: tuple,
                 init_balance: float = 1_000_000.0, dry_run: bool = False,
                 account=None, live: bool = False, lots: int = 1) -> None:
        from tqsdk import TqApi, TqSim

        if lots <= 0:
            raise ValueError("lots 必须为正整数")
        self.log = setup_logger()
        self.symbol = symbol
        self.params = PARAM_SETS[params_name]
        self.dry_run = dry_run
        self.live = live
        self.lots = lots
        if account is None:
            account = TqSim(init_balance=init_balance)
        self.api = TqApi(auth=auth, account=account, web_gui=False)
        self.quote = self.api.get_quote(symbol)
        self.klines = self.api.get_kline_serial(symbol, 60, 30)
        self.ticks = self.api.get_tick_serial(symbol, 100)
        self.strategy = PalmGapStrategy(self.params, lots=self.lots, multiplier=10, logger=self.log)
        self.journal = JsonlJournal(LOG_DIR / f"live_paper_{datetime.now():%Y%m%d_%H%M%S}.jsonl")
        self.state_path = STATE_DIR / "live_state.json"
        self.day: Optional[date] = None
        self.prev_close: Optional[float] = None
        self.entry_done = False
        self.window_done = False
        self.processed_bars: set = set()
        self._last_trade_fill: Optional[float] = None
        self._dry_pos = 0
        self._stop_requested = False
        self.day_commission_start = 0.0
        self.pending_signal = None
        self.entry_monotonic = 0.0

    # ---------------------------------------------------------------- system
    def _now(self) -> datetime:
        # 时钟必须用本机北京时间，不能用行情时间：09:05 可能已经没有新 tick，
        # 若用最后一笔行情时间会永远到不了强平时刻。
        try:
            from zoneinfo import ZoneInfo
            return datetime.now(ZoneInfo("Asia/Shanghai")).replace(tzinfo=None)
        except Exception:
            return datetime.now()

    def _quote_time(self) -> Optional[datetime]:
        candidates = []
        s = getattr(self.quote, "datetime", "") or ""
        try:
            candidates.append(datetime.fromisoformat(str(s).split(".")[0]))
        except Exception:
            pass
        try:
            candidates.append(self._ks_to_datetime(self.ticks.iloc[-1]["datetime"]))
        except Exception:
            pass
        return max(candidates) if candidates else None

    def _sleep(self, seconds: float = 0.5) -> None:
        self.api.wait_update(deadline=time.time() + seconds)

    def _save_state(self) -> None:
        trade = self.strategy.trade
        st = PersistedState(
            day=self.day.isoformat() if self.day else None,
            state=self.strategy.state.value,
            trade_id=trade.trade_id if trade else None,
            symbol=self.symbol,
            side=trade.side.value if trade else None,
            entry=trade.entry_price if trade else None,
            stop=trade.current_stop if trade else None,
            exit_reason=trade.exit_reason.value if trade and trade.exit_reason else None,
            exit_price=trade.exit_price if trade else None,
            updated_at=datetime.now().isoformat(timespec="seconds"),
        )
        self.state_path.write_text(json.dumps(asdict(st), ensure_ascii=False, indent=2), encoding="utf-8")

    def _position(self) -> int:
        if self.dry_run:
            return self._dry_pos
        pos = self.api.get_position(self.symbol)
        return int(getattr(pos, "pos_long", 0) or 0) + int(getattr(pos, "pos_short", 0) or 0)

    def _ks_to_datetime(self, ns: int) -> datetime:
        from tqsdk import tafunc
        dt = tafunc.time_to_datetime(int(ns))
        if dt.tzinfo is not None:
            from zoneinfo import ZoneInfo
            dt = dt.astimezone(ZoneInfo("Asia/Shanghai")).replace(tzinfo=None)
        return dt

    def _opening_tick(self):
        """09:00:00~09:00:59 的第一笔 tick，作为 09:00 集合竞价开盘价。"""
        if self.day is None:
            return None
        start = datetime.combine(self.day, dtime(9, 0))
        end = start + timedelta(minutes=1)
        for _, row in self.ticks.iterrows():
            try:
                dt = self._ks_to_datetime(row["datetime"])
            except Exception:
                continue
            if not (start <= dt < end):
                continue
            px = float(row["last_price"])
            if px == px and px > 0:
                return dt, px
        return None

    # ---------------------------------------------------------------- orders
    def _latest_tick(self):
        try:
            return self.ticks.iloc[-1]
        except Exception:
            return None

    def _can_fill(self, direction: str) -> bool:
        q = self.quote
        tick = self._latest_tick()
        last = float(q.last_price) if q.last_price == q.last_price else float("nan")
        if last != last and tick is not None:
            last = float(tick["last_price"])
        if direction == "BUY":
            ask = float(q.ask_price1)
            if (ask != ask or ask <= 0) and tick is not None:
                ask = float(tick["ask_price1"])
            upper = float(q.upper_limit)
            if ask != ask or ask <= 0:
                return False
            if upper == upper and last == last and last >= upper:
                return False
            return True
        bid = float(q.bid_price1)
        if (bid != bid or bid <= 0) and tick is not None:
            bid = float(tick["bid_price1"])
        lower = float(q.lower_limit)
        if bid != bid or bid <= 0:
            return False
        if lower == lower and last == last and last <= lower:
            return False
        return True

    def _wait_order(self, order, timeout: float = 5.0) -> Optional[float]:
        deadline = time.time() + timeout
        while time.time() < deadline:
            self.api.wait_update(deadline=time.time() + 0.3)
            if order.is_dead or order.status == "FINISHED":
                if order.volume_left == 0 and float(order.trade_price) == float(order.trade_price):
                    return float(order.trade_price)
                return None
        return None

    def _send_market(self, direction: str, offset: str, volume: int) -> Optional[float]:
        if self.dry_run:
            q = self.quote
            px = float(q.ask_price1 if direction == "BUY" else q.bid_price1)
            if px != px or px <= 0:
                px = float(q.last_price)
            if px != px or px <= 0:
                return None
            self._dry_pos += volume if offset == "OPEN" else -volume
            return px
        if not self._can_fill(direction):
            self.log.error("ORDER_BLOCKED direction=%s last=%s bid=%s ask=%s upper=%s lower=%s",
                           direction, self.quote.last_price, self.quote.bid_price1,
                           self.quote.ask_price1, self.quote.upper_limit, self.quote.lower_limit)
            return None
        for attempt in range(1, 4):
            order = self.api.insert_order(
                symbol=self.symbol, direction=direction, offset=offset,
                volume=volume, advanced="FAK",
            )
            fill = self._wait_order(order)
            if fill is not None and fill > 0:
                self.journal.write("order_fill", direction=direction, offset=offset,
                                   volume=volume, price=fill, attempt=attempt)
                return fill
            self.log.warning("ORDER_RETRY direction=%s offset=%s attempt=%d status=%s msg=%s",
                             direction, offset, attempt, order.status, order.last_msg)
        self.log.critical("ORDER_FAILED direction=%s offset=%s volume=%d", direction, offset, volume)
        return None

    def _send_limit(self, direction: str, offset: str, volume: int,
                    limit_price: float, timeout: float = 3.0) -> Optional[float]:
        """发可成交限价单（FAK），最多等 timeout 秒；不追价、不改价。"""
        q = self.quote
        tick = float(getattr(q, "price_tick", 1.0))
        if tick != tick or tick <= 0:
            tick = 1.0
        limit_price = round(round(limit_price / tick) * tick, 8)
        if direction == "BUY":
            upper = float(q.upper_limit)
            if upper == upper:
                limit_price = min(limit_price, upper)
        else:
            lower = float(q.lower_limit)
            if lower == lower:
                limit_price = max(limit_price, lower)

        if self.dry_run:
            self._dry_pos += volume if offset == "OPEN" else -volume
            return limit_price
        if not self._can_fill(direction):
            self.log.error("LIMIT_BLOCKED direction=%s limit=%.1f last=%s bid=%s ask=%s",
                           direction, limit_price, q.last_price, q.bid_price1, q.ask_price1)
            return None

        order = self.api.insert_order(
            symbol=self.symbol, direction=direction, offset=offset,
            volume=volume, limit_price=limit_price, advanced="FAK",
        )
        deadline = time.time() + timeout
        while time.time() < deadline:
            self.api.wait_update(deadline=time.time() + 0.2)
            if not (order.is_dead or order.status == "FINISHED"):
                continue
            filled = int(order.volume_orign) - int(order.volume_left)
            px = float(order.trade_price)
            if filled == volume and px == px and px > 0:
                self.journal.write("order_fill", direction=direction, offset=offset,
                                   volume=volume, price=px, limit_price=limit_price,
                                   order_type="LIMIT_FAK")
                return px
            if 0 < filled < volume:
                self.log.critical("PARTIAL_ENTRY direction=%s filled=%d/%d，立即平掉部分仓",
                                  direction, filled, volume)
                self.journal.write("partial_fill", direction=direction, filled=filled,
                                   volume=volume, price=px)
                close_dir = "SELL" if direction == "BUY" else "BUY"
                try:
                    o2 = self.api.insert_order(symbol=self.symbol, direction=close_dir,
                                               offset="CLOSE", volume=filled, advanced="FAK")
                    self._wait_order(o2, timeout=3.0)
                except Exception:  # noqa: BLE001
                    self.log.exception("PARTIAL_CLOSE_FAILED")
                return None
            break
        try:
            if not (order.is_dead or order.status == "FINISHED"):
                self.api.cancel_order(order)
                self._sleep(0.3)
        except Exception:  # noqa: BLE001
            self.log.exception("LIMIT_CANCEL_FAILED")
        self.log.warning("LIMIT_UNFILLED direction=%s limit=%.1f status=%s msg=%s",
                         direction, limit_price, order.status, order.last_msg)
        self.journal.write("order_failed", direction=direction, offset=offset,
                           volume=volume, limit_price=limit_price, reason="unfilled")
        return None

    # ---------------------------------------------------------------- startup
    def bootstrap(self, close_orphan: bool = True) -> None:
        self._sleep(1.0)
        q = self.quote
        acct = self.api.get_account()
        self.log.info(
            "BOOTSTRAP mode=%s symbol=%s quote=%s last=%s bid=%s ask=%s upper=%s lower=%s balance=%s available=%s margin=%s",
            "LIVE" if self.live else "SIM", self.symbol, q.datetime, q.last_price,
            q.bid_price1, q.ask_price1, q.upper_limit, q.lower_limit,
            acct.balance, acct.available, acct.margin,
        )
        if self.live:
            avail = float(acct.available)
            px = float(q.pre_close)
            if px != px or px <= 0:
                px = float(q.last_price)
            if px != px or px <= 0:
                raise RuntimeError("无法取得 p2705 有效价格，拒绝启动实盘")
            company_margin = px * 10 * 0.12 * self.lots  # 首创公司保证金 12%
            if avail < company_margin * 1.5:
                raise RuntimeError(
                    f"可用资金不足：available={avail:.2f}, 预计保证金={company_margin:.2f}，"
                    "至少保留 1.5 倍缓冲"
                )
            self.log.info("LIVE_PREFLIGHT price=%.1f company_margin_per_lot=%.2f "
                          "lots=%d required=%.2f available=%.2f buffer=%.2f",
                          px, px * 10 * 0.12, self.lots, company_margin,
                          avail, avail - company_margin)
        pos = self._position()
        if pos and close_orphan:
            self.log.warning("ORPHAN_POSITION volume=%d，启动时先市价平掉", pos)
            direction = "SELL" if int(self.api.get_position(self.symbol).pos_long or 0) > 0 else "BUY"
            fill = self._send_market(direction, "CLOSE", pos)
            if fill is None:
                raise RuntimeError("无法平掉启动前的遗留持仓，拒绝启动")
            self.log.info("ORPHAN_CLOSED price=%.1f", fill)
        self._save_state()

    # ------------------------------------------------------------------- day
    def _prepare_day(self, now: datetime) -> None:
        d = now.date()
        if self.day == d:
            return
        if self.strategy.state is StrategyState.IN_POSITION and self.strategy.trade and not self.strategy.trade.closed:
            raise RuntimeError("跨日仍有持仓，拒绝重置状态")
        self.day = d
        self.entry_done = False
        self.window_done = False
        self.pending_signal = None
        self.entry_monotonic = 0.0
        self.processed_bars.clear()
        self.prev_close = None
        self.strategy.start_session(d, self.symbol)
        try:
            acct = self.api.get_account()
            v = float(acct.commission)
            self.day_commission_start = v if v == v else 0.0
        except Exception:
            self.day_commission_start = 0.0
        # 09:00 前最后一根已收盘 K 线：夜盘 22:59
        cutoff = datetime.combine(d, dtime(9, 0))
        candidates = []
        for _, row in self.klines.iterrows():
            try:
                dt = self._ks_to_datetime(row["datetime"])
            except Exception:
                continue
            if dt < cutoff and float(row["close"]) > 0:
                candidates.append((dt, float(row["close"])))
        if candidates:
            self.prev_close = max(candidates)[1]
        exp = str(getattr(self.quote, "expire_datetime", "") or "")[:10]
        if exp:
            try:
                if (date.fromisoformat(exp) - d).days <= 3:
                    self.entry_done = True
                    self.strategy.mark_skipped("contract_near_expiry", f"expire={exp}")
                    self.journal.write("skip", date=str(d), reason="contract_near_expiry", expire=exp)
            except ValueError:
                pass
        self.log.info("DAY_PREPARE date=%s symbol=%s prev_close=%s expire=%s",
                      d, self.symbol, self.prev_close, exp or "-")
        self.journal.write("day_prepare", date=str(d), symbol=self.symbol,
                           prev_close=self.prev_close, expire=exp,
                           commission_start=self.day_commission_start)
        self._save_state()

    # ---------------------------------------------------------------- entry
    def _auction_price(self) -> Optional[float]:
        """08:59:00~08:59:59 集合竞价的可参考价格；无有效行情返回 None。"""
        qdt = self._quote_time()
        if qdt is None or not (dtime(8, 59) <= qdt.time() < dtime(9, 0)):
            return None
        q = self.quote
        p = float(q.last_price)
        if p == p and p > 0:
            return p
        tick = self._latest_tick()
        if tick is not None:
            try:
                tdt = self._ks_to_datetime(tick["datetime"])
            except Exception:
                tdt = None
            if tdt is not None and dtime(8, 59) <= tdt.time() < dtime(9, 0):
                tp = float(tick["last_price"])
                if tp == tp and tp > 0:
                    return tp
        for attr in ("bid_price1", "ask_price1"):
            v = float(getattr(q, attr))
            if v == v and v > 0:
                return v
        return None

    def _prepare_auction(self, now: datetime) -> None:
        """08:59 计算集合竞价 gap；命中则生成待执行信号，09:00 只负责下单。"""
        if (self.entry_done or self.pending_signal is not None
                or self.strategy.state is not StrategyState.IDLE):
            return
        px = self._auction_price()
        if px is None:
            return
        q = self.quote
        tick = float(getattr(q, "price_tick", self.params.tick_size_for(now.date())))
        if tick != tick or tick <= 0:
            tick = self.params.tick_size_for(now.date())

        if is_at_limit_price(px, q.upper_limit, q.lower_limit, tick):
            self.entry_done = True
            self.strategy.mark_skipped(
                "auction_at_limit",
                f"08:59 集合竞价价={px:.1f} 涨停={q.upper_limit} 跌停={q.lower_limit}",
            )
            self.journal.write("skip", reason="auction_at_limit", price=px,
                               upper=float(q.upper_limit), lower=float(q.lower_limit))
            self._save_state()
            self.log.critical("AUCTION_AT_LIMIT px=%.1f upper=%s lower=%s，当日不交易",
                              px, q.upper_limit, q.lower_limit)
            return

        if self.prev_close is None:
            return
        gap = px - self.prev_close
        if not (self.params.gap_min <= abs(gap) < self.params.gap_max):
            self.entry_done = True
            self.strategy.mark_skipped(
                "auction_gap_out_of_range",
                f"08:59 竞价={px:.1f} 昨收={self.prev_close:.1f} gap={gap:.1f}",
            )
            self.journal.write("skip", reason="auction_gap_out_of_range",
                               price=px, prev_close=self.prev_close, gap=gap)
            self._save_state()
            self.log.warning("AUCTION_GAP_OUT px=%.1f prev=%.1f gap=%.1f，当日不交易",
                             px, self.prev_close, gap)
            return

        bar0 = Bar(datetime=datetime.combine(self.day, dtime(9, 0)),
                   open=px, high=px, low=px, close=px, contract=self.symbol)
        prev = Bar(datetime=datetime.combine(self.day, dtime(9, 0)) - timedelta(minutes=1),
                   open=self.prev_close, high=self.prev_close, low=self.prev_close,
                   close=self.prev_close, contract=self.symbol)
        try:
            signal = self.strategy.make_signal(prev, bar0)
        except SkipDay as exc:
            self.entry_done = True
            self.strategy.mark_skipped(exc.reason, exc.detail)
            self.journal.write("skip", reason=exc.reason, detail=exc.detail)
            self._save_state()
            return
        except Exception as exc:  # noqa: BLE001
            self.entry_done = True
            self.log.exception("AUCTION_SIGNAL_ERROR %s", exc)
            self.journal.write("error", stage="auction_signal", detail=str(exc))
            self._save_state()
            return

        self.pending_signal = signal
        self.journal.write(
            "auction_signal", trade_id=f"{signal.date:%Y%m%d}-{signal.contract}",
            date=signal.date.isoformat(), contract=signal.contract,
            side=signal.side.value, gap=signal.gap, auction_price=px,
            stop=signal.initial_stop, lots=self.lots,
        )
        self.log.info("AUCTION_SIGNAL 08:59 price=%.1f gap=%.1f side=%s stop=%.1f",
                      px, gap, signal.side.value, signal.initial_stop)

    def _entry_limit_price(self, side: Side, open_px: float) -> float:
        """09:00 开盘价 ± 1 tick 的可成交限价。"""
        q = self.quote
        tick = float(getattr(q, "price_tick", self.params.tick_size_for(self.day)))
        if tick != tick or tick <= 0:
            tick = self.params.tick_size_for(self.day)
        return round(open_px + tick, 8) if side is Side.LONG else round(open_px - tick, 8)

    def _try_entry(self, now: datetime) -> None:
        if self.entry_done or self.prev_close is None:
            return
        if not (ENTRY_START <= now.time() < ENTRY_END):
            return

        opening = self._opening_tick()
        signal = self.pending_signal
        actual_open = signal.entry_price if signal is not None else None

        if opening is not None:
            tick_dt, actual_open = opening
            if tick_dt.time() > dtime(9, 0, 5):
                self.entry_done = True
                self.pending_signal = None
                self.strategy.mark_skipped("late_open_tick", f"首笔 tick 时间={tick_dt}")
                self.journal.write("skip", reason="late_open_tick", tick_time=str(tick_dt))
                self._save_state()
                return
            self.log.info("OPENING_TICK time=%s price=%.1f prev_close=%s",
                          tick_dt, actual_open, self.prev_close)

        if signal is None:
            if actual_open is None:
                return
            bar0 = Bar(datetime=datetime.combine(self.day, dtime(9, 0)),
                       open=actual_open, high=actual_open, low=actual_open,
                       close=actual_open, contract=self.symbol)
            prev = Bar(datetime=datetime.combine(self.day, dtime(9, 0)) - timedelta(minutes=1),
                       open=self.prev_close, high=self.prev_close, low=self.prev_close,
                       close=self.prev_close, contract=self.symbol)
            try:
                signal = self.strategy.make_signal(prev, bar0)
            except SkipDay as exc:
                self.entry_done = True
                self.strategy.mark_skipped(exc.reason, exc.detail)
                self.journal.write("skip", reason=exc.reason, detail=exc.detail)
                self._save_state()
                return
            except Exception as exc:  # noqa: BLE001
                self.entry_done = True
                self.log.exception("SIGNAL_ERROR %s", exc)
                self.journal.write("error", stage="signal", detail=str(exc))
                self._save_state()
                return
        elif actual_open is None:
            actual_open = signal.entry_price

        if self._position() != 0:
            self.log.critical("ENTRY_POSITION_CONFLICT pos=%d，拒绝开新仓", self._position())
            self.entry_done = True
            self.pending_signal = None
            self.strategy.mark_skipped("position_conflict", "账户已有持仓")
            self.journal.write("skip", reason="position_conflict")
            self._save_state()
            return

        direction = "BUY" if signal.side is Side.LONG else "SELL"
        if not self._can_fill(direction):
            self.entry_done = True
            self.pending_signal = None
            self.strategy.mark_skipped("limit_or_no_depth", f"open={actual_open}")
            self.journal.write("skip", reason="limit_or_no_depth", price=actual_open)
            self._save_state()
            return

        limit_price = self._entry_limit_price(signal.side, actual_open)
        self.journal.write(
            "signal", trade_id=f"{signal.date:%Y%m%d}-{signal.contract}",
            date=signal.date.isoformat(), contract=signal.contract,
            side=signal.side.value, gap=signal.gap, entry=signal.entry_price,
            stop=signal.initial_stop, lots=self.lots, open_0900=actual_open,
            limit_price=limit_price,
        )
        self.log.info("ENTRY_LIMIT open=%.1f side=%s limit=%.1f gap=%.1f",
                      actual_open, direction, limit_price, signal.gap)
        fill = self._send_limit(direction, "OPEN", self.lots, limit_price)
        self.entry_done = True
        self.pending_signal = None
        if fill is None:
            self.strategy.mark_skipped("limit_unfilled", f"limit={limit_price:.1f}")
            self.journal.write("skip", reason="limit_unfilled", limit_price=limit_price)
            self._save_state()
            return
        trade = self.strategy.enter(signal, entry_price=fill, entry_time=signal.entry_time)
        self.entry_monotonic = time.monotonic()
        self.journal.write("entry", **trade.as_row())
        self.log.info("LIVE_ENTRY %s gap=%.1f fill=%.1f stop=%.1f limit=%.1f",
                      trade.trade_id, trade.gap, fill, trade.initial_stop, limit_price)
        self._save_state()

    # ------------------------------------------------------------ bar/quote
    def _process_closed_bars(self, now: datetime) -> None:
        if self.strategy.state is not StrategyState.IN_POSITION or self.strategy.trade is None:
            return
        trade = self.strategy.trade
        cutoff = now.replace(second=0, microsecond=0)
        for _, row in self.klines.iterrows():
            try:
                dt = self._ks_to_datetime(row["datetime"])
            except Exception:
                continue
            if dt < datetime.combine(self.day, dtime(9, 0)):
                continue
            if dt >= cutoff:
                continue
            if dt in self.processed_bars:
                continue
            bar = Bar(
                datetime=dt, open=float(row["open"]), high=float(row["high"]),
                low=float(row["low"]), close=float(row["close"]),
                contract=self.symbol, volume=float(row["volume"]),
            )
            self.processed_bars.add(dt)
            self.journal.write("bar", trade_id=trade.trade_id, **{
                "time": dt.isoformat(), "open": bar.open, "high": bar.high,
                "low": bar.low, "close": bar.close,
            })
            self.strategy.on_bar_close(bar)
            if trade.closed:
                self._close_for_engine_exit(now)
                return
            if self.strategy.pending_reverse:
                self._close_market(now, ExitReason.FIRST_REVERSE, "bar0 收盘反向，bar1 开盘平仓")
                return
            # 关键：bar 收盘后立刻把下一根 bar 的追踪止损收紧，
            # 让盘中报价监控用新的止损，而不是等下一根收盘后才追价。
            self.strategy.preview_next_bar_stop(bar)

    def _quote_price(self) -> Optional[float]:
        for attr in ("last_price", "bid_price1", "ask_price1"):
            v = float(getattr(self.quote, attr))
            if v == v and v > 0:
                return v
        tick = self._latest_tick()
        if tick is not None:
            v = float(tick["last_price"])
            if v == v and v > 0:
                return v
        return None

    def _check_quote_stop(self, now: datetime) -> None:
        if self.strategy.state is not StrategyState.IN_POSITION or self.strategy.trade is None:
            return
        if self.strategy.pending_reverse:
            return
        trade = self.strategy.trade
        q = self.quote
        tick = float(getattr(q, "price_tick", self.params.tick_size_for(now.date())))
        if tick != tick or tick <= 0:
            tick = self.params.tick_size_for(now.date())
        if trade.side is Side.SHORT:
            ask = float(q.ask_price1)
            px = ask if ask == ask and ask > 0 else self._quote_price()
            hit = px is not None and px >= trade.current_stop
            limit = trade.current_stop + tick
        else:
            bid = float(q.bid_price1)
            px = bid if bid == bid and bid > 0 else self._quote_price()
            hit = px is not None and px <= trade.current_stop
            limit = trade.current_stop - tick
        if not hit:
            return
        reason = (
            ExitReason.INITIAL_STOP
            if abs(trade.current_stop - trade.initial_stop) < 1e-9
            else ExitReason.TRAILING_STOP
        )
        self.log.warning("STOP_TRIGGER side=%s trigger=%.1f stop=%.1f limit=%.1f",
                         trade.side.value, px, trade.current_stop, limit)
        self.journal.write("stop_trigger", trade_id=trade.trade_id, side=trade.side.value,
                           trigger=px, stop=trade.current_stop, limit=limit)
        self._close_market(now, reason,
                           f"实时价 {px:.1f} 触及 {trade.current_stop:.1f}，限价 {limit:.1f}",
                           limit_price=limit)

    def _close_for_engine_exit(self, now: datetime) -> None:
        trade = self.strategy.trade
        if trade is None or not trade.closed:
            return
        reason = trade.exit_reason or ExitReason.RISK_ABORT
        self._close_market(now, reason, trade.notes, engine_already_closed=True)

    def _close_market(self, now: datetime, reason: ExitReason, note: str,
                      engine_already_closed: bool = False,
                      limit_price: Optional[float] = None) -> None:
        trade = self.strategy.trade
        if trade is None or trade.closed and not engine_already_closed:
            return
        direction = "SELL" if trade.side is Side.LONG else "BUY"
        pos = self._position()
        if pos <= 0:
            self.log.error("CLOSE_NO_POSITION trade=%s", trade.trade_id)
            self.strategy.state = StrategyState.ERROR
            self._save_state()
            return
        fill = None
        if limit_price is not None:
            fill = self._send_limit(direction, "CLOSE", pos, limit_price, timeout=1.0)
            if fill is not None:
                self.log.info("STOP_LIMIT_FILL trade=%s limit=%.1f fill=%.1f",
                              trade.trade_id, limit_price, fill)
            else:
                pos2 = self._position()
                self.log.critical("STOP_LIMIT_MISS trade=%s limit=%.1f pos=%d，转市价兜底",
                                  trade.trade_id, limit_price, pos2)
                self.journal.write("stop_limit_miss", trade_id=trade.trade_id,
                                   limit_price=limit_price, position=pos2)
                if pos2 > 0:
                    fill = self._send_market(direction, "CLOSE", pos2)
        else:
            fill = self._send_market(direction, "CLOSE", pos)
        if fill is None:
            self.log.critical("CLOSE_FAILED trade=%s reason=%s，转人工处理", trade.trade_id, reason.value)
            self.strategy.state = StrategyState.ERROR
            self.journal.write("close_failed", trade_id=trade.trade_id, reason=reason.value)
            self._save_state()
            return
        if trade.closed:
            # 引擎已按理论价结算，这里用真实成交价重算
            trade.exit_price = fill
            trade.exit_time = now
            trade.pnl_points = round(trade.side.sign * (fill - trade.entry_price), 8)
            trade.pnl_cny = round(trade.pnl_points * trade.multiplier * trade.lots, 4)
        else:
            self.strategy.force_exit(price=fill, ts=now, reason=reason, note=note)
        self.journal.write("exit", **trade.as_row())
        self.log.info("LIVE_EXIT %s reason=%s fill=%.1f pnl=%.0f",
                      trade.trade_id, trade.exit_reason.value if trade.exit_reason else reason.value,
                      fill, trade.pnl_cny or 0)
        self._save_state()
        self._snapshot_account(trade)

    def _flatten_orphan(self, now: datetime) -> None:
        """没有策略状态但账户有持仓时的最后防线：直接市价平掉。"""
        pos = self.api.get_position(self.symbol)
        long_v = int(getattr(pos, "pos_long", 0) or 0)
        short_v = int(getattr(pos, "pos_short", 0) or 0)
        if long_v > 0:
            fill = self._send_market("SELL", "CLOSE", long_v)
            self.log.critical("ORPHAN_FLATTEN side=LONG volume=%d fill=%s", long_v, fill)
        if short_v > 0:
            fill = self._send_market("BUY", "CLOSE", short_v)
            self.log.critical("ORPHAN_FLATTEN side=SHORT volume=%d fill=%s", short_v, fill)
        self.journal.write("orphan_flatten", now=str(now), long=long_v, short=short_v)
        self._save_state()

    # ------------------------------------------------------------------ run
    def run(self, once: bool = False, max_days: Optional[int] = None) -> None:
        import signal

        def _request_stop(signum, frame):  # noqa: ANN001
            self._stop_requested = True
            self.log.critical("STOP_SIGNAL signum=%s，准备平仓退出", signum)

        signal.signal(signal.SIGTERM, _request_stop)
        signal.signal(signal.SIGINT, _request_stop)

        kill_file = STATE_DIR / "KILL"
        if kill_file.exists():
            raise RuntimeError(f"检测到 {kill_file}，拒绝启动实盘/模拟盘")
        self.bootstrap()
        days_seen = 0
        last_day = None
        while True:
            self._sleep(0.2)
            now = self._now()
            if self._stop_requested:
                self.log.critical("STOP_REQUESTED 执行退出前检查")
                if self._position() > 0:
                    self._flatten_orphan(now)
                return

            # 人工总开关
            if kill_file.exists():
                self.log.critical("KILL_SWITCH 检测到 %s，停止交易并平仓", kill_file)
                if self._position() > 0:
                    self._flatten_orphan(now)
                return

            # 状态不一致/平仓失败后的兜底：账户有仓但策略已无持仓
            if self.live and self._position() > 0 and (
                self.strategy.trade is None or self.strategy.trade.closed
            ):
                self.log.critical("LIVE_ORPHAN_POSITION，执行兜底平仓")
                self._flatten_orphan(now)
            # 非交易窗口：等待，避免无意义日志
            if not (WINDOW_START <= now.time() <= WINDOW_END):
                if once:
                    self.log.info("OUTSIDE_WINDOW now=%s，--once 退出", now)
                    return
                self._sleep(5)
                continue

            if self.day != now.date():
                self._prepare_day(now)
                days_seen += 1
                last_day = now.date()

            # 行情断线保护：入场后若行情超过 15 秒不更新，主动平仓并告警
            qdt = self._quote_time()
            if (self.strategy.state is StrategyState.IN_POSITION
                    and self.entry_monotonic > 0
                    and time.monotonic() - self.entry_monotonic > 15
                    and qdt is not None
                    and (now - qdt).total_seconds() > 15):
                self.log.critical("DATA_STALE now=%s quote=%s，尝试市价平仓", now, qdt)
                self.journal.write("data_stale", now=str(now), quote=str(qdt))
                self._close_market(now, ExitReason.DATA_GAP, "行情超过 15 秒未更新")

            if (not self.entry_done and self.strategy.state is StrategyState.IDLE
                    and now.time() >= dtime(8, 59) and now.time() < dtime(9, 0)):
                self._prepare_auction(now)

            if (not self.entry_done and self.strategy.state is StrategyState.IDLE
                    and now.time() >= dtime(9, 1)):
                self.entry_done = True
                self.strategy.mark_skipped("no_open_tick", "09:00~09:01 未取得集合竞价 tick")
                self.journal.write("skip", reason="no_open_tick")
                self._save_state()

            self._try_entry(now)
            self._process_closed_bars(now)
            if self.strategy.state is StrategyState.IN_POSITION:
                self._check_quote_stop(now)
            if self.strategy.state is StrategyState.IN_POSITION and now.time() >= dtime(9, 5):
                self._close_market(now, ExitReason.FORCE_0905, "09:05 兜底强平")

            if now.time() >= WINDOW_END:
                if self.strategy.state is StrategyState.IN_POSITION:
                    self.log.critical("WINDOW_END_STILL_POSITION trade=%s", self.strategy.trade.trade_id if self.strategy.trade else "?")
                    self._close_market(now, ExitReason.RISK_ABORT, "窗口结束仍持仓")
                self.window_done = True
                if once:
                    self.log.info("WINDOW_DONE date=%s，--once 退出", now.date())
                    return
                if max_days and days_seen >= max_days:
                    self.log.info("MAX_DAYS_REACHED %d", days_seen)
                    return
                self._sleep(30)

    def _snapshot_account(self, trade) -> None:
        """平仓后记录账户实际手续费/权益，供日报扣费使用。"""
        try:
            self._sleep(0.5)
            acct = self.api.get_account()
            commission = float(acct.commission)
            if commission != commission:
                commission = 0.0
            delta = max(0.0, commission - self.day_commission_start)
            self.journal.write(
                "account_snapshot", date=trade.date.isoformat(),
                trade_id=trade.trade_id, commission=commission,
                commission_start=self.day_commission_start,
                commission_delta=delta, balance=float(acct.balance),
                available=float(acct.available), close_profit=float(acct.close_profit),
                float_profit=float(acct.float_profit), margin=float(acct.margin),
            )
            self.log.info("ACCOUNT_SNAPSHOT commission=%.2f delta=%.2f balance=%.2f",
                          commission, delta, float(acct.balance))
        except Exception as exc:  # noqa: BLE001
            self.log.warning("ACCOUNT_SNAPSHOT_FAILED %s: %s", type(exc).__name__, exc)

    def close(self) -> None:
        try:
            self.journal.write("shutdown", state=self.strategy.state.value)
            self.journal.close()
        finally:
            self.api.close()


def parse_args(argv: Optional[List[str]] = None):
    p = argparse.ArgumentParser(description="棕榈油 09:00 跳空策略实时模拟/实盘运行器")
    p.add_argument("--symbol", default="DCE.p2705")
    p.add_argument("--params", choices=["A", "B"], default="A")
    p.add_argument("--check", action="store_true", help="只做登录/行情/账户自检")
    p.add_argument("--once", action="store_true", help="运行到下一个 09:06 后退出")
    p.add_argument("--continuous", action="store_true", help="每日循环运行")
    p.add_argument("--max-days", type=int, default=None)
    p.add_argument("--dry-run", action="store_true", help="不发单，只按盘口模拟成交")
    p.add_argument("--init-balance", type=float, default=1_000_000.0)
    p.add_argument("--live", action="store_true", help="连接首创实盘 TqAccount（危险）")
    p.add_argument("--confirm-live", action="store_true", help="确认实盘，必须与 --live 同用")
    p.add_argument("--account-config", default=None,
                   help="含 auth/account 的 JSON（如 config.act3.json）")
    p.add_argument("--broker", default=os.getenv("TQ_BROKER", "B北京首创"))
    p.add_argument("--account-id", default=os.getenv("TQ_ACCOUNT_ID", ""))
    p.add_argument("--account-pass", default=os.getenv("TQ_ACCOUNT_PASS", ""))
    p.add_argument("--max-lots", type=int, default=1,
                   help="实盘手数；首期硬上限 6 手")
    return p.parse_args(argv)


def main(argv: Optional[List[str]] = None) -> int:
    args = parse_args(argv)
    user = os.getenv("TQ_USER", "")
    pwd = os.getenv("TQ_PASS", "")
    broker = args.broker
    account_id = args.account_id
    account_pass = args.account_pass

    # 实盘优先从受控 JSON 读取账号，避免把密码写进 systemd unit/命令行
    if args.account_config:
        import json
        cfg = json.loads(Path(args.account_config).read_text(encoding="utf-8"))
        auth_cfg = cfg.get("auth", {})
        ac_cfg = cfg.get("account", {})
        user = user or auth_cfg.get("user", "")
        pwd = pwd or auth_cfg.get("password", "")
        broker = ac_cfg.get("broker", broker)
        account_id = ac_cfg.get("user", account_id)
        account_pass = ac_cfg.get("password", account_pass)

    if not user or not pwd:
        raise SystemExit("缺少天勤账号：设置 TQ_USER/TQ_PASS 或传 --account-config")
    from tqsdk import TqAuth

    if args.live:
        if not args.confirm_live:
            raise SystemExit("实盘模式必须同时传 --confirm-live；本次不会连接实盘")
        if not (1 <= args.max_lots <= 6):
            raise SystemExit("实盘首期手数必须在 1~6 之间（硬上限 6 手）")
        if not (account_id and account_pass):
            raise SystemExit("实盘需要 --account-id/--account-pass 或 --account-config")
        from tqsdk import TqAccount
        account = TqAccount(broker, account_id, account_pass)
        trader = LivePaperTrader(
            args.symbol, args.params, TqAuth(user, pwd),
            dry_run=args.dry_run, account=account, live=True, lots=args.max_lots,
        )
        trader.log.critical("LIVE_MODE_CONFIRMED broker=%s account=%s symbol=%s lots=%d",
                            broker, account_id, args.symbol, args.max_lots)
    else:
        trader = LivePaperTrader(
            args.symbol, args.params, TqAuth(user, pwd),
            init_balance=args.init_balance, dry_run=args.dry_run, lots=1,
        )
    try:
        if args.check:
            trader.bootstrap(close_orphan=False)
            # 打印最近几根 K 线，便于确认行情链路
            for _, row in trader.klines.tail(3).iterrows():
                dt = trader._ks_to_datetime(row["datetime"])
                print(f"KLINE {dt} O={row['open']} H={row['high']} L={row['low']} C={row['close']}")
            print(f"CHECK_OK symbol={args.symbol} quote={trader.quote.datetime} "
                  f"balance={trader.api.get_account().balance}")
            return 0
        if not args.once and not args.continuous:
            raise SystemExit("请指定 --check / --once / --continuous 之一")
        if args.once:
            trader.run(once=True)
        else:
            trader.run(once=False, max_days=args.max_days)
        return 0
    finally:
        trader.close()


if __name__ == "__main__":
    raise SystemExit(main())
