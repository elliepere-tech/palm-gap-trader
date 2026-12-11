# -*- coding: utf-8 -*-
"""棕榈油 09:00 跳空策略 · 三合约并行实盘执行器（v2: p2701 / p2705 / p2709）。

单 TqApi 实例同时监控与交易 1月 / 5月 / 9月 三个合约，避免同账户多连接互踢。
严格遵循 TRADING_RULES 2026-12-10 版（2026-12-11 起执行）。
"""
from __future__ import annotations

import argparse
import json
import logging
import os
import signal as os_signal
import time as time_mod
from datetime import date, datetime, time as dtime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

from tqsdk import TqAccount, TqApi, TqAuth, TqKq

from .config import LOG_DIR, STATE_DIR, StrategyParams
from .models import Bar, ExitReason, Side
from .night_auction import NightAuctionManager
from .rules_v2 import (
    DEFAULT_SYMBOLS,
    MIN_RESUME_OI,
    RiskTracker,
    compute_slot_lots,
    contract_month_slot,
    gap_range_for,
    in_trading_window,
    oi_rule_for,
    pick_dominant_symbol,
    resolve_slot_symbol,
    symbol_product,
)
from .strategy import PalmGapStrategy, SkipDay, is_at_limit_price, round_stop

BJ_TZ = timezone(timedelta(hours=8))
LOG = logging.getLogger("palm_gap.multi")
KILL_FILE = STATE_DIR / "KILL"
MULTI_STATE_FILE = STATE_DIR / "live_state_multi.json"
LEGACY_STATE_FILE = STATE_DIR / "live_state.json"
RISK_STATE_FILE = STATE_DIR / "risk_v2_state.json"
SLOT_LOTS_FILE = STATE_DIR / "slot_lots.json"
AUCTION_CFG_FILE = STATE_DIR / "config.wallet.json"
AUCTION_STATE_FILE = STATE_DIR / "auction_state.json"
AUCTION_CMD_FILE = STATE_DIR / "auction_cmd.json"


def load_slot_lots_override() -> Dict[str, Optional[int]]:
    if SLOT_LOTS_FILE.exists():
        try:
            raw = json.loads(SLOT_LOTS_FILE.read_text(encoding="utf-8"))
            out: Dict[str, Optional[int]] = {}
            for k, v in raw.items():
                out[k] = None if v is None else max(0, min(50, int(v)))
            return out
        except Exception:
            pass
    return {}


def bj_now() -> datetime:
    return datetime.now(BJ_TZ).replace(tzinfo=None)


def ns_to_bj(ns: int) -> datetime:
    return datetime.fromtimestamp(ns / 1e9, tz=timezone.utc).astimezone(BJ_TZ).replace(tzinfo=None)


def _finite(v: Any) -> Optional[float]:
    try:
        x = float(v)
        return x if x == x else None
    except (TypeError, ValueError):
        return None


class JsonlJournal:
    def __init__(self, path: Path) -> None:
        self.path = path
        self.path.parent.mkdir(parents=True, exist_ok=True)

    def write(self, event: str, **fields: Any) -> None:
        rec = {"ts": bj_now().isoformat(timespec="seconds"), "event": event, **fields}
        with self.path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(rec, ensure_ascii=False, default=str) + "\n")


