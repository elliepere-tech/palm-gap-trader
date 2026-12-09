# -*- coding: utf-8 -*-
"""棕榈油 09:00 跳空策略 v2 规则（2026-12-10 版，2026-12-11 起执行）。

支持：
- 三合约并行：1 月 (p2701) / 5 月 (p2705) / 9 月 (p2709)
- 交易窗口：3 月 1 日 ~ 12 月 15 日
- Gap 区间：5 <= |gap| < 80
- 分合约、分 OI 档位止损与手数上限（1 月 OI 5-10 万跳过）
- 主力 4 手 / 非主力 1 手（第 21 个交易日起按子账户 +2000 加 1 手）
- 15 连亏 / 日 -2% / 月 -10% / 保证金 70% 风控
"""
from __future__ import annotations

import json
import math
import re
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any, Dict, Optional, Tuple

DEFAULT_SYMBOLS = ("DCE.p2701", "DCE.p2705", "DCE.p2709")
SUB_ACCOUNT_BASE = 66667.0
GAP_MIN = 5.0
GAP_MAX = 80.0
MIN_RESUME_OI = 10_000.0


def delivery_cutoff_date(delivery_year: int, delivery_month: int) -> date:
    """交割月前第 2 个交易日（按交割月前一自然月的倒数第 2 个工作日计算）。

    从该日期（含）起停止旧合约开仓，自动切换至下年度同月合约。
    """
    first_of_delivery = date(delivery_year, delivery_month, 1)
    cur = first_of_delivery - timedelta(days=1)
    weekdays_found = 0
    while True:
        if cur.weekday() < 5:
            weekdays_found += 1
            if weekdays_found == 2:
                return cur
        cur -= timedelta(days=1)


def resolve_slot_symbol(slot: str, day: date) -> str:
    """按日期解析 01/05/09 槽位当前应跟踪的合约代码（交割月前 2 个交易日自动切下年度）。"""
    m = int(slot)
    if m not in (1, 5, 9):
        raise ValueError(f"不支持的月份槽位: {slot}")
    for y in (day.year, day.year + 1, day.year + 2):
        if m == 1 and y == day.year:
            # 1 月合约在当年 1 月已进入交割月，跳过当年直接看次年
            pass
        cutoff = delivery_cutoff_date(y, m)
        if day < cutoff:
            return f"DCE.p{y % 100:02d}{m:02d}"
    return f"DCE.p{(day.year + 2) % 100:02d}{m:02d}"


def in_trading_window(day: date) -> bool:
    """每年 3 月 1 日 ~ 12 月 15 日。"""
    return date(day.year, 3, 1) <= day <= date(day.year, 12, 15)


def contract_month_slot(symbol: str) -> str:
    """从 DCE.p2705 提取月份槽位 '01' / '05' / '09'。"""
    m = re.search(r"(\d{2})$", symbol.strip())
    if not m:
        raise ValueError(f"无法识别合约月份槽位: {symbol}")
    slot = m.group(1)
    if slot not in ("01", "05", "09"):
        raise ValueError(f"不支持的棕榈油月份槽位 {slot}: {symbol}")
    return slot


def oi_rule_for(slot: str, oi: float) -> Tuple[Optional[float], int, str]:
    """返回 (止损点数, 档位手数上限, 档位名称)。止损为 None 表示当日跳过。"""
    if oi < 10_000:
        if slot == "05":
            return 8.0, 20, "<1万"
        return 10.0, 20, "<1万"
    if oi < 50_000:
        if slot == "09":
            return 10.0, 15, "1-5万"
        return 10.0, 10, "1-5万"
    if oi < 100_000:
        if slot == "01":
            return None, 0, "5-10万(跳过)"
        if slot == "05":
            return 10.0, 50, "5-10万"
        return 10.0, 200, "5-10万"
    if oi < 300_000:
        if slot == "09":
            return 10.0, 60, "10-30万"
        return 10.0, 200, "10-30万"
    if slot == "05":
        return 13.0, 500, ">30万"
    return 10.0, 500, ">30万"


def pick_dominant_symbol(volumes: Dict[str, float], ois: Dict[str, float]) -> str:
    """当日 09:00 成交量最大者为主力；成交量相同时按 OI 最大。"""
    best_sym = ""
    best_key = (-1.0, -1.0)
    for sym, vol in volumes.items():
        key = (float(vol or 0.0), float(ois.get(sym, 0.0) or 0.0))
        if key > best_key:
            best_key = key
            best_sym = sym
    return best_sym


