# -*- coding: utf-8 -*-
"""棕榈油 09:00 缺口策略独立网关 (HTTP Hub + 自动回测 + 急停控制)。

专用于唯一北京首创账户（B北京首创）与 DCE.p2705，默认端口 8776。
"""
from __future__ import annotations

import argparse
import fcntl
import json
import logging
import os
import threading
import time as time_mod
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Dict, List, Optional
from urllib.parse import parse_qs, urlparse

from .backtest_engine import (
    fetch_and_run_backtest,
    fetch_and_run_v2_portfolio_backtest,
    load_cached_backtest,
)
from .config import LOG_DIR, STATE_DIR
from .night_auction import NightAuctionManager, WALLET_DASH_HTML
from .rules_v2 import DEFAULT_SYMBOLS, OI_SYMBOLS, PALM_SYMBOLS

BJ_TZ = timezone(timedelta(hours=8))
LOG = logging.getLogger("palm_gap.hub")

KILL_FILE = STATE_DIR / "KILL"
LIVE_STATE_FILE = STATE_DIR / "live_state.json"
MULTI_STATE_FILE = STATE_DIR / "live_state_multi.json"
LOTS_FILE = STATE_DIR / "desired_lots.json"
SLOT_LOTS_FILE = STATE_DIR / "slot_lots.json"
SCALE_CFG_FILE = STATE_DIR / "profit_scale_config.json"
LOCK_FILE = STATE_DIR / "hub.lock"
AUCTION_CFG_FILE = STATE_DIR / "config.wallet.json"
AUCTION_STATE_FILE = STATE_DIR / "auction_state.json"
AUCTION_CMD_FILE = STATE_DIR / "auction_cmd.json"

DEFAULT_SYMBOL = "DCE.p2705"
DEFAULT_BROKER = "B北京首创"


def mask_account(user: str) -> str:
    s = (user or "").strip()
    if len(s) <= 4:
        return "****" if s else "未配置"
    return f"{s[:2]}****{s[-4:]}"


def load_account_meta(cfg_path: Optional[Path]) -> Dict[str, Any]:
    meta: Dict[str, Any] = {
        "broker": DEFAULT_BROKER,
        "account_masked": "未配置",
        "mode": "live",
        "tq_user": os.getenv("TQ_USER", ""),
        "tq_password": os.getenv("TQ_PASSWORD", os.getenv("TQ_PASS", "")),
        "config_path": str(cfg_path) if cfg_path else "",
    }
    if cfg_path and cfg_path.exists():
        try:
            raw = json.loads(cfg_path.read_text(encoding="utf-8"))
            auth = raw.get("auth", {})
            acct = raw.get("account", {})
            meta["tq_user"] = meta["tq_user"] or auth.get("user", "")
            meta["tq_password"] = meta["tq_password"] or auth.get("password", "")
            meta["broker"] = acct.get("broker") or DEFAULT_BROKER
            meta["mode"] = acct.get("mode") or "live"
            meta["account_masked"] = mask_account(acct.get("user", ""))
        except Exception as exc:
            LOG.warning("读取账户配置失败: %s", exc)
    return meta


def load_desired_lots(default_lots: int = 2) -> int:
    if LOTS_FILE.exists():
        try:
            v = int(json.loads(LOTS_FILE.read_text(encoding="utf-8")).get("lots", default_lots))
            if 1 <= v <= 50:
                return v
        except Exception:
            pass
    return default_lots


def save_desired_lots(lots: int) -> int:
    lots = max(1, min(50, int(lots)))
    LOTS_FILE.parent.mkdir(parents=True, exist_ok=True)
    LOTS_FILE.write_text(json.dumps({"lots": lots, "updated_at": datetime.now(BJ_TZ).isoformat()}), encoding="utf-8")
    return lots


def load_slot_lots() -> Dict[str, Optional[int]]:
    res: Dict[str, Optional[int]] = {s: None for s in DEFAULT_SYMBOLS}
    if SLOT_LOTS_FILE.exists():
        try:
            raw = json.loads(SLOT_LOTS_FILE.read_text(encoding="utf-8"))
            for k, v in raw.items():
                res[k] = None if v is None else max(0, min(50, int(v)))
        except Exception:
            pass
    return res


def save_slot_lot(symbol: str, lots: Optional[int]) -> Dict[str, Optional[int]]:
    cur = load_slot_lots()
    cur[symbol] = None if lots is None else max(0, min(50, int(lots)))
    SLOT_LOTS_FILE.parent.mkdir(parents=True, exist_ok=True)
    SLOT_LOTS_FILE.write_text(json.dumps(cur, ensure_ascii=False, indent=2), encoding="utf-8")
    return cur


def load_scale_config(default_base_lots: int = 4) -> Dict[str, Any]:
    cfg = {
        "auto_scale_enabled": True,
        "base_lots": default_base_lots,
        "step_profit_cny": 2000.0,
        "max_lots": 500,
        "baseline_profit_cny": 0.0,
    }
    if SCALE_CFG_FILE.exists():
        try:
            raw = json.loads(SCALE_CFG_FILE.read_text(encoding="utf-8"))
            cfg["auto_scale_enabled"] = bool(raw.get("auto_scale_enabled", True))
            cfg["base_lots"] = max(1, min(500, int(raw.get("base_lots", default_base_lots))))
            cfg["step_profit_cny"] = max(100.0, float(raw.get("step_profit_cny", 2000.0)))
            cfg["max_lots"] = max(cfg["base_lots"], min(500, int(raw.get("max_lots", 500))))
            cfg["baseline_profit_cny"] = float(raw.get("baseline_profit_cny", 0.0))
        except Exception:
            pass
    return cfg


def save_scale_config(patch: Dict[str, Any], default_base_lots: int = 2) -> Dict[str, Any]:
    cur = load_scale_config(default_base_lots)
    if "auto_scale_enabled" in patch:
        cur["auto_scale_enabled"] = bool(patch["auto_scale_enabled"])
    if "base_lots" in patch:
        cur["base_lots"] = max(1, min(50, int(patch["base_lots"])))
    if "step_profit_cny" in patch:
        cur["step_profit_cny"] = max(100.0, float(patch["step_profit_cny"]))
    if "max_lots" in patch:
        cur["max_lots"] = max(cur["base_lots"], min(50, int(patch["max_lots"])))
    if "baseline_profit_cny" in patch:
        cur["baseline_profit_cny"] = float(patch["baseline_profit_cny"])
    SCALE_CFG_FILE.parent.mkdir(parents=True, exist_ok=True)
    SCALE_CFG_FILE.write_text(json.dumps(cur, ensure_ascii=False, indent=2), encoding="utf-8")
    return cur