class SlotRunner:
    """单个合约槽位（01 / 05 / 09）的当日状态机封装。"""

    def __init__(self, symbol: str, logger: logging.Logger) -> None:
        self.symbol = symbol
        self.product = symbol_product(symbol)
        self.slot = contract_month_slot(symbol)
        self.risk_key = f"{self.product}_{self.slot}"
        self.log = logger
        self.day: Optional[date] = None
        self.prev_close: Optional[float] = None
        self.oi: float = 0.0
        self.volume: float = 0.0
        self.stop_points: Optional[float] = None
        self.tier_max_lots: int = 0
        self.tier_label: str = "-"
        self.is_dominant: bool = False
        self.lots: int = 0
        self.entry_done: bool = False
        self.window_done: bool = False
        self.processed_bars: set = set()
        self.pending_signal = None
        self.strategy: Optional[PalmGapStrategy] = None

    def reset_day(self, d: date, klines_df, quote, risk: RiskTracker) -> None:
        self.day = d
        self.entry_done = False
        self.window_done = False
        self.processed_bars.clear()
        self.pending_signal = None
        self.prev_close = None
        self.is_dominant = False
        self.lots = 0

        self.oi = float(_finite(getattr(quote, "open_interest", 0.0)) or 0.0)
        self.volume = float(_finite(getattr(quote, "volume", 0.0)) or 0.0)
        sp, max_l, label = oi_rule_for(self.slot, self.oi, product=self.product)
        self.stop_points = sp
        self.tier_max_lots = max_l
        self.tier_label = label

        gmin, gmax = gap_range_for(self.product)
        params = StrategyParams(
            name=f"V2_{self.product}_{self.slot}",
            gap_min=gmin,
            gap_max=gmax,
            stop_points=sp if sp is not None else 10.0,
        )
        self.strategy = PalmGapStrategy(params=params, lots=1, multiplier=10, logger=self.log)
        self.strategy.start_session(d, self.symbol)

        cutoff = datetime.combine(d, dtime(9, 0))
        candidates = []
        for _, row in klines_df.iterrows():
            dt_ns = int(row["datetime"])
            if dt_ns <= 0:
                continue
            dt = ns_to_bj(dt_ns)
            c = _finite(row["close"])
            if dt < cutoff and c and c > 0:
                candidates.append((dt, c))
        if candidates:
            self.prev_close = max(candidates)[1]

        if not in_trading_window(d):
            self.entry_done = True
            self.strategy.mark_skipped("outside_trading_window", f"date={d}")
            return

        if (self.product == "OI" and self.oi < MIN_RESUME_OI) or (self.product == "P" and self.oi <= MIN_RESUME_OI):
            self.entry_done = True
            self.strategy.mark_skipped("wait_oi_10k", f"{self.symbol} oi={self.oi:.0f}")
            return

        ok_risk, reason = risk.can_trade(self.risk_key, d)
        if not ok_risk:
            self.entry_done = True
            self.strategy.mark_skipped("risk_halted", reason)
            return

        if sp is None:
            self.entry_done = True
            self.strategy.mark_skipped("oi_skip_tier", f"slot={self.slot} oi={self.oi:.0f} ({label})")
            return

        exp = str(getattr(quote, "expire_datetime", "") or "")[:10]
        if exp:
            try:
                if (date.fromisoformat(exp) - d).days <= 3:
                    self.entry_done = True
                    self.strategy.mark_skipped("contract_near_expiry", f"expire={exp}")
            except ValueError:
                pass

    def as_dict(self) -> Dict[str, Any]:
        st = self.strategy.state.value if self.strategy else "IDLE"
        tr = self.strategy.trade if self.strategy else None
        return {
            "symbol": self.symbol,
            "product": self.product,
            "slot": self.slot,
            "day": self.day.isoformat() if self.day else None,
            "state": st,
            "prev_close": self.prev_close,
            "oi": int(self.oi),
            "volume": int(self.volume),
            "tier_label": self.tier_label,
            "stop_points": self.stop_points,
            "is_dominant": self.is_dominant,
            "lots": self.lots,
            "skip_reason": self.strategy.skip_reason if self.strategy else None,
            "trade_id": tr.trade_id if tr else None,
            "side": tr.side.value if tr else None,
            "entry": tr.entry_price if tr else None,
            "stop": tr.current_stop if tr else None,
            "exit_reason": tr.exit_reason.value if (tr and tr.exit_reason) else None,
            "exit_price": tr.exit_price if tr else None,
            "pnl_cny": tr.pnl_cny if tr else None,
        }


