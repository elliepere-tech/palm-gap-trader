# -*- coding: utf-8 -*-
"""rules_v2 单元测试（三合约 OI 分档、主力手数、交易窗口与风控）。"""
import tempfile
import unittest
from datetime import date
from pathlib import Path

from palm_gap_strategy.rules_v2 import (
    RiskTracker,
    compute_slot_lots,
    contract_month_slot,
    delivery_cutoff_date,
    gap_range_for,
    in_trading_window,
    oi_rule_for,
    pick_dominant_symbol,
    resolve_slot_symbol,
    symbol_product,
)


class TestRulesV2(unittest.TestCase):
    def test_trading_window(self):
        self.assertTrue(in_trading_window(date(2026, 3, 1)))
        self.assertTrue(in_trading_window(date(2026, 12, 16)))
        self.assertTrue(in_trading_window(date(2026, 2, 28)))

    def test_oi_rules(self):
        self.assertEqual(contract_month_slot("DCE.p2701"), "01")
        self.assertEqual(oi_rule_for("01", 70_000)[0], None)  # 1月 5-10万跳过
        self.assertEqual(oi_rule_for("05", 8_000)[:2], (8.0, 20))
        self.assertEqual(oi_rule_for("05", 620_000)[:2], (13.0, 500))
        self.assertEqual(oi_rule_for("09", 110_000)[:2], (10.0, 60))

    def test_dominant_and_lots(self):
        dom = pick_dominant_symbol(
            {"DCE.p2701": 30000, "DCE.p2705": 138000, "DCE.p2709": 12000},
            {"DCE.p2701": 198000, "DCE.p2705": 620000, "DCE.p2709": 111000},
        )
        self.assertEqual(dom, "DCE.p2705")
        self.assertEqual(compute_slot_lots(True, 620_000, 500, trading_days_done=0), 4)
        self.assertEqual(compute_slot_lots(False, 198_000, 200, trading_days_done=0), 1)
        # 第 21 个交易日起每 +2000 加 1 手
        self.assertEqual(
            compute_slot_lots(True, 620_000, 500, trading_days_done=20, sub_equity=70_667.0),
            6,
        )

    def test_risk_tracker_15_losses(self):
        with tempfile.TemporaryDirectory() as td:
            rt = RiskTracker(Path(td) / "risk.json")
            d = date(2026, 12, 11)
            for _ in range(15):
                rt.record_trade("01", d, -100.0)
            ok, reason = rt.can_trade("01", d)
            self.assertFalse(ok)
            self.assertIn("15", reason)
            self.assertTrue(rt.can_trade("05", d)[0])

    def test_delivery_cutoff_and_auto_roll(self):
        self.assertEqual(delivery_cutoff_date(2027, 1), date(2026, 12, 25))
        self.assertEqual(delivery_cutoff_date(2027, 5), date(2027, 4, 26))
        self.assertEqual(delivery_cutoff_date(2027, 9), date(2027, 8, 25))
        self.assertEqual(resolve_slot_symbol("01", date(2026, 12, 24)), "DCE.p2701")
        self.assertEqual(resolve_slot_symbol("01", date(2026, 12, 25)), "DCE.p2801")
        self.assertEqual(resolve_slot_symbol("05", date(2027, 4, 23)), "DCE.p2705")
        self.assertEqual(resolve_slot_symbol("05", date(2027, 4, 26)), "DCE.p2805")
        self.assertEqual(resolve_slot_symbol("09", date(2027, 8, 24)), "DCE.p2709")
        self.assertEqual(resolve_slot_symbol("09", date(2027, 8, 25)), "DCE.p2809")

    def test_oi_product_rules(self):
        self.assertEqual(symbol_product("CZCE.OI705"), "OI")
        self.assertEqual(resolve_slot_symbol("01", date(2026, 12, 24), product="OI"), "CZCE.OI701")
        self.assertEqual(resolve_slot_symbol("01", date(2026, 12, 25), product="OI"), "CZCE.OI801")
        self.assertEqual(gap_range_for("OI")[1], 40.0)
        self.assertEqual(oi_rule_for("09", 8_000, product="OI")[0], None)
        self.assertEqual(oi_rule_for("05", 164_000, product="OI")[:2], (10.0, 200))
        dom_oi = pick_dominant_symbol(
            {"CZCE.OI701": 160_000, "CZCE.OI705": 110_000, "CZCE.OI709": 2_500},
            {"CZCE.OI701": 109_000, "CZCE.OI705": 164_000, "CZCE.OI709": 8_100},
            product="OI",
        )
        self.assertEqual(dom_oi, "CZCE.OI705")
        self.assertEqual(compute_slot_lots(True, 164_000, 200, product="OI"), 2)
        self.assertEqual(compute_slot_lots(False, 109_000, 200, product="OI"), 1)


if __name__ == "__main__":
    unittest.main()
