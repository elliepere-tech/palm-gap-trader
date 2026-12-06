# -*- coding: utf-8 -*-
"""核心状态机单元测试（不依赖 pandas/tqsdk）。"""
from __future__ import annotations

import sys
import unittest
from datetime import date, datetime, time, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from palm_gap_strategy.config import PARAMS_A
from palm_gap_strategy.models import Bar, ExitReason, Side
from palm_gap_strategy.strategy import (
    PalmGapStrategy,
    SkipDay,
    StrategyState,
    is_at_limit_price,
    round_stop,
)

DAY = date(2026, 1, 5)  # 2026-04-10 前，tick=2
CONTRACT = "DCE.p2705"


def make_bar(minute: int, o: float, h: float, l: float, c: float,
             contract: str = CONTRACT, second: int = 0) -> Bar:
    return Bar(
        datetime=datetime.combine(DAY, time(9, minute, second)),
        open=o, high=h, low=l, close=c, contract=contract,
    )


def prev_bar(close: float = 1000.0) -> Bar:
    return Bar(
        datetime=datetime.combine(DAY - timedelta(days=1), time(22, 59)),
        open=close, high=close, low=close, close=close, contract=CONTRACT,
    )


def new_strategy() -> PalmGapStrategy:
    s = PalmGapStrategy(PARAMS_A)
    s.start_session(DAY, CONTRACT)
    return s


def enter(s: PalmGapStrategy, gap: float = 10.0):
    b0 = make_bar(0, 100.0 + gap, 100.0 + gap, 100.0 + gap, 100.0 + gap)
    sig = s.make_signal(prev_bar(100.0), b0)
    return s.enter(sig), sig


class TestRoundedStop(unittest.TestCase):
    def test_short_rounds_up_to_tick(self):
        self.assertEqual(round_stop(Side.SHORT, 9311.0, 2.0), 9312.0)
        self.assertEqual(round_stop(Side.SHORT, 9312.0, 2.0), 9312.0)

    def test_long_rounds_down_to_tick(self):
        self.assertEqual(round_stop(Side.LONG, 9289.0, 2.0), 9288.0)
        self.assertEqual(round_stop(Side.LONG, 9288.0, 2.0), 9288.0)

    def test_current_one_yuan_tick_is_exact_11(self):
        self.assertEqual(round_stop(Side.SHORT, 9311.0, 1.0), 9311.0)
        self.assertEqual(round_stop(Side.LONG, 9289.0, 1.0), 9289.0)

    def test_tick_schedule(self):
        self.assertEqual(PARAMS_A.tick_size_for(date(2026, 4, 9)), 2.0)
        self.assertEqual(PARAMS_A.tick_size_for(date(2026, 4, 10)), 1.0)
        self.assertEqual(PARAMS_A.tick_size_for(date(2026, 12, 2)), 1.0)


class TestAuctionLimit(unittest.TestCase):
    def test_limit_prices(self):
        self.assertTrue(is_at_limit_price(9578, 9578, 8326, 1.0))
        self.assertTrue(is_at_limit_price(8326, 9578, 8326, 1.0))
        self.assertFalse(is_at_limit_price(9577, 9578, 8326, 1.0))
        self.assertFalse(is_at_limit_price(8327, 9578, 8326, 1.0))
        self.assertFalse(is_at_limit_price(float("nan"), 9578, 8326, 1.0))


class TestGapFilter(unittest.TestCase):
    def test_gap_inclusive_lower_exclusive_upper(self):
        for gap, ok in [(5, True), (4.9, False), (64.9, True), (65, False), (-5, True), (-65, False)]:
            s = new_strategy()
            b0 = make_bar(0, 1000 + gap, 1000 + gap, 1000 + gap, 1000 + gap)
            if ok:
                sig = s.make_signal(prev_bar(1000), b0)
                self.assertEqual(sig.side, Side.LONG if gap > 0 else Side.SHORT)
            else:
                with self.assertRaises(SkipDay):
                    s.make_signal(prev_bar(1000), b0)

    def test_missing_prev_close_contract(self):
        s = new_strategy()
        b0 = make_bar(0, 1010, 1010, 1010, 1010)
        old = Bar(datetime=datetime.combine(DAY, time(8, 59)), open=1000,
                  high=1000, low=1000, close=1000, contract="DCE.p2701")
        with self.assertRaises(SkipDay) as ctx:
            s.make_signal(old, b0)
        self.assertEqual(ctx.exception.reason, "contract_roll")