class MultiContractLiveRunner:
    def __init__(self, symbols: List[str], auth: TqAuth, account, live_mode: bool) -> None:
        self.symbols = symbols
        self.live_mode = live_mode
        self.api = TqApi(auth=auth, account=account, web_gui=False)
        self.quotes = {s: self.api.get_quote(s) for s in symbols}
        self.klines = {s: self.api.get_kline_serial(s, 60, 30) for s in symbols}
        self.ticks = {s: self.api.get_tick_serial(s, 100) for s in symbols}
        self.slots = {s: SlotRunner(s, LOG) for s in symbols}
        self.risk = RiskTracker(RISK_STATE_FILE)
        self.journal = JsonlJournal(LOG_DIR / f"live_multi_{bj_now():%Y%m%d_%H%M%S}.jsonl")
        self.day: Optional[date] = None
        self._stop_flag = False
        self._last_state_save = 0.0
        self._last_auction_save = 0.0
        self._last_acct_snapshot: Dict[str, Any] = {}
        self.night_auction = NightAuctionManager(
            cfg_path=str(AUCTION_CFG_FILE),
            broker_label="B北京首创 (10****1808)",
            mode=("live" if live_mode else "sim"),
        )
        self.night_auction.bind_api(
            self.api,
            broker_label="B北京首创 (10****1808)",
            mode=("live" if live_mode else "sim"),
        )

    def _refresh_account_snapshot(self) -> Dict[str, Any]:
        try:
            acct = self.api.get_account()
            bal = float(_finite(acct.balance) or 0.0)
            avail = float(_finite(acct.available) or 0.0)
            margin = float(_finite(acct.margin) or 0.0)
            self._last_acct_snapshot = {
                "balance": round(bal, 2),
                "available": round(avail, 2),
                "margin": round(margin, 2),
                "float_profit": round(float(_finite(acct.float_profit) or 0.0), 2),
                "close_profit": round(float(_finite(acct.close_profit) or 0.0), 2),
                "commission": round(float(_finite(acct.commission) or 0.0), 2),
                "margin_ratio": round(margin / bal, 4) if bal > 0 else 0.0,
                "updated_at": bj_now().isoformat(timespec="seconds"),
            }
        except Exception:
            pass
        return self._last_acct_snapshot

    def save_state(self) -> None:
        acct = self._refresh_account_snapshot()
        payload = {
            "mode": "LIVE" if self.live_mode else "SIM",
            "day": self.day.isoformat() if self.day else None,
            "updated_at": bj_now().isoformat(timespec="seconds"),
            "account": acct,
            "contracts": {s: sr.as_dict() for s, sr in self.slots.items()},
        }
        MULTI_STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
        MULTI_STATE_FILE.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")

        # 兼容旧单合约状态文件（优先写 5 月合约）
        p5 = self.slots.get("DCE.p2705") or next(iter(self.slots.values()))
        d5 = p5.as_dict()
        LEGACY_STATE_FILE.write_text(json.dumps({
            "day": d5["day"],
            "state": d5["state"],
            "trade_id": d5["trade_id"],
            "symbol": d5["symbol"],
            "side": d5["side"],
            "entry": d5["entry"],
            "stop": d5["stop"],
            "exit_reason": d5["exit_reason"],
            "exit_price": d5["exit_price"],
            "updated_at": payload["updated_at"],
        }, ensure_ascii=False, indent=2), encoding="utf-8")

    def run_check(self) -> None:
        self.api.wait_update(deadline=time_mod.time() + 10)
        d = bj_now().date()
        self._prepare_day(d)
        acct = self._refresh_account_snapshot()
        LOG.info("CHECK_ACCOUNT balance=%.2f available=%.2f margin=%.2f",
                 acct.get("balance", 0), acct.get("available", 0), acct.get("margin", 0))
        for s, sr in self.slots.items():
            q = self.quotes[s]
            LOG.info("CHECK_CONTRACT %s last=%.1f vol=%d oi=%d tier=%s stop=%s lots=%d dom=%s state=%s",
                     s, float(_finite(q.last_price) or 0.0), int(sr.volume), int(sr.oi),
                     sr.tier_label, sr.stop_points, sr.lots, sr.is_dominant,
                     sr.strategy.state.value if sr.strategy else "-")
        self.save_state()

    def _ensure_symbol_subscribed(self, sym: str) -> bool:
        if sym in self.quotes:
            return True
        try:
            self.quotes[sym] = self.api.get_quote(sym)
            self.klines[sym] = self.api.get_kline_serial(sym, 60, 30)
            self.ticks[sym] = self.api.get_tick_serial(sym, 100)
            return True
        except Exception as exc:
            LOG.warning("订阅合约失败 %s: %s", sym, exc)
            return False

    def _pick_dominants(self) -> Dict[str, str]:
        doms: Dict[str, str] = {}
        for prod in ("P", "OI"):
            vols = {s: float(_finite(self.quotes[s].volume) or 0.0) for s, sr in self.slots.items() if sr.product == prod}
            ois = {s: float(_finite(self.quotes[s].open_interest) or sr.oi) for s, sr in self.slots.items() if sr.product == prod}
            if vols:
                doms[prod] = pick_dominant_symbol(vols, ois, product=prod)
        return doms

    def _prepare_day(self, d: date) -> None:
        self.day = d
        # 交割月前 5 个交易日自动切换至下一年度同月合约
        resolved = {}
        for old_sym, sr in self.slots.items():
            new_sym = resolve_slot_symbol(sr.slot, d, product=sr.product)
            if new_sym != old_sym:
                LOG.info("CONTRACT_ROLL prod=%s slot=%s old=%s new=%s date=%s", sr.product, sr.slot, old_sym, new_sym, d)
                if self._ensure_symbol_subscribed(new_sym):
                    sr = SlotRunner(new_sym, LOG)
                else:
                    sr = SlotRunner(new_sym, LOG)
                    sr.entry_done = True
                    sr.strategy = PalmGapStrategy(StrategyParams(name=f"V2_{sr.product}_{sr.slot}", gap_min=1.0, gap_max=40.0, stop_points=10.0), lots=1)
                    sr.strategy.start_session(d, new_sym)
                    sr.strategy.mark_skipped("wait_listing", f"{new_sym} 尚未上市")
                    resolved[new_sym] = sr
                    continue
            resolved[new_sym] = sr
        self.slots = resolved
        self.symbols = [s for s in resolved.keys() if s in self.quotes]

        for s, sr in self.slots.items():
            if s in self.quotes:
                sr.reset_day(d, self.klines[s], self.quotes[s], self.risk)

        doms = self._pick_dominants()
        acct = self._refresh_account_snapshot()
        avail = acct.get("available", 200000.0)
        bal = acct.get("balance", avail)
        used_ratio = acct.get("margin_ratio", 0.0)
        overrides = load_slot_lots_override()

        for s, sr in self.slots.items():
            sr.is_dominant = (s == doms.get(sr.product, ""))
            if sr.entry_done or sr.stop_points is None:
                sr.lots = 0
                continue
            ov = overrides.get(s)
            if ov is not None:
                sr.lots = min(ov, sr.tier_max_lots, 500)
            else:
                q = self.quotes[s]
                px = float(_finite(q.last_price) or sr.prev_close or 8500.0)
                margin_per_lot = px * 10.0 * 0.10
                slot_risk = self.risk._ensure_key(sr.risk_key)
                sr.lots = compute_slot_lots(
                    is_dominant=sr.is_dominant,
                    oi=sr.oi,
                    tier_max_lots=sr.tier_max_lots,
                    trading_days_done=slot_risk.trading_days,
                    sub_equity=slot_risk.equity,
                    available_margin=avail,
                    margin_per_lot=margin_per_lot,
                    used_margin_ratio=used_ratio,
                    product=sr.product,
                )
            sr.strategy.lots = max(1, sr.lots)
            if sr.lots <= 0:
                sr.entry_done = True
                reason = "manual_lots_zero" if ov == 0 else "margin_or_oi_zero"
                sr.strategy.mark_skipped(reason, f"oi={sr.oi:.0f} used_ratio={used_ratio:.2%}")

        # 菜油 OI 总保证金检查（<= 权益 80%）
        oi_slots = [sr for sr in self.slots.values() if sr.product == "OI" and sr.lots > 0 and not sr.entry_done]
        if oi_slots and bal > 0:
            def _oi_margin():
                return sum(
                    sr.lots * float(_finite(self.quotes[sr.symbol].last_price) or sr.prev_close or 9400.0) * 10.0 * 0.08
                    for sr in oi_slots if sr.lots > 0
                )
            if _oi_margin() > bal * 0.80:
                for sr in oi_slots:
                    if sr.is_dominant and sr.lots > 1:
                        sr.lots = 1
                        sr.strategy.lots = 1
            if _oi_margin() > bal * 0.80:
                keep = max(oi_slots, key=lambda x: x.oi)
                for sr in oi_slots:
                    if sr is not keep:
                        sr.lots = 0
                        sr.entry_done = True
                        sr.strategy.mark_skipped("oi_margin_80_cap", "超权益80%只留最大非主力")
            if _oi_margin() > bal * 0.80:
                for sr in oi_slots:
                    sr.lots = 0
                    sr.entry_done = True
                    sr.strategy.mark_skipped("oi_margin_80_cap", "超权益80%停开")

        self.save_state()

    def _place_limit_entry(self, sr: SlotRunner, side: Side, open_px: float, tick_size: float) -> Optional[float]:
        """按第 6 节：在 O 挂限价，最多追 1 点；未成交撤单放弃，不追市价。"""
        direction = "BUY" if side is Side.LONG else "SELL"
        limit_px = open_px + tick_size if side is Side.LONG else open_px - tick_size
        order = self.api.insert_order(
            symbol=sr.symbol,
            direction=direction,
            offset="OPEN",
            volume=sr.lots,
            limit_price=limit_px,
        )
        deadline = time_mod.monotonic() + 1.2
        while time_mod.monotonic() < deadline:
            self.api.wait_update(deadline=time_mod.time() + 0.15)
            if order.status == "FINISHED":
                break
        if order.status != "FINISHED":
            self.api.cancel_order(order)
            self.api.wait_update(deadline=time_mod.time() + 0.3)
        filled = int(order.volume_orign - order.volume_left)
        if filled <= 0:
            return None
        if filled < sr.lots:
            sr.lots = filled
            sr.strategy.lots = filled
        return float(_finite(order.trade_price) or limit_px)

    def _place_exit(self, sr: SlotRunner, side: Side, ref_px: float, tick_size: float) -> float:
        """按第 5/6 节：盘口可成交限价追 2 跳，再不行 FAK 市价兜底。"""
        direction = "SELL" if side is Side.LONG else "BUY"
        q = self.quotes[sr.symbol]
        if side is Side.LONG:
            bid = _finite(q.bid_price1) or ref_px
            limit_px = bid - 2 * tick_size
        else:
            ask = _finite(q.ask_price1) or ref_px
            limit_px = ask + 2 * tick_size

        order = self.api.insert_order(
            symbol=sr.symbol,
            direction=direction,
            offset="CLOSETODAY",
            volume=sr.lots,
            limit_price=limit_px,
            advanced="FAK",
        )
        deadline = time_mod.monotonic() + 1.0
        while time_mod.monotonic() < deadline:
            self.api.wait_update(deadline=time_mod.time() + 0.15)
            if order.status == "FINISHED":
                break
        filled = int(order.volume_orign - order.volume_left)
        if filled < sr.lots:
            rem = sr.lots - filled
            mkt = self.api.insert_order(
                symbol=sr.symbol,
                direction=direction,
                offset="CLOSETODAY",
                volume=rem,
            )
            d2 = time_mod.monotonic() + 1.5
            while time_mod.monotonic() < d2:
                self.api.wait_update(deadline=time_mod.time() + 0.15)
                if mkt.status == "FINISHED":
                    break
            return float(_finite(mkt.trade_price) or limit_px)
        return float(_finite(order.trade_price) or limit_px)

    def _on_0859(self) -> None:
        assert self.day is not None
        # 08:59 集合竞价撮合出开盘价 O，立即按品种核算 Gap、OI 档位与手数，为 09:00:00 准时发单做好准备
        doms = self._pick_dominants()
        overrides = load_slot_lots_override()

        for s, sr in self.slots.items():
            if sr.entry_done or sr.pending_signal is not None or sr.strategy is None or s not in self.quotes:
                continue
            q = self.quotes[s]
            px = _finite(q.open) or _finite(q.last_price)
            if px is None or px <= 0 or sr.prev_close is None:
                continue
            if is_at_limit_price(px, _finite(q.upper_limit) or float("nan"), _finite(q.lower_limit) or float("nan")):
                sr.entry_done = True
                sr.strategy.mark_skipped("limit_locked_0859", f"px={px}")
                self.journal.write("skip", symbol=s, reason="limit_locked_0859", px=px)
                continue

            bid1 = _finite(q.bid_price1)
            ask1 = _finite(q.ask_price1)
            if bid1 and ask1 and (ask1 - bid1) > 6.0:
                sr.entry_done = True
                sr.strategy.mark_skipped("spread_too_wide_0859", f"bid1={bid1} ask1={ask1}")
                self.journal.write("skip", symbol=s, reason="spread_too_wide_0859", bid1=bid1, ask1=ask1)
                continue

            cur_oi = float(_finite(q.open_interest) or sr.oi)
            sp_now, max_l_now, lbl_now = oi_rule_for(sr.slot, cur_oi, product=sr.product)
            if sp_now is None:
                sr.entry_done = True
                sr.strategy.mark_skipped("oi_skip_tier_0859", f"slot={sr.slot} oi={cur_oi:.0f} ({lbl_now})")
                self.journal.write("skip", symbol=s, reason="oi_skip_tier_0859", oi=cur_oi)
                continue

            sr.oi = cur_oi
            sr.stop_points = sp_now
            sr.tier_max_lots = max_l_now
            sr.tier_label = lbl_now
            sr.is_dominant = (s == doms.get(sr.product, ""))
            gmin, gmax = gap_range_for(sr.product)
            sr.strategy.params = StrategyParams(
                name=f"V2_{sr.product}_{sr.slot}",
                gap_min=gmin,
                gap_max=gmax,
                stop_points=sp_now,
            )
            ov = overrides.get(s)
            if ov is not None:
                sr.lots = min(ov, max_l_now, 500)
            if sr.lots <= 0:
                sr.entry_done = True
                sr.strategy.mark_skipped("lots_zero_0859", f"ov={ov}")
                continue
            sr.strategy.lots = sr.lots

            bar0 = Bar(datetime=datetime.combine(self.day, dtime(9, 0)), open=px, high=px, low=px, close=px, contract=s)
            prev = Bar(datetime=datetime.combine(self.day, dtime(9, 0)) - timedelta(minutes=1),
                       open=sr.prev_close, high=sr.prev_close, low=sr.prev_close, close=sr.prev_close, contract=s)
            try:
                sr.pending_signal = sr.strategy.make_signal(prev, bar0)
                self.journal.write("auction_signal", symbol=s, open_0859=px, prev_close=sr.prev_close,
                                   gap=sr.pending_signal.gap, side=sr.pending_signal.side.value,
                                   stop=sr.pending_signal.initial_stop, lots=sr.lots)
            except SkipDay as exc:
                sr.entry_done = True
                sr.strategy.mark_skipped(exc.reason, exc.detail)
                self.journal.write("skip", symbol=s, reason=exc.reason, detail=exc.detail)
        self.save_state()

    def _on_0900_open(self) -> None:
        assert self.day is not None
        pending_orders = []  # [(symbol, sr, sig, open_px, limit_px, order)]

        for s, sr in self.slots.items():
            if sr.entry_done or sr.strategy is None:
                continue
            q = self.quotes[s]
            sig = sr.pending_signal
            if sig is not None:
                open_px = sig.open_0900
            else:
                open_px = _finite(q.open) or _finite(q.last_price)
                if open_px is None or open_px <= 0 or sr.prev_close is None:
                    continue
                if is_at_limit_price(open_px, _finite(q.upper_limit) or float("nan"), _finite(q.lower_limit) or float("nan")):
                    sr.entry_done = True
                    sr.strategy.mark_skipped("limit_locked_0900", f"open={open_px}")
                    continue
                bar0 = Bar(datetime=datetime.combine(self.day, dtime(9, 0)), open=open_px, high=open_px, low=open_px, close=open_px, contract=s)
                prev = Bar(datetime=datetime.combine(self.day, dtime(9, 0)) - timedelta(minutes=1),
                           open=sr.prev_close, high=sr.prev_close, low=sr.prev_close, close=sr.prev_close, contract=s)
                try:
                    sig = sr.strategy.make_signal(prev, bar0)
                except SkipDay as exc:
                    sr.entry_done = True
                    sr.strategy.mark_skipped(exc.reason, exc.detail)
                    self.journal.write("skip", symbol=s, reason=exc.reason, detail=exc.detail)
                    continue

            sr.entry_done = True
            tick_size = sr.strategy.params.tick_size_for(self.day)
            direction = "BUY" if sig.side is Side.LONG else "SELL"
            limit_px = open_px + tick_size if sig.side is Side.LONG else open_px - tick_size
            order = self.api.insert_order(
                symbol=sr.symbol,
                direction=direction,
                offset="OPEN",
                volume=sr.lots,
                limit_price=limit_px,
            )
            pending_orders.append((s, sr, sig, open_px, limit_px, order))

        if not pending_orders:
            return

        # 09:00:00 并发等待所有已发限价单成交（最多 1.2s），未成撤单放弃
        deadline = time_mod.monotonic() + 1.2
        while time_mod.monotonic() < deadline:
            self.api.wait_update(deadline=time_mod.time() + 0.15)
            if all(o.status == "FINISHED" for _, _, _, _, _, o in pending_orders):
                break

        for _, _, _, _, _, o in pending_orders:
            if o.status != "FINISHED":
                self.api.cancel_order(o)
        self.api.wait_update(deadline=time_mod.time() + 0.3)

        for s, sr, sig, open_px, limit_px, o in pending_orders:
            filled = int(o.volume_orign - o.volume_left)
            if filled <= 0:
                sr.strategy.mark_skipped("entry_unfilled", f"open={open_px}")
                self.journal.write("skip", symbol=s, reason="entry_unfilled", open=open_px)
                continue
            if filled < sr.lots:
                sr.lots = filled
                sr.strategy.lots = filled
            fill_px = float(_finite(o.trade_price) or limit_px)
            trade = sr.strategy.enter(sig, entry_price=fill_px, entry_time=datetime.combine(self.day, dtime(9, 0)))
            trade.initial_stop = sig.initial_stop
            trade.current_stop = sig.initial_stop
            self.journal.write("entry", symbol=s, side=sig.side.value, lots=sr.lots, open=open_px, fill=fill_px, stop=sig.initial_stop)
        self.save_state()

    def _on_window_tick(self, now: datetime) -> None:
        assert self.day is not None
        for s, sr in self.slots.items():
            if sr.strategy is None or sr.strategy.state.value != "IN_POSITION":
                continue
            tr = sr.strategy.trade
            if tr is None or tr.closed:
                continue

            # 1. 已收盘 1 分钟 K 线推进
            kdf = self.klines[s]
            for _, row in kdf.iterrows():
                dt_ns = int(row["datetime"])
                if dt_ns <= 0:
                    continue
                bdt = ns_to_bj(dt_ns)
                if bdt.date() != self.day or bdt.time() < dtime(9, 0) or bdt.time() > dtime(9, 4):
                    continue
                if bdt in sr.processed_bars:
                    continue
                # 确认该根 bar 已收盘（当前时间 >= bdt + 1m）
                if now < bdt + timedelta(minutes=1):
                    continue
                sr.processed_bars.add(bdt)
                b = Bar(
                    datetime=bdt,
                    open=float(row["open"]),
                    high=float(row["high"]),
                    low=float(row["low"]),
                    close=float(row["close"]),
                    contract=s,
                    volume=float(row["volume"]),
                )
                closed = sr.strategy.on_bar_close(b)
                if closed is not None and not closed.closed:
                    pass
                if sr.strategy.state.value == "DONE":
                    fill = self._place_exit(sr, tr.side, tr.exit_price or b.close, 1.0)
                    tr.exit_price = fill
                    tr.pnl_points = round(tr.side.sign * (fill - tr.entry_price), 4)
                    tr.pnl_cny = round(tr.pnl_points * 10.0 * sr.lots, 2)
                    self.risk.record_trade(sr.risk_key, self.day, tr.pnl_cny)
                    self.journal.write("exit", symbol=s, reason=tr.exit_reason.value, fill=fill, pnl_cny=tr.pnl_cny, lots=sr.lots)
                    break
                sr.strategy.preview_next_bar_stop(b)

            if sr.strategy.state.value != "IN_POSITION":
                continue

            # 2. 盘中实时价格触及止损
            last_px = _finite(self.quotes[s].last_price)
            if last_px and last_px > 0:
                res = sr.strategy.on_price(last_px, now)
                if res is not None:
                    fill = self._place_exit(sr, tr.side, last_px, 1.0)
                    tr.exit_price = fill
                    tr.pnl_points = round(tr.side.sign * (fill - tr.entry_price), 4)
                    tr.pnl_cny = round(tr.pnl_points * 10.0 * sr.lots, 2)
                    self.risk.record_trade(sr.risk_key, self.day, tr.pnl_cny)
                    self.journal.write("exit", symbol=s, reason=tr.exit_reason.value, fill=fill, pnl_cny=tr.pnl_cny, lots=sr.lots)
                    continue

            # 3. 09:05 兜底强平
            if now.time() >= dtime(9, 5):
                px = last_px or tr.entry_price
                fill = self._place_exit(sr, tr.side, px, 1.0)
                sr.strategy.force_exit(price=fill, ts=now, reason=ExitReason.FORCE_0905, note="09:05 强平")
                tr.pnl_points = round(tr.side.sign * (fill - tr.entry_price), 4)
                tr.pnl_cny = round(tr.pnl_points * 10.0 * sr.lots, 2)
                self.risk.record_trade(sr.risk_key, self.day, tr.pnl_cny)
                self.journal.write("exit", symbol=s, reason="force_0905", fill=fill, pnl_cny=tr.pnl_cny, lots=sr.lots)

    def _save_auction_state(self) -> None:
        try:
            snap = self.night_auction.snapshot()
            AUCTION_STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
            AUCTION_STATE_FILE.write_text(json.dumps(snap, ensure_ascii=False), encoding="utf-8")
        except Exception:
            pass

    def _process_auction_cmd(self) -> None:
        if not AUCTION_CMD_FILE.exists():
            return
        try:
            cmd = json.loads(AUCTION_CMD_FILE.read_text(encoding="utf-8"))
            AUCTION_CMD_FILE.unlink(missing_ok=True)
            act = str(cmd.get("action", "")).strip()
            if act == "start":
                self.night_auction.start(session=cmd.get("session"))
            elif act == "stop":
                self.night_auction.stop(session=cmd.get("session"))
            elif act == "config":
                self.night_auction.save_config(cmd.get("payload") or {})
            self._save_auction_state()
        except Exception as exc:
            LOG.warning("处理夜盘竞价指令失败: %s", exc)

    def run_continuous(self) -> None:
        def _sig(_signum, _frame):
            self._stop_flag = True

        os_signal.signal(os_signal.SIGTERM, _sig)
        os_signal.signal(os_signal.SIGINT, _sig)

        try:
            while not self._stop_flag:
                if KILL_FILE.exists():
                    LOG.critical("检测到 KILL 文件，停止交易")
                    break
                self.api.wait_update(deadline=time_mod.time() + 0.25)
                now = bj_now()
                d = now.date()
                t = now.time()

                if d.weekday() < 5 and t >= dtime(8, 50) and self.day != d:
                    self._prepare_day(d)
                if self.day == d and dtime(8, 59) <= t < dtime(9, 0):
                    self._on_0859()
                if self.day == d and dtime(9, 0) <= t < dtime(9, 1):
                    self._on_0900_open()
                if self.day == d and dtime(9, 0) <= t <= dtime(9, 6):
                    self._on_window_tick(now)
                if self.day == d and t >= dtime(9, 6):
                    for sr in self.slots.values():
                        if not sr.window_done and sr.strategy:
                            sr.strategy.end_session()
                            sr.window_done = True

                if time_mod.monotonic() - self._last_state_save > 10.0:
                    self._last_state_save = time_mod.monotonic()
                    self.save_state()

                self._process_auction_cmd()
                try:
                    self.night_auction.step()
                except Exception as exc:
                    LOG.warning("夜盘竞价 step 异常: %s", exc)
                if time_mod.monotonic() - self._last_auction_save > 1.0:
                    self._last_auction_save = time_mod.monotonic()
                    self._save_auction_state()
        finally:
            self.save_state()
            self.api.close()


