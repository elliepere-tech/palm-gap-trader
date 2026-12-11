# -*- coding: utf-8 -*-
"""棕榈油 (DCE.p) + 菜油 (CZCE.OI) 09:00 跳空策略 v2 规则。

支持两类品种共 6 个合约槽位：
1. 棕榈油 DCE.p (p2701 / p2705 / p2709)：
   - 5 <= |gap| < 80；分合约分 OI 档位止损 (8/10/13点，1月 5-10万跳过)
   - 主力(成交量最大) 4 手 / 非主力 1 手，第 21 日起每 +2000 加 1 手
2. 菜油 CZCE.OI (OI701 / OI705 / OI709)：
   - 0 < |gap| < 40；固定 10 点止损，OI < 10000 跳过
   - 主力(OI最大) 2 手 / 非主力 1 手，测试期固定 2/1/1 不复利
   - 总保证金 <= 权益 80%（超限先降主力 2->1 -> 仅做最大非主力 1 手 -> 不做）

共同规则：
- 交割月前第 5 个交易日起停开旧合约，自动切换下年度同月合约（OI >= 10000 恢复）。
"""
from __future__ import annotations

import json
import math
import re
from dataclasses import dataclass
from datetime import date, timedelta
from pathlib import Path
from typing import Any, Dict, Optional, Tuple

PALM_SYMBOLS = ("DCE.p2701", "DCE.p2705", "DCE.p2709")
OI_SYMBOLS = ("CZCE.OI701", "CZCE.OI705", "CZCE.OI709")
DEFAULT_SYMBOLS = PALM_SYMBOLS + OI_SYMBOLS

SUB_ACCOUNT_BASE = 66667.0
GAP_MIN = 5.0
GAP_MAX = 80.0
OI_GAP_MIN = 1e-6  # 0 < |gap| < 40（严格大于 0）
OI_GAP_MAX = 40.0
MIN_RESUME_OI = 10_000.0


def symbol_product(symbol: str) -> str:
    """识别品种代码：'OI'（菜油）或 'P'（棕榈油）。"""
    s = symbol.strip().upper()
    if s.startswith("CZCE.OI") or s.startswith("KQ.M@CZCE.OI"):
        return "OI"
    return "P"


def delivery_cutoff_date(delivery_year: int, delivery_month: int) -> date:
    """交割月前第 5 个交易日（按交割月前一自然月的倒数第 5 个工作日计算）。"""
    cur = date(delivery_year, delivery_month, 1) - timedelta(days=1)
    weekdays_found = 0
    while True:
        if cur.weekday() < 5:
            weekdays_found += 1
            if weekdays_found == 5:
                return cur
        cur -= timedelta(days=1)


def resolve_slot_symbol(slot: str, day: date, product: str = "P") -> str:
    """按日期与品种解析 01/05/09 槽位当前合约（DCE.p2701 vs CZCE.OI701）。"""
    m = int(slot)
    if m not in (1, 5, 9):
        raise ValueError(f"不支持的月份槽位: {slot}")
    target_year = day.year + 2
    for y in (day.year, day.year + 1, day.year + 2):
        if day < delivery_cutoff_date(y, m):
            target_year = y
            break
    if product == "OI":
        return f"CZCE.OI{target_year % 10}{m:02d}"
    return f"DCE.p{target_year % 100:02d}{m:02d}"


def in_trading_window(day: date) -> bool:
    """全年有效。"""
    return True


def contract_month_slot(symbol: str) -> str:
    """提取月份槽位 '01' / '05' / '09'。"""
    m = re.search(r"(\d{2})$", symbol.strip())
    if not m:
        raise ValueError(f"无法识别合约月份槽位: {symbol}")
    slot = m.group(1)
    if slot not in ("01", "05", "09"):
        raise ValueError(f"不支持的月份槽位 {slot}: {symbol}")
    return slot


def gap_range_for(product: str) -> Tuple[float, float]:
    """返回 (gap_min, gap_max)。"""
    if product == "OI":
        return OI_GAP_MIN, OI_GAP_MAX
    return GAP_MIN, GAP_MAX


