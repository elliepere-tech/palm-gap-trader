# -*- coding: utf-8 -*-
"""backtest_engine 与 gap_hub 单元测试（离线）。"""
import json
import threading
import unittest
import urllib.request
from datetime import datetime, timedelta, timezone
from http.server import ThreadingHTTPServer

import pandas as pd

from palm_gap_strategy.backtest_engine import run_backtest_df
from palm_gap_strategy.config import PARAMS_A
from palm_gap_strategy.gap_hub import HubRuntime, make_handler

BJ_TZ = timezone(timedelta(hours=8))


def to_ns(dt_bj: datetime) -> int:
    dt_utc = dt_bj.replace(tzinfo=BJ_TZ).astimezone(timezone.utc)
    return int(dt_utc.timestamp() * 1e9)


class TestBacktestAndHub(unittest.TestCase):
    def test_backtest_df_basic(self):
        rows = [
            # 前一日 22:59 收盘 9000
            {"datetime": to_ns(datetime(2026, 12, 3, 22, 59)), "open": 9000.0, "high": 9002.0, "low": 8998.0, "close": 9000.0, "volume": 10},
            # 09:00 高开 +20 (在 5..65 内) -> 做多，止损 9009
            {"datetime": to_ns(datetime(2026, 12, 4, 9, 0)), "open": 9020.0, "high": 9030.0, "low": 9018.0, "close": 9028.0, "volume": 100},
            {"datetime": to_ns(datetime(2026, 12, 4, 9, 1)), "open": 9028.0, "high": 9040.0, "low": 9025.0, "close": 9036.0, "volume": 80},
            # bar2 跌破 bar1 低点 9025 -> 追踪止损 @ 9025 (+5 点 = +100 元/2手)
            {"datetime": to_ns(datetime(2026, 12, 4, 9, 2)), "open": 9036.0, "high": 9037.0, "low": 9020.0, "close": 9022.0, "volume": 90},
        ]
        df = pd.DataFrame(rows)
        res = run_backtest_df(
            df,
            symbol="DCE.p2705",
            params=PARAMS_A,
            lots=2,
            days=30,
            end_day=datetime(2026, 12, 6).date(),
        )
        self.assertEqual(res["summary"]["traded_days"], 1)
        self.assertEqual(res["summary"]["wins"], 1)
        self.assertEqual(res["summary"]["total_points"], 5.0)
        self.assertEqual(res["summary"]["total_cny"], 100.0)
        self.assertEqual(res["trades"][0]["exit_reason"], "trailing_stop")

    def test_hub_endpoints(self):
        rt = HubRuntime(symbol="DCE.p2705", cfg_path=None, lots=2, token="tok123")
        srv = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(rt))
        port = srv.server_address[1]
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        try:
            # 缺 token 返回 401
            with self.assertRaises(urllib.error.HTTPError) as ctx:
                urllib.request.urlopen(f"http://127.0.0.1:{port}/hubstate")
            self.assertEqual(ctx.exception.code, 401)

            # 带 token 返回 200
            raw = urllib.request.urlopen(f"http://127.0.0.1:{port}/hubstate?token=tok123").read()
            data = json.loads(raw)
            self.assertEqual(data["account"]["broker"], "B北京首创")
            self.assertTrue(data["account"]["single_account_locked"])
            self.assertEqual(data["strategy"]["symbol"], "DCE.p2701/05/09 + CZCE.OI701/05/09")
        finally:
            srv.shutdown()
            srv.server_close()


if __name__ == "__main__":
    unittest.main()
