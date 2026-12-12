# -*- coding: utf-8 -*-
"""夜盘竞价策略（开盘捡钱包 / WalletOpen）。

从 DeepSeek Harness 会话提取并集成到 QuantMobile 服务端网关（与动态网格共享同一 TqApi 会话，
按 order_id 严格隔离账本与仓位，避免同账户多端互踢）。

默认流程（均可在配置/手机端修改）：
  20:55:01  按【昨收盘 pre_close】铺双边限价梯子：
            买入梯子：pre_close + buy_offset - i * step_points（默认 -40 起，步长1，共5档×5手）
            卖出梯子：pre_close + sell_offset + i * step_points（默认 +20 起，步长1，共5档×5手）
            集合竞价拒单每 2 秒重试，最多重试 3 次；3 次仍被拒撤掉该品种已挂部分并跳过今晚。
  21:00:00  开盘瞬间：第一时间撤掉全部未成交开仓单（反复补撤直到全死）。
            对今晚已成交开仓按【真实成交均价】挂三档平仓单（+7/+10/+13，拆 2/2/1；卖出对称 -7/-10/-13）。
  21:01:00  开盘满 60 秒：撤掉剩余平仓挂单，仅将【今晚本策略所开仓位】市价清仓（拒单则停板价限价兜底），
            写交接文件 state/wallet_handover_YYYYMMDD.json 后自动结束让位给动态网格。
"""

from __future__ import annotations

import argparse
import json
import math
import os
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Callable, Dict, List, Optional

HERE = os.path.dirname(os.path.abspath(__file__))

DEF_PLACE = "20:55:01"
DEF_OPEN = "21:00:00"
DEF_MORNING_PLACE = "08:55:01"
DEF_MORNING_OPEN = "09:00:00"
DEF_DEADLINE_SEC = 60
DEF_STEP = 1
DEF_LEVELS = 5
DEF_LOTS = 5
DEF_EXITS = [7, 10, 13]
DEF_SPLIT = [2, 2, 1]

DEFAULT_WALLET_SYMBOLS = [
    {"symbol": "y2701", "buy_offset": -40, "sell_offset": 20, "lots": 5, "enabled": True},
    {"symbol": "y2705", "buy_offset": -40, "sell_offset": 20, "lots": 5, "enabled": True},
    {"symbol": "y2709", "buy_offset": -40, "sell_offset": 20, "lots": 5, "enabled": True},
    {"symbol": "p2701", "buy_offset": -40, "sell_offset": 20, "lots": 5, "enabled": True},
    {"symbol": "p2705", "buy_offset": -40, "sell_offset": 20, "lots": 5, "enabled": True},
    {"symbol": "p2709", "buy_offset": -40, "sell_offset": 20, "lots": 5, "enabled": True},
]


def log(msg: str) -> None:
    line = "[%s] %s" % (time.strftime("%Y-%m-%d %H:%M:%S"), msg)
    print(line, flush=True)
    try:
        d = os.path.join(HERE, "logs")
        os.makedirs(d, exist_ok=True)
        with open(os.path.join(d, "wallet_%s.log" % time.strftime("%Y%m%d")), "a", encoding="utf-8") as fh:
            fh.write(line + "\n")
    except Exception:
        pass


def load_cfg(path: str) -> Dict[str, Any]:
    if not os.path.exists(path):
        return {
            "dash_port": 8790,
            "dash_token": "wallet2026",
            "wallet": {
                "morning_enabled": False,
                "night_enabled": True,
                "morning_place_time": DEF_MORNING_PLACE,
                "morning_open_time": DEF_MORNING_OPEN,
                "place_time": DEF_PLACE,
                "open_time": DEF_OPEN,
                "deadline_sec": DEF_DEADLINE_SEC,
                "step_points": DEF_STEP,
                "levels": DEF_LEVELS,
                "lots_per_level": DEF_LOTS,
                "exit_offsets": list(DEF_EXITS),
                "exit_split": list(DEF_SPLIT),
                "symbols": [dict(x) for x in DEFAULT_WALLET_SYMBOLS],
            },
        }
    with open(path, encoding="utf-8-sig") as fh:
        return json.load(fh)


def save_cfg(path: str, cfg: Dict[str, Any]) -> None:
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(cfg, fh, ensure_ascii=False, indent=2)
    os.replace(tmp, path)


def hms_to_sec(s: Any) -> int:
    p = [int(x) for x in str(s).strip().split(":")]
    while len(p) < 3:
        p.append(0)
    return p[0] * 3600 + p[1] * 60 + p[2]


def sec_of_day(ts: Optional[float] = None) -> int:
    t = time.localtime(ts if ts is not None else time.time())
    return t.tm_hour * 3600 + t.tm_min * 60 + t.tm_sec


def norm_symbol(s: Any) -> str:
    """p2701 -> DCE.p2701；已带交易所前缀的原样保留（大写交易所）。"""
    s = str(s or "").strip()
    if not s:
        return ""
    if "." in s:
        ex, ins = s.split(".", 1)
        return "%s.%s" % (ex.upper(), ins)
    low = s.lower()
    if low.startswith(("oi", "rm", "sr", "cf", "ta", "ma", "fg", "sa", "ur",
                       "pf", "pk", "cy", "ap", "cj", "px", "sh")):
        return "CZCE." + s.upper()
    if low.startswith(("if", "ih", "ic", "im", "tf", "ts", "tl")):
        return "CFFEX." + s.upper()
    if low.startswith(("cu", "al", "zn", "pb", "ni", "sn", "au", "ag", "rb",
                       "hc", "ss", "bu", "ru", "fu", "sp", "wr", "ao", "br")):
        return "SHFE." + s
    if low.startswith(("sc", "lu", "nr", "bc", "ec")):
        return "INE." + s
    return "DCE." + low


