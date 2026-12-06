# -*- coding: utf-8 -*-
"""策略参数与运行配置。

所有价格单位均为元/吨，点数即元/吨；棕榈油合约乘数 10 吨/手。
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date, time
from pathlib import Path
from typing import Dict


@dataclass(frozen=True)
class StrategyParams:
    """单组策略参数（信号阈值 + 止损）。"""

    name: str
    gap_min: float = 5.0
    gap_max: float = 65.0
    stop_points: float = 11.0
    # 2026-04-10 交易时起，棕榈油最小变动价位由 2 元/吨调整为 1 元/吨。
    tick_size: float = 1.0
    legacy_tick_size: float = 2.0
    tick_change_date: date = date(2026, 4, 10)
    entry_time: time = time(9, 0)
    force_exit_time: time = time(9, 5)

    def tick_size_for(self, day: date) -> float:
        """按交易日返回当时的最小变动价位。"""
        return self.tick_size if day >= self.tick_change_date else self.legacy_tick_size

    def validate(self) -> None:
        if self.gap_min < 0:
            raise ValueError("gap_min 不能为负")
        if self.gap_max <= self.gap_min:
            raise ValueError("gap_max 必须大于 gap_min")
        if self.stop_points <= 0:
            raise ValueError("stop_points 必须大于 0")
        if self.tick_size <= 0 or self.legacy_tick_size <= 0:
            raise ValueError("tick_size/legacy_tick_size 必须大于 0")
        if self.entry_time != time(9, 0):
            raise ValueError("当前实现固定 09:00 入场")
        if self.force_exit_time <= time(9, 4):
            raise ValueError("强平时间必须晚于 09:04")


# 参数组 A：用户推荐参数
PARAMS_A = StrategyParams(name="A", gap_min=5.0, gap_max=65.0, stop_points=11.0)
# 参数组 B：对照参数
PARAMS_B = StrategyParams(name="B", gap_min=5.0, gap_max=80.0, stop_points=13.0)
PARAM_SETS: Dict[str, StrategyParams] = {"A": PARAMS_A, "B": PARAMS_B}


@dataclass(frozen=True)
class RuntimeConfig:
    """实盘/模拟盘运行参数。"""

    symbol: str = "DCE.p2705"          # 交易合约，显式指定，避免静默换月
    data_symbol: str = "KQ.m@DCE.p"    # 回测/主连数据源
    lots: int = 1
    multiplier: int = 10
    tick_size: float = 1.0
    commission_per_lot: float = 0.0    # 回测默认 0；实盘另行配置
    slippage_points: float = 0.0       # 回测默认 0；实盘另行配置
    max_daily_trades: int = 1

    def validate(self) -> None:
        if self.lots <= 0:
            raise ValueError("lots 必须为正整数")
        if self.multiplier <= 0:
            raise ValueError("multiplier 必须为正整数")
        if self.max_daily_trades != 1:
            raise ValueError("本策略一天最多一笔，max_daily_trades 必须为 1")


BASE_DIR = Path(__file__).resolve().parent
DATA_DIR = BASE_DIR / "data"
LOG_DIR = BASE_DIR / "logs"
REPORT_DIR = BASE_DIR / "reports"
STATE_DIR = BASE_DIR / "state"

for _p in (DATA_DIR, LOG_DIR, REPORT_DIR, STATE_DIR):
    _p.mkdir(parents=True, exist_ok=True)
