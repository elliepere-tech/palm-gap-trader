# -*- coding: utf-8 -*-
"""棕榈油 09:00 跳空策略自动回测引擎（支持 600 交易日主连历史回测与阶梯加仓模拟）。"""
from __future__ import annotations

import json
import time as time_mod
from collections import Counter
from datetime import date, datetime, time, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

import pandas as pd

from .config import PARAMS_A, PARAM_SETS, STATE_DIR, StrategyParams
from .models import Bar
from .strategy import PalmGapStrategy, SkipDay

BJ_TZ = timezone(timedelta(hours=8))
CACHE_PATH = STATE_DIR / "backtest_cache.json"


def ns_to_bj_naive(ns: int) -> datetime:
    return datetime.fromtimestamp(ns / 1e9, tz=timezone.utc).astimezone(BJ_TZ).replace(tzinfo=None)


def run_backtest_df(
    df: pd.DataFrame,
    symbol: str,
    params: StrategyParams,
    lots: int = 2,
    days: int = 30,
    trading_days: Optional[int] = None,
    end_day: Optional[date] = None,
    step_profit_cny: float = 5000.0,
) -> Dict[str, Any]:
    """在 1 分钟 K 线 DataFrame 上执行回测并返回结构化 JSON 字典。

    若传入 trading_days（如 600），则按交易日个数截取最近 N 个含 09:00 K 线的交易日。
    """
    if end_day is None:
        end_day = datetime.now(BJ_TZ).date()
    start_day = end_day - timedelta(days=days)

    work = df.copy()
    work = work[work["datetime"] > 0].reset_index(drop=True)
    if work.empty:
        return {
            "symbol": symbol,
            "params": params.name,
            "lots": lots,
            "days": days,
            "trading_days": trading_days or 0,
            "start_day": start_day.isoformat(),
            "end_day": end_day.isoformat(),
            "updated_at": datetime.now(BJ_TZ).strftime("%Y-%m-%d %H:%M:%S"),
            "summary": {
                "total_days": 0,
                "traded_days": 0,
                "skipped_days": 0,
                "wins": 0,
                "losses": 0,
                "flats": 0,
                "win_rate": 0.0,
                "total_points": 0.0,
                "total_cny": 0.0,
                "scaled_total_cny": 0.0,
                "final_scaled_lots": lots,
                "max_drawdown_cny": 0.0,
                "profit_factor": 0.0,
                "reason_breakdown": {},
            },
            "trades": [],
            "skips": [],
        }

    work["dt"] = work["datetime"].apply(ns_to_bj_naive)
    work = work.sort_values("dt").drop_duplicates("dt").reset_index(drop=True)

    all_0900 = work[(work["dt"].dt.time == time(9, 0)) & (work["dt"].dt.date <= end_day)]
    if trading_days is not None and trading_days > 0:
        bars_0900 = all_0900.tail(trading_days)
    else:
        bars_0900 = all_0900[all_0900["dt"].dt.date >= start_day]

    strat = PalmGapStrategy(params=params, lots=lots, multiplier=10)
    trades_out: List[Dict[str, Any]] = []
    skips_out: List[Dict[str, Any]] = []
    trades_obj = []

    for idx in bars_0900.index:
        row0 = work.loc[idx]
        d = row0["dt"].date()
        cutoff = datetime.combine(d, time(9, 0))

        prev_df = work[work["dt"] < cutoff]
        if prev_df.empty:
            skips_out.append({"date": d.isoformat(), "reason": "no_prev_bar", "detail": ""})
            continue
        prev_row = prev_df.iloc[-1]

        prev_bar = Bar(
            datetime=prev_row["dt"].to_pydatetime(),
            open=float(prev_row["open"]),
            high=float(prev_row["high"]),
            low=float(prev_row["low"]),
            close=float(prev_row["close"]),
            contract=symbol,
            volume=float(prev_row.get("volume", 0.0)),
        )
        bar0 = Bar(
            datetime=row0["dt"].to_pydatetime(),
            open=float(row0["open"]),
            high=float(row0["high"]),
            low=float(row0["low"]),
            close=float(row0["close"]),
            contract=symbol,
            volume=float(row0.get("volume", 0.0)),
        )

        strat.start_session(d, symbol)
        try:
            sig = strat.make_signal(prev_bar, bar0)
        except SkipDay as exc:
            strat.mark_skipped(exc.reason, exc.detail)
            skips_out.append({
                "date": d.isoformat(),
                "reason": exc.reason,
                "gap": round(bar0.open - prev_bar.close, 1),
                "prev_close": round(prev_bar.close, 1),
                "open_0900": round(bar0.open, 1),
            })
            continue

        trade = strat.enter(sig)
        window_df = work[(work["dt"] >= cutoff) & (work["dt"] <= cutoff + timedelta(minutes=4))]
        for _, r in window_df.iterrows():
            b = Bar(
                datetime=r["dt"].to_pydatetime(),
                open=float(r["open"]),
                high=float(r["high"]),
                low=float(r["low"]),
                close=float(r["close"]),
                contract=symbol,
                volume=float(r.get("volume", 0.0)),
            )
            res = strat.on_bar_close(b)
            if res is not None:
                break

        if not trade.closed:
            strat.on_clock(datetime.combine(d, time(9, 5)))
        strat.end_session()
        trades_obj.append(trade)
        trades_out.append(trade.as_row())

    wins = [t for t in trades_obj if (t.pnl_points or 0.0) > 0]
    losses = [t for t in trades_obj if (t.pnl_points or 0.0) < 0]
    flats = [t for t in trades_obj if (t.pnl_points or 0.0) == 0]
    tot_pts = round(sum(t.pnl_points or 0.0 for t in trades_obj), 2)
    tot_cny = round(sum(t.pnl_cny or 0.0 for t in trades_obj), 2)
    gross_win = sum(t.pnl_cny or 0.0 for t in wins)
    gross_loss = abs(sum(t.pnl_cny or 0.0 for t in losses))
    pf = round(gross_win / gross_loss, 2) if gross_loss > 0 else (99.99 if gross_win > 0 else 0.0)

    eq = 0.0
    peak = 0.0
    max_dd = 0.0
    # 模拟“每满 step_profit_cny 加 1 手”的复利累计盈利
    scaled_eq = 0.0
    scaled_peak = 0.0
    scaled_max_dd = 0.0
    cur_scaled_lots = lots
    for idx_t, t in enumerate(trades_obj):
        eq += t.pnl_cny or 0.0
        if eq > peak:
            peak = eq
        dd = peak - eq
        if dd > max_dd:
            max_dd = dd

        s_pnl = round((t.pnl_points or 0.0) * 10.0 * cur_scaled_lots, 1)
        trades_out[idx_t]["scaled_lots"] = cur_scaled_lots
        trades_out[idx_t]["scaled_pnl_cny"] = s_pnl
        scaled_eq += s_pnl
        if scaled_eq > scaled_peak:
            scaled_peak = scaled_eq
        s_dd = scaled_peak - scaled_eq
        if s_dd > scaled_max_dd:
            scaled_max_dd = s_dd
        if step_profit_cny > 0:
            cur_scaled_lots = max(lots, lots + max(0, int(scaled_eq // step_profit_cny)))

    reason_cnt = Counter(t.exit_reason.cn for t in trades_obj if t.exit_reason)
    reason_pnl: Dict[str, float] = {}
    for t in trades_obj:
        if t.exit_reason:
            k = t.exit_reason.cn
            reason_pnl[k] = round(reason_pnl.get(k, 0.0) + (t.pnl_cny or 0.0), 1)
    breakdown = {k: {"count": v, "pnl_cny": reason_pnl.get(k, 0.0)} for k, v in reason_cnt.items()}

    actual_start = bars_0900.iloc[0]["dt"].date().isoformat() if not bars_0900.empty else start_day.isoformat()
    actual_end = bars_0900.iloc[-1]["dt"].date().isoformat() if not bars_0900.empty else end_day.isoformat()

    return {
        "symbol": symbol,
        "params": params.name,
        "lots": lots,
        "days": days,
        "trading_days": int(len(bars_0900)),
        "data_start": str(work["dt"].min()),
        "data_end": str(work["dt"].max()),
        "start_day": actual_start,
        "end_day": actual_end,
        "updated_at": datetime.now(BJ_TZ).strftime("%Y-%m-%d %H:%M:%S"),
        "summary": {
            "total_days": int(len(bars_0900)),
            "traded_days": len(trades_obj),
            "skipped_days": len(skips_out),
            "wins": len(wins),
            "losses": len(losses),
            "flats": len(flats),
            "win_rate": round(len(wins) / len(trades_obj) * 100, 1) if trades_obj else 0.0,
            "total_points": tot_pts,
            "total_cny": tot_cny,
            "scaled_total_cny": round(scaled_eq, 1),
            "scaled_max_drawdown_cny": round(scaled_max_dd, 1),
            "final_scaled_lots": cur_scaled_lots,
            "step_profit_cny": step_profit_cny,
            "max_drawdown_cny": round(max_dd, 1),
            "profit_factor": pf,
            "reason_breakdown": breakdown,
        },
        "trades": list(reversed(trades_out)),
        "skips": list(reversed(skips_out)),
    }


def fetch_and_run_backtest(
    tq_user: str,
    tq_password: str,
    symbol: str = "DCE.p2705",
    params_name: str = "A",
    lots: int = 2,
    days: int = 30,
    trading_days: Optional[int] = None,
    step_profit_cny: float = 5000.0,
    save_cache: bool = True,
) -> Dict[str, Any]:
    """连接 TqSdk 拉取 1 分钟 K 线并执行回测。

    当 trading_days > 30（如 600 个交易日）时，自动使用主连 KQ.m@DCE.p 历史序列。
    """
    from tqsdk import TqApi, TqAuth

    params = PARAM_SETS.get(params_name, PARAMS_A)
    target_td = trading_days if trading_days and trading_days > 0 else None
    use_sym = "KQ.m@DCE.p" if (target_td and target_td > 30) else symbol

    api = TqApi(auth=TqAuth(tq_user, tq_password), web_gui=False)
    try:
        if target_td and target_td > 30:
            end_dt = datetime.now(BJ_TZ).replace(tzinfo=None)
            cal_days = int(target_td * 1.65) + 45
            start_dt = end_dt - timedelta(days=cal_days)
            df = api.get_kline_data_series(use_sym, 60, start_dt, end_dt)
        else:
            data_len = min(10000, max(3000, days * 380))
            klines = api.get_kline_serial(use_sym, 60, data_length=data_len)
            if (klines["datetime"] > 0).sum() == 0:
                api.wait_update(deadline=time_mod.time() + 10)
            df = klines.copy()
    finally:
        api.close()

    result = run_backtest_df(
        df=df,
        symbol=use_sym,
        params=params,
        lots=lots,
        days=days,
        trading_days=target_td,
        step_profit_cny=step_profit_cny,
    )
    if save_cache:
        CACHE_PATH.parent.mkdir(parents=True, exist_ok=True)
        CACHE_PATH.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    return result


def load_cached_backtest() -> Optional[Dict[str, Any]]:
    if not CACHE_PATH.exists():
        return None
    try:
        return json.loads(CACHE_PATH.read_text(encoding="utf-8"))
    except Exception:
        return None