def load_auth_and_account(cfg_path: str, live_mode: bool):
    raw = json.loads(Path(cfg_path).read_text(encoding="utf-8"))
    auth_cfg = raw.get("auth", {})
    acct_cfg = raw.get("account", {})
    auth = TqAuth(auth_cfg["user"], auth_cfg["password"])
    if live_mode:
        acct = TqAccount(acct_cfg["broker"], acct_cfg["user"], acct_cfg["password"])
    else:
        acct = TqKq()
    return auth, acct


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    ap = argparse.ArgumentParser(description="棕榈油 09:00 三合约并行执行器 (v2)")
    ap.add_argument("--symbols", default=",".join(DEFAULT_SYMBOLS))
    ap.add_argument("--account-config", required=True)
    ap.add_argument("--live", action="store_true")
    ap.add_argument("--confirm-live", action="store_true")
    ap.add_argument("--check", action="store_true")
    ap.add_argument("--continuous", action="store_true")
    args = ap.parse_args()

    if args.live and not args.confirm_live:
        raise SystemExit("实盘模式必须同时传 --confirm-live")
    symbols = [s.strip() for s in args.symbols.split(",") if s.strip()]
    auth, account = load_auth_and_account(args.account_config, args.live)
    runner = MultiContractLiveRunner(symbols=symbols, auth=auth, account=account, live_mode=args.live)
    if args.check:
        runner.run_check()
        return
    if args.continuous:
        runner.run_continuous()


if __name__ == "__main__":
    main()
