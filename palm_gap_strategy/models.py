# -*- coding: utf-8 -*-
"""纯数据模型：K 线、方向、离场原因、成交与信号。"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from enum import Enum
from typing import Optional


class Side(str, Enum):
    LONG = "long"
    SHORT = "short"

    @property
    def sign(self) -> int:
        return 1 if self is Side.LONG else -1

    @property
    def cn(self) -> str:
        return "做多" if self is Side.LONG else "做空"


class ExitReason(str, Enum):
    INITIAL_STOP = "initial_stop"          # 初始止损
    TRAILING_STOP = "trailing_stop"        # 追踪止损
    FIRST_REVERSE = "first_reverse"        # 首根反向
    TIME_STOP = "time_stop"                # 5 分钟强平（bar[4] 收盘）
    FORCE_0905 = "force_0905"              # 09:05 兜底市价强平
    DATA_GAP = "data_gap"                  # 行情断线/K 线缺口
    RISK_ABORT = "risk_abort"              # 其他风控强平

    @property
    def cn(self) -> str:
        return {
            ExitReason.INITIAL_STOP: "初始止损",
            ExitReason.TRAILING_STOP: "追踪止损",
            ExitReason.FIRST_REVERSE: "首根反向",
            ExitReason.TIME_STOP: "5分钟强平",
            ExitReason.FORCE_0905: "09:05强平",
            ExitReason.DATA_GAP: "行情缺口强平",
            ExitReason.RISK_ABORT: "风控强平",
        }[self]


# 验收统计口径：只统计正常四类离场
REFERENCE_REASONS = (
    ExitReason.TRAILING_STOP,
    ExitReason.INITIAL_STOP,
    ExitReason.FIRST_REVERSE,
    ExitReason.TIME_STOP,
)


@dataclass(frozen=True)
class Bar:
    """一根已收盘的 1 分钟 K 线。

    datetime 必须是 K 线起始时间（北京时间、naive datetime）：
    09:00 这根 K 线覆盖 09:00:00 ~ 09:00:59.999。
    """

    datetime: datetime
    open: float
    high: float
    low: float
    close: float
    contract: str
    volume: float = 0.0

    def validate(self) -> None:
        if self.datetime.tzinfo is not None:
            raise ValueError("Bar.datetime 必须是北京时间 naive datetime")
        if not (self.high >= max(self.open, self.close) >= min(self.open, self.close) >= self.low):
            raise ValueError(f"非法 OHLC: {self}")
        if self.high < self.low:
            raise ValueError(f"high < low: {self}")
        if not self.contract:
            raise ValueError("Bar.contract 不能为空")


@dataclass(frozen=True)
class Signal:
    """09:00 入场信号（尚未成交）。"""

    date: object                    # datetime.date
    contract: str
    side: Side
    prev_close: float
    open_0900: float
    gap: float
    entry_price: float
    raw_stop: float
    initial_stop: float
    entry_time: datetime


@dataclass
class Trade:
    """一笔完整交易，逐字段落 CSV/日志。"""

    trade_id: str
    date: object
    contract: str
    side: Side
    gap: float
    prev_close: float
    entry_time: datetime
    entry_price: float
    raw_stop: float
    initial_stop: float
    current_stop: float
    lots: int
    multiplier: int
    exit_time: Optional[datetime] = None
    exit_price: Optional[float] = None
    exit_reason: Optional[ExitReason] = None
    pnl_points: Optional[float] = None
    pnl_cny: Optional[float] = None
    bars_held: int = 0
    notes: str = ""
    bar_highs: list = field(default_factory=list)
    bar_lows: list = field(default_factory=list)
    bar_closes: list = field(default_factory=list)

    @property
    def closed(self) -> bool:
        return self.exit_reason is not None

    def as_row(self) -> dict:
        return {
            "trade_id": self.trade_id,
            "date": self.date.isoformat() if hasattr(self.date, "isoformat") else str(self.date),
            "contract": self.contract,
            "side": self.side.value,
            "side_cn": self.side.cn,
            "gap": self.gap,
            "prev_close": self.prev_close,
            "entry_time": self.entry_time.strftime("%Y-%m-%d %H:%M:%S"),
            "entry_price": self.entry_price,
            "raw_stop": self.raw_stop,
            "initial_stop": self.initial_stop,
            "final_stop": self.current_stop,
            "exit_time": self.exit_time.strftime("%Y-%m-%d %H:%M:%S") if self.exit_time else "",
            "exit_price": self.exit_price if self.exit_price is not None else "",
            "exit_reason": self.exit_reason.value if self.exit_reason else "",
            "exit_reason_cn": self.exit_reason.cn if self.exit_reason else "",
            "pnl_points": self.pnl_points if self.pnl_points is not None else "",
            "pnl_cny": self.pnl_cny if self.pnl_cny is not None else "",
            "lots": self.lots,
            "bars_held": self.bars_held,
            "notes": self.notes,
        }


@dataclass(frozen=True)
class DaySkip:
    """当日未交易的原因，用于日志与回测审计。"""

    date: object
    contract: str
    reason: str
    detail: str = ""