class TestExitPriority(unittest.TestCase):
    def test_bar0_stop_beats_reverse(self):
        s = new_strategy()
        trade, _ = enter(s)
        # long entry 110, stop 98；bar0 低点 97 且收盘阴线
        b0 = make_bar(0, 110, 111, 97, 99)
        s.on_bar_close(b0)
        self.assertTrue(trade.closed)
        self.assertEqual(trade.exit_reason, ExitReason.INITIAL_STOP)
        self.assertEqual(trade.exit_price, trade.initial_stop)
        self.assertEqual(s.state, StrategyState.DONE)

    def test_bar0_reverse_exits_at_bar1_open(self):
        s = new_strategy()
        trade, _ = enter(s)
        b0 = make_bar(0, 110, 112, 100, 105)  # 阴线，未触及 98
        self.assertIsNone(s.on_bar_close(b0))
        self.assertTrue(s.pending_reverse)
        b1 = make_bar(1, 97, 99, 95, 96)      # 开盘 97 已跳空跌破止损 98，仍按首根反向
        s.on_bar_close(b1)
        self.assertTrue(trade.closed)
        self.assertEqual(trade.exit_reason, ExitReason.FIRST_REVERSE)
        self.assertEqual(trade.exit_price, 97)

    def test_short_trailing_stop(self):
        s = new_strategy()
        trade, _ = enter(s, gap=-10)  # short entry 90, initial stop 102
        b0 = make_bar(0, 90, 91, 89, 90)   # 收盘不低于开盘，不反向
        self.assertIsNone(s.on_bar_close(b0))
        b1 = make_bar(1, 90, 91.5, 89, 90)
        s.on_bar_close(b1)
        self.assertTrue(trade.closed)
        self.assertEqual(trade.exit_reason, ExitReason.TRAILING_STOP)
        self.assertEqual(trade.exit_price, 91)  # bar0.high
        self.assertEqual(trade.pnl_points, -1)

    def test_long_trailing_stop(self):
        s = new_strategy()
        trade, _ = enter(s)  # long entry 110, stop 98
        b0 = make_bar(0, 110, 111, 109, 110)
        self.assertIsNone(s.on_bar_close(b0))
        b1 = make_bar(1, 110, 111, 108.5, 109)
        s.on_bar_close(b1)
        self.assertTrue(trade.closed)
        self.assertEqual(trade.exit_reason, ExitReason.TRAILING_STOP)
        self.assertEqual(trade.exit_price, 109)  # bar0.low
        self.assertEqual(trade.pnl_points, -1)

    def test_preview_next_bar_stop_short(self):
        s = new_strategy()
        trade, _ = enter(s, gap=-10)  # short entry 90, stop 102
        b0 = make_bar(0, 90, 91, 89, 90)
        s.on_bar_close(b0)
        self.assertEqual(trade.current_stop, 102)
        s.preview_next_bar_stop(b0)
        self.assertEqual(trade.current_stop, 91)

    def test_preview_next_bar_stop_long(self):
        s = new_strategy()
        trade, _ = enter(s)  # long entry 110, stop 98
        b0 = make_bar(0, 110, 111, 109, 110)
        s.on_bar_close(b0)
        self.assertEqual(trade.current_stop, 98)
        s.preview_next_bar_stop(b0)
        self.assertEqual(trade.current_stop, 109)

    def test_time_stop_at_bar4_close(self):
        s = new_strategy()
        trade, _ = enter(s, gap=-10)  # short entry 90, stop 102
        bars = [
            make_bar(0, 90, 90.5, 89.5, 90.0),
            make_bar(1, 90, 90.3, 89.4, 90.1),
            make_bar(2, 90.1, 90.2, 89.3, 90.0),
            make_bar(3, 90.0, 90.1, 89.2, 90.0),
            make_bar(4, 90.0, 90.05, 89.1, 89.8),
        ]
        for b in bars:
            s.on_bar_close(b)
        self.assertTrue(trade.closed)
        self.assertEqual(trade.exit_reason, ExitReason.TIME_STOP)
        self.assertEqual(trade.exit_price, 89.8)
        self.assertEqual(trade.pnl_points, 0.2)

    def test_data_gap_forces_exit_next_open(self):
        s = new_strategy()
        trade, _ = enter(s)
        s.on_bar_close(make_bar(0, 110, 111, 109, 110))
        # 缺 09:01，直接来 09:02
        s.on_bar_close(make_bar(2, 110, 111, 109, 110))
        self.assertTrue(trade.closed)
        self.assertEqual(trade.exit_reason, ExitReason.DATA_GAP)
        self.assertEqual(trade.exit_price, 110)

    def test_0905_clock_force(self):
        s = new_strategy()
        trade, _ = enter(s)
        s.on_bar_close(make_bar(0, 110, 111, 109, 110))
        # 故意不喂 bar1..bar4，09:05 兜底
        s.on_clock(datetime.combine(DAY, time(9, 5, 0)), last_price=110)
        self.assertTrue(trade.closed)
        self.assertEqual(trade.exit_reason, ExitReason.FORCE_0905)

    def test_one_trade_per_day(self):
        s = new_strategy()
        trade, sig = enter(s)
        s.force_exit(111, datetime.combine(DAY, time(9, 1)), ExitReason.RISK_ABORT)
        with self.assertRaises(RuntimeError):
            s.enter(sig)


if __name__ == "__main__":
    unittest.main()