def compute_live_cumulative_profit() -> Dict[str, Any]:
    total = 0.0
    trade_count = 0
    if LOG_DIR.exists():
        for pattern in ("live_multi_*.jsonl", "live_paper_*.jsonl"):
            for f in sorted(LOG_DIR.glob(pattern)):
                try:
                    for line in f.read_text(encoding="utf-8", errors="ignore").splitlines():
                        line = line.strip()
                        if not line:
                            continue
                        try:
                            obj = json.loads(line)
                        except Exception:
                            continue
                        if obj.get("event") in ("exit", "trade_exit") and obj.get("pnl_cny") is not None:
                            total += float(obj["pnl_cny"])
                            trade_count += 1
                except Exception:
                    continue
    return {"live_log_profit_cny": round(total, 1), "live_trade_count": trade_count}


def is_live_service_active() -> bool:
    try:
        import subprocess
        r = subprocess.run(["systemctl", "is-active", "--quiet", "palm-gap-live"], timeout=3)
        return r.returncode == 0
    except Exception:
        return not KILL_FILE.exists()


def load_live_state() -> Dict[str, Any]:
    if LIVE_STATE_FILE.exists():
        try:
            return json.loads(LIVE_STATE_FILE.read_text(encoding="utf-8"))
        except Exception:
            pass
    return {"state": "IDLE", "symbol": DEFAULT_SYMBOL, "note": "尚未启动或等待交易日"}


def load_multi_state() -> Optional[Dict[str, Any]]:
    if MULTI_STATE_FILE.exists():
        try:
            return json.loads(MULTI_STATE_FILE.read_text(encoding="utf-8"))
        except Exception:
            pass
    return None


def load_recent_logs(limit: int = 25) -> List[Dict[str, Any]]:
    if not LOG_DIR.exists():
        return []
    files = sorted(
        list(LOG_DIR.glob("live_multi_*.jsonl")) + list(LOG_DIR.glob("live_paper_*.jsonl")),
        key=lambda p: p.stat().st_mtime,
        reverse=True,
    )
    events: List[Dict[str, Any]] = []
    for f in files[:3]:
        try:
            lines = f.read_text(encoding="utf-8", errors="ignore").splitlines()
            for line in reversed(lines):
                line = line.strip()
                if not line:
                    continue
                try:
                    events.append(json.loads(line))
                except Exception:
                    events.append({"raw": line})
                if len(events) >= limit:
                    return events
        except Exception:
            continue
    return events


