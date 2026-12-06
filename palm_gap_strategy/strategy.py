# -*- coding: utf-8 -*-
"""棕榈油 09:00 跳空策略核心状态机。

设计原则
--------
1. 纯逻辑，不依赖 tqsdk / pandas，便于单元测试与回放。
2. 所有 bar 都是“已收盘”的 1 分钟 K 线，datetime 为 K 线起始时间。
3. 离场严格按优先级：
   bar[0] 初始止损 -> bar[0] 首根反向 -> bar[1..4] 追踪止损 -> bar[4] 收盘强平
   -> 09:05 兜底强平（仅行情缺口/延迟时使用）。
4. 初始止损按最小变动价位取整：空单向上、多单向下。
"""
from __future__ import annotations

import logging
import math
from datetime import datetime, timedelta
from enum import Enum
from typing import List, Optional

from .config import StrategyParams
from .models import Bar, ExitReason, Side, Signal, Trade

LOG = logging.getLogger("palm_gap.strategy")


class StrategyState(str, Enum):
    IDLE = "IDLE"                 # 当日未开始
    IN_POSITION = "IN_POSITION"   # 持仓中
    DONE = "DONE"                 # 当日已平仓
    SKIPPED = "SKIPPED"           # 当日跳过
    ERROR = "ERROR"               # 异常，需要人工介入


class SkipDay(Exception):
    """当日不交易（不构成系统错误）。"""

    def __init__(self, reason: str, detail: str = "") -> None:
        super().__init__(f"{reason}: {detail}")
        self.reason = reason
        self.detail = detail


def round_stop(side: Side, raw_stop: float, tick_size: float) -> float:
    """止损价按最小变动价位取整。

    空单向上取整（更早止损），多单向下取整（更早止损）。
    使用 1e-9 容差避免 9284.000000001 / 2 的浮点误差。
    """
    if tick_size <= 0:
        raise ValueError("tick_size 必须大于 0")
    units = raw_stop / tick_size
    if side is Side.SHORT:
        rounded = math.ceil(units - 1e-9) * tick_size
    else:
        rounded = math.floor(units + 1e-9) * tick_size
    return round(rounded, 8)


def is_at_limit_price(price: float, upper_limit: float, lower_limit: float,
                      tick_size: float = 1.0) -> bool:
    """判断价格是否等于涨停/跌停板价（按 tick 容差）。

    集合竞价/开盘价只要等于涨跌停板价，按用户风控规则当日不交易。
    涨跌停价缺失或为 nan 时返回 False，由调用方决定是否继续。
    """
    try:
        p = float(price); u = float(upper_limit); l = float(lower_limit)
    except (TypeError, ValueError):
        return False
    if p != p or u != u or l != l:
        return False
    tol = max(abs(float(tick_size)) * 0.25, 1e-9)
    return (p >= u - tol) or (p <= l + tol)


