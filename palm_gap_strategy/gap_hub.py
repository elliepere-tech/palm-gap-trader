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

from .backtest_engine import fetch_and_run_backtest, load_cached_backtest
from .config import LOG_DIR, STATE_DIR

BJ_TZ = timezone(timedelta(hours=8))
LOG = logging.getLogger("palm_gap.hub")

KILL_FILE = STATE_DIR / "KILL"
LIVE_STATE_FILE = STATE_DIR / "live_state.json"
LOTS_FILE = STATE_DIR / "desired_lots.json"
LOCK_FILE = STATE_DIR / "hub.lock"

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
            if 1 <= v <= 6:
                return v
        except Exception:
            pass
    return default_lots


def save_desired_lots(lots: int) -> int:
    lots = max(1, min(6, int(lots)))
    LOTS_FILE.parent.mkdir(parents=True, exist_ok=True)
    LOTS_FILE.write_text(json.dumps({"lots": lots, "updated_at": datetime.now(BJ_TZ).isoformat()}), encoding="utf-8")
    return lots


def load_live_state() -> Dict[str, Any]:
    if LIVE_STATE_FILE.exists():
        try:
            return json.loads(LIVE_STATE_FILE.read_text(encoding="utf-8"))
        except Exception:
            pass
    return {"state": "IDLE", "symbol": DEFAULT_SYMBOL, "note": "尚未启动或等待交易日"}


def load_recent_logs(limit: int = 25) -> List[Dict[str, Any]]:
    if not LOG_DIR.exists():
        return []
    files = sorted(LOG_DIR.glob("live_paper_*.jsonl"), key=lambda p: p.stat().st_mtime, reverse=True)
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
        self.backtest_lock = threading.Lock()
        self.backtest_running = False
        self.backtest_error: Optional[str] = None
        self.backtest_data: Optional[Dict[str, Any]] = load_cached_backtest()
        self._last_auto_slot: Optional[str] = None

    def trigger_backtest(self, days: int = 30, async_run: bool = False) -> Dict[str, Any]:
        if async_run:
            t = threading.Thread(target=self._run_bt_safe, args=(days,), daemon=True)
            t.start()
            return {"ok": True, "started": True, "days": days}
        return self._run_bt_safe(days)

    def _run_bt_safe(self, days: int) -> Dict[str, Any]:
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
            res = fetch_and_run_backtest(
                tq_user=tq_user,
                tq_password=tq_pwd,
                symbol=self.symbol,
                params_name="A",
                lots=self.lots,
                days=days,
                save_cache=True,
            )
            self.backtest_data = res
            LOG.info("自动回测完成: days=%d traded=%s total_cny=%s",
                     days, res["summary"]["traded_days"], res["summary"]["total_cny"])
            return {"ok": True, "backtest": res}
        except Exception as exc:
            self.backtest_error = str(exc)
            LOG.exception("自动回测失败: %s", exc)
            return {"ok": False, "error": self.backtest_error}
        finally:
            self.backtest_running = False
            self.backtest_lock.release()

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
                "name": "棕榈油 09:00 跳空策略",
                "symbol": self.symbol,
                "params_group": "A",
                "gap_range": "5 <= |gap| < 65",
                "stop_points": 11.0,
                "lots": self.lots,
                "kill_active": KILL_FILE.exists(),
                "live_state": live_state,
            },
            "backtest_status": {
                "running": self.backtest_running,
                "error": self.backtest_error,
                "has_data": self.backtest_data is not None,
            },
            "backtest": self.backtest_data,
            "recent_logs": load_recent_logs(20),
        }

    def scheduler_loop(self) -> None:
        # 启动后自动触发一次 30 天回测（若无缓存或缓存过期）
        if self.meta.get("tq_user") and self.meta.get("tq_password"):
            self.trigger_backtest(days=30, async_run=True)

        while True:
            now = datetime.now(BJ_TZ)
            slot = now.strftime("%Y-%m-%d %H:%M")
            if now.strftime("%H:%M") in ("09:07", "15:05") and self._last_auto_slot != slot:
                self._last_auto_slot = slot
                LOG.info("触发定时自动回测 slot=%s", slot)
                self.trigger_backtest(days=30, async_run=True)
            time_mod.sleep(15)