class HubRuntime:
    def __init__(self, symbol: str, cfg_path: Optional[Path], lots: int, token: str = "") -> None:
        self.symbol = symbol
        self.cfg_path = cfg_path
        self.token = token.strip()
        self.meta = load_account_meta(cfg_path)
        self.lots = load_desired_lots(lots)
        self.scale_cfg = load_scale_config(lots)
        self.backtest_lock = threading.Lock()
        self.backtest_running = False
        self.backtest_error: Optional[str] = None
        self.backtest_data: Optional[Dict[str, Any]] = load_cached_backtest()
        self._last_auto_slot: Optional[str] = None

    def trigger_backtest(self, days: int = 30, trading_days: Optional[int] = 600, mode: str = "single", async_run: bool = False) -> Dict[str, Any]:
        if async_run:
            t = threading.Thread(target=self._run_bt_safe, args=(days, trading_days, mode), daemon=True)
            t.start()
            return {"ok": True, "started": True, "days": days, "trading_days": trading_days, "mode": mode}
        return self._run_bt_safe(days, trading_days, mode)

    def _run_bt_safe(self, days: int, trading_days: Optional[int], mode: str = "single") -> Dict[str, Any]:
        tq_user = self.meta.get("tq_user", "")
        tq_pwd = self.meta.get("tq_password", "")
        if not tq_user or not tq_pwd:
            self.backtest_error = "缺少天勤账号（TQ_USER/TQ_PASSWORD 或 config.shouchuang.json）"
            return {"ok": False, "error": self.backtest_error}
        if not self.backtest_lock.acquire(blocking=False):
            return {"ok": False, "error": "回测正在运行中，请稍候"}
        self.backtest_running = True
        self.backtest_error = None
        try:
            step_cny = float(self.scale_cfg.get("step_profit_cny", 2000.0))
            if mode in ("portfolio", "palm_portfolio", "oi_portfolio", "all_portfolio"):
                syms = OI_SYMBOLS if mode == "oi_portfolio" else (DEFAULT_SYMBOLS if mode == "all_portfolio" else PALM_SYMBOLS)
                res = fetch_and_run_v2_portfolio_backtest(
                    tq_user=tq_user,
                    tq_password=tq_pwd,
                    symbols=syms,
                    days=days,
                    step_profit_cny=step_cny,
                    save_cache=True,
                )
            else:
                use_oi = (mode == "oi_single")
                res = fetch_and_run_backtest(
                    tq_user=tq_user,
                    tq_password=tq_pwd,
                    symbol=("CZCE.OI705" if use_oi else self.symbol),
                    params_name=("OI" if use_oi else "V2"),
                    lots=(2 if use_oi else 4),
                    days=days,
                    trading_days=trading_days,
                    step_profit_cny=step_cny,
                    save_cache=True,
                )
            self.backtest_data = res
            LOG.info("自动回测完成: mode=%s td=%s traded=%s total_cny=%s",
                     mode, res.get("trading_days"), res["summary"]["traded_days"], res["summary"]["total_cny"])
            return {"ok": True, "backtest": res}
        except Exception as exc:
            self.backtest_error = str(exc)
            LOG.exception("自动回测失败: %s", exc)
            return {"ok": False, "error": self.backtest_error}
        finally:
            self.backtest_running = False
            self.backtest_lock.release()

    def build_profit_scale_info(self) -> Dict[str, Any]:
        live_stat = compute_live_cumulative_profit()
        cfg = self.scale_cfg
        cum_cny = round(live_stat["live_log_profit_cny"] + float(cfg.get("baseline_profit_cny", 0.0)), 1)
        step = float(cfg.get("step_profit_cny", 5000.0))
        base = int(cfg.get("base_lots", 2))
        max_l = int(cfg.get("max_lots", 20))
        bonus = max(0, int(cum_cny // step)) if (cfg.get("auto_scale_enabled", True) and step > 0) else 0
        suggested = min(max_l, base + bonus)
        next_target = (bonus + 1) * step
        rem = round(max(0.0, next_target - cum_cny), 1)
        progress = round(min(100.0, max(0.0, (cum_cny - bonus * step) / step * 100.0)), 1) if step > 0 else 0.0
        return {
            **cfg,
            **live_stat,
            "cumulative_profit_cny": cum_cny,
            "bonus_lots": bonus,
            "suggested_lots": suggested,
            "next_milestone_cny": round(next_target, 1),
            "remaining_to_next_cny": rem,
            "progress_pct": progress,
        }

    def build_hubstate(self) -> Dict[str, Any]:
        now = datetime.now(BJ_TZ)
        live_state = load_live_state()
        return {
            "app": "palm_gap_trader",
            "server_time": now.strftime("%Y-%m-%d %H:%M:%S"),
            "account": {
                "broker": self.meta["broker"],
                "account_masked": self.meta["account_masked"],
                "mode": self.meta["mode"],
                "single_account_locked": True,
            },
            "strategy": {
                "name": "棕榈油 + 菜油 09:00 跳空策略 (六合约)",
                "symbol": "DCE.p2701/05/09 + CZCE.OI701/05/09",
                "params_group": "六合约联合版",
                "gap_range": "棕榈5~80 · 菜油0~40",
                "stop_points": "棕榈8/10/13 · 菜油10",
                "lots": self.lots,
                "kill_active": KILL_FILE.exists(),
                "service_active": is_live_service_active(),
                "live_state": live_state,
                "multi_state": load_multi_state(),
                "slot_lots": load_slot_lots(),
            },
            "profit_scale": self.build_profit_scale_info(),
            "backtest_status": {
                "running": self.backtest_running,
                "error": self.backtest_error,
                "has_data": self.backtest_data is not None,
            },
            "backtest": self.backtest_data,
            "recent_logs": load_recent_logs(20),
        }

    def scheduler_loop(self) -> None:
        # 启动后自动触发一次 600 交易日回测
        if self.meta.get("tq_user") and self.meta.get("tq_password"):
            self.trigger_backtest(days=30, trading_days=600, async_run=True)

        while True:
            now = datetime.now(BJ_TZ)
            slot = now.strftime("%Y-%m-%d %H:%M")
            if now.strftime("%H:%M") in ("09:07", "15:05") and self._last_auto_slot != slot:
                self._last_auto_slot = slot
                LOG.info("触发定时自动回测 slot=%s", slot)
                self.trigger_backtest(days=30, trading_days=600, async_run=True)
            time_mod.sleep(15)


DASHBOARD_HTML = """<!doctype html>
<html lang="zh-CN">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width,initial-scale=1,maximum-scale=1,user-scalable=no,viewport-fit=cover">
  <meta name="apple-mobile-web-app-capable" content="yes">
  <meta name="apple-mobile-web-app-status-bar-style" content="black-translucent">
  <meta name="apple-mobile-web-app-title" content="棕榈油缺口">
  <meta name="theme-color" content="#0e131b">
  <link rel="manifest" href="/manifest.json">
  <link rel="apple-touch-icon" href="/icon.svg">
  <title>棕榈油 09:00 缺口 · 首创专版</title>
    <style>
    :root{--bg:#090d14;--card:#111824;--card2:#162030;--bd:#223047;--pri:#3b82f6;--ok:#10b981;--warn:#f59e0b;--err:#ef4444;--txt:#f0f6fc;--sub:#8b949e}
    *{box-sizing:border-box;-webkit-tap-highlight-color:transparent}
    body{font-family:-apple-system,BlinkMacSystemFont,"SF Pro Text","Inter",sans-serif;background:var(--bg);color:var(--txt);margin:0;padding:calc(14px + env(safe-area-inset-top)) 14px calc(82px + env(safe-area-inset-bottom));font-variant-numeric:tabular-nums}
    .hdr{display:flex;justify-content:space-between;align-items:center;margin-bottom:14px;padding:4px 2px}
    .hdr h1{font-size:19px;margin:0;font-weight:700;letter-spacing:-0.3px}
    .subhdr{font-size:12px;color:var(--sub);margin-top:3px;display:flex;align-items:center;gap:6px}
    .dot{width:7px;height:7px;border-radius:50%;background:var(--ok);display:inline-block;box-shadow:0 0 8px var(--ok)}
    .dot.err{background:var(--err);box-shadow:0 0 8px var(--err)}
    .badge{font-size:12px;padding:5px 11px;border-radius:999px;background:#1f6feb26;color:#60a5fa;border:1px solid #3b82f644;font-weight:600}
    .badge.danger{background:#ef444426;color:#f87171;border-color:#ef444455}
    .card{background:linear-gradient(180deg,var(--card) 0%,#0e141f 100%);border:1px solid var(--bd);border-radius:16px;padding:15px;margin-bottom:12px;box-shadow:0 6px 20px rgba(0,0,0,0.28)}
    .title{font-size:14px;font-weight:700;margin-bottom:10px;display:flex;justify-content:space-between;align-items:center;color:#e2e8f0}
    .grid{display:grid;grid-template-columns:repeat(2,1fr);gap:10px}
    .kv{background:var(--card2);border:1px solid #1e2b3e;border-radius:12px;padding:10px 12px}
    .kv .k{font-size:11px;color:var(--sub)}.kv .v{font-size:18px;font-weight:700;margin-top:3px}
    .pos{color:var(--ok)}.neg{color:var(--err)}
    .row{display:flex;gap:8px;flex-wrap:wrap;align-items:center}
    button{background:var(--pri);color:#fff;border:none;border-radius:11px;padding:11px 14px;font-size:14px;font-weight:600;cursor:pointer;transition:opacity .15s}
    button:active{opacity:.8}
    button.red{background:linear-gradient(180deg,#ef4444,#dc2626)} button.ok{background:linear-gradient(180deg,#10b981,#059669)} button.sec{background:#1e293b;color:var(--txt);border:1px solid var(--bd)}
    button.chip{padding:7px 13px;font-size:13px;background:#1a2434;border:1px solid var(--bd)} button.chip.active{background:var(--pri);border-color:var(--pri)}
    .timeline{display:grid;grid-template-columns:repeat(4,1fr);gap:6px;margin:10px 0 12px}
    .step{background:var(--card2);border:1px solid #1e2b3e;border-radius:10px;padding:8px 6px;text-align:center}
    .step .t{font-size:11px;font-weight:700;color:#60a5fa}.step .d{font-size:10px;color:var(--sub);margin-top:2px}
    .chart-wrap{background:#0b1019;border:1px solid #1e2b3e;border-radius:12px;padding:10px;margin-top:10px}
    .trade-item{display:flex;justify-content:space-between;align-items:center;padding:10px 0;border-bottom:1px solid #1b2536}
    .trade-item:last-child{border-bottom:none}
    .tag{font-size:10px;padding:2px 7px;border-radius:6px;background:#1e293b;color:#94a3b8;margin-left:6px}
    .tabbar{position:fixed;left:0;right:0;bottom:0;background:rgba(17,24,36,.94);backdrop-filter:blur(12px);border-top:1px solid var(--bd);display:flex;padding:8px 0 calc(8px + env(safe-area-inset-bottom))}
    .tabbar button{flex:1;background:none;color:var(--sub);font-size:12px;padding:6px;border-radius:0}
    .tabbar button.active{color:#60a5fa}
    .hide{display:none}
    .logline{font-family:ui-monospace,SFMono-Regular,monospace;font-size:11px;color:var(--sub);padding:5px 0;border-bottom:1px dashed #1e293b;word-break:break-all}
    .swbar{display:flex;gap:8px;margin-bottom:12px;background:var(--card);border:1px solid var(--bd);border-radius:12px;padding:4px}
    .swbar a{flex:1;text-align:center;text-decoration:none;color:var(--sub);padding:9px 8px;border-radius:9px;font-size:13px;font-weight:600}
    .swbar a.active{background:var(--pri);color:#fff}
  </style>
</head>
<body>
  <div class="swbar">
    <a href="/" class="active">早盘缺口 (09:00)</a>
    <a href="/wallet">夜盘竞价 (20:55)</a>
  </div>
  <div class="hdr">
    <div>
      <h1>棕榈油 09:00 缺口策略</h1>
      <div class="subhdr"><span id="liveDot" class="dot"></span><span id="subHdr">B北京首创 · DCE.p2705 · 专版</span></div>
    </div>
    <span id="badge" class="badge">连接中</span>
  </div>

  <div id="tab0">
    <div class="card">
      <div class="title"><span>首创专版实盘控制台</span><span id="srvTime" style="font-size:11px;color:var(--sub)"></span></div>
      <div id="acctMeta" style="font-size:12px;color:var(--sub)"></div>
      <div class="timeline">
        <div class="step"><div class="t">08:59</div><div class="d">竞价算Gap</div></div>
        <div class="step"><div class="t">09:00</div><div class="d">±1t FAK入场</div></div>
        <div class="step"><div class="t">盘中</div><div class="d">OI分档/追踪止损</div></div>
        <div class="step"><div class="t">09:05</div><div class="d">时间强平</div></div>
      </div>
      <button id="killBtn" class="red" style="width:100%" onclick="toggleKill()">停止策略（后续交易日不再运行）</button>
    </div>

    <div class="card">
      <div class="title"><span>账户权益与六合约手数</span><span id="eqBadge" class="badge">棕榈+菜油</span></div>
      <div class="grid" id="acctEqGrid" style="margin-bottom:10px"></div>
      <div id="multiList"></div>
    </div>

    <div class="card">
      <div class="title"><span>累计盈利与阶梯加仓</span><span id="scaleBadge" class="badge">每满5000 +1手</span></div>
      <div class="grid" id="scaleGrid"></div>
      <div style="margin-top:10px;background:#0b1019;border-radius:8px;height:8px;overflow:hidden;border:1px solid #1e2b3e">
        <div id="scaleBar" style="height:100%;width:0%;background:linear-gradient(90deg,#3b82f6,#10b981);transition:width .3s"></div>
      </div>
      <div id="scaleHint" style="font-size:11px;color:var(--sub);margin-top:6px"></div>
      <div class="row" style="margin-top:10px">
        <input id="stepIn" type="number" min="100" step="500" placeholder="每满多少元加1手" style="flex:1;background:#1a2434;color:#fff;border:1px solid var(--bd);border-radius:10px;padding:7px 10px;font-size:12px">
        <input id="baseOffIn" type="number" step="100" placeholder="历史盈利修正(元)" style="flex:1;background:#1a2434;color:#fff;border:1px solid var(--bd);border-radius:10px;padding:7px 10px;font-size:12px">
        <button class="sec" style="padding:7px 12px;font-size:12px" onclick="saveScaleCfg()">保存规则</button>
      </div>
    </div>

    <div class="card">
      <div class="title"><span>策略回测表现速览</span><button class="sec" style="padding:5px 10px;font-size:12px" onclick="showTab(1)">查看明细 →</button></div>
      <div class="grid" id="miniBtGrid"></div>
    </div>

    <div class="card">
      <div class="title"><span>最近运行日志</span><button class="sec" style="padding:4px 10px;font-size:12px" onclick="load()">刷新</button></div>
      <div id="logsBox"></div>
    </div>
  </div>

  <div id="tab1" class="hide">
    <div class="card">
      <div class="title"><span>自动回测净值曲线</span><span id="btTime" style="font-size:11px;color:var(--sub)"></span></div>
      <div class="row" style="margin-bottom:10px">
        <select id="btDays" style="background:#1a2434;color:#fff;border:1px solid var(--bd);border-radius:10px;padding:9px 12px;font-size:14px">
          <option value="all_portfolio">近 30 天 (六合约全品种)</option>
          <option value="palm_portfolio">近 30 天 (棕榈油三合约)</option>
          <option value="oi_portfolio">近 30 天 (菜油OI三合约)</option>
          <option value="600" selected>600 交易日 (棕榈油主连)</option>
          <option value="oi_600">600 交易日 (菜油OI主连)</option>
          <option value="120">120 交易日 (棕榈油主连)</option>
          <option value="250">250 交易日 (棕榈油主连)</option>
        </select>
        <button style="flex:1" id="btBtn" onclick="runBt()">立即刷新自动回测</button>
      </div>
      <div class="row" style="margin-bottom:10px">
        <span style="font-size:12px;color:var(--sub)">回测模式:</span>
        <button id="btModeFixed" class="chip" onclick="setBtMode('fixed')">固定手数</button>
        <button id="btModeScaled" class="chip active" onclick="setBtMode('scaled')">自动复利(满阶梯+1手)</button>
      </div>
      <div class="grid" id="btGrid"></div>
      <div class="chart-wrap" id="eqChart"></div>
    </div>
    <div class="card">
      <div class="title"><span>逐笔成交明细</span><span id="tradeCnt" style="font-size:12px;color:var(--sub)"></span></div>
      <div id="btList"></div>
    </div>
  </div>

  <div id="tab2" class="hide">
    <div class="card">
      <div class="title"><span>安全与 iPhone 安装</span></div>
      <div style="font-size:13px;line-height:1.7;color:var(--sub)">
        • 当前已启用随机口令鉴权与防爆破限流，且链接打开后会自动隐藏地址栏口令。<br>
        • iPhone 用 <b>Safari</b> 打开后，点底部「<b>分享</b>」→「<b>添加到主屏幕</b>」，即可作为独立全屏 App 长期使用。
      </div>
    </div>
  </div>

  <div class="tabbar">
    <button id="tb0" class="active" onclick="showTab(0)">实盘监控</button>
    <button id="tb1" onclick="showTab(1)">自动回测</button>
    <button id="tb2" onclick="showTab(2)">安全与安装</button>
  </div>

<script>
const urlTok = new URLSearchParams(location.search).get('token');
if(urlTok){
  localStorage.setItem('pg_tok', urlTok);
  try{ history.replaceState({}, '', location.pathname); }catch(e){}
}
const tok = urlTok || localStorage.getItem('pg_tok') || '';
const hdrs = tok ? {'Authorization': 'Bearer ' + tok} : {};
let killActive = false;
let btMode = 'scaled';
let lastHubData = null;

function setBtMode(m){
  btMode = m;
  document.getElementById('btModeFixed').classList.toggle('active', m === 'fixed');
  document.getElementById('btModeScaled').classList.toggle('active', m === 'scaled');
  if(lastHubData && lastHubData.backtest) renderBacktestSection(lastHubData.backtest);
}

function showTab(n){
  [0,1,2].forEach(i => {
    document.getElementById('tab'+i).classList.toggle('hide', i !== n);
    document.getElementById('tb'+i).classList.toggle('active', i === n);
  });
}

function renderEquityChart(trades, mode){
  const box = document.getElementById('eqChart');
  if(!trades || !trades.length){ box.innerHTML = '<div style="color:var(--sub);font-size:12px">暂无曲线数据</div>'; return; }
  const asc = [...trades].reverse();
  let eq = 0;
  const pts = [0];
  for(const t of asc){
    const v = (mode === 'scaled' && t.scaled_pnl_cny !== undefined) ? Number(t.scaled_pnl_cny) : Number(t.pnl_cny || 0);
    eq += v;
    pts.push(eq);
  }
  const minV = Math.min(...pts, 0), maxV = Math.max(...pts, 100);
  const span = Math.max(maxV - minV, 1);
  const w = 320, h = 110, pad = 10;
  const coords = pts.map((v, i) => {
    const x = pad + (i / (pts.length - 1 || 1)) * (w - pad * 2);
    const y = h - pad - ((v - minV) / span) * (h - pad * 2);
    return [x.toFixed(1), y.toFixed(1)];
  });
  const line = coords.map((p, i) => (i===0?'M':'L') + p[0] + ',' + p[1]).join(' ');
  const area = line + ` L${coords[coords.length-1][0]},${h-pad} L${coords[0][0]},${h-pad} Z`;
  const zeroY = (h - pad - ((0 - minV) / span) * (h - pad * 2)).toFixed(1);
  const color = eq >= 0 ? '#10b981' : '#ef4444';
  const modeTxt = mode === 'scaled' ? '复利净值曲线' : '固定手数曲线';
  box.innerHTML = `
    <div style="display:flex;justify-content:space-between;font-size:11px;color:var(--sub);margin-bottom:4px">
      <span>${modeTxt} (${asc.length}笔)</span>
      <span style="color:${color};font-weight:700">${eq>=0?'+':''}${eq.toFixed(0)} 元</span>
    </div>
    <svg viewBox="0 0 ${w} ${h}" style="width:100%;height:110px;display:block">
      <defs><linearGradient id="g" x1="0" y1="0" x2="0" y2="1"><stop offset="0%" stop-color="${color}" stop-opacity="0.35"/><stop offset="100%" stop-color="${color}" stop-opacity="0.02"/></linearGradient></defs>
      <line x1="${pad}" y1="${zeroY}" x2="${w-pad}" y2="${zeroY}" stroke="#334155" stroke-dasharray="3,3" stroke-width="1"/>
      <path d="${area}" fill="url(#g)"/>
      <path d="${line}" fill="none" stroke="${color}" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round"/>
    </svg>`;
}

function renderSummaryGrid(elId, bt, mode){
  const s = bt.summary;
  const isScaled = (mode === 'scaled' && s.scaled_total_cny !== undefined);
  const tot = isScaled ? s.scaled_total_cny : s.total_cny;
  const dd = isScaled ? (s.scaled_max_drawdown_cny ?? s.max_drawdown_cny) : s.max_drawdown_cny;
  const cls = tot >= 0 ? 'pos' : 'neg';
  const tdLabel = bt.trading_days ? `${bt.trading_days}交易日` : `${bt.days}天`;
  const lotsTitle = isScaled ? `复利(${bt.lots}→${s.final_scaled_lots||bt.lots}手)` : `固定${bt.lots}手`;
  document.getElementById(elId).innerHTML = `
    <div class="kv"><div class="k">${lotsTitle}盈亏 (${tdLabel})</div><div class="v ${cls}">${tot >= 0 ? '+' : ''}${tot} 元</div></div>
    <div class="kv"><div class="k">胜率 / 笔数</div><div class="v">${s.win_rate}% <span style="font-size:12px;color:var(--sub)">(${s.traded_days}笔)</span></div></div>
    <div class="kv"><div class="k">最大回撤</div><div class="v" style="color:var(--warn)">${dd} 元</div></div>
    <div class="kv"><div class="k">盈亏比 (PF)</div><div class="v" style="color:#60a5fa">${s.profit_factor}</div></div>`;
}

function renderBacktestSection(bt){
  document.getElementById('btTime').textContent = `${bt.symbol} · 更新于 ${bt.updated_at}`;
  renderSummaryGrid('miniBtGrid', bt, btMode);
  renderSummaryGrid('btGrid', bt, btMode);
  renderEquityChart(bt.trades || [], btMode);
  const allTrades = bt.trades || [];
  document.getElementById('tradeCnt').textContent = `显示最近 ${Math.min(60, allTrades.length)} / 共 ${allTrades.length} 笔`;
  document.getElementById('btList').innerHTML = allTrades.slice(0, 60).map(t => {
    const useScaled = (btMode === 'scaled' && t.scaled_pnl_cny !== undefined);
    const pnl = useScaled ? Number(t.scaled_pnl_cny) : Number(t.pnl_cny);
    const lotShow = useScaled ? (t.scaled_lots || t.lots) : t.lots;
    const c = pnl >= 0 ? 'pos' : 'neg';
    const sc = t.side === 'long' ? 'color:#f87171' : 'color:#34d399';
    return `<div class="trade-item">
      <div>
        <div style="font-size:13px;font-weight:600">${t.date} <span style="${sc}">${t.side_cn}</span><span class="tag">${lotShow}手</span><span class="tag">Gap ${t.gap > 0 ? '+'+t.gap : t.gap}</span></div>
        <div style="font-size:11px;color:var(--sub);margin-top:3px">开 ${t.entry_price} → 平 ${t.exit_price} · ${t.exit_reason_cn} (${t.bars_held}m)</div>
      </div>
      <div class="${c}" style="font-size:15px;font-weight:700">${pnl >= 0 ? '+'+pnl : pnl}元</div>
    </div>`;
  }).join('');
}

async function load(){
  try{
    const r = await fetch('/hubstate', {headers: hdrs});
    if(r.status === 401 || r.status === 403){ document.getElementById('badge').textContent = '鉴权失败'; return; }
    const d = await r.json();
    lastHubData = d;
    const svcActive = d.strategy.service_active !== undefined ? d.strategy.service_active : !d.strategy.kill_active;
    killActive = d.strategy.kill_active || !svcActive;
    const b = document.getElementById('badge');
    const todaySt = d.strategy.live_state.state || 'IDLE';
    b.textContent = !killActive ? `运行中 · ${todaySt}` : '已停止';
    b.className = 'badge' + (killActive ? ' danger' : '');
    document.getElementById('liveDot').className = 'dot' + (killActive ? ' err' : '');
    const kb = document.getElementById('killBtn');
    kb.textContent = killActive ? '启动策略（每日 08:59 自动监视）' : '停止策略（后续交易日不再运行）';
    kb.className = killActive ? 'ok' : 'red';
    document.getElementById('srvTime').textContent = d.server_time || '';
    document.getElementById('subHdr').textContent = `${d.account.broker} (${d.account.account_masked}) · ${d.strategy.symbol}`;
    document.getElementById('acctMeta').textContent = `${d.strategy.params_group} · ${d.strategy.gap_range} · 每日最多6笔(每合约1笔) · 全年有效(交割月前5日/OI<1万跳过)`;

    const ms = d.strategy.multi_state;
    if(ms){
      const eq = ms.account || {};
      const bal = Number(eq.balance || 0).toLocaleString('zh-CN', {maximumFractionDigits:0});
      const avail = Number(eq.available || 0).toLocaleString('zh-CN', {maximumFractionDigits:0});
      const mRatio = ((Number(eq.margin_ratio || 0)) * 100).toFixed(1);
      document.getElementById('acctEqGrid').innerHTML = `
        <div class="kv"><div class="k">账户动态权益</div><div class="v" style="color:#60a5fa">${bal} 元</div></div>
        <div class="kv"><div class="k">可用资金 / 保证金率</div><div class="v">${avail} <span style="font-size:11px;color:var(--sub)">(${mRatio}%)</span></div></div>`;
      const cts = ms.contracts || {};
      const slotOv = d.strategy.slot_lots || {};
      const mlEl = document.getElementById('multiList');
      const typingInMulti = document.activeElement && document.activeElement.tagName === 'INPUT' && mlEl.contains(document.activeElement);
      if(!typingInMulti){
        mlEl.innerHTML = Object.values(cts).map(c => {
          const domTag = c.is_dominant ? '<span class="tag" style="background:#1d4ed8;color:#fff">主力</span>' : '<span class="tag">非主力</span>';
          const oiW = (Number(c.oi || 0) / 10000).toFixed(1);
          const ov = slotOv[c.symbol];
          const isAuto = (ov === null || ov === undefined);
          const inpId = 'lot_' + c.symbol.replace(/[^a-zA-Z0-9]/g, '_');
          const chips = [
            {lbl: '自动', val: null, active: isAuto},
            {lbl: '停(0)', val: 0, active: !isAuto && ov === 0},
            {lbl: '1', val: 1, active: !isAuto && ov === 1},
            {lbl: '2', val: 2, active: !isAuto && ov === 2},
            {lbl: '4', val: 4, active: !isAuto && ov === 4},
            {lbl: '6', val: 6, active: !isAuto && ov === 6},
            {lbl: '8', val: 8, active: !isAuto && ov === 8},
            {lbl: '10', val: 10, active: !isAuto && ov === 10},
          ].map(ch => `<button class="chip ${ch.active?'active':''}" style="padding:5px 10px;font-size:12px" onclick="quickSlotLot('${c.symbol}',${ch.val === null ? 'null' : ch.val})">${ch.lbl}</button>`).join('');
          const curDesc = isAuto ? `自动(${c.lots || 0}手)` : (ov === 0 ? '已停开(0手)' : `固定 ${ov}手`);
          return `<div style="background:var(--card2);border:1px solid #1e2b3e;border-radius:12px;padding:12px;margin-top:10px">
            <div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:6px">
              <div>
                <div style="font-size:14px;font-weight:700">${c.symbol}${domTag} <span class="tag" style="color:#60a5fa">${curDesc}</span></div>
                <div style="font-size:11px;color:var(--sub);margin-top:2px">OI ${oiW}万 (${c.tier_label || '-'}) · 止损 ${c.stop_points ?? '跳过'}点</div>
              </div>
              <span class="badge">${c.state || 'IDLE'}</span>
            </div>
            <div class="row" style="gap:6px;margin-top:8px">${chips}</div>
            <div class="row" style="gap:6px;margin-top:8px">
              <input id="${inpId}" type="number" min="0" max="50" value="${isAuto ? '' : ov}" placeholder="自定义手数 (1-50)" style="flex:1;background:#0e141f;color:#fff;border:1px solid var(--bd);border-radius:9px;padding:7px 10px;font-size:12px">
              <button class="sec" style="padding:7px 14px;font-size:12px" onclick="setSlotLot('${c.symbol}','${inpId}',false)">应用</button>
            </div>
          </div>`;
        }).join('');
      }
    } else {
      document.getElementById('acctEqGrid').innerHTML = '<div style="font-size:12px;color:var(--sub)">等待三合约服务同步权益...</div>';
      document.getElementById('multiList').innerHTML = '';
    }

    const ps = d.profit_scale;
    if(ps){
      const pCls = ps.cumulative_profit_cny >= 0 ? 'pos' : 'neg';
      document.getElementById('scaleBadge').textContent = `每满${ps.step_profit_cny} +1手`;
      document.getElementById('scaleGrid').innerHTML = `
        <div class="kv"><div class="k">实盘累计盈利</div><div class="v ${pCls}">${ps.cumulative_profit_cny>=0?'+':''}${ps.cumulative_profit_cny} 元</div></div>
        <div class="kv"><div class="k">阶梯建议手数</div><div class="v" style="color:#60a5fa">${ps.suggested_lots} 手 <span style="font-size:11px;color:var(--sub)">(基${ps.base_lots}+${ps.bonus_lots})</span></div></div>`;
      document.getElementById('scaleBar').style.width = `${ps.progress_pct}%`;
      document.getElementById('scaleHint').textContent = `下一阶梯 ${ps.next_milestone_cny} 元，还差 ${ps.remaining_to_next_cny} 元 (+1手)`;
      if(!document.getElementById('stepIn').value) document.getElementById('stepIn').value = ps.step_profit_cny;
      if(!document.getElementById('baseOffIn').value) document.getElementById('baseOffIn').value = ps.baseline_profit_cny;
    }

    const logs = d.recent_logs || [];
    document.getElementById('logsBox').innerHTML = logs.length
      ? logs.slice(0,10).map(x => `<div class="logline">${x.ts || ''} ${x.event || ''} ${x.detail || x.reason || ''}</div>`).join('')
      : '<div style="color:var(--sub);font-size:13px">暂无日志</div>';

    const bt = d.backtest;
    if(bt && bt.summary){
      renderBacktestSection(bt);
    }
  }catch(e){}
}
function toast(msg){
  let el = document.getElementById('pgToast');
  if(!el){
    el = document.createElement('div');
    el.id = 'pgToast';
    el.style.cssText = 'position:fixed;top:18px;left:50%;transform:translateX(-50%);background:#1d4ed8;color:#fff;padding:8px 16px;border-radius:999px;font-size:13px;font-weight:600;z-index:9999;box-shadow:0 4px 14px rgba(0,0,0,.4)';
    document.body.appendChild(el);
  }
  el.textContent = msg;
  el.style.display = 'block';
  clearTimeout(window._pgToastT);
  window._pgToastT = setTimeout(()=>{ el.style.display='none'; }, 1800);
}
async function quickSlotLot(sym, val){
  if(document.activeElement) document.activeElement.blur();
  const r = await fetch('/slot_lots', {method:'POST', credentials:'same-origin', headers: hdrs, body: JSON.stringify({symbol: sym, lots: val})});
  if(!r.ok){ alert('设置失败: HTTP ' + r.status); return; }
  toast(val === null ? `${sym} 已设为自动` : `${sym} 已设为 ${val} 手`);
  await load();
}
async function setSlotLot(sym, inpId, isAuto){
  const raw = document.getElementById(inpId).value.trim();
  const lots = isAuto || raw === '' ? null : Math.max(0, Math.min(50, Math.floor(Number(raw))));
  if(document.activeElement) document.activeElement.blur();
  const r = await fetch('/slot_lots', {method:'POST', credentials:'same-origin', headers: hdrs, body: JSON.stringify({symbol: sym, lots})});
  if(!r.ok){ alert('设置失败: HTTP ' + r.status); return; }
  toast(lots === null ? `${sym} 已设为自动` : `${sym} 已设为 ${lots} 手`);
  await load();
}
async function saveScaleCfg(){
  const step = Number(document.getElementById('stepIn').value || 5000);
  const off = Number(document.getElementById('baseOffIn').value || 0);
  await fetch('/scale_config', {method:'POST', headers: hdrs, body: JSON.stringify({step_profit_cny: step, baseline_profit_cny: off})});
  load();
}
async function runBt(){
  const btn = document.getElementById('btBtn'); btn.textContent = '回测计算中...'; btn.disabled = true;
  const raw = document.getElementById('btDays').value;
  let body = {days: 30, trading_days: 600, mode: 'single'};
  if(raw.endsWith('portfolio')){
    body = {days: 30, mode: raw};
  } else if(raw === 'oi_600'){
    body = {days: 30, trading_days: 600, mode: 'oi_single'};
  } else {
    const val = Number(raw || 600);
    body = val > 30 ? {days: 30, trading_days: val, mode: 'single'} : {days: val, mode: 'single'};
  }
  await fetch('/backtest', {method:'POST', headers: hdrs, body: JSON.stringify(body)});
  btn.textContent = '立即刷新自动回测'; btn.disabled = false; load();
}
async function toggleKill(){
  if(!killActive && !confirm('确认停止策略？停止后当前及后续交易日将不再自动运行，直到您再次点击启动。')) return;
  await fetch(killActive ? '/start' : '/stop', {method:'POST', headers: hdrs});
  load();
}
load(); setInterval(load, 4000);
</script>
</body>
</html>"""

PWA_MANIFEST = json.dumps({
    "name": "棕榈油 09:00 缺口策略 · 首创专版",
    "short_name": "棕榈油缺口",
    "start_url": "/",
    "display": "standalone",
    "background_color": "#0e131b",
    "theme_color": "#0e131b",
    "icons": [{"src": "/icon.svg", "sizes": "any", "type": "image/svg+xml"}],
}, ensure_ascii=False)

PWA_ICON_SVG = (
    '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 180 180">'
    '<rect width="180" height="180" rx="38" fill="#161d29"/>'
    '<path d="M36 122 L72 86 L102 104 L144 54" stroke="#10b981" stroke-width="14" fill="none" stroke-linecap="round" stroke-linejoin="round"/>'
    '<circle cx="144" cy="54" r="10" fill="#3b82f6"/>'
    '</svg>'
)


def make_handler(rt: HubRuntime):
    import hmac
    fail_lock = threading.Lock()
    fail_history: Dict[str, List[float]] = {}

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, fmt: str, *args: Any) -> None:
            return

        def _client_ip(self) -> str:
            return str(self.client_address[0] if self.client_address else "unknown")

        def _is_rate_limited(self, ip: str) -> bool:
            now = time_mod.time()
            with fail_lock:
                arr = [t for t in fail_history.get(ip, []) if now - t < 300]
                fail_history[ip] = arr
                return len(arr) >= 8

        def _record_fail(self, ip: str) -> None:
            now = time_mod.time()
            with fail_lock:
                arr = [t for t in fail_history.get(ip, []) if now - t < 300]
                arr.append(now)
                fail_history[ip] = arr

        def _check_auth(self, parsed) -> bool:
            if not rt.token:
                return True
            ip = self._client_ip()
            if self._is_rate_limited(ip):
                self._send_json(429, {"ok": False, "error": "too_many_requests"})
                return False
            qs = parse_qs(parsed.query)
            q_tok = (qs.get("token") or [""])[0]
            h_tok = self.headers.get("Authorization", "").replace("Bearer ", "").strip()
            c_tok = ""
            for part in (self.headers.get("Cookie") or "").split(";"):
                if "=" in part:
                    k, v = part.strip().split("=", 1)
                    if k == "pg_tok":
                        c_tok = v.strip()
            for cand in (q_tok, h_tok, c_tok):
                if cand and hmac.compare_digest(cand, rt.token):
                    self._matched_query_token = bool(q_tok and hmac.compare_digest(q_tok, rt.token))
                    return True
            self._record_fail(ip)
            self._send_json(401, {"ok": False, "error": "unauthorized"})
            return False

        def _send_json(self, code: int, payload: Any) -> None:
            body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("X-Robots-Tag", "noindex, nofollow")
            self.send_header("Access-Control-Allow-Origin", "*")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _read_json_body(self) -> Dict[str, Any]:
            n = int(self.headers.get("Content-Length", "0") or "0")
            if n <= 0:
                return {}
            try:
                return json.loads(self.rfile.read(n).decode("utf-8"))
            except Exception:
                return {}

        def do_OPTIONS(self) -> None:
            self.send_response(204)
            self.send_header("Access-Control-Allow-Origin", "*")
            self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
            self.send_header("Access-Control-Allow-Headers", "Content-Type, Authorization")
            self.end_headers()

        def do_GET(self) -> None:
            parsed = urlparse(self.path)
            if not self._check_auth(parsed):
                return
            if parsed.path == "/manifest.json":
                body = PWA_MANIFEST.encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/manifest+json; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            if parsed.path == "/icon.svg":
                body = PWA_ICON_SVG.encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "image/svg+xml; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            if parsed.path in ("/wallet", "/wallet/"):
                html = WALLET_DASH_HTML.encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Cache-Control", "no-store, no-cache, must-revalidate, max-age=0")
                self.send_header("Pragma", "no-cache")
                self.send_header("X-Robots-Tag", "noindex, nofollow")
                if getattr(self, "_matched_query_token", False) and rt.token:
                    self.send_header("Set-Cookie", f"pg_tok={rt.token}; Path=/; Max-Age=2592000; HttpOnly; SameSite=Lax")
                self.send_header("Content-Length", str(len(html)))
                self.end_headers()
                self.wfile.write(html)
                return
            if parsed.path in ("/api/auction/status", "/api/status"):
                if AUCTION_STATE_FILE.exists():
                    try:
                        self._send_json(200, json.loads(AUCTION_STATE_FILE.read_text(encoding="utf-8")))
                        return
                    except Exception:
                        pass
                na = NightAuctionManager(
                    cfg_path=str(AUCTION_CFG_FILE),
                    broker_label=f"{rt.meta['broker']} ({rt.meta['account_masked']})",
                    mode=rt.meta.get("mode", "live"),
                )
                self._send_json(200, na.snapshot())
                return
            if parsed.path in ("/", "/dashboard"):
                html = DASHBOARD_HTML.encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Cache-Control", "no-store, no-cache, must-revalidate, max-age=0")
                self.send_header("Pragma", "no-cache")
                self.send_header("X-Robots-Tag", "noindex, nofollow")
                if getattr(self, "_matched_query_token", False) and rt.token:
                    self.send_header("Set-Cookie", f"pg_tok={rt.token}; Path=/; Max-Age=2592000; HttpOnly; SameSite=Lax")
                self.send_header("Content-Length", str(len(html)))
                self.end_headers()
                self.wfile.write(html)
                return
            if parsed.path == "/hubstate":
                self._send_json(200, rt.build_hubstate())
                return
            if parsed.path == "/health":
                self._send_json(200, {"ok": True, "symbol": rt.symbol, "broker": rt.meta["broker"]})
                return
            self._send_json(404, {"ok": False, "error": "not_found"})

        def do_POST(self) -> None:
            parsed = urlparse(self.path)
            if not self._check_auth(parsed):
                return
            body = self._read_json_body()
            if parsed.path == "/backtest":
                days = max(7, min(1200, int(body.get("days", 30))))
                td_raw = body.get("trading_days")
                td = max(7, min(800, int(td_raw))) if td_raw is not None else None
                mode = str(body.get("mode", "single"))
                res = rt.trigger_backtest(days=days, trading_days=td, mode=mode, async_run=False)
                self._send_json(200 if res.get("ok") else 400, res)
                return
            if parsed.path == "/scale_config":
                rt.scale_cfg = save_scale_config(body, default_base_lots=rt.lots)
                self._send_json(200, {"ok": True, "profit_scale": rt.build_profit_scale_info()})
                return
            if parsed.path in ("/kill", "/stop"):
                KILL_FILE.parent.mkdir(parents=True, exist_ok=True)
                KILL_FILE.write_text(datetime.now(BJ_TZ).isoformat(), encoding="utf-8")
                try:
                    import subprocess
                    subprocess.run(["systemctl", "disable", "--now", "palm-gap-live"], timeout=5, check=False)
                except Exception:
                    pass
                self._send_json(200, {"ok": True, "kill_active": True, "service_active": False})
                return
            if parsed.path in ("/unkill", "/start"):
                if KILL_FILE.exists():
                    KILL_FILE.unlink()
                try:
                    import subprocess
                    subprocess.run(["systemctl", "enable", "--now", "palm-gap-live"], timeout=5, check=False)
                except Exception:
                    pass
                self._send_json(200, {"ok": True, "kill_active": False, "service_active": True})
                return
            if parsed.path == "/lots":
                lots = save_desired_lots(int(body.get("lots", rt.lots)))
                rt.lots = lots
                self._send_json(200, {"ok": True, "lots": lots})
                return
            if parsed.path in ("/api/auction/start", "/auction/start"):
                AUCTION_CMD_FILE.parent.mkdir(parents=True, exist_ok=True)
                AUCTION_CMD_FILE.write_text(json.dumps({"action": "start", "session": body.get("session")}), encoding="utf-8")
                time_mod.sleep(0.45)
                snap = json.loads(AUCTION_STATE_FILE.read_text(encoding="utf-8")) if AUCTION_STATE_FILE.exists() else {}
                self._send_json(200, {"ok": True, "night_auction": snap})
                return
            if parsed.path in ("/api/auction/stop", "/auction/stop"):
                AUCTION_CMD_FILE.parent.mkdir(parents=True, exist_ok=True)
                AUCTION_CMD_FILE.write_text(json.dumps({"action": "stop", "session": body.get("session")}), encoding="utf-8")
                time_mod.sleep(0.45)
                snap = json.loads(AUCTION_STATE_FILE.read_text(encoding="utf-8")) if AUCTION_STATE_FILE.exists() else {}
                self._send_json(200, {"ok": True, "night_auction": snap})
                return
            if parsed.path in ("/api/auction/config", "/auction/config"):
                na = NightAuctionManager(cfg_path=str(AUCTION_CFG_FILE))
                ok_cfg, msg_cfg = na.save_config(body)
                if ok_cfg:
                    AUCTION_CMD_FILE.parent.mkdir(parents=True, exist_ok=True)
                    AUCTION_CMD_FILE.write_text(json.dumps({"action": "config", "payload": body}), encoding="utf-8")
                    time_mod.sleep(0.45)
                self._send_json(200 if ok_cfg else 400, {"ok": ok_cfg, "error": ("" if ok_cfg else msg_cfg), "message": msg_cfg})
                return
            if parsed.path == "/slot_lots":
                sym = str(body.get("symbol", "")).strip()
                if not sym:
                    self._send_json(400, {"ok": False, "error": "missing_symbol"})
                    return
                raw_lots = body.get("lots")
                val = None if raw_lots is None else int(raw_lots)
                res = save_slot_lot(sym, val)
                self._send_json(200, {"ok": True, "slot_lots": res})
                return
            self._send_json(404, {"ok": False, "error": "not_found"})

    return Handler


def acquire_single_instance_lock() -> Any:
    LOCK_FILE.parent.mkdir(parents=True, exist_ok=True)
    fp = open(LOCK_FILE, "w", encoding="utf-8")
    try:
        fcntl.flock(fp.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        raise SystemExit("检测到已有 palm_gap_trader 网关实例在运行，禁止同首创账号双开！")
    fp.write(str(os.getpid()))
    fp.flush()
    return fp


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    ap = argparse.ArgumentParser(description="棕榈油 09:00 缺口策略独立 HTTP Hub（首创专版）")
    ap.add_argument("--host", default="0.0.0.0")
    ap.add_argument("--port", type=int, default=int(os.getenv("GAP_HUB_PORT", "8776")))
    ap.add_argument("--token", default=os.getenv("GAP_HUB_TOKEN", ""))
    ap.add_argument("--symbol", default=DEFAULT_SYMBOL)
    ap.add_argument("--lots", type=int, default=2)
    ap.add_argument("--account-config", default="/etc/palm_gap/config.shouchuang.json")
    args = ap.parse_args()

    _lock_fp = acquire_single_instance_lock()
    cfg_path = Path(args.account_config) if args.account_config else None
    rt = HubRuntime(symbol=args.symbol, cfg_path=cfg_path, lots=args.lots, token=args.token)

    sched = threading.Thread(target=rt.scheduler_loop, daemon=True)
    sched.start()

    srv = ThreadingHTTPServer((args.host, args.port), make_handler(rt))
    LOG.info("PalmGap Hub 启动: http://%s:%d/hubstate (symbol=%s, broker=%s)",
             args.host, args.port, rt.symbol, rt.meta["broker"])
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        srv.server_close()


if __name__ == "__main__":
    main()