def oi_rule_for(slot: str, oi: float, product: str = "P") -> Tuple[Optional[float], int, str]:
    """返回 (止损点数, 档位手数上限, 档位名称)。止损为 None 表示当日跳过。"""
    if product == "OI":
        if oi < MIN_RESUME_OI:
            return None, 0, "<1万(跳过)"
        if oi < 50_000:
            return 10.0, 20, "1-5万"
        if oi < 100_000:
            return 10.0, 50, "5-10万"
        if oi < 300_000:
            return 10.0, 200, "10-30万"
        return 10.0, 500, ">30万"

    if oi < 10_000:
        return (8.0 if slot == "05" else 10.0), 20, "<1万"
    if oi < 50_000:
        return 10.0, (15 if slot == "09" else 10), "1-5万"
    if oi < 100_000:
        if slot == "01":
            return None, 0, "5-10万(跳过)"
        return 10.0, (50 if slot == "05" else 200), "5-10万"
    if oi < 300_000:
        return 10.0, (60 if slot == "09" else 200), "10-30万"
    return (13.0 if slot == "05" else 10.0), 500, ">30万"


def pick_dominant_symbol(volumes: Dict[str, float], ois: Dict[str, float], product: str = "P") -> str:
    """判定主力合约：
    - 棕榈油 (P)：09:00 成交量最大者为主力（同量比 OI）；
    - 菜油 (OI)：OI >= 10000 中 OI 最大者为主力（同 OI 比成交量，再比近月）。
    """
    if product == "OI":
        qualified = [s for s in ois if float(ois.get(s, 0.0) or 0.0) >= MIN_RESUME_OI]
        if not qualified:
            return ""
        return max(
            qualified,
            key=lambda s: (
                float(ois.get(s, 0.0) or 0.0),
                float(volumes.get(s, 0.0) or 0.0),
                -int(contract_month_slot(s)),
            ),
        )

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
    product: str = "P",
) -> int:
    """按品种规则计算单合约手数。"""
    if tier_max_lots <= 0:
        return 0
    if product == "OI":
        # 菜油测试期固定 主力 2 / 非主力 1，不复利
        return 2 if is_dominant else 1

    base = 4 if is_dominant else 1
    target = base
    if trading_days_done >= 20:
        bonus = max(0, int(math.floor((sub_equity - SUB_ACCOUNT_BASE) / 2000.0)))
        target = base + bonus

    oi_cap = max(1, int(oi * 0.01)) if oi > 0 else tier_max_lots
    lots = min(target, tier_max_lots, oi_cap, 500)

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
    """分品种分合约虚拟子账户风控与连续亏损跟踪（持久化至 JSON）。"""

    def __init__(self, path: Path) -> None:
        self.path = path
        self.slots: Dict[str, SlotRiskState] = {}
        for prod in ("P", "OI"):
            for m in ("01", "05", "09"):
                self.slots[f"{prod}_{m}"] = SlotRiskState()
        self.account_halted_until: str = ""
        self.load()

    def _ensure_key(self, key: str) -> SlotRiskState:
        if key not in self.slots:
            self.slots[key] = SlotRiskState()
        return self.slots[key]

    def load(self) -> None:
        if not self.path.exists():
            return
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
            self.account_halted_until = raw.get("account_halted_until", "")
            for raw_k, d in (raw.get("slots") or {}).items():
                key = f"P_{raw_k}" if raw_k in ("01", "05", "09") else raw_k
                if isinstance(d, dict):
                    self.slots[key] = SlotRiskState(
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

    def can_trade(self, slot_key: str, day: date) -> Tuple[bool, str]:
        d_str = day.isoformat()
        if self.account_halted_until and d_str <= self.account_halted_until:
            return False, f"全账户停机至 {self.account_halted_until}"
        st = self._ensure_key(slot_key)
        if st.halted_until and d_str <= st.halted_until:
            return False, f"{slot_key} 停机至 {st.halted_until}"
        if st.consecutive_losses >= 15:
            return False, f"{slot_key} 已连续 {st.consecutive_losses} 笔亏损"
        m_key = day.strftime("%Y-%m")
        if st.day_key == d_str and st.day_pnl <= -0.02 * SUB_ACCOUNT_BASE:
            return False, f"{slot_key} 单日亏损超 -2% ({st.day_pnl:.1f})"
        if st.month_key == m_key and st.month_pnl <= -0.10 * SUB_ACCOUNT_BASE:
            return False, f"{slot_key} 单月亏损超 -10% ({st.month_pnl:.1f})"
        return True, ""

    def record_trade(self, slot_key: str, day: date, pnl_cny: float) -> None:
        st = self._ensure_key(slot_key)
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

        prod = slot_key.split("_")[0] if "_" in slot_key else "P"
        prod_slots = [self._ensure_key(f"{prod}_{m}") for m in ("01", "05", "09")]
        if all(s.consecutive_losses >= 15 for s in prod_slots):
            self.account_halted_until = (day + timedelta(days=7)).isoformat()
        self.save()