class WalletEngine(object):
    """竞价核心引擎：一个账户、一组品种，按 cfg_key（wallet / wallet_morning）独立参数与验单。"""

    def __init__(
        self,
        api: Any,
        cfg: Dict[str, Any],
        cfg_path: str,
        cfg_key: str = "wallet",
        session_mode: str = "night",
    ) -> None:
        self.api = api
        self.cfg = cfg
        self.cfg_path = cfg_path
        self.cfg_key = cfg_key
        self.session_mode = session_mode
        w = self._section_cfg(cfg)
        def_p = DEF_MORNING_PLACE if session_mode == "morning" else DEF_PLACE
        def_o = DEF_MORNING_OPEN if session_mode == "morning" else DEF_OPEN
        self.place_at = hms_to_sec(w.get("place_time", def_p))
        self.open_at = hms_to_sec(w.get("open_time", def_o))
        self.deadline_sec = float(w.get("deadline_sec", DEF_DEADLINE_SEC))
        self.step_points = int(w.get("step_points", DEF_STEP))
        self.levels = int(w.get("levels", DEF_LEVELS))
        self.lots = int(w.get("lots_per_level", DEF_LOTS))
        self.exits = [float(x) for x in (w.get("exit_offsets") or DEF_EXITS)]
        self.split = [int(x) for x in (w.get("exit_split") or DEF_SPLIT)]
        self.stop_file = os.path.join(HERE, "logs", "stop_wallet")
        self.lock = threading.RLock()
        self.items: Dict[str, Dict[str, Any]] = {}
        self.orders: Dict[str, Dict[str, Any]] = {}
        self.phase = "idle"      # idle / placed / opened / done
        self.round_date = ""
        self.round_key = ""
        self.open_ts: Optional[float] = None
        self.last_msg = "等待 %s 挂单" % w.get("place_time", def_p)
        self.pnl_points = 0.0
        self._baseline_done = False
        self._seen_trades: set[str] = set()
        self._last_place_try = 0.0
        self._stop_req = False
        self._load_items()

    def _section_cfg(self, cfg: Dict[str, Any]) -> Dict[str, Any]:
        sec = cfg.get(self.cfg_key)
        if isinstance(sec, dict):
            return sec
        base = dict(cfg.get("wallet") or {})
        if self.session_mode == "morning":
            base["place_time"] = base.get("morning_place_time", DEF_MORNING_PLACE)
            base["open_time"] = base.get("morning_open_time", DEF_MORNING_OPEN)
        return base

    # ------------------------------------------------------------ 品种/订阅
    def _load_items(self) -> None:
        rows = (self._section_cfg(self.cfg)).get("symbols") or []
        with self.lock:
            for row in rows:
                sym = norm_symbol(row.get("symbol"))
                if not sym or sym in self.items:
                    continue
                it: Dict[str, Any] = {
                    "symbol": sym,
                    "buy_off": float(row.get("buy_offset", -40)),
                    "sell_off": float(row.get("sell_offset", 20)),
                    "lots": int(row.get("lots", self.lots)),
                    "step": int(row.get("step", row.get("step_points", self.step_points))),
                    "levels": int(row.get("levels", self.levels)),
                    "enabled": bool(row.get("enabled", True)),
                    "manual_pre_close": self._num(row.get("manual_pre_close")),
                    "quote": None, "pre_close": None, "tick": 1.0,
                    "mult": 1.0, "upper": None, "lower": None, "last": None,
                    "placed": False, "opened": False, "finished": False,
                    "entries": [],
                    "placed_pc": None,
                    "msg": "",
                }
                try:
                    it["quote"] = self.api.get_quote(sym)
                except Exception as exc:
                    it["msg"] = "订阅失败:%s" % exc
                    log("[订阅失败] %s：%s" % (sym, exc))
                self.items[sym] = it
            keep = {norm_symbol(r.get("symbol")) for r in rows}
            for sym in list(self.items):
                if sym not in keep and not self.items[sym]["placed"]:
                    del self.items[sym]

    def reload_cfg(self) -> bool:
        """保存后重读配置；已挂单的品种本轮不动，下场用新参数。"""
        try:
            self.cfg = load_cfg(self.cfg_path)
        except Exception as exc:
            log("[配置] 重读失败：%s" % exc)
            return False
        w = self._section_cfg(self.cfg)
        def_p = DEF_MORNING_PLACE if self.session_mode == "morning" else DEF_PLACE
        def_o = DEF_MORNING_OPEN if self.session_mode == "morning" else DEF_OPEN
        self.place_at = hms_to_sec(w.get("place_time", def_p))
        self.open_at = hms_to_sec(w.get("open_time", def_o))
        self.deadline_sec = float(w.get("deadline_sec", DEF_DEADLINE_SEC))
        self.step_points = int(w.get("step_points", DEF_STEP))
        self.levels = int(w.get("levels", DEF_LEVELS))
        self.lots = int(w.get("lots_per_level", DEF_LOTS))
        self.exits = [float(x) for x in (w.get("exit_offsets") or DEF_EXITS)]
        self.split = [int(x) for x in (w.get("exit_split") or DEF_SPLIT)]
        self._load_items()
        rows = {norm_symbol(r.get("symbol")): r for r in (w.get("symbols") or [])}
        with self.lock:
            for sym, it in self.items.items():
                r = rows.get(sym)
                if r is None:
                    continue
                if not it["placed"]:
                    it["buy_off"] = float(r.get("buy_offset", it["buy_off"]))
                    it["sell_off"] = float(r.get("sell_offset", it["sell_off"]))
                    it["lots"] = int(r.get("lots", it["lots"]))
                    it["step"] = int(r.get("step", r.get("step_points", self.step_points)))
                    it["levels"] = int(r.get("levels", self.levels))
                mpc = self._num(r.get("manual_pre_close"))
                it["manual_pre_close"] = mpc if (mpc is not None and mpc > 0) else None
                if it["manual_pre_close"] is not None:
                    it["pre_close"] = it["manual_pre_close"]
                else:
                    self._refresh_quote(it)
                it["enabled"] = bool(r.get("enabled", True))
        return True

    # ------------------------------------------------------------ 工具
    @staticmethod
    def _num(v: Any) -> Optional[float]:
        try:
            f = float(v)
        except (TypeError, ValueError):
            return None
        if math.isnan(f) or math.isinf(f):
            return None
        return f

    def _refresh_quote(self, it: Dict[str, Any]) -> None:
        mpc = self._num(it.get("manual_pre_close"))
        q = it["quote"]
        if q is None:
            if mpc is not None and mpc > 0:
                it["pre_close"] = mpc
            return
        now_hhmm = time.strftime("%H:%M")
        close_px = self._num(getattr(q, "close", None))
        last_px = self._num(getattr(q, "last_price", None))
        pre_close_px = self._num(getattr(q, "pre_close", None))
        pre_settle_px = self._num(getattr(q, "pre_settlement", None))

        # 夜盘期间持续缓存夜盘最新收盘价，供次日早盘 08:55 竞价作为基准价
        if (now_hhmm >= "21:00" or now_hhmm < "02:35") and last_px is not None and last_px > 0:
            it["cached_night_close"] = last_px

        if self.session_mode == "morning":
            # 早盘 08:55 优先使用昨晚夜盘收盘价（08:55 集合竞价前 last_price 即昨夜盘收盘价；无夜盘品种回退昨收/昨结）
            if it.get("cached_night_close"):
                pc = it["cached_night_close"]
            elif "02:30" <= now_hhmm < "08:55" and last_px is not None and last_px > 0:
                pc = last_px
                it["cached_night_close"] = last_px
            elif close_px is not None and close_px > 0:
                pc = close_px
            elif pre_close_px is not None and pre_close_px > 0:
                pc = pre_close_px
            else:
                pc = pre_settle_px
        else:
            # 15:00~20:55 盘后夜盘开盘前，TqApi 的 pre_close 往往还是前一日的旧昨收，
            # 此时当日 15:00 收盘价在 q.close 或 q.last_price 上，需优先读取并缓存；
            # 20:55 进入新交易日集合竞价后 q.close 归 NaN，TqApi 的 q.pre_close 会切换为 15:00 收盘价。
            if close_px is not None and close_px > 0:
                pc = close_px
                it["cached_day_close"] = close_px
            elif "15:00" <= now_hhmm < "20:55" and last_px is not None and last_px > 0:
                pc = last_px
                it["cached_day_close"] = last_px
            elif pre_close_px is not None and pre_close_px > 0:
                pc = pre_close_px
            elif it.get("cached_day_close"):
                pc = it["cached_day_close"]
            else:
                pc = pre_settle_px

        if mpc is not None and mpc > 0:
            pc = mpc

        it["pre_close"] = pc
        it["tick"] = self._num(getattr(q, "price_tick", None)) or 1.0
        it["mult"] = self._num(getattr(q, "volume_multiple", None)) or 1.0
        it["upper"] = self._num(getattr(q, "upper_limit", None))
        it["lower"] = self._num(getattr(q, "lower_limit", None))
        it["last"] = last_px

    def _clamp(self, it: Dict[str, Any], px: float) -> float:
        """钳到涨跌停板内（B5 教训：超板连拒会熔断）。"""
        if it["upper"] is not None and px > it["upper"]:
            px = it["upper"]
        if it["lower"] is not None and px < it["lower"]:
            px = it["lower"]
        tick = it["tick"] or 1.0
        return round(round(px / tick) * tick, 6)

    def _insert(
        self,
        it: Dict[str, Any],
        direction: str,
        offset: str,
        vol: int,
        price: Optional[float],
        kind: str,
        level: int = -1,
    ) -> Optional[str]:
        sym = it["symbol"]
        try:
            kwargs: Dict[str, Any] = {
                "symbol": sym,
                "direction": direction,
                "offset": offset,
                "volume": int(vol),
            }
            if price is not None:
                kwargs["limit_price"] = price
            order = self.api.insert_order(**kwargs)
        except Exception as exc:
            log("[报单异常] %s %s/%s %s手 @%s：%s" % (sym, direction, offset, vol, price, exc))
            return None
        if order is None:
            return None
        oid = str(getattr(order, "order_id", "") or id(order))
        self.orders[oid] = {
            "sym": sym,
            "kind": kind,
            "level": level,
            "price": price,
            "vol": int(vol),
            "direction": direction,
            "offset": offset,
            "order": order,
        }
        log("[报单] %s %s/%s %s手 @%s (%s档%s) oid=%s" % (sym, direction, offset, vol, price, kind, level, oid))
        return oid

    def _cancel(self, oid: str) -> None:
        info = self.orders.get(oid)
        if info is None:
            return
        o = info["order"]
        try:
            if not getattr(o, "is_dead", False):
                self.api.cancel_order(o)
        except Exception as exc:
            log("[撤单异常] oid=%s：%s" % (oid, exc))

    def _alive_entry_oids(self, sym: str) -> List[str]:
        return [
            oid for oid, info in self.orders.items()
            if info["sym"] == sym and info["kind"] == "entry"
            and not getattr(info["order"], "is_dead", False)
        ]

    def _close_buckets(self, sym: str, direction: str) -> Dict[str, int]:
        """返回分桶可平量：his / today / total（SHFE/INE 区分平昨与平今）。"""
        try:
            p = self.api.get_position(sym)
        except Exception:
            return {"his": 0, "today": 0, "total": 0}
        sell = direction == "SELL"
        today = int((getattr(p, "pos_long_today", 0) if sell else getattr(p, "pos_short_today", 0)) or 0)
        his = int((getattr(p, "pos_long_his", 0) if sell else getattr(p, "pos_short_his", 0)) or 0)
        inflight_his = 0
        inflight_today = 0
        try:
            for o in (self.api.get_order() or {}).values():
                if str(getattr(o, "status", "")) == "ALIVE" \
                        and "%s.%s" % (getattr(o, "exchange_id", ""), getattr(o, "instrument_id", "")) == sym \
                        and str(getattr(o, "direction", "")).upper() == direction:
                    off = str(getattr(o, "offset", "")).upper()
                    left = int(getattr(o, "volume_left", 0) or 0)
                    if off == "CLOSETODAY":
                        inflight_today += left
                    elif off == "CLOSE":
                        inflight_his += left
        except Exception:
            pass
        if sym.startswith(("SHFE.", "INE.")):
            av_his = max(0, his - inflight_his)
            av_today = max(0, today - inflight_today)
            return {"his": av_his, "today": av_today, "total": av_his + av_today}
        total = max(0, today + his - inflight_his - inflight_today)
        return {"his": total, "today": 0, "total": total}

    def _close_avail(self, sym: str, direction: str) -> int:
        return self._close_buckets(sym, direction)["total"]

    def _pick_close_offset(self, sym: str, direction: str, want_vol: int) -> str:
        if not sym.startswith(("SHFE.", "INE.")):
            return "CLOSE"
        bk = self._close_buckets(sym, direction)
        if bk["today"] >= want_vol:
            return "CLOSETODAY"
        if bk["his"] >= want_vol:
            return "CLOSE"
        return "CLOSETODAY" if bk["today"] > 0 else "CLOSE"

    # ------------------------------------------------------------ 阶段1：挂单
    def place_ladders(self) -> None:
        now = time.time()
        if now - self._last_place_try < 2.0:
            return
        self._last_place_try = now
        all_done = True
        with self.lock:
            for sym, it in self.items.items():
                if not it["enabled"] or it["placed"]:
                    continue
                self._refresh_quote(it)
                pc = it["pre_close"]
                if pc is None:
                    it["msg"] = "等昨收盘价…"
                    all_done = False
                    continue
                ok = True
                placed_n = 0
                it_levels = max(1, int(it.get("levels", self.levels)))
                it_step = max(1, int(it.get("step", self.step_points)))
                for i in range(it_levels):
                    bp = self._clamp(it, pc + it["buy_off"] - i * it_step)
                    sp = self._clamp(it, pc + it["sell_off"] + i * it_step)
                    if self._insert(it, "BUY", "OPEN", it["lots"], bp, "entry", i) is None:
                        ok = False
                    else:
                        placed_n += 1
                    if self._insert(it, "SELL", "OPEN", it["lots"], sp, "entry", i) is None:
                        ok = False
                    else:
                        placed_n += 1
                if ok:
                    it["placed"] = True
                    it["placed_pc"] = pc
                    it["msg"] = (
                        "已挂：买 %.0f~%.0f / 卖 %.0f~%.0f（昨收 %.0f）"
                        % (
                            pc + it["buy_off"],
                            pc + it["buy_off"] - (it_levels - 1) * it_step,
                            pc + it["sell_off"],
                            pc + it["sell_off"] + (it_levels - 1) * it_step,
                            pc,
                        )
                    )
                    log("[铺单完成] %s %s" % (sym, it["msg"]))
                else:
                    it["tries"] = int(it.get("tries", 0)) + 1
                    if it["tries"] >= 3:
                        for oid in self._alive_entry_oids(sym):
                            self._cancel(oid)
                        it["placed"] = True
                        it["giveup"] = True
                        it["msg"] = "挂单被拒，已重试3次，今晚放弃该品种"
                        log("[铺单放弃] %s 重试3次仍被拒，撤掉已挂部分，今晚跳过" % sym)
                    else:
                        it["msg"] = "部分挂单被拒，2秒后重试（第%d/3次）" % it["tries"]
                        all_done = False
        if all_done and any(i["placed"] for i in self.items.values()):
            self.phase = "placed"
            self.last_msg = "梯子已挂，等开盘撤单"

    # ------------------------------------------------------------ 阶段2：开盘
    def on_open(self) -> None:
        self.open_ts = time.time()
        self.phase = "opened"
        log("=== 开盘：撤全部未成交开仓单，处理今晚成交 ===")
        with self.lock:
            for sym, it in self.items.items():
                if not it["placed"]:
                    continue
                for oid in self._alive_entry_oids(sym):
                    self._cancel(oid)
                it["opened"] = True
        self._process_fills()

    def _process_fills(self) -> None:
        with self.lock:
            for sym, it in self.items.items():
                if not it["opened"] or it["finished"]:
                    continue
                for oid in self._alive_entry_oids(sym):
                    self._cancel(oid)
                for ent in it["entries"]:
                    if ent["exit_placed"] or ent["filled"] <= 0:
                        continue
                    self._place_exits(it, ent)

    def _place_exits(self, it: Dict[str, Any], ent: Dict[str, Any]) -> None:
        """一笔成交拆三档平仓：+7/+10/+13（买单）或 -7/-10/-13（卖单）。"""
        sym = it["symbol"]
        close_dir = "SELL" if ent["dir"] == "BUY" else "BUY"
        sign = 1.0 if ent["dir"] == "BUY" else -1.0
        remain = int(ent["filled"])
        parts = list(self.split)
        placed_any = False
        for idx, off in enumerate(self.exits):
            if remain <= 0:
                break
            want = parts[idx] if idx < len(parts) else remain
            if idx == len(self.exits) - 1:
                want = remain
            vol = min(want, remain)
            if vol <= 0:
                continue
            avail = self._close_avail(sym, close_dir)
            if avail < vol:
                log("[跳过平仓] %s %s %s手：可平不足(%s)" % (sym, close_dir, vol, avail))
                break
            px = self._clamp(it, ent["price"] + sign * off)
            close_offset = self._pick_close_offset(sym, close_dir, vol)
            oid = self._insert(it, close_dir, close_offset, vol, px, "exit", idx)
            if oid is None:
                break
            self.orders[oid]["entry"] = ent
            ent.setdefault("exit_oids", []).append(oid)
            remain -= vol
            placed_any = True
        ent["exit_placed"] = True
        ent["exit_remain"] = remain
        if placed_any:
            log("[三档平仓] %s %s开@%s %s手 → %s 挂出，剩%s手待兜底"
                % (sym, ent["dir"], ent["price"], ent["filled"], close_dir, remain))

    # ------------------------------------------------------------ 阶段3：到点清仓
    def force_stop_loss(self) -> None:
        """开盘满 deadline_sec：撤剩余挂单，只把【今晚本策略开的量】全部清掉。"""
        log("=== 开盘满 %s 秒：撤剩余挂单，今晚自己的量全部清仓（不管赚亏）===" % int(self.deadline_sec))
        with self.lock:
            for sym, it in self.items.items():
                if not it["placed"]:
                    continue
                for oid, info in list(self.orders.items()):
                    if info["sym"] == sym and not getattr(info["order"], "is_dead", False):
                        self._cancel(oid)
                it["finished"] = True
                it["msg"] = "到点清仓中…"
        deadline = time.time() + 3.0
        while time.time() < deadline:
            try:
                self.api.wait_update(deadline=time.time() + 0.2)
            except Exception:
                time.sleep(0.2)
            self._scan_trades()
            if not any(not getattr(i["order"], "is_dead", False) for i in self.orders.values()):
                break
        with self.lock:
            for sym, it in self.items.items():
                if not it["placed"]:
                    continue
                self._market_flatten(it)
        t0 = time.time()
        while time.time() - t0 < 8.0:
            try:
                self.api.wait_update(deadline=time.time() + 0.2)
            except Exception:
                time.sleep(0.2)
            self._scan_trades()
            self._check_stop_orders()
            left = sum(e["filled"] - e["closed"] for it in self.items.values() for e in it["entries"])
            alive = any(not getattr(i["order"], "is_dead", False) for i in self.orders.values())
            if left <= 0 and not alive:
                break
        self._write_handover()
        self.phase = "done"
        left = sum(e["filled"] - e["closed"] for it in self.items.values() for e in it["entries"])
        if left > 0:
            self.last_msg = "本轮结束：盈亏 %.1f 点×手；⚠️ 仍有 %d 手未清，见交接文件" % (self.pnl_points, left)
        else:
            self.last_msg = "本轮结束：盈亏 %.1f 点×手，已清仓让位网格" % self.pnl_points
        log("=== 本轮结束：%s ===" % self.last_msg)

    def _write_handover(self) -> None:
        try:
            d = os.path.join(HERE, "state")
            os.makedirs(d, exist_ok=True)
            path = os.path.join(d, "wallet_handover_%s.json" % (self.round_date or time.strftime("%Y%m%d")))
            data: Dict[str, Any] = {
                "date": self.round_date,
                "written_at": time.strftime("%Y-%m-%d %H:%M:%S"),
                "pnl_points": round(self.pnl_points, 1),
                "symbols": {},
            }
            with self.lock:
                for sym, it in self.items.items():
                    if not it["entries"]:
                        continue
                    data["symbols"][sym] = [
                        {
                            "dir": e["dir"],
                            "level": e["level"],
                            "open_price": round(e["price"], 2),
                            "filled": e["filled"],
                            "closed": e["closed"],
                            "left": e["filled"] - e["closed"],
                        }
                        for e in it["entries"]
                    ]
            tmp = path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as fh:
                json.dump(data, fh, ensure_ascii=False, indent=1)
            os.replace(tmp, path)
            log("[交接] 已写 %s" % path)
        except Exception as exc:
            log("[交接] 写交接文件失败：%s" % exc)

    def _market_flatten(self, it: Dict[str, Any]) -> None:
        """清仓兜底：量 = 自己今晚成交 - 已平，账户持仓仅做上限保护。"""
        sym = it["symbol"]
        tonight_long = sum(e["filled"] - e["closed"] for e in it["entries"] if e["dir"] == "BUY")
        tonight_short = sum(e["filled"] - e["closed"] for e in it["entries"] if e["dir"] == "SELL")
        try:
            p = self.api.get_position(sym)
        except Exception as exc:
            log("[清仓] %s 读持仓失败：%s" % (sym, exc))
            return
        long_pos = int(getattr(p, "pos_long", 0) or 0)
        short_pos = int(getattr(p, "pos_short", 0) or 0)
        lv = min(tonight_long, long_pos)
        sv = min(tonight_short, short_pos)
        for direction, vol in (("SELL", lv), ("BUY", sv)):
            if vol <= 0:
                continue
            close_offset = self._pick_close_offset(sym, direction, vol)
            log("[清仓] %s %s %s手（市价，不管赚亏）" % (sym, direction, vol))
            try:
                o = self.api.insert_order(symbol=sym, direction=direction, offset=close_offset, volume=vol)
                if o is not None:
                    oid = str(getattr(o, "order_id", "") or id(o))
                    self.orders[oid] = {
                        "sym": sym,
                        "kind": "stop",
                        "level": -1,
                        "price": None,
                        "vol": vol,
                        "direction": direction,
                        "offset": close_offset,
                        "order": o,
                    }
            except Exception as exc:
                log("[清仓] %s 市价被拒（%s），改用停板价限价" % (sym, exc))
                self._limit_flatten(it, direction, vol)
        it["msg"] = "已发清仓：平多%s/平空%s" % (lv, sv)

    def _limit_flatten(self, it: Dict[str, Any], direction: str, vol: int) -> None:
        self._refresh_quote(it)
        px = it["lower"] if direction == "SELL" else it["upper"]
        if px is None:
            last = it.get("last") or it["pre_close"] or 0
            px = last * (0.9 if direction == "SELL" else 1.1)
        px = self._clamp(it, px)
        close_offset = self._pick_close_offset(it["symbol"], direction, vol)
        self._insert(it, direction, close_offset, vol, px, "stop")

    # ------------------------------------------------------------ 成交扫描
    def _scan_trades(self) -> None:
        try:
            trades = self.api.get_trade() or {}
        except Exception:
            return
        if not self._baseline_done:
            self._baseline_done = True
            for k, tr in trades.items():
                self._seen_trades.add(str(getattr(tr, "trade_id", "") or k))
            log("[基线] 忽略启动前已有 %d 笔成交" % len(self._seen_trades))
            return
        for k, tr in trades.items():
            tid = str(getattr(tr, "trade_id", "") or k)
            if tid in self._seen_trades:
                continue
            self._seen_trades.add(tid)
            oid = str(getattr(tr, "order_id", "") or "")
            info = self.orders.get(oid)
            if info is None:
                continue
            sym = info["sym"]
            it = self.items.get(sym)
            if it is None:
                continue
            vol = int(getattr(tr, "volume", 0) or 0)
            px = self._num(getattr(tr, "price", None)) or info["price"] or 0
            with self.lock:
                if info["kind"] == "entry":
                    ent = None
                    for e in it["entries"]:
                        if e["level"] == info["level"] and e["dir"] == info["direction"]:
                            ent = e
                            break
                    if ent is None:
                        ent = {
                            "level": info["level"],
                            "dir": info["direction"],
                            "price": px,
                            "filled": 0,
                            "closed": 0,
                            "close_amt": 0.0,
                            "exit_placed": False,
                            "exit_oids": [],
                            "exit_remain": 0,
                        }
                        it["entries"].append(ent)
                    tot = ent["filled"] + vol
                    ent["price"] = (ent["price"] * ent["filled"] + px * vol) / tot
                    ent["filled"] = tot
                    log("[开仓成交] %s %s %s手 @%s（档%s）" % (sym, info["direction"], vol, px, info["level"]))
                    if it["opened"] and not ent["exit_placed"]:
                        self._place_exits(it, ent)
                elif info["kind"] in ("exit", "stop"):
                    ent = info.get("entry")
                    close_dir = info["direction"]
                    if ent is None:
                        want = "BUY" if close_dir == "SELL" else "SELL"
                        for e in it["entries"]:
                            if e["dir"] == want and e["filled"] > e["closed"]:
                                ent = e
                                break
                    if ent is not None:
                        ent["closed"] += vol
                        ent["close_amt"] = ent.get("close_amt", 0.0) + px * vol
                        sign = 1.0 if ent["dir"] == "BUY" else -1.0
                        self.pnl_points += sign * (px - ent["price"]) * vol
                    log("[平仓成交] %s %s %s手 @%s（%s）累计 %.1f 点×手"
                        % (sym, close_dir, vol, px, info["kind"], self.pnl_points))

    def _check_stop_orders(self) -> None:
        with self.lock:
            for oid, info in list(self.orders.items()):
                if info["kind"] != "stop" or info["price"] is not None:
                    continue
                o = info["order"]
                if getattr(o, "is_dead", False) and int(getattr(o, "volume_left", 0) or 0) > 0:
                    it = self.items.get(info["sym"])
                    if it is None:
                        continue
                    left = int(getattr(o, "volume_left", 0) or 0)
                    info["price"] = -1
                    log("[止损] %s 市价单未成（%s），改停板价限价 %s手" % (info["sym"], getattr(o, "last_msg", ""), left))
                    self._limit_flatten(it, info["direction"], left)

    # ------------------------------------------------------------ 主循环步进
    def step(self, now_ts: Optional[float] = None) -> bool:
        """主循环每 ~0.2 秒调一次。返回 False 表示本轮收尾完成可退场。"""
        if os.path.exists(self.stop_file):
            if not self._stop_req:
                self._stop_req = True
                log("[停止] 检测到停止标记，撤单后退出")
                with self.lock:
                    for oid, info in list(self.orders.items()):
                        if not getattr(info["order"], "is_dead", False):
                            self._cancel(oid)
            if self.phase in ("opened", "done") and any(
                e["filled"] > e["closed"] for it in self.items.values() for e in it["entries"]
            ):
                self.force_stop_loss()
            alive = any(not getattr(i["order"], "is_dead", False) for i in self.orders.values())
            if not alive:
                return False
            return True

        self._scan_trades()
        sod = sec_of_day(now_ts)
        today = time.strftime("%Y%m%d", time.localtime(now_ts)) if now_ts is not None else time.strftime("%Y%m%d")

        if self.phase == "done" and sod < self.place_at - 3600 and self.round_date and self.round_date != today:
            self._reset_round()

        if self.phase == "idle":
            if self.place_at <= sod < self.open_at:
                cur_key = f"{today}_{self.session_mode}"
                if self.round_date != today or self.round_key != cur_key:
                    self.round_date = today
                    self.round_key = cur_key
                    self.pnl_points = 0.0
                self.place_ladders()
        elif self.phase == "placed":
            if sod >= self.open_at or sod < self.place_at - 3600:
                self.on_open()
            else:
                self.place_ladders()
        elif self.phase == "opened":
            self._process_fills()
            if self.open_ts and time.time() - self.open_ts >= self.deadline_sec:
                self.force_stop_loss()
        elif self.phase == "done":
            self._check_stop_orders()
            alive = any(not getattr(i["order"], "is_dead", False) for i in self.orders.values())
            if not alive:
                return False
        return True

    def _reset_round(self) -> None:
        with self.lock:
            for it in self.items.values():
                it["placed"] = False
                it["opened"] = False
                it["finished"] = False
                it["entries"] = []
                it["placed_pc"] = None
                it["tries"] = 0
                it.pop("giveup", None)
                it["msg"] = ""
            self.orders = {}
        self.phase = "idle"
        self.round_date = ""
        self.open_ts = None
        self.last_msg = "新的一天，等今晚挂单"
        log("[重置] 新一轮就绪")

    def cancel_all_working(self) -> None:
        with self.lock:
            for oid, info in list(self.orders.items()):
                if not getattr(info["order"], "is_dead", False):
                    self._cancel(oid)

    # ------------------------------------------------------------ 看板数据
    def snapshot(self) -> Dict[str, Any]:
        with self.lock:
            items = []
            for sym, it in self.items.items():
                self._refresh_quote(it)
                entries = [
                    {
                        "dir": e["dir"],
                        "level": e["level"],
                        "price": round(e["price"], 2),
                        "filled": e["filled"],
                        "closed": e["closed"],
                        "close_avg": round(e["close_amt"] / e["closed"], 2) if e["closed"] else None,
                        "pnl_pts": (
                            round(
                                (1.0 if e["dir"] == "BUY" else -1.0)
                                * (e["close_amt"] - e["price"] * e["closed"]),
                                1,
                            )
                            if e["closed"]
                            else 0.0
                        ),
                    }
                    for e in it["entries"]
                ]
                summ = {}
                for d in ("BUY", "SELL"):
                    es = [e for e in it["entries"] if e["dir"] == d]
                    f = sum(e["filled"] for e in es)
                    c = sum(e["closed"] for e in es)
                    ca = sum(e.get("close_amt", 0.0) for e in es)
                    summ[d] = {
                        "n": len(es),
                        "filled": f,
                        "closed": c,
                        "open_avg": round(sum(e["price"] * e["filled"] for e in es) / f, 2) if f else None,
                        "close_avg": round(ca / c, 2) if c else None,
                    }
                alive = sum(
                    1 for i in self.orders.values()
                    if i["sym"] == sym and not getattr(i["order"], "is_dead", False)
                )
                pc_show = it.get("placed_pc") or it["pre_close"]
                buy_start = sell_start = None
                if pc_show is not None:
                    buy_start = self._clamp(it, pc_show + it["buy_off"])
                    sell_start = self._clamp(it, pc_show + it["sell_off"])

                entry_ord_map: Dict[tuple[str, int], Dict[str, Any]] = {}
                exit_ladders: List[Dict[str, Any]] = []
                for oi in self.orders.values():
                    if oi["sym"] != sym:
                        continue
                    o = oi["order"]
                    is_dead = bool(getattr(o, "is_dead", False))
                    vol_orign = int(getattr(o, "volume_orign", oi.get("vol", 0)) or 0)
                    vol_left = int(getattr(o, "volume_left", 0) or 0)
                    filled_o = max(0, vol_orign - vol_left)
                    if oi.get("kind") == "entry":
                        entry_ord_map[(str(oi.get("direction", "")), int(oi.get("level", -1)))] = {
                            "alive": not is_dead,
                            "filled": filled_o,
                            "price": oi.get("price"),
                            "vol": vol_orign or it["lots"],
                        }
                    else:
                        exit_ladders.append({
                            "side": str(oi.get("direction", "")),
                            "kind": str(oi.get("kind", "exit")),
                            "level": int(oi.get("level", -1)) + 1,
                            "label": "止盈%d" % (int(oi.get("level", 0)) + 1) if oi.get("kind") == "exit" else "清仓",
                            "price": oi.get("price"),
                            "lots": vol_orign,
                            "filled": filled_o,
                            "status": ("已成 %d手" % filled_o) if filled_o > 0 else ("挂单中" if not is_dead else "已撤"),
                        })

                ent_map = {(e["dir"], int(e["level"])): e for e in it["entries"]}
                it_levels = max(1, int(it.get("levels", self.levels)))
                it_step = max(1, int(it.get("step", self.step_points)))
                ladders: List[Dict[str, Any]] = []
                for side, rng in (("SELL", range(it_levels - 1, -1, -1)), ("BUY", range(it_levels))):
                    for i in rng:
                        if pc_show is not None:
                            raw_px = pc_show + (it["sell_off"] + i * it_step if side == "SELL" else it["buy_off"] - i * it_step)
                            px = self._clamp(it, raw_px)
                        else:
                            px = None
                        om = entry_ord_map.get((side, i))
                        em = ent_map.get((side, i))
                        filled_cnt = em["filled"] if em else (om["filled"] if om else 0)
                        if it.get("giveup"):
                            st = "已放弃"
                        elif filled_cnt > 0:
                            st = "已成 %d手" % filled_cnt
                        elif om and om["alive"]:
                            st = "挂单中"
                        elif it["placed"]:
                            st = "已撤"
                        elif not it["enabled"]:
                            st = "停用"
                        else:
                            st = "待挂"
                        ladders.append({
                            "side": side,
                            "kind": "entry",
                            "level": i + 1,
                            "label": "%s%d" % ("卖" if side == "SELL" else "买", i + 1),
                            "price": px,
                            "lots": om["vol"] if om else it["lots"],
                            "filled": filled_cnt,
                            "status": st,
                        })
                ladders.extend(exit_ladders)

                items.append({
                    "symbol": sym,
                    "enabled": it["enabled"],
                    "buy_off": it["buy_off"],
                    "sell_off": it["sell_off"],
                    "lots": it["lots"],
                    "step": it_step,
                    "levels": it_levels,
                    "pre_close": it["pre_close"],
                    "manual_pre_close": it.get("manual_pre_close"),
                    "placed_pc": it.get("placed_pc"),
                    "buy_start": buy_start,
                    "sell_start": sell_start,
                    "last": it.get("last"),
                    "placed": it["placed"],
                    "opened": it["opened"],
                    "finished": it["finished"],
                    "alive_orders": alive,
                    "entries": entries,
                    "ladders": ladders,
                    "summary": summ,
                    "msg": it["msg"],
                })
            countdown = None
            if self.phase == "opened" and self.open_ts:
                countdown = max(0.0, self.deadline_sec - (time.time() - self.open_ts))
            return {
                "phase": self.phase,
                "session": self.session_mode,
                "msg": self.last_msg,
                "place_time": "%02d:%02d:%02d" % (self.place_at // 3600, self.place_at % 3600 // 60, self.place_at % 60),
                "open_time": "%02d:%02d:%02d" % (self.open_at // 3600, self.open_at % 3600 // 60, self.open_at % 60),
                "deadline_sec": self.deadline_sec,
                "countdown": countdown,
                "pnl_points": round(self.pnl_points, 1),
                "step": self.step_points,
                "levels": self.levels,
                "exits": list(self.exits),
                "split": list(self.split),
                "items": items,
                "now": time.strftime("%H:%M:%S"),
            }


class NightAuctionManager(object):
    """嵌入 TqGatewayCore 的竞价策略管理器：早盘(08:55) + 夜盘(20:55) 双独立引擎与验单。"""

    def __init__(self, cfg_path: Optional[str] = None, broker_label: str = "", mode: str = "live") -> None:
        self.cfg_path = cfg_path or os.path.join(HERE, "config.wallet.json")
        self.broker_label = broker_label
        self.mode = mode
        self.lock = threading.RLock()
        self.api: Any = None
        self.morning_eng: Optional[WalletEngine] = None
        self.night_eng: Optional[WalletEngine] = None
        self.eng: Optional[WalletEngine] = None
        self.morning_armed = False
        self.night_armed = False
        self.morning_ctrl_state = "stopped"
        self.night_ctrl_state = "stopped"
        self.err = ""
        self._done_at: Optional[float] = None

    @property
    def armed(self) -> bool:
        return self.morning_armed or self.night_armed

    @armed.setter
    def armed(self, v: bool) -> None:
        self.night_armed = bool(v)
        if not v:
            self.morning_armed = False

    @property
    def ctrl_state(self) -> str:
        if self.morning_armed or self.night_armed:
            return "running"
        if self.morning_ctrl_state == "done" or self.night_ctrl_state == "done":
            return "done"
        return self.night_ctrl_state

    @ctrl_state.setter
    def ctrl_state(self, v: str) -> None:
        self.night_ctrl_state = v

    @staticmethod
    def _default_session_for_now(now_ts: Optional[float] = None) -> str:
        return "morning" if sec_of_day(now_ts) < 9 * 3600 + 1800 else "night"

    def _resolve_session(self, session: Optional[str] = None) -> str:
        s = str(session or "").strip().lower()
        if s in ("morning", "night"):
            return s
        return "night"

    def bind_api(self, api: Any, broker_label: str = "", mode: str = "live") -> None:
        with self.lock:
            self.api = api
            if broker_label:
                self.broker_label = broker_label
            if mode:
                self.mode = mode
            cfg = load_cfg(self.cfg_path)
            if self.morning_eng is None:
                self.morning_eng = WalletEngine(api, cfg, self.cfg_path, cfg_key="wallet_morning", session_mode="morning")
                self.morning_eng._scan_trades()
            else:
                self.morning_eng.api = api
                self.morning_eng.reload_cfg()
            if self.night_eng is None:
                self.night_eng = WalletEngine(api, cfg, self.cfg_path, cfg_key="wallet", session_mode="night")
                self.night_eng._scan_trades()
            else:
                self.night_eng.api = api
                self.night_eng.reload_cfg()
            self.eng = self.night_eng

    def start(self, session: Optional[str] = None) -> tuple[bool, str]:
        with self.lock:
            if self.api is None:
                return False, "网关尚未连接天勤账户"
            sess = self._resolve_session(session)
            cfg = load_cfg(self.cfg_path)
            if sess == "morning":
                if self.morning_eng is None or self.morning_eng.phase == "done":
                    self.morning_eng = WalletEngine(self.api, cfg, self.cfg_path, cfg_key="wallet_morning", session_mode="morning")
                    self.morning_eng._scan_trades()
                else:
                    self.morning_eng.reload_cfg()
                self.morning_armed = True
                self.morning_ctrl_state = "running"
                eng = self.morning_eng
                label = "早盘竞价"
            else:
                if self.night_eng is None or self.night_eng.phase == "done":
                    self.night_eng = WalletEngine(self.api, cfg, self.cfg_path, cfg_key="wallet", session_mode="night")
                    self.night_eng._scan_trades()
                else:
                    self.night_eng.reload_cfg()
                self.night_armed = True
                self.night_ctrl_state = "running"
                eng = self.night_eng
                self.eng = eng
                label = "夜盘竞价"
            self.err = ""
            self._done_at = None
            log("=== [%s备战] 共享网关已启动（%d 品种，%02d:%02d:%02d 挂单，%s秒清仓）==="
                % (label, len(eng.items), eng.place_at // 3600, eng.place_at % 3600 // 60, eng.place_at % 60, int(eng.deadline_sec)))
            return True, f"{label}已备战"

    def _stop_one(self, eng: Optional[WalletEngine], label: str) -> None:
        if eng is None:
            return
        try:
            if eng.phase in ("opened", "done") and any(
                e["filled"] > e["closed"] for it in eng.items.values() for e in it["entries"]
            ):
                eng.force_stop_loss()
            eng.cancel_all_working()
            if eng.phase == "placed":
                eng._reset_round()
        except Exception as exc:
            log("[%s停止异常] %s" % (label, exc))

    def stop(self, session: Optional[str] = None) -> tuple[bool, str]:
        with self.lock:
            s = str(session or "").strip().lower()
            if s == "morning":
                self.morning_armed = False
                self.morning_ctrl_state = "stopping"
                self._stop_one(self.morning_eng, "早盘竞价")
                self.morning_ctrl_state = "stopped"
                log("=== [早盘竞价已停止] 撤单收尾完成 ===")
                return True, "早盘竞价已撤单停止"
            if s == "night":
                self.night_armed = False
                self.night_ctrl_state = "stopping"
                self._stop_one(self.night_eng, "夜盘竞价")
                self.night_ctrl_state = "stopped"
                log("=== [夜盘竞价已停止] 撤单收尾完成 ===")
                return True, "夜盘竞价已撤单停止"
            self.morning_armed = False
            self.night_armed = False
            self.morning_ctrl_state = "stopping"
            self.night_ctrl_state = "stopping"
            self._stop_one(self.morning_eng, "早盘竞价")
            self._stop_one(self.night_eng, "夜盘竞价")
            self.morning_ctrl_state = "stopped"
            self.night_ctrl_state = "stopped"
            log("=== [竞价策略已停止] 撤单收尾完成 ===")
            return True, "竞价策略已撤单停止"

    def save_config(self, payload: Dict[str, Any]) -> tuple[bool, str]:
        with self.lock:
            cfg = load_cfg(self.cfg_path)
            sess = str(payload.get("session") or "").strip().lower()
            is_morning = sess == "morning"
            cfg_key = "wallet_morning" if is_morning else "wallet"
            if is_morning and not isinstance(cfg.get("wallet_morning"), dict):
                base_w = json.loads(json.dumps(cfg.get("wallet") or {}))
                base_w["place_time"] = DEF_MORNING_PLACE
                base_w["open_time"] = DEF_MORNING_OPEN
                cfg["wallet_morning"] = base_w
            w = cfg.setdefault(cfg_key, {})
            if "place_time" in payload and payload["place_time"]:
                w["place_time"] = str(payload["place_time"]).strip()
            if "open_time" in payload and payload["open_time"]:
                w["open_time"] = str(payload["open_time"]).strip()
            if "deadline_sec" in payload:
                w["deadline_sec"] = max(5, int(payload["deadline_sec"]))
            if "step_points" in payload:
                w["step_points"] = max(1, int(payload["step_points"]))
            if "levels" in payload:
                w["levels"] = max(1, int(payload["levels"]))
            if "lots_per_level" in payload:
                w["lots_per_level"] = max(1, int(payload["lots_per_level"]))
            if isinstance(payload.get("exit_offsets"), list) and payload["exit_offsets"]:
                w["exit_offsets"] = [float(x) for x in payload["exit_offsets"]]
            if isinstance(payload.get("exit_split"), list) and payload["exit_split"]:
                w["exit_split"] = [max(1, int(x)) for x in payload["exit_split"]]
            if isinstance(payload.get("symbols"), list):
                clean = []
                for r in payload["symbols"]:
                    sym = str(r.get("symbol") or "").strip()
                    if not sym:
                        continue
                    item_cfg = {
                        "symbol": sym,
                        "buy_offset": float(r.get("buy_offset", -40)),
                        "sell_offset": float(r.get("sell_offset", 20)),
                        "lots": max(1, int(r.get("lots", w.get("lots_per_level", 5)))),
                        "enabled": bool(r.get("enabled", True)),
                    }
                    if r.get("step") is not None:
                        item_cfg["step"] = max(1, int(r["step"]))
                    if r.get("levels") is not None:
                        item_cfg["levels"] = max(1, int(r["levels"]))
                    clean.append(item_cfg)
                w["symbols"] = clean
            save_cfg(self.cfg_path, cfg)
            if is_morning and self.morning_eng is not None:
                self.morning_eng.reload_cfg()
            elif not is_morning and self.night_eng is not None:
                self.night_eng.reload_cfg()
            log("[%s设置] 已保存配置 (%d 品种)" % ("早盘竞价" if is_morning else "夜盘竞价", len(w.get("symbols") or [])))
            return True, "配置已保存"

    @staticmethod
    def _eng_blocking(armed: bool, eng: Optional[WalletEngine], sod: int) -> bool:
        if not armed or eng is None:
            return False
        if eng.phase in ("placed", "opened"):
            return True
        if eng.phase == "done":
            return False
        return eng.place_at - 5 <= sod <= eng.open_at + int(eng.deadline_sec) + 5

    def is_blocking_grids(self, now_ts: Optional[float] = None) -> bool:
        """竞价策略备战且处在早盘(08:55)/夜盘(20:55)挂单~清仓窗口时，网格让位，结束后自动恢复。"""
        with self.lock:
            sod = sec_of_day(now_ts)
            return (
                self._eng_blocking(self.morning_armed, self.morning_eng, sod)
                or self._eng_blocking(self.night_armed, self.night_eng, sod)
            )

    def step(self, now_ts: Optional[float] = None) -> None:
        with self.lock:
            if self.morning_armed and self.morning_eng is not None:
                if not self.morning_eng.step(now_ts=now_ts):
                    self.morning_armed = False
                    self.morning_ctrl_state = "done"
                    self._done_at = time.time()
                    log("=== [早盘竞价] 本轮清仓收尾完成，自动退出备战并让位网格 ===")
            if self.night_armed and self.night_eng is not None:
                if not self.night_eng.step(now_ts=now_ts):
                    self.night_armed = False
                    self.night_ctrl_state = "done"
                    self._done_at = time.time()
                    log("=== [夜盘竞价] 本轮清仓收尾完成，自动退出备战并让位网格 ===")

    def _build_offline_snap(self, cfg: Dict[str, Any], cfg_key: str, session_mode: str, armed: bool, ctrl_state: str) -> Dict[str, Any]:
        sec = cfg.get(cfg_key) if isinstance(cfg.get(cfg_key), dict) else dict(cfg.get("wallet") or {})
        def_p = DEF_MORNING_PLACE if session_mode == "morning" else DEF_PLACE
        def_o = DEF_MORNING_OPEN if session_mode == "morning" else DEF_OPEN
        items = []
        for r in (sec.get("symbols") or []):
            items.append({
                "symbol": norm_symbol(r.get("symbol")),
                "enabled": bool(r.get("enabled", True)),
                "buy_off": float(r.get("buy_offset", -40)),
                "sell_off": float(r.get("sell_offset", 20)),
                "lots": int(r.get("lots", 5)),
                "step": int(r.get("step", sec.get("step_points", DEF_STEP))),
                "levels": int(r.get("levels", sec.get("levels", DEF_LEVELS))),
                "pre_close": None,
                "placed_pc": None,
                "buy_start": None,
                "sell_start": None,
                "last": None,
                "placed": False,
                "opened": False,
                "finished": False,
                "alive_orders": 0,
                "entries": [],
                "summary": {
                    "BUY": {"n": 0, "filled": 0, "closed": 0, "open_avg": None, "close_avg": None},
                    "SELL": {"n": 0, "filled": 0, "closed": 0, "open_avg": None, "close_avg": None},
                },
                "msg": "",
            })
        return {
            "session": session_mode,
            "running": armed,
            "ctrl_state": ctrl_state,
            "err": self.err,
            "phase": "idle",
            "msg": "未启动 —— 点「启动竞价」备战（到点自动挂单、开盘撤单、60秒清仓让位网格）",
            "place_time": sec.get("place_time", def_p) if session_mode != "morning" or isinstance(cfg.get(cfg_key), dict) else def_p,
            "open_time": sec.get("open_time", def_o) if session_mode != "morning" or isinstance(cfg.get(cfg_key), dict) else def_o,
            "deadline_sec": sec.get("deadline_sec", DEF_DEADLINE_SEC),
            "countdown": None,
            "pnl_points": 0.0,
            "step": sec.get("step_points", DEF_STEP),
            "levels": sec.get("levels", DEF_LEVELS),
            "exits": list(sec.get("exit_offsets") or DEF_EXITS),
            "split": list(sec.get("exit_split") or DEF_SPLIT),
            "items": items,
            "account": self.broker_label or "TqGateway",
            "mode": self.mode,
            "now": time.strftime("%H:%M:%S"),
        }

    def snapshot(self) -> Dict[str, Any]:
        with self.lock:
            cfg = load_cfg(self.cfg_path)
            if self.morning_eng is not None:
                m_snap = self.morning_eng.snapshot()
                m_snap["running"] = self.morning_armed
                m_snap["ctrl_state"] = self.morning_ctrl_state
                m_snap["err"] = self.err
                m_snap["account"] = self.broker_label or "TqGateway"
                m_snap["mode"] = self.mode
            else:
                m_snap = self._build_offline_snap(cfg, "wallet_morning", "morning", self.morning_armed, self.morning_ctrl_state)

            if self.night_eng is not None:
                n_snap = self.night_eng.snapshot()
                n_snap["running"] = self.night_armed
                n_snap["ctrl_state"] = self.night_ctrl_state
                n_snap["err"] = self.err
                n_snap["account"] = self.broker_label or "TqGateway"
                n_snap["mode"] = self.mode
            else:
                n_snap = self._build_offline_snap(cfg, "wallet", "night", self.night_armed, self.night_ctrl_state)

            def_sess = self._default_session_for_now()
            top = dict(m_snap if (self.morning_armed and not self.night_armed) or def_sess == "morning" else n_snap)
            top["morning"] = m_snap
            top["night"] = n_snap
            top["default_expanded"] = def_sess
            return top


class WalletController(object):
    """独立启动模式的常驻看板控制器（兼容 `python night_auction.py --serve`）。"""

    def __init__(self, cfg_path: str) -> None:
        self.cfg_path = cfg_path
        self.lock = threading.RLock()
        self.eng: Optional[WalletEngine] = None
        self.api: Any = None
        self.state = "stopped"
        self.err = ""
        self._thread: Optional[threading.Thread] = None
        self._stop_req = False

    def status(self) -> Dict[str, Any]:
        with self.lock:
            eng = self.eng
        if eng is not None:
            snap = eng.snapshot()
            snap["running"] = True
            snap["ctrl_state"] = self.state
            snap["err"] = self.err
            return snap
        cfg = load_cfg(self.cfg_path)
        w = cfg.get("wallet") or {}
        items = []
        for r in (w.get("symbols") or []):
            items.append({
                "symbol": norm_symbol(r.get("symbol")),
                "enabled": bool(r.get("enabled", True)),
                "buy_off": float(r.get("buy_offset", -40)),
                "sell_off": float(r.get("sell_offset", 20)),
                "lots": int(r.get("lots", 5)),
                "pre_close": None, "placed_pc": None,
                "buy_start": None, "sell_start": None, "last": None,
                "placed": False, "opened": False, "finished": False, "alive_orders": 0,
                "entries": [],
                "summary": {
                    "BUY": {"n": 0, "filled": 0, "closed": 0, "open_avg": None, "close_avg": None},
                    "SELL": {"n": 0, "filled": 0, "closed": 0, "open_avg": None, "close_avg": None},
                },
                "msg": "",
            })
        acc = cfg.get("account") or {}
        return {
            "running": False,
            "ctrl_state": self.state,
            "err": self.err,
            "phase": "idle",
            "msg": {
                "stopped": "未启动 —— 点「启动」连账户待命",
                "starting": "正在连接账户…",
                "stopping": "正在撤单收尾…",
                "error": "启动失败：" + self.err,
            }.get(self.state, self.state),
            "place_time": w.get("place_time", DEF_PLACE),
            "open_time": w.get("open_time", DEF_OPEN),
            "deadline_sec": w.get("deadline_sec", DEF_DEADLINE_SEC),
            "countdown": None,
            "pnl_points": 0,
            "step": w.get("step_points", DEF_STEP),
            "levels": w.get("levels", DEF_LEVELS),
            "exits": w.get("exit_offsets", DEF_EXITS),
            "split": w.get("exit_split", DEF_SPLIT),
            "items": items,
            "account": "%s / %s" % (acc.get("broker", "?"), acc.get("user", "?")),
            "mode": acc.get("mode", "?"),
            "now": time.strftime("%H:%M:%S"),
        }

    def start(self) -> tuple[bool, str]:
        with self.lock:
            if self.state in ("starting", "running", "stopping"):
                return False, "已经在跑（%s）" % self.state
            self.state = "starting"
            self.err = ""
            self._stop_req = False
        t = threading.Thread(target=self._run, daemon=True)
        self._thread = t
        t.start()
        return True, "启动中…"

    def _run(self) -> None:
        api = None
        eng = None
        try:
            try:
                os.remove(os.path.join(HERE, "logs", "stop_wallet"))
            except OSError:
                pass
            cfg = load_cfg(self.cfg_path)
            log("=== [按钮启动] 连接账户… ===")
            api = make_api(cfg)
            eng = WalletEngine(api, cfg, self.cfg_path)
            with self.lock:
                self.api = api
                self.eng = eng
                self.state = "running"
            while True:
                try:
                    api.wait_update(deadline=time.time() + 0.2)
                except Exception as exc:
                    log("[wait_update] %s" % exc)
                    time.sleep(0.2)
                if self._stop_req or not eng.step():
                    break
        except Exception as exc:
            log("[启动失败] %s" % exc)
            with self.lock:
                self.err = str(exc)
                self.state = "error"
        finally:
            if eng is not None:
                try:
                    eng.cancel_all_working()
                    t0 = time.time()
                    while time.time() - t0 < 3 and api is not None:
                        try:
                            api.wait_update(deadline=time.time() + 0.2)
                        except Exception:
                            break
                        if not any(not getattr(i["order"], "is_dead", False) for i in eng.orders.values()):
                            break
                except Exception as exc:
                    log("[收尾异常] %s" % exc)
            if api is not None:
                try:
                    api.close()
                except Exception:
                    pass
            with self.lock:
                self.eng = None
                self.api = None
                if self.state != "error":
                    self.state = "stopped"
            log("=== [引擎已停止] 看板仍在线，可再次点启动 ===")

    def stop(self) -> tuple[bool, str]:
        with self.lock:
            if self.state not in ("running", "starting"):
                return False, "当前没在跑（%s）" % self.state
            self.state = "stopping"
            self._stop_req = True
            eng = self.eng
        if eng is not None:
            try:
                if eng.phase in ("opened", "done") and any(
                    e["filled"] > e["closed"] for it in eng.items.values() for e in it["entries"]
                ):
                    eng.force_stop_loss()
                eng.cancel_all_working()
            except Exception as exc:
                log("[停止] 收尾异常：%s" % exc)
        return True, "停止中：撤单收尾后回到待命"

    def save_symbols(self, clean: List[Dict[str, Any]]) -> None:
        with self.lock:
            eng = self.eng
            if eng is not None:
                with eng.lock:
                    eng.cfg.setdefault("wallet", {})["symbols"] = clean
                    save_cfg(eng.cfg_path, eng.cfg)
                eng.reload_cfg()
            else:
                cfg = load_cfg(self.cfg_path)
                cfg.setdefault("wallet", {})["symbols"] = clean
                save_cfg(self.cfg_path, cfg)
        log("[设置] 看板保存 %d 个品种：%s" % (len(clean), ", ".join(r["symbol"] for r in clean)))


WALLET_DASH_HTML = u"""<!DOCTYPE html>
<html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1,maximum-scale=1,user-scalable=no,viewport-fit=cover">
<meta name="apple-mobile-web-app-capable" content="yes">
<meta name="apple-mobile-web-app-status-bar-style" content="black-translucent">
<meta name="theme-color" content="#090d14">
<title>竞价策略 · 早盘/夜盘</title>
<style>
:root{--bg:#090d14;--card:#111824;--card2:#0e1420;--line:#223047;--txt:#f0f6fc;--mut:#8b949e;--acc:#3b82f6;--warn:#f59e0b;--up:#ef5350;--dn:#26a69a}
*{box-sizing:border-box;-webkit-tap-highlight-color:transparent}
body{font-family:-apple-system,BlinkMacSystemFont,"SF Pro Text",sans-serif;background:var(--bg);color:var(--txt);margin:0;padding:calc(12px + env(safe-area-inset-top)) 12px 24px;font-variant-numeric:tabular-nums}
.swbar{display:flex;gap:8px;margin-bottom:12px;background:var(--card);border:1px solid var(--line);border-radius:12px;padding:4px}
.swbar a{flex:1;text-align:center;text-decoration:none;color:var(--mut);padding:9px 8px;border-radius:9px;font-size:13px;font-weight:600}
.swbar a.active{background:var(--acc);color:#fff}
.card{background:var(--card);border:1px solid var(--line);border-radius:12px;padding:12px;margin-bottom:10px}
.row{display:flex;gap:8px;align-items:center;flex-wrap:wrap;margin-bottom:8px}
.btn{border:none;border-radius:10px;padding:9px 14px;font-size:13px;font-weight:600;cursor:pointer;color:#fff;background:var(--acc)}
.btn-warn{background:linear-gradient(180deg,#f59e0b,#d97706);color:#111}
.btn-sell{background:linear-gradient(180deg,#ef4444,#dc2626)}
.btn-pri{background:var(--acc)}
.btn:disabled{opacity:.45}
.icon-btn{background:#1a2434;color:var(--txt);border:1px solid var(--line);border-radius:8px;padding:5px 10px;font-size:12px;cursor:pointer}
.tag{display:inline-block;padding:3px 8px;border-radius:8px;font-size:11px;font-weight:600}
.tag-basic{background:#1f6feb26;color:#60a5fa;border:1px solid #3b82f644}
.tag-run{background:#10b98126;color:#34d399;border:1px solid #10b98144}
.tag-stop{background:#1e293b;color:var(--mut)}
.tag-long{background:#f59e0b26;color:#fbbf24}
.small{font-size:12px;color:var(--mut)}
.up{color:var(--up)}.dn{color:var(--dn)}
input{background:#1a2434;color:#fff;border:1px solid var(--line);border-radius:8px;padding:6px 8px;font-size:12px}
.na-wheel-box{background:#131b29;border:1px solid #1e2b3e;border-radius:8px}
.na-wheel-wrap{position:relative;height:110px;overflow:hidden}
.na-wheel-band{position:absolute;left:0;right:0;top:44px;height:22px;border-radius:4px;pointer-events:none;background:rgba(59,130,246,0.2);border:1px solid rgba(59,130,246,0.5)}
.na-wheel{height:110px;padding:44px 0;overflow-y:auto;scroll-snap-type:y mandatory;scrollbar-width:none;-ms-overflow-style:none}
.na-wheel::-webkit-scrollbar{display:none}
.na-wheel-item{height:22px;line-height:22px;text-align:center;font-size:12px;color:var(--mut);scroll-snap-align:center;cursor:pointer;user-select:none}
.na-wheel-item.active{font-size:14px;font-weight:800;color:#93c5fd}
.modal-bg{position:fixed;inset:0;background:rgba(0,0,0,.72);display:none;align-items:center;justify-content:center;padding:16px;z-index:99}
.modal-bg.open{display:flex}
.modal{background:var(--card);border:1px solid var(--line);border-radius:12px;padding:12px;width:100%;max-width:340px}
</style></head><body>
<div class="swbar">
  <a href="/">早盘缺口 (09:00)</a>
  <a href="/wallet" class="active">竞价策略 (早/夜)</a>
</div>
<div id="naRoot">加载中...</div>
<div class="modal-bg" id="naWheelModal">
  <div class="modal">
    <div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:10px">
      <b id="naWheelTitle" style="font-size:14px">设置竞价参数</b>
      <button class="icon-btn" onclick="closeNaWheelModal()">✕</button>
    </div>
    <div style="display:grid;grid-template-columns:repeat(3,1fr);gap:8px;margin-bottom:12px">
      <div><div class="small" style="text-align:center;margin-bottom:4px;font-weight:700">步长(点)</div><div class="na-wheel-box"><div class="na-wheel-wrap"><div class="na-wheel-band"></div><div class="na-wheel" id="naM_step" onscroll="onNaModalWheel('step',this)"></div></div></div></div>
      <div><div class="small" style="text-align:center;margin-bottom:4px;font-weight:700">档数</div><div class="na-wheel-box"><div class="na-wheel-wrap"><div class="na-wheel-band"></div><div class="na-wheel" id="naM_lv" onscroll="onNaModalWheel('lv',this)"></div></div></div></div>
      <div><div class="small" style="text-align:center;margin-bottom:4px;font-weight:700">每档手数</div><div class="na-wheel-box"><div class="na-wheel-wrap"><div class="na-wheel-band"></div><div class="na-wheel" id="naM_lots" onscroll="onNaModalWheel('lots',this)"></div></div></div></div>
    </div>
    <div class="row" style="margin-bottom:0">
      <button class="btn" style="flex:1;background:#37474f" onclick="closeNaWheelModal()">取消</button>
      <button class="btn btn-pri" style="flex:1" onclick="confirmNaWheelModal()">确定</button>
    </div>
  </div>
</div>
<script>
const urlTok = new URLSearchParams(location.search).get('token');
if(urlTok){ localStorage.setItem('pg_tok', urlTok); try{ history.replaceState({}, '', location.pathname); }catch(e){} }
const tok = urlTok || localStorage.getItem('pg_tok') || '';
const hdrs = tok ? {'Authorization': 'Bearer ' + tok} : {};

const st = {
  naSession: (new Date().getHours() < 9 ? 'morning' : 'night'),
  naCfgExpanded: false,
  expandedAuctionSym: null,
  editing: false,
  data: null,
  simOverride: null,
};

function getModel(sess){
  if(st.simOverride && sess === st.naSession) return st.simOverride;
  const d = st.data || {};
  if(sess === 'morning' && d.morning) return d.morning;
  if(sess === 'night' && d.night) return d.night;
  return d;
}

function selectNaSession(sess){ st.naSession = sess; st.naCfgExpanded = false; st.simOverride = null; render(); }
function toggleNaCfgExpand(){ st.naCfgExpanded = !st.naCfgExpanded; render(); }
function toggleNaLadder(sym){ st.expandedAuctionSym = (st.expandedAuctionSym === sym ? null : sym); render(); }

async function postCmd(path, payload){
  const r = await fetch(path, {method:'POST', credentials:'same-origin', headers:{...hdrs,'Content-Type':'application/json'}, body: JSON.stringify(payload||{})});
  const j = await r.json();
  if(!j.ok && j.error) alert(j.error);
  st.simOverride = null;
  await refresh();
}

function startNightAuction(){
  const sess = st.naSession || 'night';
  const na = getModel(sess);
  const label = sess === 'morning' ? '早盘竞价 (08:55)' : '夜盘竞价 (20:55)';
  const syms = (na.items||[]).filter(x=>x.enabled).map(x=>`${x.symbol}(${x.lots}手)`).join('、');
  if(!confirm(`确认在首创账户启动「${label}·开盘捡钱包」？\n挂单: ${na.place_time} / 清仓: ${na.open_time}+${na.deadline_sec}s\n品种: ${syms}`)) return;
  postCmd('/api/auction/start', {session: sess});
}
function stopNightAuction(){
  const sess = st.naSession || 'night';
  if(!confirm('停止：撤掉本策略挂单；若正在处理会先平干净再停。确认？')) return;
  postCmd('/api/auction/stop', {session: sess});
}

function simNightAuction(){
  const sess = st.naSession || 'night';
  const na = JSON.parse(JSON.stringify(getModel(sess)));
  if(na.running) return;
  let total = 0;
  (na.items||[]).forEach((it, idx)=>{
    if(!it.enabled) return;
    const pc = it.pre_close || (it.symbol.startsWith('y') ? 8350 : 8950);
    it.pre_close = pc; it.placed_pc = pc;
    it.buy_start = pc + it.buy_off; it.sell_start = pc + it.sell_off;
    it.placed = true; it.opened = true; it.finished = true; it.alive_orders = 0;
    if(idx % 2 === 0){
      const tpVol = Math.min(it.lots, (na.split||[2])[0] || 2);
      const stopVol = it.lots - tpVol;
      const p1 = it.buy_start + ((na.exits||[7])[0] || 7);
      const stopPx = it.buy_start - 4;
      const avgC = (p1*tpVol + stopPx*stopVol) / Math.max(1, it.lots);
      total += (avgC - it.buy_start) * it.lots;
      it.last = stopPx;
      it.summary = {BUY:{n:1,filled:it.lots,closed:it.lots},SELL:{n:0,filled:0,closed:0}};
      it.msg = `模拟演练：开盘买成${it.lots}手，+7平${tpVol}手+60s清${stopVol}手`;
    } else {
      const p1 = it.sell_start - ((na.exits||[7])[0] || 7);
      total += (it.sell_start - p1) * it.lots;
      it.last = p1;
      it.summary = {BUY:{n:0,filled:0,closed:0},SELL:{n:1,filled:it.lots,closed:it.lots}};
      it.msg = '模拟演练：卖梯首档成交并全部止盈';
    }
  });
  na.phase = 'done'; na.ctrl_state = 'done'; na.pnl_points = +total.toFixed(1);
  na.msg = `模拟演练结束：净盈亏 ${total>=0?'+':''}${total.toFixed(1)} 点×手`;
  st.simOverride = na;
  render();
}

function stepNaOffset(idx, side, delta){
  st.editing = true;
  const na = getModel(st.naSession);
  const it = (na.items||[])[idx];
  if(!it) return;
  const cur = side === 'buy' ? Number(it.buy_off||0) : Number(it.sell_off||0);
  const val = Math.max(-100, Math.min(100, cur + delta));
  if(side === 'buy') it.buy_off = val; else it.sell_off = val;
  const hidden = document.getElementById(side==='buy' ? `naB_${idx}` : `naS_${idx}`);
  if(hidden) hidden.value = String(val);
  const pc = it.placed_pc ?? it.pre_close;
  const lbl = document.getElementById(`na_${side}_lbl_${idx}`);
  if(lbl){
    const sign = val >= 0 ? '+' : '';
    const px = pc != null ? ` @ ${Math.round(pc + val)}` : '';
    lbl.textContent = `${sign}${val}${px}`;
  }
}

let _naModalState = { idx: -1, step: 1, lv: 5, lots: 5 };
function _fillModalWheel(id, maxVal, curVal){
  const el = document.getElementById(id);
  if(!el) return;
  let html = '';
  for(let v=1; v<=maxVal; v++){
    html += `<div class="na-wheel-item ${v===curVal?'active':''}" onclick="this.parentElement.scrollTop=${(v-1)*22}">${v}</div>`;
  }
  el.innerHTML = html;
  el.scrollTop = (Math.max(1, curVal) - 1) * 22;
}
function openNaWheelModal(idx){
  const na = getModel(st.naSession);
  const it = (na.items||[])[idx];
  if(!it) return;
  const s = Math.max(1, Math.min(50, Number(it.step ?? na.step ?? 1)));
  const l = Math.max(1, Math.min(20, Number(it.levels ?? na.levels ?? 5)));
  const lo = Math.max(1, Math.min(100, Number(it.lots ?? 5)));
  _naModalState = { idx, step: s, lv: l, lots: lo };
  const shortSym = String(it.symbol||'').includes('.') ? String(it.symbol).split('.').pop() : it.symbol;
  document.getElementById('naWheelTitle').textContent = `设置 ${shortSym} 竞价参数`;
  _fillModalWheel('naM_step', 50, s);
  _fillModalWheel('naM_lv', 20, l);
  _fillModalWheel('naM_lots', 100, lo);
  document.getElementById('naWheelModal').classList.add('open');
}
function onNaModalWheel(kind, el){
  const v = Math.max(1, Math.round(el.scrollTop / 22) + 1);
  _naModalState[kind] = v;
  el.querySelectorAll('.na-wheel-item').forEach((n, i) => n.classList.toggle('active', (i+1) === v));
}
function closeNaWheelModal(){ document.getElementById('naWheelModal').classList.remove('open'); }
function confirmNaWheelModal(){
  const na = getModel(st.naSession);
  const it = (na.items||[])[_naModalState.idx];
  if(it){
    it.step = _naModalState.step;
    it.levels = _naModalState.lv;
    it.lots = _naModalState.lots;
    st.editing = true;
  }
  closeNaWheelModal();
  render();
}

function addNightAuctionSym(){
  const v = (document.getElementById('naNewSym')?.value || '').trim();
  if(!v) return;
  const sym = v.includes('.') ? v.split('.').pop() : v;
  const na = getModel(st.naSession);
  (na.items = na.items || []).push({symbol:sym,enabled:true,buy_off:-40,sell_off:20,lots:5,step:1,levels:5,pre_close:null,alive_orders:0,summary:{BUY:{filled:0,closed:0},SELL:{filled:0,closed:0}},msg:'新增待命'});
  st.editing = true;
  render();
}

function saveNightAuctionCfg(){
  const sess = st.naSession || 'night';
  const na = getModel(sess);
  const pt = document.getElementById('naPlace')?.value.trim();
  const ot = document.getElementById('naOpen')?.value.trim();
  const dl = parseInt(document.getElementById('naDead')?.value || na.deadline_sec, 10);
  const ex = (document.getElementById('naExits')?.value || '').split(',').map(x=>parseFloat(x.trim())).filter(v=>Number.isFinite(v)&&v>0);
  const sp = (document.getElementById('naSplit')?.value || '').split(',').map(x=>parseInt(x.trim(),10)).filter(v=>Number.isFinite(v)&&v>0);
  if(ex.length && ex.length === sp.length){ na.exits = ex; na.split = sp; }
  if(pt) na.place_time = pt;
  if(ot) na.open_time = ot;
  if(Number.isFinite(dl) && dl >= 5) na.deadline_sec = dl;
  (na.items||[]).forEach((it, idx)=>{
    const bo = parseFloat(document.getElementById(`naB_${idx}`)?.value);
    const so = parseFloat(document.getElementById(`naS_${idx}`)?.value);
    const stepv = parseInt(document.getElementById(`naStep_${idx}`)?.value, 10);
    const lv = parseInt(document.getElementById(`naLv_${idx}`)?.value, 10);
    const lo = parseInt(document.getElementById(`naL_${idx}`)?.value, 10);
    const en = document.getElementById(`naE_${idx}`)?.checked;
    if(Number.isFinite(bo)) it.buy_off = bo;
    if(Number.isFinite(so)) it.sell_off = so;
    if(Number.isFinite(stepv) && stepv >= 1) it.step = stepv;
    if(Number.isFinite(lv) && lv >= 1) it.levels = lv;
    if(Number.isFinite(lo) && lo >= 1) it.lots = lo;
    if(en !== undefined) it.enabled = en;
  });
  st.naCfgExpanded = false;
  st.editing = false;
  postCmd('/api/auction/config', {
    session: sess,
    place_time: na.place_time, open_time: na.open_time, deadline_sec: na.deadline_sec,
    step_points: na.items[0]?.step || na.step || 1, levels: na.items[0]?.levels || na.levels || 5, lots_per_level: na.items[0]?.lots || 5,
    exit_offsets: na.exits, exit_split: na.split,
    symbols: (na.items||[]).map(it=>({symbol:it.symbol,buy_offset:it.buy_off,sell_offset:it.sell_off,step:it.step??na.step??1,levels:it.levels??na.levels??5,lots:it.lots,enabled:it.enabled})),
  });
}

function buildEffectiveLadders(it, na){
  if(Array.isArray(it.ladders) && it.ladders.length) return it.ladders;
  const pc = it.placed_pc ?? it.pre_close;
  const lv = it.levels || na.levels || 5, step = it.step || na.step || 1;
  const out = [];
  for(let i = lv - 1; i >= 0; i--) out.push({side:'SELL',label:`卖${i+1}`,price:pc!=null?pc+it.sell_off+i*step:null,lots:it.lots,status:it.enabled?(it.placed?'已挂':'待挂'):'停用'});
  for(let i = 0; i < lv; i++) out.push({side:'BUY',label:`买${i+1}`,price:pc!=null?pc+it.buy_off-i*step:null,lots:it.lots,status:it.enabled?(it.placed?'已挂':'待挂'):'停用'});
  return out;
}

function render(){
  const box = document.getElementById('naRoot');
  if(!st.data && !st.simOverride){ return; }
  const sess = st.naSession || 'night';
  const mNa = getModel('morning');
  const nNa = getModel('night');
  const na = sess === 'morning' ? mNa : nNa;
  const phases = [['idle','待命'],['placed','已挂单'],['opened','开盘'],['done','60s已结']];
  const activeTag = sess === 'morning' ? '早盘 08:55 · 基准昨晚夜盘收盘价' : '夜盘 20:55 · 基准15:00日盘收盘价';
  box.innerHTML = `
    <div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:8px">
      <b style="font-size:14px">💰 竞价策略 · ${activeTag}</b>
      <span class="tag tag-basic">${(na.mode||'live').toUpperCase()} · ${na.account||'B北京首创'}</span>
    </div>
    <div style="display:grid;grid-template-columns:1fr 1fr;gap:8px;margin-bottom:8px">
      <button class="btn" style="text-align:left;padding:9px 10px;border:1px solid ${sess==='morning'?'#38bdf8':'var(--line)'};background:${sess==='morning'?'#1e3a5f':'var(--card)'};color:${sess==='morning'?'#7dd3fc':'var(--mut)'}" onclick="selectNaSession('morning')">
        🌅 早盘 08:55 (${mNa.running?'运行中':'待命'}) ${sess==='morning'?'▲':'▼'}
      </button>
      <button class="btn" style="text-align:left;padding:9px 10px;border:1px solid ${sess==='night'?'#f59e0b':'var(--line)'};background:${sess==='night'?'#3b2a14':'var(--card)'};color:${sess==='night'?'#fcd34d':'var(--mut)'}" onclick="selectNaSession('night')">
        🌙 夜盘 20:55 (${nNa.running?'运行中':'待命'}) ${sess==='night'?'▲':'▼'}
      </button>
    </div>
    <div class="row">
      <button class="btn ${na.running?'btn-sell':'btn-warn'}" onclick="${na.running?'stopNightAuction()':'startNightAuction()'}">${na.running?'■ 停止竞价':'▶ 启动竞价'}</button>
      <button class="btn btn-pri" ${na.running?'disabled':''} onclick="simNightAuction()">⚡ 模拟演练</button>
    </div>
    <div class="card">
      <div style="display:flex;gap:4px;flex-wrap:wrap;margin-bottom:6px">
        ${phases.map(([k,lbl])=>`<span class="tag ${na.phase===k?'tag-run':'tag-stop'}">${lbl}</span>`).join('')}
        ${na.countdown!=null?`<span class="tag tag-long">清仓倒计时 ${Number(na.countdown).toFixed(1)}s</span>`:''}
      </div>
      <div class="small" style="color:var(--txt)">${na.msg||'待命'} ｜ 净盈亏 <b class="${na.pnl_points>=0?'up':'dn'}">${na.pnl_points>=0?'+':''}${Number(na.pnl_points||0).toFixed(1)}</b> 点×手</div>
      ${na.err?`<div class="small" style="color:#f87171;margin-top:4px">⚠ ${na.err}</div>`:''}
    </div>
    <div class="card" style="overflow-x:auto">
      <b style="font-size:12px">实盘验单表（单击合约展开上下挂单）</b>
      <table style="width:100%;border-collapse:collapse;font-size:11px;margin-top:6px;white-space:nowrap">
        <tr style="color:var(--mut);border-bottom:1px solid var(--line)">
          <th align="left">合约</th><th align="right">${sess==='morning'?'昨夜收🔒':'昨收🔒'}</th><th align="right">买起挂</th><th align="right">卖起挂</th><th align="right">最新</th><th align="right">在场</th><th align="right">成交/平</th>
        </tr>
        ${(na.items||[]).map(it=>{
          const b=(it.summary&&it.summary.BUY)||{filled:0,closed:0};
          const se=(it.summary&&it.summary.SELL)||{filled:0,closed:0};
          const isExp=st.expandedAuctionSym===it.symbol;
          return `<tr style="border-bottom:1px solid #1c2230;cursor:pointer;${isExp?'background:#162033;':''}" onclick="toggleNaLadder('${it.symbol}')">
            <td><b style="color:${isExp?'var(--acc)':'inherit'}">${isExp?'▾ ':'▸ '}${it.symbol}</b></td>
            <td align="right">${it.placed_pc??it.pre_close??'-'}</td>
            <td align="right" class="up">${it.buy_start??'-'}</td>
            <td align="right" class="dn">${it.sell_start??'-'}</td>
            <td align="right">${it.last??'-'}</td>
            <td align="right">${it.alive_orders||0}</td>
            <td align="right">多${b.filled||0}/${b.closed||0} 空${se.filled||0}/${se.closed||0}</td>
          </tr>`;
        }).join('')}
      </table>
      ${(()=>{
        const exp=(na.items||[]).find(x=>x.symbol===st.expandedAuctionSym);
        if(!exp)return '';
        const ladders=buildEffectiveLadders(exp, na);
        return `<div style="margin-top:8px;padding:8px;background:#0e1420;border:1px solid #264170;border-radius:8px;font-size:11px">
          <div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:5px">
            <b style="color:var(--acc)">${exp.symbol} 上下挂单梯子（${exp.placed_pc??exp.pre_close??'-'} · ${exp.levels||na.levels||5}档×${exp.lots}手）</b>
            <button class="icon-btn" onclick="toggleNaLadder('${exp.symbol}')">✕</button>
          </div>
          ${ladders.map(l=>`<div style="display:flex;justify-content:space-between;padding:2px 0;border-bottom:1px dashed #1c2436">
            <b style="width:48px" class="${l.side==='SELL'?'dn':'up'}">${l.label}</b>
            <span style="width:68px"><b>${l.price??'-'}</b></span>
            <span style="width:42px;color:var(--mut)">${l.lots}手</span>
            <span style="flex:1;text-align:right;color:var(--mut)">${l.status}</span>
          </div>`).join('')}
        </div>`;
      })()}
    </div>
    <div class="card">
      <div style="display:flex;justify-content:space-between;align-items:center;cursor:pointer;margin-bottom:${st.naCfgExpanded?'8px':'6px'}" onclick="toggleNaCfgExpand()">
        <div>
          <b style="font-size:12px">时间与止盈配置（点击${st.naCfgExpanded?'收起':'展开修改'}）</b>
          <div class="small">挂单 ${na.place_time} · 开盘 ${na.open_time} · ${na.deadline_sec}s清仓 · 止盈+${(na.exits||[]).join(',')} (拆${(na.split||[]).join(',')})</div>
        </div>
        <span class="small" style="color:var(--acc)">${st.naCfgExpanded?'▲ 收起':'▼ 展开'}</span>
      </div>
      ${st.naCfgExpanded?`
      <div class="row">
        <input type="text" id="naPlace" value="${na.place_time}" style="flex:1" placeholder="挂单">
        <input type="text" id="naOpen" value="${na.open_time}" style="flex:1" placeholder="开盘">
        <input type="number" id="naDead" value="${na.deadline_sec}" style="width:70px" placeholder="清仓秒">
      </div>
      <div class="row">
        <input type="text" id="naExits" value="${(na.exits||[]).join(',')}" style="flex:1" placeholder="止盈点差 7,10,13">
        <input type="text" id="naSplit" value="${(na.split||[]).join(',')}" style="flex:1" placeholder="三批拆分 2,2,1">
      </div>`:''}
      <div class="small" style="font-weight:bold;color:var(--txt);margin:6px 0">品种清单（红=买起挂 / 绿=卖起挂，正负可调）</div>
      ${(na.items||[]).map((it, idx)=>{
        const pc=it.placed_pc??it.pre_close;
        const itStep=it.step??na.step??1, itLevels=it.levels??na.levels??5;
        const bOff=Number(it.buy_off||0), sOff=Number(it.sell_off||0);
        const bPx=pc!=null?` @ ${Math.round(pc+bOff)}`:'';
        const sPx=pc!=null?` @ ${Math.round(pc+sOff)}`:'';
        return `<div style="background:#0e1420;border:1px solid #243047;border-radius:10px;padding:8px;margin-bottom:8px;font-size:11px">
          <div style="display:flex;align-items:center;gap:6px;margin-bottom:6px">
            <input type="checkbox" id="naE_${idx}" ${it.enabled?'checked':''} style="width:15px;flex-shrink:0">
            <b style="font-size:12.5px;white-space:nowrap">${String(it.symbol||'').includes('.')?String(it.symbol).split('.').pop():it.symbol}</b>
            <div style="display:flex;flex-direction:column;align-items:center;background:#1e293b;border-radius:5px;padding:2px 6px;line-height:1.1">
              <span style="font-size:9.5px;color:#fbbf24;font-weight:600">${sess==='morning'?'昨夜收':'昨收'}</span>
              <b style="font-size:13.5px;color:#fbbf24">${pc??'-'}</b>
            </div>
            <input type="hidden" id="naStep_${idx}" value="${itStep}">
            <input type="hidden" id="naLv_${idx}" value="${itLevels}">
            <input type="hidden" id="naL_${idx}" value="${it.lots}">
            <button class="icon-btn" onclick="openNaWheelModal(${idx})" style="margin-left:auto;background:#1f2b44;border-color:rgba(59,130,246,0.45);color:#93c5fd;font-weight:700;padding:4px 8px;font-size:11px;white-space:nowrap">步${itStep} 档${itLevels} 手${it.lots}</button>
          </div>
          <div style="display:grid;grid-template-columns:1fr 1fr;gap:8px">
            <div class="na-wheel-box" style="padding:6px">
              <div style="display:flex;justify-content:space-between;margin-bottom:5px"><span style="color:#ef5350;font-weight:bold">买起挂</span><span id="na_buy_lbl_${idx}" style="color:#ef5350;font-weight:bold">${bOff>=0?'+':''}${bOff}${bPx}</span></div>
              <input type="hidden" id="naB_${idx}" value="${bOff}">
              <div style="display:grid;grid-template-columns:repeat(4,1fr);gap:4px">
                <button class="icon-btn" style="padding:5px 0;color:#ef5350" onclick="stepNaOffset(${idx},'buy',-5)">-5</button>
                <button class="icon-btn" style="padding:5px 0;color:#ef5350" onclick="stepNaOffset(${idx},'buy',-1)">-1</button>
                <button class="icon-btn" style="padding:5px 0;color:#ef5350" onclick="stepNaOffset(${idx},'buy',1)">+1</button>
                <button class="icon-btn" style="padding:5px 0;color:#ef5350" onclick="stepNaOffset(${idx},'buy',5)">+5</button>
              </div>
            </div>
            <div class="na-wheel-box" style="padding:6px">
              <div style="display:flex;justify-content:space-between;margin-bottom:5px"><span style="color:#26a69a;font-weight:bold">卖起挂</span><span id="na_sell_lbl_${idx}" style="color:#26a69a;font-weight:bold">${sOff>=0?'+':''}${sOff}${sPx}</span></div>
              <input type="hidden" id="naS_${idx}" value="${sOff}">
              <div style="display:grid;grid-template-columns:repeat(4,1fr);gap:4px">
                <button class="icon-btn" style="padding:5px 0;color:#26a69a" onclick="stepNaOffset(${idx},'sell',-5)">-5</button>
                <button class="icon-btn" style="padding:5px 0;color:#26a69a" onclick="stepNaOffset(${idx},'sell',-1)">-1</button>
                <button class="icon-btn" style="padding:5px 0;color:#26a69a" onclick="stepNaOffset(${idx},'sell',1)">+1</button>
                <button class="icon-btn" style="padding:5px 0;color:#26a69a" onclick="stepNaOffset(${idx},'sell',5)">+5</button>
              </div>
            </div>
          </div>
        </div>`;
      }).join('')}
      <div class="row" style="margin-top:6px">
        <input type="text" id="naNewSym" style="flex:1" placeholder="新增品种 如 m2705">
        <button class="icon-btn" style="white-space:nowrap;flex-shrink:0" onclick="addNightAuctionSym()">+ 添加</button>
      </div>
      <button class="btn btn-pri" style="width:100%" onclick="saveNightAuctionCfg()">💾 保存竞价策略配置</button>
    </div>`;
}

async function refresh(){
  if(st.editing) return;
  try{
    const r = await fetch('/api/auction/status', {credentials:'same-origin', headers: hdrs});
    if(!r.ok) return;
    st.data = await r.json();
    render();
  }catch(e){}
}
refresh();
setInterval(refresh, 2000);
</script></body></html>"""
_DASH_HTML = WALLET_DASH_HTML


class DashHandler(BaseHTTPRequestHandler):
    ctrl: Optional[WalletController] = None
    token: str = ""

    def log_message(self, *a: Any) -> None:
        pass

    def _send(self, code: int, body: Any, ctype: str = "application/json; charset=utf-8") -> None:
        data = body.encode("utf-8") if isinstance(body, str) else body
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _auth_ok(self) -> bool:
        from urllib.parse import urlparse, parse_qs
        q = parse_qs(urlparse(self.path).query)
        return (q.get("token", [""])[0] == self.token) or not self.token

    def do_GET(self) -> None:
        from urllib.parse import urlparse
        path = urlparse(self.path).path
        if not self._auth_ok():
            self._send(403, '{"error":"token 不对"}')
            return
        if path == "/":
            self._send(200, WALLET_DASH_HTML, "text/html; charset=utf-8")
        elif path == "/api/status":
            self._send(200, json.dumps(self.ctrl.status(), ensure_ascii=False))
        else:
            self._send(404, '{"error":"not found"}')

    def do_POST(self) -> None:
        from urllib.parse import urlparse
        path = urlparse(self.path).path
        if not self._auth_ok():
            self._send(403, '{"error":"token 不对"}')
            return
        if path == "/api/start":
            ok, msg = self.ctrl.start()
            self._send(200, json.dumps({"ok": ok, "error": "" if ok else msg}, ensure_ascii=False))
            return
        if path == "/api/stop":
            ok, msg = self.ctrl.stop()
            self._send(200, json.dumps({"ok": ok, "error": "" if ok else msg}, ensure_ascii=False))
            return
        if path != "/api/config":
            self._send(404, '{"error":"not found"}')
            return
        try:
            n = int(self.headers.get("Content-Length", 0))
            body = json.loads(self.rfile.read(n).decode("utf-8"))
            rows = body.get("symbols") or []
            clean = []
            for r in rows:
                sym = str(r.get("symbol") or "").strip()
                if not sym:
                    continue
                clean.append({
                    "symbol": sym,
                    "buy_offset": float(r.get("buy_offset", -40)),
                    "sell_offset": float(r.get("sell_offset", 20)),
                    "lots": max(1, int(r.get("lots", 5))),
                    "enabled": bool(r.get("enabled", True)),
                })
            self.ctrl.save_symbols(clean)
            self._send(200, '{"ok":true}')
        except Exception as exc:
            self._send(200, json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False))


def start_dash(ctrl: WalletController, port: int, token: str) -> ThreadingHTTPServer:
    DashHandler.ctrl = ctrl
    DashHandler.token = token
    srv = ThreadingHTTPServer(("0.0.0.0", int(port)), DashHandler)
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    log("[看板] http://127.0.0.1:%s/?token=%s" % (port, token))
    return srv


def _load_env_creds() -> Dict[str, str]:
    creds: Dict[str, str] = {}
    for fname in (".env", "tq_config.txt"):
        p = os.path.join(HERE, fname)
        if not os.path.exists(p):
            continue
        with open(p, encoding="utf-8", errors="ignore") as fh:
            for raw in fh:
                line = raw.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                k, v = line.split("=", 1)
                creds[k.strip()] = v.strip().strip('"').strip("'")
    return creds


def make_api(cfg: Dict[str, Any]) -> Any:
    from tqsdk import TqApi, TqAuth, TqAccount, TqKq, TqSim
    env_creds = _load_env_creds()
    auth_cfg = cfg.get("auth") or {}
    u = auth_cfg.get("user") or env_creds.get("TQ_USERNAME") or env_creds.get("TQ_USER") or os.getenv("TQ_USERNAME", "")
    w = auth_cfg.get("password") or env_creds.get("TQ_PASSWORD") or os.getenv("TQ_PASSWORD", "")
    if not u or not w:
        raise SystemExit("config 或 tq_config.txt/.env 里天勤账号密码必填")
    auth = TqAuth(u, w)
    acc = cfg.get("account") or {}
    broker = acc.get("broker") or env_creds.get("TQ_BROKER_ID") or os.getenv("TQ_BROKER_ID", "")
    b_user = acc.get("user") or env_creds.get("TQ_BROKER_ACCOUNT") or os.getenv("TQ_BROKER_ACCOUNT", "")
    b_pass = acc.get("password") or env_creds.get("TQ_BROKER_PASSWORD") or os.getenv("TQ_BROKER_PASSWORD", "")
    mode = str(acc.get("mode") or env_creds.get("TQ_MODE") or ("live" if (broker and b_user and b_pass) else "kq")).lower()
    if mode == "live":
        if cfg.get("account") and not cfg.get("i_understand_live") and not (broker and b_user and b_pass):
            raise SystemExit('实盘需要 "i_understand_live": true')
        account = TqAccount(broker, b_user, b_pass)
        log("模式：**实盘** %s / %s" % (broker, b_user))
    elif mode == "sim":
        account = TqSim(float(acc.get("init_balance") or 500000), account_id=str(acc.get("account_id") or "wallet_sim"))
        log("模式：本地模拟")
    else:
        account = TqKq()
        log("模式：快期模拟")
    return TqApi(account=account, auth=auth)


def main() -> int:
    ap = argparse.ArgumentParser(description="夜盘竞价 · 开盘捡钱包")
    ap.add_argument("--config", default=os.path.join(HERE, "config.wallet.json"))
    ap.add_argument("--serve", action="store_true", help="常驻看板模式")
    args = ap.parse_args()
    cfg = load_cfg(args.config)

    if args.serve:
        ctrl = WalletController(args.config)
        start_dash(ctrl, cfg.get("dash_port", 8790), str(cfg.get("dash_token") or ""))
        log("=== 常驻看板已就绪（引擎未启动，等网页点「启动」）===")
        try:
            while True:
                time.sleep(1)
        except KeyboardInterrupt:
            ctrl.stop()
        return 0

    api = make_api(cfg)
    eng = WalletEngine(api, cfg, args.config)
    ctrl = WalletController(args.config)
    ctrl.eng = eng
    ctrl.api = api
    ctrl.state = "running"
    start_dash(ctrl, cfg.get("dash_port", 8790), str(cfg.get("dash_token") or ""))
    try:
        os.remove(eng.stop_file)
    except OSError:
        pass
    try:
        while True:
            try:
                api.wait_update(deadline=time.time() + 0.2)
            except Exception as exc:
                log("[wait_update] %s" % exc)
                time.sleep(0.2)
            if not eng.step():
                break
    except KeyboardInterrupt:
        eng.cancel_all_working()
    finally:
        try:
            api.close()
        except Exception:
            pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