DASHBOARD_HTML = """<!doctype html>
<html lang="zh-CN">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width,initial-scale=1,maximum-scale=1">
  <title>棕榈油 09:00 缺口策略 · 首创专版</title>
  <style>
    body{font-family:-apple-system,BlinkMacSystemFont,sans-serif;background:#0f141c;color:#e6edf3;margin:0;padding:16px}
    .card{background:#161d29;border:1px solid #263142;border-radius:12px;padding:14px;margin-bottom:12px}
    .title{font-size:18px;font-weight:700;margin-bottom:6px;display:flex;justify-content:space-between;align-items:center}
    .badge{font-size:12px;padding:3px 8px;border-radius:999px;background:#1f6feb33;color:#58a6ff}
    .danger{background:#da363333;color:#ff7b72}
    .grid{display:grid;grid-template-columns:repeat(2,1fr);gap:10px}
    .kv .k{font-size:12px;color:#8b949e}
    .kv .v{font-size:16px;font-weight:600;margin-top:2px}
    .pos{color:#3fb950}.neg{color:#f85149}
    button{background:#238636;color:#fff;border:none;border-radius:8px;padding:9px 14px;font-size:14px;font-weight:600;cursor:pointer}
    button.red{background:#da3633} button.sec{background:#30363d}
    table{width:100%;border-collapse:collapse;font-size:12px;margin-top:8px}
    th,td{padding:6px 4px;border-bottom:1px solid #263142;text-align:right}
    th:first-child,td:first-child{text-align:left}
  </style>
</head>
<body>
  <div class="card">
    <div class="title"><span>棕榈油 09:00 缺口策略</span><span id="badge" class="badge">加载中</span></div>
    <div id="acct" style="font-size:13px;color:#8b949e"></div>
    <div style="margin-top:10px;display:flex;gap:8px;flex-wrap:wrap">
      <button onclick="runBt()">立即回测(30天)</button>
      <button class="red" id="killBtn" onclick="toggleKill()">急停 KILL</button>
    </div>
  </div>
  <div class="card">
    <div class="title"><span>自动回测概览</span><span id="btTime" style="font-size:12px;color:#8b949e"></span></div>
    <div class="grid" id="btGrid"></div>
    <table><thead><tr><th>日期</th><th>方向</th><th>Gap</th><th>盈亏</th><th>原因</th></tr></thead><tbody id="btBody"></tbody></table>
  </div>
<script>
const tok = new URLSearchParams(location.search).get('token') || '';
const q = tok ? ('?token=' + encodeURIComponent(tok)) : '';
let killActive = false;
async function load(){
  const r = await fetch('/hubstate' + q); const d = await r.json();
  killActive = d.strategy.kill_active;
  const b = document.getElementById('badge');
  b.textContent = killActive ? '已急停 KILL' : (d.strategy.live_state.state || 'IDLE');
  b.className = 'badge' + (killActive ? ' danger' : '');
  document.getElementById('killBtn').textContent = killActive ? '解除急停' : '急停 KILL';
  document.getElementById('acct').textContent = `${d.account.broker} (${d.account.account_masked}) · ${d.strategy.symbol} · ${d.strategy.lots}手 · 参数${d.strategy.params_group}`;
  const bt = d.backtest;
  if(bt && bt.summary){
    const s = bt.summary;
    document.getElementById('btTime').textContent = bt.updated_at;
    const cls = s.total_cny >= 0 ? 'pos' : 'neg';
    document.getElementById('btGrid').innerHTML = `
      <div class="kv"><div class="k">总盈亏(${bt.lots}手)</div><div class="v ${cls}">${s.total_cny >= 0 ? '+' : ''}${s.total_cny} 元</div></div>
      <div class="kv"><div class="k">胜率 / 笔数</div><div class="v">${s.win_rate}% (${s.traded_days}笔)</div></div>
      <div class="kv"><div class="k">最大回撤</div><div class="v">${s.max_drawdown_cny} 元</div></div>
      <div class="kv"><div class="k">盈亏比 (PF)</div><div class="v">${s.profit_factor}</div></div>`;
    document.getElementById('btBody').innerHTML = (bt.trades || []).slice(0, 20).map(t => {
      const c = Number(t.pnl_cny) >= 0 ? 'pos' : 'neg';
      return `<tr><td>${t.date}</td><td>${t.side_cn}</td><td>${t.gap > 0 ? '+'+t.gap : t.gap}</td><td class="${c}">${t.pnl_cny >= 0 ? '+'+t.pnl_cny : t.pnl_cny}</td><td>${t.exit_reason_cn}</td></tr>`;
    }).join('');
  }
}
async function runBt(){ await fetch('/backtest' + q, {method:'POST', body: JSON.stringify({days:30})}); setTimeout(load, 1500); }
async function toggleKill(){ await fetch((killActive ? '/unkill' : '/kill') + q, {method:'POST'}); load(); }
load(); setInterval(load, 5000);
</script>
</body>
</html>"""


def make_handler(rt: HubRuntime):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, fmt: str, *args: Any) -> None:
            return

        def _check_auth(self, parsed) -> bool:
            if not rt.token:
                return True
            qs = parse_qs(parsed.query)
            q_tok = (qs.get("token") or [""])[0]
            h_tok = self.headers.get("Authorization", "").replace("Bearer ", "").strip()
            if q_tok == rt.token or h_tok == rt.token:
                return True
            self._send_json(401, {"ok": False, "error": "unauthorized"})
            return False

        def _send_json(self, code: int, payload: Any) -> None:
            body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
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
            if parsed.path in ("/", "/wallet", "/dashboard"):
                html = DASHBOARD_HTML.encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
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
                days = int(body.get("days", 30))
                days = max(7, min(90, days))
                res = rt.trigger_backtest(days=days, async_run=False)
                self._send_json(200 if res.get("ok") else 400, res)
                return
            if parsed.path == "/kill":
                KILL_FILE.parent.mkdir(parents=True, exist_ok=True)
                KILL_FILE.write_text(datetime.now(BJ_TZ).isoformat(), encoding="utf-8")
                self._send_json(200, {"ok": True, "kill_active": True})
                return
            if parsed.path == "/unkill":
                if KILL_FILE.exists():
                    KILL_FILE.unlink()
                self._send_json(200, {"ok": True, "kill_active": False})
                return
            if parsed.path == "/lots":
                lots = save_desired_lots(int(body.get("lots", rt.lots)))
                rt.lots = lots
                self._send_json(200, {"ok": True, "lots": lots})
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