def compute_slot_lots(
    is_dominant: bool,
    oi: float,
    tier_max_lots: int,
    trading_days_done: int = 0,
    sub_equity: float = SUB_ACCOUNT_BASE,
    available_margin: Optional[float] = None,
    margin_per_lot: Optional[float] = None,
    used_margin_ratio: float = 0.0,
) -> int:
    """按第 4 节计算单合约手数。"""
    if tier_max_lots <= 0:
        return 0
    base = 4 if is_dominant else 1
    target = base
    if trading_days_done >= 20:
        bonus = max(0, int(math.floor((sub_equity - SUB_ACCOUNT_BASE) / 2000.0)))
        target = base + bonus

    oi_cap = max(1, int(oi * 0.01)) if oi > 0 else tier_max_lots
    lots = min(target, tier_max_lots, oi_cap, 500)

    # 保证金约束：组合保证金 <= 可用 70%（>50% 减半）
    if available_margin is not None and margin_per_lot and margin_per_lot > 0:
        if used_margin_ratio > 0.70:
            return 0
        if used_margin_ratio > 0.50:
            lots = max(1, lots // 2)
        max_by_margin = int((available_margin * 0.70) // margin_per_lot)
        lots = min(lots, max(0, max_by_margin))
    return max(0, lots)


@dataclass
class SlotRiskState:
    equity: float = SUB_ACCOUNT_BASE
    consecutive_losses: int = 0
    halted_until: str = ""
    month_key: str = ""
    month_pnl: float = 0.0
    day_key: str = ""
    day_pnl: float = 0.0
    trading_days: int = 0


class RiskTracker:
    """三合约虚拟子账户风控与连续亏损跟踪（持久化至 JSON）。"""

    def __init__(self, path: Path) -> None:
        self.path = path
        self.slots: Dict[str, SlotRiskState] = {
            "01": SlotRiskState(),
            "05": SlotRiskState(),
            "09": SlotRiskState(),
        }
        self.account_halted_until: str = ""
        self.load()

    def load(self) -> None:
        if not self.path.exists():
            return
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
            self.account_halted_until = raw.get("account_halted_until", "")
            for slot, d in (raw.get("slots") or {}).items():
                if slot in self.slots and isinstance(d, dict):
                    self.slots[slot] = SlotRiskState(
                        equity=float(d.get("equity", SUB_ACCOUNT_BASE)),
                        consecutive_losses=int(d.get("consecutive_losses", 0)),
                        halted_until=str(d.get("halted_until", "")),
                        month_key=str(d.get("month_key", "")),
                        month_pnl=float(d.get("month_pnl", 0.0)),
                        day_key=str(d.get("day_key", "")),
                        day_pnl=float(d.get("day_pnl", 0.0)),
                        trading_days=int(d.get("trading_days", 0)),
                    )
        except Exception:
            pass

    def save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "account_halted_until": self.account_halted_until,
            "slots": {
                k: {
                    "equity": round(v.equity, 2),
                    "consecutive_losses": v.consecutive_losses,
                    "halted_until": v.halted_until,
                    "month_key": v.month_key,
                    "month_pnl": round(v.month_pnl, 2),
                    "day_key": v.day_key,
                    "day_pnl": round(v.day_pnl, 2),
                    "trading_days": v.trading_days,
                }
                for k, v in self.slots.items()
            },
        }
        self.path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")

    def can_trade(self, slot: str, day: date) -> Tuple[bool, str]:
        d_str = day.isoformat()
        if self.account_halted_until and d_str <= self.account_halted_until:
            return False, f"全账户停机至 {self.account_halted_until}"
        st = self.slots[slot]
        if st.halted_until and d_str <= st.halted_until:
            return False, f"{slot}月停机至 {st.halted_until}"
        if st.consecutive_losses >= 15:
            return False, f"{slot}月已连续 {st.consecutive_losses} 笔亏损"
        m_key = day.strftime("%Y-%m")
        if st.day_key == d_str and st.day_pnl <= -0.02 * SUB_ACCOUNT_BASE:
            return False, f"{slot}月单日亏损超 -2% ({st.day_pnl:.1f})"
        if st.month_key == m_key and st.month_pnl <= -0.10 * SUB_ACCOUNT_BASE:
            return False, f"{slot}月单月亏损超 -10% ({st.month_pnl:.1f})"
        return True, ""

    def record_trade(self, slot: str, day: date, pnl_cny: float) -> None:
        st = self.slots[slot]
        d_str = day.isoformat()
        m_key = day.strftime("%Y-%m")
        if st.day_key != d_str:
            st.day_key = d_str
            st.day_pnl = 0.0
        if st.month_key != m_key:
            st.month_key = m_key
            st.month_pnl = 0.0

        st.equity += pnl_cny
        st.day_pnl += pnl_cny
        st.month_pnl += pnl_cny
        st.trading_days += 1
        if pnl_cny < 0:
            st.consecutive_losses += 1
        elif pnl_cny > 0:
            st.consecutive_losses = 0

        if all(s.consecutive_losses >= 15 for s in self.slots.values()):
            self.account_halted_until = (day + timedelta(days=7)).isoformat()
        self.save()