class PalmGapStrategy:
    """单日单笔的 09:00 跳空状态机。"""

    def __init__(
        self,
        params: StrategyParams,
        lots: int = 1,
        multiplier: int = 10,
        logger: Optional[logging.Logger] = None,
    ) -> None:
        params.validate()
        if lots <= 0:
            raise ValueError("lots 必须为正整数")
        if multiplier <= 0:
            raise ValueError("multiplier 必须为正整数")

        self.params = params
        self.lots = lots
        self.multiplier = multiplier
        self.log = logger or LOG

        self.state: StrategyState = StrategyState.IDLE
        self.trade: Optional[Trade] = None
        self.signal: Optional[Signal] = None
        self.session_date = None
        self.session_contract: Optional[str] = None
        self.pending_reverse: bool = False
        self.bars: List[Bar] = []
        self.skip_reason: Optional[str] = None
        self.last_price: Optional[float] = None
        self.last_bar_time: Optional[datetime] = None

    # ------------------------------------------------------------------ day
    def start_session(self, day, contract: str) -> None:
        """开始一个交易日；若上一日仍有持仓则拒绝重置（需先强平）。"""
        if self.trade and not self.trade.closed:
            raise RuntimeError(
                f"上一交易日仍有未平仓持仓 {self.trade.trade_id}，禁止开始新交易日"
            )
        if not contract:
            raise ValueError("contract 不能为空")
        if self.session_date == day and self.session_contract == contract:
            return

        self.session_date = day
        self.session_contract = contract
        self.state = StrategyState.IDLE
        self.trade = None
        self.signal = None
        self.pending_reverse = False
        self.bars = []
        self.skip_reason = None
        self.last_price = None
        self.last_bar_time = None
        self.log.info("SESSION_START date=%s contract=%s params=%s", day, contract, self.params.name)

    def mark_skipped(self, reason: str, detail: str = "") -> None:
        if self.trade and not self.trade.closed:
            raise RuntimeError("持仓中不能标记跳过当日")
        self.state = StrategyState.SKIPPED
        self.skip_reason = reason
        self.log.warning("DAY_SKIP date=%s contract=%s reason=%s detail=%s",
                         self.session_date, self.session_contract, reason, detail)

    # ---------------------------------------------------------------- signal
    def make_signal(self, prev_bar: Bar, bar0: Bar) -> Signal:
        """由 09:00 前最后一根已收盘 K 线和 09:00 K 线生成信号。

        不满足条件时抛 SkipDay，调用方记录后跳过当日。
        """
        if self.state is not StrategyState.IDLE:
            raise RuntimeError(f"当前状态 {self.state.value} 不允许生成信号")
        prev_bar.validate()
        bar0.validate()

        if bar0.datetime.time().replace(second=0, microsecond=0) != self.params.entry_time:
            raise SkipDay("bar0_not_0900", f"bar0={bar0.datetime}")
        if bar0.datetime.second != 0 or bar0.datetime.microsecond != 0:
            raise SkipDay("bar0_not_exact_minute", f"bar0={bar0.datetime}")
        if prev_bar.contract != bar0.contract:
            raise SkipDay(
                "contract_roll",
                f"prev={prev_bar.contract} bar0={bar0.contract}",
            )
        if prev_bar.datetime >= bar0.datetime:
            raise SkipDay("prev_not_before_open", f"prev={prev_bar.datetime}")
        if not (prev_bar.close > 0 and bar0.open > 0):
            raise SkipDay("bad_price", f"prev_close={prev_bar.close} open={bar0.open}")

        gap = float(bar0.open) - float(prev_bar.close)
        if not (self.params.gap_min <= abs(gap) < self.params.gap_max):
            raise SkipDay(
                "gap_out_of_range",
                f"gap={gap:.1f} 需满足 {self.params.gap_min:g} <= |gap| < {self.params.gap_max:g}",
            )

        side = Side.LONG if gap > 0 else Side.SHORT
        raw_stop = (
            float(bar0.open) - self.params.stop_points
            if side is Side.LONG
            else float(bar0.open) + self.params.stop_points
        )
        tick_size = self.params.tick_size_for(bar0.datetime.date())
        stop = round_stop(side, raw_stop, tick_size)

        sig = Signal(
            date=bar0.datetime.date(),
            contract=bar0.contract,
            side=side,
            prev_close=float(prev_bar.close),
            open_0900=float(bar0.open),
            gap=gap,
            entry_price=float(bar0.open),
            raw_stop=raw_stop,
            initial_stop=stop,
            entry_time=bar0.datetime,
        )
        self.log.info(
            "SIGNAL date=%s contract=%s gap=%.1f side=%s entry=%.1f raw_stop=%.1f stop=%.1f",
            sig.date, sig.contract, sig.gap, sig.side.value, sig.entry_price, sig.raw_stop, sig.initial_stop,
        )
        return sig

    # ----------------------------------------------------------------- entry
    def enter(self, signal: Signal, entry_price: Optional[float] = None,
              entry_time: Optional[datetime] = None) -> Trade:
        """按信号建仓。返回 Trade（此时尚未离场）。

        entry_price 可覆盖为实盘成交价；止损会按实际成交价重新计算并取整。
        """
        if self.state is not StrategyState.IDLE:
            raise RuntimeError(f"当前状态 {self.state.value} 不允许开仓")
        if self.session_date is not None and signal.date != self.session_date:
            raise ValueError("信号日期与当前交易日不一致")
        if self.session_contract is not None and signal.contract != self.session_contract:
            raise ValueError("信号合约与当前交易日合约不一致")

        actual_entry = float(entry_price if entry_price is not None else signal.entry_price)
        actual_time = entry_time or signal.entry_time
        side = signal.side

        if entry_price is None:
            raw_stop = signal.raw_stop
            stop = signal.initial_stop
        else:
            raw_stop = (
                actual_entry - self.params.stop_points
                if side is Side.LONG
                else actual_entry + self.params.stop_points
            )
            tick_size = self.params.tick_size_for(actual_time.date())
            stop = round_stop(side, raw_stop, tick_size)

        trade = Trade(
            trade_id=f"{signal.date:%Y%m%d}-{signal.contract}",
            date=signal.date,
            contract=signal.contract,
            side=side,
            gap=signal.gap,
            prev_close=signal.prev_close,
            entry_time=actual_time,
            entry_price=actual_entry,
            raw_stop=raw_stop,
            initial_stop=stop,
            current_stop=stop,
            lots=self.lots,
            multiplier=self.multiplier,
        )
        self.trade = trade
        self.signal = signal
        self.state = StrategyState.IN_POSITION
        self.pending_reverse = False
        self.bars = []
        self.last_price = actual_entry
        self.log.info(
            "ENTRY trade=%s side=%s price=%.1f stop=%.1f lots=%d",
            trade.trade_id, side.value, actual_entry, stop, self.lots,
        )
        return trade

    # ------------------------------------------------------------- bar close
    def on_bar_close(self, bar: Bar) -> Optional[Trade]:
        """喂入一根已收盘 1 分钟 K 线；若触发离场则返回已平仓 Trade。"""
        if self.state is not StrategyState.IN_POSITION or self.trade is None:
            return None
        bar.validate()
        trade = self.trade

        if len(self.bars) == 0:
            # bar[0]：入场那根 K 线
            if bar.datetime != trade.entry_time:
                return self.force_exit(
                    price=bar.open, ts=bar.datetime, reason=ExitReason.DATA_GAP,
                    note=f"bar0 时间 {bar.datetime} != 入场时间 {trade.entry_time}",
                )
            if bar.contract != trade.contract:
                return self.force_exit(
                    price=bar.open, ts=bar.datetime, reason=ExitReason.DATA_GAP,
                    note=f"bar0 合约 {bar.contract} != {trade.contract}",
                )
            self.bars.append(bar)
            trade.bars_held = len(self.bars)
            trade.bar_highs.append(bar.high)
            trade.bar_lows.append(bar.low)
            trade.bar_closes.append(bar.close)
            self.last_bar_time = bar.datetime
            self.last_price = bar.close

            # 优先级 1：bar[0] 内初始止损
            if self._stop_hit(bar, trade.initial_stop):
                return self.force_exit(
                    price=trade.initial_stop, ts=bar.datetime,
                    reason=ExitReason.INITIAL_STOP, note="bar0 内触发初始止损",
                )

            # 优先级 2：bar[0] 收盘反向，等 bar[1] 开盘平仓
            if self._is_reverse_bar(bar, trade.side):
                self.pending_reverse = True
                self.log.info(
                    "FIRST_REVERSE_PENDING trade=%s bar0 open=%.1f close=%.1f",
                    trade.trade_id, bar.open, bar.close,
                )
            return None

        # bar[1..4]
        expected = self.last_bar_time + timedelta(minutes=1) if self.last_bar_time else None
        if expected is None or bar.datetime != expected:
            return self.force_exit(
                price=bar.open, ts=bar.datetime, reason=ExitReason.DATA_GAP,
                note=f"K线不连续 expected={expected} actual={bar.datetime}",
            )
        if bar.contract != trade.contract:
            return self.force_exit(
                price=bar.open, ts=bar.datetime, reason=ExitReason.DATA_GAP,
                note=f"合约不一致 {bar.contract} != {trade.contract}",
            )

        # 优先级 2：首根反向，bar[1] 开盘平仓（高于追踪止损）
        if self.pending_reverse:
            self.bars.append(bar)
            trade.bars_held = len(self.bars)
            trade.bar_highs.append(bar.high)
            trade.bar_lows.append(bar.low)
            trade.bar_closes.append(bar.close)
            self.last_bar_time = bar.datetime
            self.last_price = bar.open
            return self.force_exit(
                price=bar.open, ts=bar.datetime,
                reason=ExitReason.FIRST_REVERSE, note="bar0 收盘反向，bar1 开盘平仓",
            )

        # 优先级 3：用前一根 high/low 计算有效止损，只收紧不放宽
        prev_bar = self.bars[-1]
        if trade.side is Side.SHORT:
            new_stop = min(trade.current_stop, float(prev_bar.high))
        else:
            new_stop = max(trade.current_stop, float(prev_bar.low))
        if new_stop != trade.current_stop:
            self.log.info(
                "TRAIL_UPDATE trade=%s old=%.1f new=%.1f prev_bar=%s",
                trade.trade_id, trade.current_stop, new_stop, prev_bar.datetime,
            )
            trade.current_stop = new_stop

        self.bars.append(bar)
        trade.bars_held = len(self.bars)
        trade.bar_highs.append(bar.high)
        trade.bar_lows.append(bar.low)
        trade.bar_closes.append(bar.close)
        self.last_bar_time = bar.datetime
        self.last_price = bar.close

        if self._stop_hit(bar, trade.current_stop):
            reason = (
                ExitReason.INITIAL_STOP
                if abs(trade.current_stop - trade.initial_stop) < 1e-9
                else ExitReason.TRAILING_STOP
            )
            return self.force_exit(
                price=trade.current_stop, ts=bar.datetime,
                reason=reason,
                note=f"bar[{len(self.bars) - 1}] 触发有效止损 {trade.current_stop:.1f}",
            )

        # 优先级 4：5 根走完，bar[4] 收盘强平
        if len(self.bars) == 5:
            return self.force_exit(
                price=bar.close, ts=bar.datetime,
                reason=ExitReason.TIME_STOP, note="5 分钟窗口结束，bar4 收盘强平",
            )
        return None

    def preview_next_bar_stop(self, bar: Bar) -> None:
        """当前 bar 收盘后，提前把下一根 bar 的追踪止损收紧。

        回测在 on_bar_close 内一次性完成“用前一根 high/low 更新 + 检查当根”；
        实时行情只能在一根 bar 收盘后知道它的 high/low，所以必须在下一根
        bar 开始前就把止损收紧，否则会等到下一根收盘才追价，产生额外滑点。
        """
        if self.state is not StrategyState.IN_POSITION or self.trade is None:
            return
        trade = self.trade
        if trade.closed or self.pending_reverse:
            return
        if len(self.bars) >= 5:
            return
        if bar.datetime != self.last_bar_time:
            return
        if trade.side is Side.SHORT:
            new_stop = min(trade.current_stop, float(bar.high))
        else:
            new_stop = max(trade.current_stop, float(bar.low))
        if new_stop != trade.current_stop:
            self.log.info(
                "TRAIL_PREP trade=%s old=%.1f new=%.1f closed_bar=%s",
                trade.trade_id, trade.current_stop, new_stop, bar.datetime,
            )
            trade.current_stop = new_stop

    # --------------------------------------------------------------- exits
    def on_price(self, price: float, ts: datetime) -> Optional[Trade]:
        """实时价格监控（可选）。价格触及当前有效止损时立即平仓。

        回测不调用此方法，仍按 bar 的 high/low 精确判定；
        实时模拟盘可调用，以贴近盘中 stop-market 的实际触发。
        """
        if self.state is not StrategyState.IN_POSITION or self.trade is None:
            return None
        if not math.isfinite(price) or price <= 0:
            return None
        self.last_price = float(price)
        trade = self.trade
        if self.pending_reverse:
            return None  # 等 bar[1] 开盘，不提前动
        if self._stop_hit_price(price, trade.current_stop):
            reason = (
                ExitReason.INITIAL_STOP
                if abs(trade.current_stop - trade.initial_stop) < 1e-9
                else ExitReason.TRAILING_STOP
            )
            return self.force_exit(
                price=float(price), ts=ts, reason=reason,
                note=f"实时价格 {price:.1f} 触及有效止损 {trade.current_stop:.1f}",
            )
        return None

    def on_clock(self, now: datetime, last_price: Optional[float] = None) -> Optional[Trade]:
        """09:05 兜底强平。正常回测中 bar[4] 已先按 5 分钟强平处理。"""
        if self.state is not StrategyState.IN_POSITION or self.trade is None:
            return None
        if now.time() < self.params.force_exit_time:
            return None
        price = last_price if last_price is not None else self.last_price
        if price is None:
            self.state = StrategyState.ERROR
            self.log.error("FORCE_EXIT_NO_PRICE trade=%s now=%s", self.trade.trade_id, now)
            return None
        return self.force_exit(
            price=float(price), ts=now, reason=ExitReason.FORCE_0905,
            note="09:05 仍未平仓，兜底市价强平",
        )

    def force_exit(self, price: float, ts: datetime, reason: ExitReason,
                   note: str = "") -> Optional[Trade]:
        """按给定价格平仓并结算。重复调用安全返回已平仓 trade。"""
        if self.trade is None:
            return None
        trade = self.trade
        if trade.closed:
            return trade
        if not math.isfinite(price) or price <= 0:
            raise ValueError(f"非法离场价: {price}")

        trade.exit_time = ts
        trade.exit_price = float(price)
        trade.exit_reason = reason
        trade.pnl_points = round(
            trade.side.sign * (float(price) - trade.entry_price), 8
        )
        trade.pnl_cny = round(trade.pnl_points * trade.multiplier * trade.lots, 4)
        trade.notes = note
        self.state = StrategyState.DONE
        self.pending_reverse = False
        self.log.info(
            "EXIT trade=%s reason=%s exit=%.1f pnl_pts=%.1f pnl_cny=%.1f bars=%d note=%s",
            trade.trade_id, reason.value, float(price), trade.pnl_points,
            trade.pnl_cny, trade.bars_held, note,
        )
        return trade

    def end_session(self) -> None:
        """收盘检查：持仓未平则标记 ERROR，绝不静默留仓过夜。"""
        if self.state is StrategyState.IN_POSITION and self.trade and not self.trade.closed:
            self.state = StrategyState.ERROR
            self.log.error("OVERNIGHT_POSITION trade=%s 未平仓，必须人工处理", self.trade.trade_id)
        elif self.state is StrategyState.IDLE:
            self.state = StrategyState.SKIPPED
            self.skip_reason = self.skip_reason or "no_trade"

    # -------------------------------------------------------------- helpers
    @staticmethod
    def _is_reverse_bar(bar: Bar, side: Side) -> bool:
        if side is Side.SHORT:
            return bar.close > bar.open
        return bar.close < bar.open

    @staticmethod
    def _stop_hit_for_side(bar: Bar, side: Side, stop: float) -> bool:
        if side is Side.SHORT:
            return bar.high >= stop
        return bar.low <= stop

    def _stop_hit(self, bar: Bar, stop: float) -> bool:  # type: ignore[override]
        if self.trade is None:
            return False
        return self._stop_hit_for_side(bar, self.trade.side, stop)

    def _stop_hit_price(self, price: float, stop: float) -> bool:
        if self.trade is None:
            return False
        if self.trade.side is Side.SHORT:
            return price >= stop
        return price <= stop
