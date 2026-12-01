"""PM-Quant investor dashboard server.

Exposes only cash results and human-readable order actions. Market internals,
model decisions and parameters remain in the local journals, not the web API.
"""
import os
import re
import sys
import json
import math
import time
import gzip
import hashlib
import hmac
import base64
import shutil
import signal
import datetime
import platform
import mimetypes
import threading
from collections import OrderedDict, deque
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler
from urllib.parse import urlparse, parse_qs
from urllib.request import Request as UrlRequest, urlopen as url_open

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import config
from core.difficulty import (
    DIFFICULTY_ALGO_VERSION,
    classify_difficulty_score,
    score_round_fallback,
    score_round_profit_difficulty,
)
from runtime.pipeline import PID_FILE, is_pid_running
from runtime.retention import (
    cleanup_old_data,
    get_disk_guard_state,
    get_storage_breakdown,
    is_raw_recording_allowed,
)

STATIC_DIR = config.ROOT / "web" / "static"
_SERVER_START_T = time.time()
_STORAGE_CACHE = {"t": 0.0, "data": None}
_STORAGE_LOCK = threading.Lock()
_CLEANUP_API_LOCK = threading.Lock()
_LAST_MANUAL_CLEANUP_MONO = 0.0

_SAFE_SEGMENT_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
_WEAK_PASSWORDS = frozenset({
    "change_me_to_a_strong_password",
    "changeme",
    "password",
    "password123",
    "123456",
    "12345678",
    "123456789",
    "admin",
    "admin123",
    "qwerty",
    "pm-quant",
})


def _is_safe_segment(val: str) -> bool:
    """Strictly validate a single path segment (blocks '.', '..', slashes, null bytes)."""
    if not val or val in (".", ".."):
        return False
    if "/" in val or "\\" in val or ".." in val:
        return False
    return bool(_SAFE_SEGMENT_RE.match(val))


def _resolve_ledger_dir(batch: str):
    """Resolve batch directory strictly inside config.LEDGERS_DIR, else None."""
    if not _is_safe_segment(batch):
        return None
    try:
        base = config.LEDGERS_DIR.resolve()
        candidate = (base / batch).resolve()
        candidate.relative_to(base)
        if candidate == base:
            return None
        return candidate
    except (ValueError, OSError):
        return None

# Below this many traded windows a regime cell cannot separate a 5-cent edge
# from noise (per-window sd is roughly 0.25-1.5 USD), so the dashboard marks
# it as under-sampled instead of letting it read as a finding.
ATTRIBUTION_MIN_SAMPLES = 30


def _strategy_features() -> dict:
    """Public non-sensitive feature toggles so the dashboard hides disabled modules."""
    return {
        "maker_enabled": bool(config.PARAMS.get("ENABLE_MAKER_ENTRY", False)),
        "pyramid_enabled": bool(config.PARAMS.get("ENABLE_PYRAMID_ADD", False)),
        "flip_enabled": bool(config.PARAMS.get("ENABLE_REVERSAL_FLIP", False)),
        "circuit_breaker_enabled": bool(config.PARAMS.get("ENABLE_CIRCUIT_BREAKER", False)),
    }


def _num(value, default=0.0):
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def _clean_action(raw):
    """Keep all fields needed to explain what the robot actually did and market context."""
    action = raw.get("action", "fill")
    if action not in ("quote", "fill", "cancel", "taker_reject", "taker_partial"):
        action = "fill"
    size_val = _num(raw.get("size"))
    if action == "taker_partial" and size_val <= 0:
        size_val = _num(raw.get("filled"))
    if action == "fill" and (_num(raw.get("price")) <= 0 or size_val <= 0):
        action = "taker_reject"
    elif action == "taker_partial" and size_val <= 0:
        action = "taker_reject"
    out = {
        "t": _num(raw.get("t")),
        "action": action,
        "side": raw.get("side") if raw.get("side") in ("Up", "Down") else None,
        "price": _num(raw.get("price")),
        "size": size_val,
        "purpose": raw.get("purpose", "entry"),
        "kind": raw.get("kind", "taker" if action in ("taker_partial", "taker_reject") else "maker"),
        "poly_up": _num(raw.get("poly_up")) if raw.get("poly_up") is not None else None,
        "poly_down": _num(raw.get("poly_down")) if raw.get("poly_down") is not None else None,
        "spot_price": _num(raw.get("spot_price")) if raw.get("spot_price") is not None else None,
        "tau_s": _num(raw.get("tau_s")) if raw.get("tau_s") is not None else None,
        "reason": raw.get("reason", ""),
        "order_id": raw.get("order_id"),
        "queue_ahead": _num(raw.get("queue_ahead")) if raw.get("queue_ahead") is not None else None,
    }
    if raw.get("requested") is not None:
        out["requested"] = _num(raw.get("requested"))
    if raw.get("filled") is not None:
        out["filled"] = _num(raw.get("filled"))
    return out


def _legacy_actions(detail):
    """Convert old journals into placements and executions without wait ticks."""
    decisions = sorted(detail.get("decisions", []), key=lambda d: _num(d.get("t")))
    decision_by_time = {round(_num(d.get("t")), 2): d for d in decisions}
    actions = []
    working = None

    for decision in decisions:
        kind = decision.get("action")
        side = decision.get("side")
        if kind == "quote" and side in ("Up", "Down"):
            desired = (side, round(_num(decision.get("price")), 4), round(_num(decision.get("size")), 4))
            if desired != working:
                reason = decision.get("reason", "")
                actions.append({
                    "t": decision.get("t"), "action": "quote", "side": side,
                    "price": desired[1], "size": desired[2],
                    "purpose": "entry" if reason.startswith("Enter ") else "hedge",
                })
                working = desired
        elif kind in ("wait", "taker_buy", "taker_hedge", "taker_unwind"):
            working = None

    held_up = 0.0
    held_down = 0.0
    for fill in sorted(detail.get("fills", []), key=lambda f: _num(f.get("t"))):
        side = fill.get("side")
        if side not in ("Up", "Down"):
            continue
        size = _num(fill.get("size"))
        purpose = fill.get("purpose")
        decision = decision_by_time.get(round(_num(fill.get("t")), 2), {})
        if not purpose:
            if decision.get("action") == "taker_unwind":
                purpose = "unwind"
            elif decision.get("action") == "taker_hedge":
                purpose = "hedge"
            elif decision.get("action") == "taker_buy":
                purpose = "entry"
            elif abs(held_up - held_down) > 1e-6:
                held_side = "Up" if held_up > held_down else "Down"
                purpose = "hedge" if side != held_side else "entry"
            else:
                purpose = "entry"
        actions.append(dict(fill, action="fill", purpose=purpose))
        if purpose == "unwind":
            if side == "Up":
                held_up = max(0.0, held_up - size)
            else:
                held_down = max(0.0, held_down - size)
        elif side == "Up":
            held_up += size
        else:
            held_down += size

    actions.sort(key=lambda a: (_num(a.get("t")), 0 if a.get("action") == "quote" else 1))
    return [_clean_action(a) for a in actions]


def _average_prices(actions):
    totals = {"Up": [0.0, 0.0], "Down": [0.0, 0.0]}
    for action in actions:
        if action["action"] != "fill" or action["purpose"] == "unwind" or not action["side"]:
            continue
        size = action["size"]
        totals[action["side"]][0] += action["price"] * size
        totals[action["side"]][1] += size
    return {
        side: round(cost / size, 4) if size > 1e-9 else None
        for side, (cost, size) in totals.items()
    }


def _public_round(record, detail=None, active=False):
    detail = detail or {}
    if detail.get("actions"):
        actions = [_clean_action(a) for a in detail["actions"]]
    elif record.get("actions"):
        actions = [_clean_action(a) for a in record["actions"]]
    else:
        actions = _legacy_actions(detail)

    start = _num(record.get("start"))
    end = _num(record.get("end"))
    slug = record.get("slug", "")
    if start <= 0 and slug.rsplit("-", 1)[-1].isdigit():
        start = float(slug.rsplit("-", 1)[-1])
        end = start + 300.0

    pnl = _num(record.get("net_pnl"))
    traded = bool(record.get("traded") or record.get("fills_count") or any(a["action"] == "fill" for a in actions))
    if active:
        result = "pending"
    elif not traded:
        result = "no_trade"
    elif pnl > 1e-9:
        result = "win"
    elif pnl < -1e-9:
        result = "loss"
    else:
        result = "flat"

    # Extract numeric shares and cost whether record is summary row or live state dict
    pos_up_raw = record.get("pos_up", 0.0)
    pos_down_raw = record.get("pos_down", 0.0)
    pos_up = float(pos_up_raw.get("shares", 0.0)) if isinstance(pos_up_raw, dict) else _num(pos_up_raw)
    pos_down = float(pos_down_raw.get("shares", 0.0)) if isinstance(pos_down_raw, dict) else _num(pos_down_raw)
    
    if isinstance(pos_up_raw, dict) and isinstance(pos_down_raw, dict):
        total_cost = (
            float(pos_up_raw.get("cash", 0.0))
            + float(pos_down_raw.get("cash", 0.0))
            + _num(record.get("unwind_cost_basis", 0.0))
        )
    else:
        total_cost = _num(record.get("total_cost", 0.0))

    proceeds = _num(record.get("proceeds", 0.0))
    if active:
        proceeds = _num(record.get("unwind_proceeds", 0.0))

    return {
        "slug": slug,
        "start": start,
        "end": end,
        "winner": record.get("winner") if not active else None,
        "net_pnl": None if active else round(pnl, 4),
        "traded": traded,
        "result": result,
        "open_px": record.get("open_px"),
        "close_px": record.get("close_px"),
        "pos_up": round(pos_up, 2),
        "pos_down": round(pos_down, 2),
        "total_cost": round(total_cost, 4),
        "proceeds": round(proceeds, 4),
        "fills_count": record.get("fills_count", 0),
        "insurance_paid": record.get("insurance_paid", 0.0),
        "average_prices": _average_prices(actions),
        "actions": actions,
    }


_DETAIL_CACHE = OrderedDict()
_DETAIL_CACHE_LOCK = threading.Lock()
_DETAIL_CACHE_MAX_ENTRIES = 24

_HISTORY_CACHE = OrderedDict()
_HISTORY_CACHE_LOCK = threading.Lock()
_HISTORY_CACHE_MAX_ENTRIES = 4

# Per-batch incremental summary.jsonl aggregator (O(1) RAM tail-append & 128KB checkpoint patch)
# Prevents scanning 105k+ lines (~50MB at 1 year) on every 5-minute settlement/reconcile.
_LEDGER_AGG_STATE = OrderedDict()
_LEDGER_AGG_LOCK = threading.Lock()
_SUMMARY_AGG_CACHE = _LEDGER_AGG_STATE  # backward-compatible alias for cache clear/tests
_SUMMARY_AGG_LOCK = _LEDGER_AGG_LOCK
_LEDGER_AGG_MAX_BATCHES = 2
_LEDGER_TAIL_CHECKPOINT_BYTES = 131072
_LEDGER_RECENT_BUF_MAX = 640

_ENTRY_MODE_CACHE = OrderedDict()
_ENTRY_MODE_LOCK = threading.Lock()
_ENTRY_MODE_MAX_ENTRIES = 2000

_FX_CACHE_LOCK = threading.Lock()
_FX_SYNC_EVENT = threading.Event()
_FX_SYNC_EVENT.set()
_FX_DEFAULT_RATE = 6.68
_FX_VALID_SOURCES = frozenset({"yahoo_fx", "coinbase_fx", "hexarate", "frankfurter.app", "jsdelivr.net", "open.er-api.com"})
_FX_REALTIME_SOURCES = frozenset({"yahoo_fx", "coinbase_fx", "hexarate"})
_FX_CACHE = {
    "rate": _FX_DEFAULT_RATE,
    "date": "",
    "market_time": "",
    "fetched_at": "",
    "source": "default",
    "loaded": False,
    "refreshing": False,
    "last_attempt_mono": 0.0,
}
_FX_CACHE_FILE = config.RUNTIME_DIR / "fx_usd_cny.json"


def _today_bjt_str() -> str:
    tz = datetime.timezone(datetime.timedelta(hours=8))
    return datetime.datetime.now(tz).strftime("%Y-%m-%d")


def _now_bjt_hms() -> str:
    tz = datetime.timezone(datetime.timedelta(hours=8))
    return datetime.datetime.now(tz).strftime("%H:%M:%S")


def _unpack_fx_fetch(res) -> tuple:
    """Support both 3-tuple (rate, src, market_time) and legacy 2-tuple (rate, src) mocks."""
    if not isinstance(res, tuple):
        return None, None, ""
    if len(res) >= 3:
        return res[0], res[1], str(res[2] or "")
    if len(res) == 2:
        return res[0], res[1], ""
    return None, None, ""


def _fetch_single_fx_source(src_name: str, url: str, timeout: float = 2.2) -> tuple:
    bjt = datetime.timezone(datetime.timedelta(hours=8))
    try:
        ua = "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36" if src_name == "yahoo_fx" else "PM-Quant/3.5"
        req = UrlRequest(url, headers={"User-Agent": ua, "Accept": "application/json"})
        with url_open(req, timeout=timeout) as resp:
            if getattr(resp, "status", 200) != 200:
                return None, None, ""
            data = json.loads(resp.read().decode("utf-8", errors="ignore"))
        if not isinstance(data, dict):
            return None, None, ""
        raw_cny = None
        mkt_time = ""
        if src_name == "yahoo_fx":
            res_list = ((data.get("chart") or {}).get("result")) or []
            meta = (res_list[0].get("meta") or {}) if res_list and isinstance(res_list[0], dict) else {}
            raw_cny = meta.get("regularMarketPrice")
            ts = meta.get("regularMarketTime")
            if ts:
                try:
                    mkt_time = datetime.datetime.fromtimestamp(float(ts), bjt).strftime("%m/%d %H:%M")
                except Exception:
                    mkt_time = ""
        elif src_name == "coinbase_fx":
            raw_cny = ((data.get("data") or {}).get("rates") or {}).get("CNY")
            mkt_time = datetime.datetime.now(bjt).strftime("%m/%d %H:%M")
        elif src_name == "hexarate":
            d_obj = data.get("data") or {}
            raw_cny = d_obj.get("mid")
            ts_str = str(d_obj.get("timestamp") or "")
            if ts_str:
                try:
                    dt_utc = datetime.datetime.fromisoformat(ts_str.replace("Z", "+00:00"))
                    mkt_time = dt_utc.astimezone(bjt).strftime("%m/%d %H:%M")
                except Exception:
                    mkt_time = ts_str[:10]
        elif isinstance(data.get("rates"), dict):
            raw_cny = data["rates"].get("CNY")
            mkt_time = str(data.get("date") or "")
        val = float(raw_cny) if raw_cny is not None else 0.0
        if math.isfinite(val) and 5.0 <= val <= 10.0:
            return round(val, 4), src_name, mkt_time
    except Exception:
        pass
    return None, None, ""


def _fetch_usd_cny_from_web(timeout: float = 2.2) -> tuple:
    """Concurrently query real-time FX feeds (total latency <= timeout) and pick highest-priority valid quote.

    Priority: yahoo_fx (CNY=X) > hexarate (mid) > coinbase_fx (cloud-friendly live spot) > frankfurter.app (ECB).
    Concurrency guarantees a single rate-limited/blocked source (e.g. Yahoo 429 on VPS IPs) never stalls the request.
    """
    endpoints = (
        ("yahoo_fx", "https://query1.finance.yahoo.com/v8/finance/chart/CNY=X?interval=1m&range=1d"),
        ("hexarate", "https://hexarate.paikama.co/api/rates/latest/USD?target=CNY"),
        ("coinbase_fx", "https://api.coinbase.com/v2/exchange-rates?currency=USD"),
        ("frankfurter.app", "https://api.frankfurter.app/latest?from=USD&to=CNY"),
    )
    results = {}
    with ThreadPoolExecutor(max_workers=len(endpoints), thread_name_prefix="fx_fetch") as pool:
        futs = [(name, pool.submit(_fetch_single_fx_source, name, url, timeout)) for name, url in endpoints]
        for name, fut in futs:
            try:
                rate, src, mt = fut.result(timeout=timeout + 0.5)
                if rate is not None and src in _FX_VALID_SOURCES:
                    results[name] = (rate, src, mt)
            except Exception:
                continue
    for name, _ in endpoints:
        if name in results:
            return results[name]
    return None, None, ""


def _persist_fx_cache(rate: float, date_str: str, src: str, cache_file: Path = None, market_time: str = "", fetched_at: str = "") -> None:
    if src not in _FX_VALID_SOURCES:
        return
    target = cache_file or _FX_CACHE_FILE
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        tmp = target.with_suffix(".json.tmp")
        tmp.write_text(
            json.dumps(
                {
                    "rate": rate,
                    "date": date_str,
                    "source": src,
                    "market_time": market_time,
                    "fetched_at": fetched_at,
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        os.replace(tmp, target)
    except Exception:
        pass


def _fx_snapshot_locked(today: str) -> dict:
    is_valid = _FX_CACHE["source"] in _FX_VALID_SOURCES
    return {
        "rate": _FX_CACHE["rate"],
        "date": _FX_CACHE["date"] if is_valid and _FX_CACHE["date"] else today,
        "market_time": str(_FX_CACHE.get("market_time") or "") if is_valid else "",
        "fetched_at": str(_FX_CACHE.get("fetched_at") or "") if is_valid else "",
        "source": _FX_CACHE["source"],
        "is_realtime_source": (_FX_CACHE["source"] in _FX_REALTIME_SOURCES),
        "synced_today": (is_valid and _FX_CACHE["date"] == today),
    }


def _get_usd_cny_fx(force_refresh: bool = False) -> dict:
    """Return USD->CNY rate.

    - Default (`force_refresh=False`): cached per Beijing calendar day (cold start syncs once,
      warm cross-day cache refreshes in background).
    - Live refresh (`force_refresh=True`, e.g. `/api/fx?refresh=1` on currency toggle):
      fetches latest intraday quote synchronously (Yahoo CNY=X primary) and coalesces
      concurrent in-flight requests via `_FX_SYNC_EVENT`.
    """
    today = _today_bjt_str()
    cache_file = _FX_CACHE_FILE
    need_sync_fetch = False
    need_async_fetch = False
    wait_for_inflight = False

    with _FX_CACHE_LOCK:
        if not _FX_CACHE["loaded"]:
            _FX_CACHE["loaded"] = True
            if cache_file.exists():
                try:
                    saved = json.loads(cache_file.read_text(encoding="utf-8"))
                    s_rate = float(saved.get("rate", 0.0) or 0.0)
                    s_date = str(saved.get("date") or "")
                    s_src = str(saved.get("source") or "")
                    s_mt = str(saved.get("market_time") or "")
                    s_fa = str(saved.get("fetched_at") or "")
                    if math.isfinite(s_rate) and 5.0 <= s_rate <= 10.0 and s_src in _FX_VALID_SOURCES:
                        _FX_CACHE["rate"] = round(s_rate, 4)
                        _FX_CACHE["date"] = s_date
                        _FX_CACHE["source"] = s_src
                        _FX_CACHE["market_time"] = s_mt
                        _FX_CACHE["fetched_at"] = s_fa
                except Exception:
                    pass
        has_real = _FX_CACHE["source"] in _FX_VALID_SOURCES
        stale_today = (not has_real) or (_FX_CACHE["date"] != today)
        now_m = time.monotonic()
        min_gap_s = 0.0 if force_refresh else 1800.0
        cooldown_ok = (force_refresh or _FX_CACHE["last_attempt_mono"] <= 0.0 or (now_m - _FX_CACHE["last_attempt_mono"]) >= min_gap_s)
        if (force_refresh or stale_today) and not _FX_CACHE["refreshing"] and cooldown_ok:
            _FX_CACHE["refreshing"] = True
            _FX_CACHE["last_attempt_mono"] = now_m
            _FX_SYNC_EVENT.clear()
            if force_refresh or not has_real:
                need_sync_fetch = True
            else:
                need_async_fetch = True
        elif (force_refresh or not has_real) and _FX_CACHE["refreshing"]:
            wait_for_inflight = True
        snapshot = _fx_snapshot_locked(today)

    if need_sync_fetch:
        try:
            rate, src, mkt_time = _unpack_fx_fetch(_fetch_usd_cny_from_web(timeout=2.5))
            fa = _now_bjt_hms()
            got_fresh = bool(rate is not None and src in _FX_VALID_SOURCES)
            if got_fresh:
                _persist_fx_cache(rate, today, src, cache_file=cache_file, market_time=mkt_time, fetched_at=fa)
            with _FX_CACHE_LOCK:
                if got_fresh:
                    _FX_CACHE["rate"] = rate
                    _FX_CACHE["date"] = today
                    _FX_CACHE["source"] = src
                    _FX_CACHE["market_time"] = mkt_time
                    _FX_CACHE["fetched_at"] = fa
                _FX_CACHE["refreshing"] = False
                snap = _fx_snapshot_locked(today)
                snap["refreshed"] = got_fresh
                return snap
        finally:
            with _FX_CACHE_LOCK:
                _FX_CACHE["refreshing"] = False
            _FX_SYNC_EVENT.set()

    if wait_for_inflight:
        _FX_SYNC_EVENT.wait(timeout=3.0)
        with _FX_CACHE_LOCK:
            return _fx_snapshot_locked(today)

    if need_async_fetch:
        def _bg_fx(target_file: Path, target_day: str):
            try:
                rate, src, mkt_time = _unpack_fx_fetch(_fetch_usd_cny_from_web(timeout=3.5))
                fa = _now_bjt_hms()
                if rate is not None and src in _FX_VALID_SOURCES:
                    _persist_fx_cache(rate, target_day, src, cache_file=target_file, market_time=mkt_time, fetched_at=fa)
                with _FX_CACHE_LOCK:
                    if rate is not None and src in _FX_VALID_SOURCES:
                        _FX_CACHE["rate"] = rate
                        _FX_CACHE["date"] = target_day
                        _FX_CACHE["source"] = src
                        _FX_CACHE["market_time"] = mkt_time
                        _FX_CACHE["fetched_at"] = fa
            finally:
                with _FX_CACHE_LOCK:
                    _FX_CACHE["refreshing"] = False
                _FX_SYNC_EVENT.set()

        threading.Thread(target=_bg_fx, args=(cache_file, today), daemon=True, name="FxDailySync").start()

    return snapshot


def _infer_entry_mode(ledger_dir: Path, record: dict):
    """返回该轮执行控仓模式（flip / maker / taker / legacy mode_b），旧记录通过缓存仅解压一次 detail 文件。"""
    if _num(record.get("pos_up")) > 1e-6 and _num(record.get("pos_down")) > 1e-6:
        return "flip"
    existing = record.get("entry_mode")
    if existing in ("flip", "mode_b", "maker", "taker"):
        return existing
    slug = str(record.get("slug") or "")
    if not slug:
        return None
    cache_key = (str(ledger_dir), slug)
    with _ENTRY_MODE_LOCK:
        if cache_key in _ENTRY_MODE_CACHE:
            _ENTRY_MODE_CACHE.move_to_end(cache_key)
            return _ENTRY_MODE_CACHE[cache_key]
    mode = None
    try:
        detail = _read_detail(ledger_dir, slug)
        fills = (detail or {}).get("fills") or []
        if fills:
            filled_sides = {f.get("side") for f in fills if f.get("side") in ("Up", "Down")}
            f0 = fills[0]
            r0 = str(f0.get("reason") or "")
            if len(filled_sides) >= 2:
                mode = "flip"
            elif "模式B" in r0 or "[MODE_B]" in r0:
                mode = "mode_b"
            elif str(f0.get("kind") or "").lower() == "maker":
                mode = "maker"
            else:
                mode = "taker"
    except Exception:
        mode = None
    with _ENTRY_MODE_LOCK:
        _ENTRY_MODE_CACHE[cache_key] = mode
        _ENTRY_MODE_CACHE.move_to_end(cache_key)
        while len(_ENTRY_MODE_CACHE) > _ENTRY_MODE_MAX_ENTRIES:
            _ENTRY_MODE_CACHE.popitem(last=False)
    return mode

_STATIC_CACHE = OrderedDict()
_STATIC_CACHE_LOCK = threading.Lock()
_STATIC_CACHE_MAX_ENTRIES = 16


def _lookup_summary_record(summary_file: Path, slug: str):
    """Find one slug in summary.jsonl with O(1) RAM: checks last 128KB tail first, then streams."""
    if not slug or not summary_file.exists():
        return None
    target_bytes = json.dumps(slug, ensure_ascii=False).encode("utf-8")
    try:
        file_size = summary_file.stat().st_size
        tail_start = max(0, file_size - 131072)
        with open(summary_file, "rb") as f:
            if tail_start > 0:
                f.seek(tail_start)
                f.readline()
            tail_lines = f.read().splitlines()
        for raw_ln in reversed(tail_lines):
            if target_bytes in raw_ln:
                try:
                    rec = json.loads(raw_ln.decode("utf-8"))
                    if isinstance(rec, dict) and rec.get("slug") == slug:
                        return rec
                except (ValueError, json.JSONDecodeError):
                    continue
        if tail_start == 0:
            return None
        # Fallback: stream prefix without loading the whole 1-year file into RAM
        with open(summary_file, "rb") as f:
            while f.tell() < tail_start:
                raw_ln = f.readline()
                if not raw_ln:
                    break
                if target_bytes in raw_ln:
                    try:
                        rec = json.loads(raw_ln.decode("utf-8"))
                        if isinstance(rec, dict) and rec.get("slug") == slug:
                            return rec
                    except (ValueError, json.JSONDecodeError):
                        continue
    except OSError:
        return None
    return None


def _downsample_curve(points: list, max_points: int = 600) -> list:
    """Preserve endpoints while uniformly downsampling large equity curves for mobile speed."""
    n = len(points)
    if n <= max_points or max_points < 2:
        return points
    step = (n - 1) / float(max_points - 1)
    idxs = sorted({min(n - 1, int(round(i * step))) for i in range(max_points)})
    if idxs[0] != 0:
        idxs.insert(0, 0)
    if idxs[-1] != n - 1:
        idxs.append(n - 1)
    return [points[i] for i in idxs]


def _file_window_digest(fh, offset: int, length: int) -> bytes:
    """Read up to `length` bytes at `offset` and return its SHA-1 digest for prefix integrity check."""
    if offset < 0 or length <= 0:
        return b""
    fh.seek(offset)
    data = fh.read(length)
    return hashlib.sha1(data).digest()


def _new_ledger_state() -> dict:
    return {
        "total_rounds": 0,
        "total_pnl": 0.0,
        "total_won": 0.0,
        "total_lost": 0.0,
        "turnover": 0.0,
        "wins": 0,
        "losses": 0,
        "paired_rounds": 0,
        "total_fills": 0,
        "count": 0,
        "running_pnl": 0.0,
        "peak_pnl": 0.0,
        "max_drawdown": 0.0,
        # Compact tuples (idx, start_ts, cum_pnl, round_pnl): ~6MB RAM even at 1-year 105k rounds
        "equity_curve_raw": [],
        "trend_n": 1,       # includes synthetic origin (0, 0)
        "trend_sx": 0.0,
        "trend_sy": 0.0,
        "trend_sxx": 0.0,
        "trend_sxy": 0.0,
        "regime_stats": {},
        "occurrence": {},
        "brier_model_sum": 0.0,
        "brier_market_sum": 0.0,
        "brier_count": 0,
        "daily_map": {},
        "first_start_ts": 0.0,
        "last_end_ts": 0.0,
        "exec_breakdown": {
            "maker": {"count": 0, "wins": 0, "losses": 0, "pnl": 0.0},
            "taker": {"count": 0, "wins": 0, "losses": 0, "pnl": 0.0},
            "flip": {"count": 0, "wins": 0, "losses": 0, "pnl": 0.0},
        },
        "recent_buf": deque(maxlen=_LEDGER_RECENT_BUF_MAX),
    }


def _clone_daily_map(dmap: dict) -> dict:
    out = {}
    for k, v in dmap.items():
        c = dict(v)
        ex = v.get("exec")
        if isinstance(ex, dict):
            c["exec"] = {ek: dict(ev) for ek, ev in ex.items()}
        out[k] = c
    return out


def _snapshot_ledger_state(st: dict) -> dict:
    """Create a deep-enough checkpoint snapshot (curve list copied by length marker, zero duplication)."""
    return {
        "total_rounds": st["total_rounds"],
        "total_pnl": st["total_pnl"],
        "total_won": st["total_won"],
        "total_lost": st["total_lost"],
        "turnover": st["turnover"],
        "wins": st["wins"],
        "losses": st["losses"],
        "paired_rounds": st["paired_rounds"],
        "total_fills": st["total_fills"],
        "count": st["count"],
        "running_pnl": st["running_pnl"],
        "peak_pnl": st["peak_pnl"],
        "max_drawdown": st["max_drawdown"],
        "curve_len": len(st["equity_curve_raw"]),
        "trend_n": st["trend_n"],
        "trend_sx": st["trend_sx"],
        "trend_sy": st["trend_sy"],
        "trend_sxx": st["trend_sxx"],
        "trend_sxy": st["trend_sxy"],
        "regime_stats": {k: dict(v) for k, v in st["regime_stats"].items()},
        "occurrence": dict(st["occurrence"]),
        "brier_model_sum": st["brier_model_sum"],
        "brier_market_sum": st["brier_market_sum"],
        "brier_count": st["brier_count"],
        "daily_map": _clone_daily_map(st["daily_map"]),
        "first_start_ts": st["first_start_ts"],
        "last_end_ts": st["last_end_ts"],
        "exec_breakdown": {k: dict(v) for k, v in st["exec_breakdown"].items()},
        "recent_buf": list(st["recent_buf"]),
    }


def _restore_ledger_state(snap: dict, curve_list: list) -> dict:
    """Restore mutable accumulator state from a checkpoint snapshot without copying the full curve."""
    del curve_list[snap["curve_len"]:]
    return {
        "total_rounds": snap["total_rounds"],
        "total_pnl": snap["total_pnl"],
        "total_won": snap["total_won"],
        "total_lost": snap["total_lost"],
        "turnover": snap["turnover"],
        "wins": snap["wins"],
        "losses": snap["losses"],
        "paired_rounds": snap["paired_rounds"],
        "total_fills": snap["total_fills"],
        "count": snap["count"],
        "running_pnl": snap["running_pnl"],
        "peak_pnl": snap["peak_pnl"],
        "max_drawdown": snap["max_drawdown"],
        "equity_curve_raw": curve_list,
        "trend_n": snap["trend_n"],
        "trend_sx": snap["trend_sx"],
        "trend_sy": snap["trend_sy"],
        "trend_sxx": snap["trend_sxx"],
        "trend_sxy": snap["trend_sxy"],
        "regime_stats": {k: dict(v) for k, v in snap["regime_stats"].items()},
        "occurrence": dict(snap["occurrence"]),
        "brier_model_sum": snap["brier_model_sum"],
        "brier_market_sum": snap["brier_market_sum"],
        "brier_count": snap["brier_count"],
        "daily_map": _clone_daily_map(snap["daily_map"]),
        "first_start_ts": snap["first_start_ts"],
        "last_end_ts": snap["last_end_ts"],
        "exec_breakdown": {k: dict(v) for k, v in snap["exec_breakdown"].items()},
        "recent_buf": deque(snap["recent_buf"], maxlen=_LEDGER_RECENT_BUF_MAX),
    }


def _ingest_summary_row(st: dict, ledger_dir: Path, w: dict, tz, today_cal: str) -> None:
    """Apply a single decoded summary.jsonl row into the incremental accumulator state."""
    if not isinstance(w, dict):
        return
    if str(w.get("slug", "")).startswith("test_"):
        return

    st["total_rounds"] += 1
    st_ts = _num(w.get("start"))
    if st_ts <= 0:
        _slug_s = str(w.get("slug") or "")
        if _slug_s.rsplit("-", 1)[-1].isdigit():
            st_ts = float(_slug_s.rsplit("-", 1)[-1])
    en_ts = _num(w.get("end")) or (st_ts + 300.0 if st_ts > 0 else 0.0)
    if st_ts > 0 and (st["first_start_ts"] <= 0 or st_ts < st["first_start_ts"]):
        st["first_start_ts"] = st_ts
    if en_ts > st["last_end_ts"]:
        st["last_end_ts"] = en_ts
    st["recent_buf"].append(w)

    fills_c = int(_num(w.get("fills_count")))
    st["total_fills"] += fills_c
    pnl = _num(w.get("net_pnl"))
    cost_usd = _num(w.get("total_cost"))
    is_traded = bool(w.get("traded") or fills_c > 0 or abs(pnl) > 1e-9)

    # Attribute each 5m window (e.g. 23:55~24:00) to its opening calendar day (`start`)
    # so the 288th slot never bleeds across Beijing 00:00 into the next day.
    ts_day = st_ts if st_ts > 0 else _num(w.get("end"))
    day_k = datetime.datetime.fromtimestamp(ts_day, tz).strftime("%Y-%m-%d") if ts_day > 0 else today_cal
    b_day = st["daily_map"].get(day_k)
    if b_day is None:
        b_day = {
            "date": day_k,
            "rounds": 0,
            "traded": 0,
            "wins": 0,
            "losses": 0,
            "fills": 0,
            "pnl": 0.0,
            "won": 0.0,
            "lost": 0.0,
            "turnover": 0.0,
            "start_cum_pnl": round(st["running_pnl"], 4),
            "end_cum_pnl": round(st["running_pnl"], 4),
            "exec": {
                "maker": {"count": 0, "wins": 0, "losses": 0, "pnl": 0.0},
                "taker": {"count": 0, "wins": 0, "losses": 0, "pnl": 0.0},
                "flip": {"count": 0, "wins": 0, "losses": 0, "pnl": 0.0},
            },
        }
        st["daily_map"][day_k] = b_day
    b_day["rounds"] += 1
    b_day["fills"] += fills_c

    raw_reg = w.get("regime") or "unlabeled"
    occ = st["occurrence"]
    occ[raw_reg] = occ.get(raw_reg, 0) + 1

    bm_v = w.get("brier_model")
    bk_v = w.get("brier_market")
    if bm_v is not None and bk_v is not None:
        try:
            bm_f = float(bm_v)
            bk_f = float(bk_v)
            if math.isfinite(bm_f) and math.isfinite(bk_f):
                st["brier_model_sum"] += bm_f
                st["brier_market_sum"] += bk_f
                st["brier_count"] += 1
        except (TypeError, ValueError):
            pass

    if is_traded:
        e_mode = _infer_entry_mode(ledger_dir, w)
        if e_mode:
            w["entry_mode"] = e_mode
            eb_key = "taker" if e_mode == "mode_b" else e_mode
            eb = st["exec_breakdown"].get(eb_key)
            if eb is not None:
                eb["count"] += 1
                eb["pnl"] = round(eb["pnl"] + pnl, 4)
                if pnl > 1e-4:
                    eb["wins"] += 1
                elif pnl < -1e-4:
                    eb["losses"] += 1
            d_eb = b_day["exec"].get(eb_key)
            if d_eb is not None:
                d_eb["count"] += 1
                d_eb["pnl"] = round(d_eb["pnl"] + pnl, 4)
                if pnl > 1e-4:
                    d_eb["wins"] += 1
                elif pnl < -1e-4:
                    d_eb["losses"] += 1

        st["count"] += 1
        cnt = st["count"]
        st["total_pnl"] += pnl
        st["running_pnl"] += pnl
        rp = st["running_pnl"]
        if rp > st["peak_pnl"]:
            st["peak_pnl"] = rp
        dd_now = st["peak_pnl"] - rp
        if dd_now > st["max_drawdown"]:
            st["max_drawdown"] = dd_now
        st["turnover"] += cost_usd
        if pnl > 1e-4:
            st["total_won"] += pnl
            st["wins"] += 1
        elif pnl < -1e-4:
            st["total_lost"] += abs(pnl)
            st["losses"] += 1
        if _num(w.get("pos_up")) > 1e-6 and _num(w.get("pos_down")) > 1e-6:
            st["paired_rounds"] += 1

        rp_r = round(rp, 4)
        st["equity_curve_raw"].append((cnt, st_ts, rp_r, round(pnl, 4)))
        x_val = float(cnt)
        st["trend_n"] += 1
        st["trend_sx"] += x_val
        st["trend_sy"] += rp_r
        st["trend_sxx"] += x_val * x_val
        st["trend_sxy"] += x_val * rp_r

        b_day["pnl"] = round(b_day["pnl"] + pnl, 4)
        b_day["traded"] += 1
        b_day["turnover"] = round(b_day["turnover"] + cost_usd, 4)
        b_day["end_cum_pnl"] = rp_r
        if pnl > 1e-4:
            b_day["won"] = round(b_day["won"] + pnl, 4)
            b_day["wins"] += 1
        elif pnl < -1e-4:
            b_day["lost"] = round(b_day["lost"] + abs(pnl), 4)
            b_day["losses"] += 1

        reg = raw_reg if w.get("regime_source") == "entry_time" else "legacy"
        bucket = st["regime_stats"].setdefault(reg, {
            "rounds": 0, "traded": 0, "wins": 0, "losses": 0, "flats": 0,
            "net_pnl": 0.0, "_n": 0, "_mean": 0.0, "_m2": 0.0,
        })
        bucket["traded"] += 1
        bucket["net_pnl"] = round(bucket["net_pnl"] + pnl, 4)
        if pnl > 1e-9:
            bucket["wins"] += 1
        elif pnl < -1e-9:
            bucket["losses"] += 1
        else:
            bucket["flats"] += 1
        n_cur = bucket["_n"] + 1
        delta = pnl - bucket["_mean"]
        new_mean = bucket["_mean"] + delta / n_cur
        bucket["_n"] = n_cur
        bucket["_mean"] = new_mean
        bucket["_m2"] += delta * (pnl - new_mean)


def _finalize_ledger_agg(st: dict, today_cal: str) -> dict:
    """Build lightweight read-only summary view from incremental state (never mutates `st`)."""
    count = st["count"]
    wins = st["wins"]
    losses = st["losses"]
    flats = count - wins - losses

    regime_out = {}
    for reg, raw_b in st["regime_stats"].items():
        regime_out[reg] = dict(raw_b)
    for reg, r_cnt in st["occurrence"].items():
        regime_out.setdefault(reg, {
            "rounds": 0, "traded": 0, "wins": 0, "losses": 0, "flats": 0,
            "net_pnl": 0.0, "_n": 0, "_mean": 0.0, "_m2": 0.0,
        })["rounds"] = r_cnt
    if "legacy" in regime_out:
        regime_out["legacy"]["rounds"] = regime_out["legacy"]["traded"]

    for bucket in regime_out.values():
        n = bucket.pop("_n", 0)
        mean = bucket.pop("_mean", 0.0)
        m2 = bucket.pop("_m2", 0.0)
        if n:
            var = (m2 / (n - 1)) if n > 1 else 0.0
            sd = math.sqrt(max(0.0, var))
            se = sd / math.sqrt(n) if n else 0.0
            bucket["mean"] = round(mean, 4)
            bucket["sd"] = round(sd, 4)
            bucket["ci_low"] = round(mean - 1.96 * se, 4)
            bucket["ci_high"] = round(mean + 1.96 * se, 4)
            bucket["t_stat"] = round(mean / se, 2) if se else 0.0
        else:
            bucket["mean"] = bucket["sd"] = 0.0
            bucket["ci_low"] = bucket["ci_high"] = 0.0
            bucket["t_stat"] = 0.0
        bucket["sample_ok"] = n >= ATTRIBUTION_MIN_SAMPLES

    rev_recent = list(reversed(st["recent_buf"]))
    daily_map_all = _clone_daily_map(st["daily_map"])
    daily_summary = [
        {
            "date": daily_map_all[k]["date"],
            "pnl": daily_map_all[k]["pnl"],
            "traded": daily_map_all[k]["traded"],
            "wins": daily_map_all[k]["wins"],
            "losses": daily_map_all[k]["losses"],
        }
        for k in sorted(daily_map_all.keys(), reverse=True)
        if daily_map_all[k].get("traded", 0) > 0
    ][:14]
    today_bucket = dict(daily_map_all.get(today_cal, {"pnl": 0.0, "traded": 0, "wins": 0, "losses": 0}))
    base_rounds_50 = [_public_round(w, {}) for w in rev_recent[:50]]

    trend_slope = 0.0
    pnl_trend = "pending"
    if count >= 3 and st["trend_n"] >= 4:
        n_pts = float(st["trend_n"])
        sx = st["trend_sx"]
        sy = st["trend_sy"]
        denom = st["trend_sxx"] - (sx * sx) / n_pts
        if denom > 1e-9:
            trend_slope = (st["trend_sxy"] - (sx * sy) / n_pts) / denom
        if trend_slope > 0.08 and st["total_pnl"] > 0:
            pnl_trend = "up"
        elif trend_slope < -0.08 and st["total_pnl"] < 0:
            pnl_trend = "down"
        else:
            pnl_trend = "flat"

    bc = st["brier_count"]
    return {
        "total_rounds": st["total_rounds"],
        "first_start_ts": st["first_start_ts"],
        "last_end_ts": st["last_end_ts"],
        "trend_slope": round(trend_slope, 4),
        "pnl_trend": pnl_trend,
        "total_pnl": st["total_pnl"],
        "total_won": st["total_won"],
        "total_lost": st["total_lost"],
        "turnover": st["turnover"],
        "wins": wins,
        "losses": losses,
        "flats": flats,
        "paired_rounds": st["paired_rounds"],
        "total_fills": st["total_fills"],
        "peak_pnl": st["peak_pnl"],
        "max_drawdown": st["max_drawdown"],
        "count": count,
        "regime_stats": regime_out,
        "rev_recent": rev_recent,
        "base_rounds_50": base_rounds_50,
        "daily_summary": daily_summary,
        "daily_map_all": daily_map_all,
        "today_bucket": today_bucket,
        "equity_curve_raw": st["equity_curve_raw"],
        "brier_count": bc,
        "brier_model": round(st["brier_model_sum"] / bc, 5) if bc > 0 else None,
        "brier_market": round(st["brier_market_sum"] / bc, 5) if bc > 0 else None,
        "execution_breakdown": {
            k: {
                "count": v["count"],
                "wins": v["wins"],
                "losses": v["losses"],
                "win_rate": round((v["wins"] / (v["wins"] + v["losses"])) * 100.0, 1) if (v["wins"] + v["losses"]) > 0 else 0.0,
                "pnl": round(v["pnl"], 4),
            }
            for k, v in st["exec_breakdown"].items()
        },
    }


def _get_or_update_ledger_agg(target_batch: str, ledger_dir: Path, summary_file: Path, sum_sig: tuple, today_cal: str) -> dict:
    """Incrementally maintain summary.jsonl aggregates with O(1) append and 128KB checkpoint reconcile.

    - Unchanged file: instant O(1) cache hit.
    - Pure append (every 5m settlement): seeks to previous EOF and reads only the newly appended bytes.
    - Tail reconcile (TWAP/Gamma patching last 64KB): restores checkpoint snapshot before last 128KB
      and re-scans only the last ~250 lines instead of all 105k lines.
    - Cold start / truncated / historical edit: falls back to full single-pass streaming scan.
    """
    tz = _display_tz()
    file_size = int(sum_sig[1]) if sum_sig else 0
    cache_key = (target_batch, str(summary_file))

    with _LEDGER_AGG_LOCK:
        entry = _LEDGER_AGG_STATE.get(cache_key)
        if entry is not None:
            _LEDGER_AGG_STATE.move_to_end(cache_key)
            if entry["sum_sig"] == sum_sig and entry["today_cal"] == today_cal:
                return entry["agg"]

        if not summary_file.exists() or file_size <= 0:
            st = _new_ledger_state()
            agg = _finalize_ledger_agg(st, today_cal)
            _LEDGER_AGG_STATE[cache_key] = {
                "sum_sig": sum_sig,
                "today_cal": today_cal,
                "file_offset": 0,
                "head_hash": b"",
                "eof_tail_hash": b"",
                "checkpoint_offset": 0,
                "checkpoint_tail_hash": b"",
                "checkpoint_snap": None,
                "state": st,
                "agg": agg,
            }
            while len(_LEDGER_AGG_STATE) > _LEDGER_AGG_MAX_BATCHES:
                _LEDGER_AGG_STATE.popitem(last=False)
            return agg

        mode = "full"
        st = None
        start_offset = 0
        prev_sig = entry["sum_sig"] if entry is not None else None
        prev_ino = prev_sig[2] if (prev_sig is not None and len(prev_sig) >= 3) else None
        cur_ino = sum_sig[2] if (sum_sig and len(sum_sig) >= 3) else None
        # Pure appends keep the same inode; reconcile_record replaces summary.jsonl atomically (new inode).
        # Disallowing the append fast path on inode change guarantees equal-length historical reconciles are never skipped.
        same_inode = (prev_ino is None and cur_ino is None) or (prev_ino == cur_ino and cur_ino not in (None, 0))
        try:
            with open(summary_file, "rb") as fh:
                cur_head_hash = _file_window_digest(fh, 0, min(4096, file_size))
                if entry is not None and entry["head_hash"] == cur_head_hash:
                    prev_off = int(entry.get("file_offset", 0))
                    # Fast path 1: pure append (same inode + existing prefix & old EOF tail unchanged)
                    if same_inode and prev_off > 0 and file_size >= prev_off:
                        tail_len = min(4096, prev_off)
                        cur_old_eof_hash = _file_window_digest(fh, prev_off - tail_len, tail_len)
                        if cur_old_eof_hash == entry.get("eof_tail_hash"):
                            mode = "append"
                            st = entry["state"]
                            start_offset = prev_off
                    # Fast path 2: tail reconcile (file prefix up to checkpoint unchanged; only safe when tail_bytes > cp)
                    if mode == "full" and entry.get("checkpoint_snap") is not None:
                        cp_off = int(entry.get("checkpoint_offset", 0))
                        if cp_off > 0 and file_size >= cp_off:
                            cp_tail_len = min(4096, cp_off)
                            cur_cp_hash = _file_window_digest(fh, cp_off - cp_tail_len, cp_tail_len)
                            if cur_cp_hash == entry.get("checkpoint_tail_hash"):
                                mode = "checkpoint"
                                st = _restore_ledger_state(entry["checkpoint_snap"], entry["state"]["equity_curve_raw"])
                                start_offset = cp_off

                if st is None:
                    st = _new_ledger_state()
                    start_offset = 0
                    mode = "full"

                # Target offset for refreshing checkpoint (~128KB before EOF so tail reconciles always hit it)
                cp_target = max(0, file_size - _LEDGER_TAIL_CHECKPOINT_BYTES)
                new_cp_offset = entry["checkpoint_offset"] if (entry is not None and mode != "full") else 0
                new_cp_snap = entry["checkpoint_snap"] if (entry is not None and mode != "full") else None
                new_cp_hash = entry["checkpoint_tail_hash"] if (entry is not None and mode != "full") else b""

                fh.seek(start_offset)
                while True:
                    raw_ln = fh.readline()
                    if not raw_ln:
                        break
                    pos_after = fh.tell()
                    if not raw_ln.strip():
                        continue
                    try:
                        w = json.loads(raw_ln.decode("utf-8"))
                    except (UnicodeDecodeError, json.JSONDecodeError, ValueError):
                        continue
                    _ingest_summary_row(st, ledger_dir, w, tz, today_cal)
                    # Capture/advance checkpoint once we cross cp_target (and only if advancing by >= 64KB or unset)
                    if cp_target > 0 and pos_after >= cp_target and (new_cp_snap is None or (pos_after - new_cp_offset) >= 65536):
                        if pos_after < file_size:
                            new_cp_offset = pos_after
                            new_cp_snap = _snapshot_ledger_state(st)
                            cp_tlen = min(4096, new_cp_offset)
                            new_cp_hash = _file_window_digest(fh, new_cp_offset - cp_tlen, cp_tlen)
                            fh.seek(pos_after)

                end_offset = fh.tell()
                eof_tlen = min(4096, end_offset)
                eof_tail_hash = _file_window_digest(fh, end_offset - eof_tlen, eof_tlen)
        except OSError:
            # Never poison the cache with an all-zero ledger on transient replace/lock errors
            if entry is not None:
                return entry["agg"]
            return _finalize_ledger_agg(_new_ledger_state(), today_cal)

        agg = _finalize_ledger_agg(st, today_cal)
        _LEDGER_AGG_STATE[cache_key] = {
            "sum_sig": sum_sig,
            "today_cal": today_cal,
            "file_offset": end_offset,
            "head_hash": cur_head_hash,
            "eof_tail_hash": eof_tail_hash,
            "checkpoint_offset": new_cp_offset,
            "checkpoint_tail_hash": new_cp_hash,
            "checkpoint_snap": new_cp_snap,
            "state": st,
            "agg": agg,
        }
        _LEDGER_AGG_STATE.move_to_end(cache_key)
        while len(_LEDGER_AGG_STATE) > _LEDGER_AGG_MAX_BATCHES:
            _LEDGER_AGG_STATE.popitem(last=False)
        return agg


def _build_curve_view(curve_raw: list, curve_range: str, now_ts: float) -> tuple:
    """Slice compact curve tuples by time range (all/24h/7d/30d) and downsample to <= 600 points."""
    rng = str(curve_range or "all").strip().lower()
    range_secs = {"24h": 86400.0, "7d": 7.0 * 86400.0, "30d": 30.0 * 86400.0}.get(rng, 0.0)
    if range_secs > 0.0 and curve_raw:
        ref_ts = max(now_ts, float(curve_raw[-1][1] or 0.0))
        cutoff = ref_ts - range_secs
        sliced = [pt for pt in curve_raw if float(pt[1] or 0.0) >= cutoff]
    else:
        rng = "all"
        sliced = curve_raw

    # Compute peak & max drawdown within the selected curve range (relative to range baseline)
    base_pnl = 0.0
    if rng != "all" and sliced:
        # Baseline is cumulative PnL right before first point in range
        first_idx = int(sliced[0][0])
        if first_idx > 1 and (first_idx - 2) < len(curve_raw):
            base_pnl = float(curve_raw[first_idx - 2][2])
        else:
            base_pnl = float(sliced[0][2]) - float(sliced[0][3])

    rng_peak = 0.0
    rng_dd = 0.0
    for _, _, cum_p, _ in sliced:
        rel_p = cum_p - base_pnl
        if rel_p > rng_peak:
            rng_peak = rel_p
        dd_v = rng_peak - rel_p
        if dd_v > rng_dd:
            rng_dd = dd_v

    pts = _downsample_curve(sliced, max_points=600)
    compact = [
        {
            "idx": idx,
            "slug": f"btc-updown-5m-{int(st_t)}" if st_t > 0 else "",
            "pnl": round(cum_p - base_pnl, 4) if rng != "all" else cum_p,
            "cum_pnl_total": cum_p,
            "round_pnl": r_p,
            "start": st_t,
        }
        for idx, st_t, cum_p, r_p in pts
    ]
    return rng, compact, round(rng_peak, 4), round(rng_dd, 4), round(base_pnl, 4)


def _period_calendar_bounds(period: str, now_ts: float, tz) -> tuple:
    """Return (norm_period, label, start_day_str, start_ts) strictly aligned to Beijing 00:00."""
    p = str(period or "all").strip().lower()
    if p not in ("today", "week", "month", "year", "all"):
        p = "all"
    now_dt = datetime.datetime.fromtimestamp(float(now_ts), tz)
    day0 = now_dt.replace(hour=0, minute=0, second=0, microsecond=0)
    if p == "today":
        return "today", f"今日 ({day0.strftime('%m/%d')})", day0.strftime("%Y-%m-%d"), day0.timestamp()
    if p == "week":
        mon = day0 - datetime.timedelta(days=day0.weekday())
        sun = mon + datetime.timedelta(days=6)
        return "week", f"本周 ({mon.strftime('%m/%d')}~{sun.strftime('%m/%d')})", mon.strftime("%Y-%m-%d"), mon.timestamp()
    if p == "month":
        m1 = day0.replace(day=1)
        return "month", f"本月 ({m1.strftime('%Y-%m')})", m1.strftime("%Y-%m-%d"), m1.timestamp()
    if p == "year":
        y1 = day0.replace(month=1, day=1)
        return "year", f"今年 ({y1.strftime('%Y')}年)", y1.strftime("%Y-%m-%d"), y1.timestamp()
    return "all", "全部累计", "", 0.0


def _build_period_reports(daily_map_all: dict, initial_capital: float) -> dict:
    """Aggregate read-only USD daily/weekly/monthly/yearly statements from incremental daily_map."""
    if not daily_map_all:
        return {"daily": [], "weekly": [], "monthly": [], "yearly": []}

    ordered_keys = sorted(daily_map_all.keys())
    running_cum = 0.0
    daily_list = []

    wk_buckets = OrderedDict()
    mo_buckets = OrderedDict()
    yr_buckets = OrderedDict()

    def _init_bucket(key: str, label: str, full_label: str, start_eq: float) -> dict:
        return {
            "key": key,
            "label": label,
            "full_label": full_label,
            "rounds": 0,
            "traded": 0,
            "wins": 0,
            "losses": 0,
            "fills": 0,
            "pnl": 0.0,
            "won": 0.0,
            "lost": 0.0,
            "turnover": 0.0,
            "days_total": 0,
            "days_profit": 0,
            "days_loss": 0,
            "start_equity": round(start_eq, 4),
            "end_equity": round(start_eq, 4),
        }

    def _finalize_item(b: dict) -> dict:
        pnl_v = round(b["pnl"], 4)
        won_v = round(b["won"], 4)
        lost_v = round(b["lost"], 4)
        turn_v = round(b["turnover"], 4)
        dec = b["wins"] + b["losses"]
        wr = round((b["wins"] / dec) * 100.0, 1) if dec > 0 else 0.0
        pf = round(won_v / lost_v, 2) if lost_v > 1e-6 else (99.9 if won_v > 1e-6 else 0.0)
        st_eq = max(1e-6, float(b["start_equity"] or initial_capital))
        roi = round((pnl_v / st_eq) * 100.0, 2)
        t_roi = round((pnl_v / turn_v) * 100.0, 2) if turn_v > 1e-4 else 0.0
        out = dict(b)
        out["pnl"] = pnl_v
        out["won"] = won_v
        out["lost"] = lost_v
        out["turnover"] = turn_v
        out["win_rate"] = wr
        out["pf"] = pf
        out["roi_pct"] = roi
        out["turnover_roi_pct"] = t_roi
        return out

    for dk in ordered_keys:
        d = daily_map_all[dk]
        try:
            dt = datetime.date.fromisoformat(dk)
        except ValueError:
            continue
        start_eq = max(1.0, initial_capital + running_cum)
        d_pnl = float(d.get("pnl", 0.0) or 0.0)
        d_won = float(d.get("won", 0.0) or 0.0)
        d_lost = float(d.get("lost", 0.0) or 0.0)
        d_turn = float(d.get("turnover", 0.0) or 0.0)
        d_rounds = int(d.get("rounds", 0) or 0)
        d_traded = int(d.get("traded", 0) or 0)
        d_wins = int(d.get("wins", 0) or 0)
        d_losses = int(d.get("losses", 0) or 0)
        d_fills = int(d.get("fills", 0) or 0)
        running_cum += d_pnl
        end_eq = max(0.0, initial_capital + running_cum)

        d_item = _init_bucket(dk, dt.strftime("%m/%d"), dk, start_eq)
        d_item.update({
            "rounds": d_rounds,
            "traded": d_traded,
            "wins": d_wins,
            "losses": d_losses,
            "fills": d_fills,
            "pnl": d_pnl,
            "won": d_won,
            "lost": d_lost,
            "turnover": d_turn,
            "days_total": 1,
            "days_profit": 1 if d_pnl > 1e-4 else 0,
            "days_loss": 1 if d_pnl < -1e-4 else 0,
            "end_equity": round(end_eq, 4),
        })
        daily_list.append(_finalize_item(d_item))

        # Weekly (ISO week Mon-Sun)
        iso_y, iso_w, _ = dt.isocalendar()
        mon = dt - datetime.timedelta(days=dt.weekday())
        sun = mon + datetime.timedelta(days=6)
        wk_k = f"{iso_y}-W{iso_w:02d}"
        wb = wk_buckets.get(wk_k)
        if wb is None:
            wb = _init_bucket(
                wk_k,
                f"{mon.strftime('%m/%d')}~{sun.strftime('%m/%d')}",
                f"{iso_y} 第{iso_w}周 ({mon.strftime('%m/%d')}~{sun.strftime('%m/%d')})",
                start_eq,
            )
            wk_buckets[wk_k] = wb

        # Monthly (YYYY-MM)
        mo_k = dt.strftime("%Y-%m")
        mb = mo_buckets.get(mo_k)
        if mb is None:
            mb = _init_bucket(mo_k, dt.strftime("%Y-%m"), f"{dt.year}年{dt.month}月", start_eq)
            mo_buckets[mo_k] = mb

        # Yearly (YYYY)
        yr_k = str(dt.year)
        yb = yr_buckets.get(yr_k)
        if yb is None:
            yb = _init_bucket(yr_k, f"{dt.year}年", f"{dt.year}年", start_eq)
            yr_buckets[yr_k] = yb

        for grp in (wb, mb, yb):
            grp["rounds"] += d_rounds
            grp["traded"] += d_traded
            grp["wins"] += d_wins
            grp["losses"] += d_losses
            grp["fills"] += d_fills
            grp["pnl"] += d_pnl
            grp["won"] += d_won
            grp["lost"] += d_lost
            grp["turnover"] += d_turn
            grp["days_total"] += 1
            if d_pnl > 1e-4:
                grp["days_profit"] += 1
            elif d_pnl < -1e-4:
                grp["days_loss"] += 1
            grp["end_equity"] = round(end_eq, 4)

    return {
        "daily": daily_list,
        "weekly": [_finalize_item(v) for v in wk_buckets.values()],
        "monthly": [_finalize_item(v) for v in mo_buckets.values()],
        "yearly": [_finalize_item(v) for v in yr_buckets.values()],
    }


def _build_period_overview(
    daily_map_all: dict,
    curve_raw: list,
    period: str,
    now_ts: float,
    initial_capital: float,
    tz,
) -> dict:
    """Compute exact Beijing-calendar-aligned metrics & equity curve for today/week/month/year."""
    p_key, p_label, start_day_str, start_ts = _period_calendar_bounds(period, now_ts, tz)
    if p_key == "all":
        return {"period": "all", "period_label": p_label, "metrics": None}

    # Sum exact USD metrics from daily_map_all for day_k >= start_day_str
    prior_pnl = 0.0
    p_rounds = 0
    p_traded = 0
    p_wins = 0
    p_losses = 0
    p_fills = 0
    p_pnl = 0.0
    p_won = 0.0
    p_lost = 0.0
    p_turn = 0.0
    p_exec = {
        "maker": {"count": 0, "wins": 0, "losses": 0, "pnl": 0.0},
        "taker": {"count": 0, "wins": 0, "losses": 0, "pnl": 0.0},
        "flip": {"count": 0, "wins": 0, "losses": 0, "pnl": 0.0},
    }

    for dk in sorted(daily_map_all.keys()):
        d = daily_map_all[dk]
        if dk < start_day_str:
            prior_pnl += float(d.get("pnl", 0.0) or 0.0)
            continue
        p_rounds += int(d.get("rounds", 0) or 0)
        p_traded += int(d.get("traded", 0) or 0)
        p_wins += int(d.get("wins", 0) or 0)
        p_losses += int(d.get("losses", 0) or 0)
        p_fills += int(d.get("fills", 0) or 0)
        p_pnl += float(d.get("pnl", 0.0) or 0.0)
        p_won += float(d.get("won", 0.0) or 0.0)
        p_lost += float(d.get("lost", 0.0) or 0.0)
        p_turn += float(d.get("turnover", 0.0) or 0.0)
        d_ex = d.get("exec") or {}
        for ek in ("maker", "taker", "flip"):
            sv = d_ex.get(ek) or {}
            p_exec[ek]["count"] += int(sv.get("count", 0) or 0)
            p_exec[ek]["wins"] += int(sv.get("wins", 0) or 0)
            p_exec[ek]["losses"] += int(sv.get("losses", 0) or 0)
            p_exec[ek]["pnl"] = round(p_exec[ek]["pnl"] + float(sv.get("pnl", 0.0) or 0.0), 4)

    p_flats = max(0, p_traded - p_wins - p_losses)
    dec = p_wins + p_losses
    win_rate = round((p_wins / dec) * 100.0, 1) if dec > 0 else 0.0
    start_equity = round(max(1.0, initial_capital + prior_pnl), 4)
    roi_pct = round((p_pnl / start_equity) * 100.0, 2)
    turnover_roi_pct = round((p_pnl / p_turn) * 100.0, 2) if p_turn > 1e-4 else 0.0

    # Slice curve_raw strictly from period start_ts (Beijing 00:00)
    sliced = [pt for pt in (curve_raw or []) if float(pt[1] or 0.0) >= start_ts]
    base_pnl = round(prior_pnl, 4)
    if sliced:
        first_idx = int(sliced[0][0])
        if first_idx > 1 and (first_idx - 2) < len(curve_raw):
            base_pnl = float(curve_raw[first_idx - 2][2])
        else:
            base_pnl = float(sliced[0][2]) - float(sliced[0][3])

    p_peak = 0.0
    p_dd = 0.0
    for _, _, cum_p, _ in sliced:
        rel_p = cum_p - base_pnl
        if rel_p > p_peak:
            p_peak = rel_p
        dd_v = p_peak - rel_p
        if dd_v > p_dd:
            p_dd = dd_v

    pts = _downsample_curve(sliced, max_points=600)
    compact = [
        {
            "idx": idx,
            "slug": f"btc-updown-5m-{int(st_t)}" if st_t > 0 else "",
            "pnl": round(cum_p - base_pnl, 4),
            "cum_pnl_total": cum_p,
            "round_pnl": r_p,
            "start": st_t,
        }
        for idx, st_t, cum_p, r_p in pts
    ]

    exec_out = {}
    for ek, ev in p_exec.items():
        ec = ev["count"]
        ew = ev["wins"]
        el = ev["losses"]
        edec = ew + el
        exec_out[ek] = {
            "count": ec,
            "wins": ew,
            "losses": el,
            "win_rate": round((ew / edec) * 100.0, 1) if edec > 0 else 0.0,
            "pnl": round(ev["pnl"], 4),
            "avg_pnl": round(ev["pnl"] / ec, 4) if ec > 0 else 0.0,
        }

    return {
        "period": p_key,
        "period_label": p_label,
        "metrics": {
            "period": p_key,
            "period_label": p_label,
            "start_date": start_day_str,
            "start_ts": int(start_ts),
            "period_start_equity": start_equity,
            "total_pnl": round(p_pnl, 4),
            "total_won": round(p_won, 4),
            "total_lost": round(p_lost, 4),
            "roi_pct": roi_pct,
            "turnover": round(p_turn, 4),
            "turnover_roi_pct": turnover_roi_pct,
            "total_rounds": p_rounds,
            "traded_rounds": p_traded,
            "wins": p_wins,
            "losses": p_losses,
            "flats": p_flats,
            "win_rate": win_rate,
            "avg_pnl": round(p_pnl / p_traded, 4) if p_traded else 0.0,
            "avg_win": round(p_won / p_wins, 4) if p_wins else 0.0,
            "avg_loss": round(p_lost / p_losses, 4) if p_losses else 0.0,
            "total_fills": p_fills,
            "execution_breakdown": exec_out,
            "equity_curve": compact,
            "curve_peak_pnl": round(p_peak, 4),
            "curve_max_drawdown": round(p_dd, 4),
            "curve_base_pnl": round(base_pnl, 4),
        },
    }


_ROUND_DIFF_CACHE = OrderedDict()
_ROUND_DIFF_LOCK = threading.Lock()
_ROUND_DIFF_CACHE_MAX = 1024


def _resolve_round_difficulty(row: dict, ledger_dir=None):
    """Return objective per-round profitability difficulty dict for one 5m window.

    Priority:
      1. Pre-computed `round_difficulty` persisted in summary.jsonl by PaperRunner.
      2. Lazy exact computation from `windows/{slug}.json.gz` price_history (cached per
         (ledger_dir, slug, winner) in O(1) RAM LRU).
      3. Graceful summary-only fallback when window gz archive is absent.
    """
    embedded = row.get("round_difficulty")
    if (
        isinstance(embedded, dict)
        and embedded.get("score") is not None
        and embedded.get("algo_v") == DIFFICULTY_ALGO_VERSION
    ):
        return embedded

    slug = str(row.get("slug") or "")
    winner = str(row.get("winner") or "")
    st_ts = _num(row.get("start"))
    if st_ts <= 0 and slug.rsplit("-", 1)[-1].isdigit():
        st_ts = float(slug.rsplit("-", 1)[-1])

    cache_key = (str(ledger_dir or ""), slug, winner, DIFFICULTY_ALGO_VERSION)
    if slug and winner in ("Up", "Down"):
        with _ROUND_DIFF_LOCK:
            cached = _ROUND_DIFF_CACHE.get(cache_key)
            if cached is not None:
                _ROUND_DIFF_CACHE.move_to_end(cache_key)
                return cached

    computed = None
    if ledger_dir is not None and slug and winner in ("Up", "Down"):
        try:
            detail = _read_detail(ledger_dir, slug)
            ph = detail.get("price_history") if isinstance(detail, dict) else None
            if isinstance(ph, list) and ph:
                computed = score_round_profit_difficulty(ph, winner, st_ts)
        except Exception:
            computed = None

    if computed is None:
        if isinstance(embedded, dict) and embedded.get("score") is not None and ledger_dir is None:
            return embedded
        computed = score_round_fallback(row)
        if computed is None and isinstance(embedded, dict) and embedded.get("score") is not None:
            computed = embedded

    if computed is not None and slug and winner in ("Up", "Down"):
        with _ROUND_DIFF_LOCK:
            _ROUND_DIFF_CACHE[cache_key] = computed
            _ROUND_DIFF_CACHE.move_to_end(cache_key)
            while len(_ROUND_DIFF_CACHE) > _ROUND_DIFF_CACHE_MAX:
                _ROUND_DIFF_CACHE.popitem(last=False)
    return computed


def _score_difficulty_rows(items: list):
    """Aggregate independent per-round profitability difficulty scores into a composite score.

    Each element of `items` may be either an enriched `(row, round_diff)` tuple or a raw
    summary row dict (for backwards-compatible direct unit tests).
    """
    if not items:
        return None
    scores = []
    max_losers = []
    sweets = []
    crosses_list = []
    counts = {"tailwind": 0, "neutral": 0, "headwind": 0, "severe": 0}
    traded_cnt = 0
    wins_cnt = 0
    losses_cnt = 0
    pnl_sum = 0.0

    for it in items:
        if isinstance(it, tuple) and len(it) == 2:
            r, rd = it
        else:
            r = it
            rd = _resolve_round_difficulty(r, None)
        if rd is None or rd.get("score") is None:
            continue
        sc = float(rd["score"])
        scores.append(sc)
        lvl_r, _ = classify_difficulty_score(sc)
        counts[lvl_r] = counts.get(lvl_r, 0) + 1
        if rd.get("max_loser_pct") is not None:
            max_losers.append(float(rd["max_loser_pct"]))
        if rd.get("sweet_s") is not None:
            sweets.append(float(rd["sweet_s"]))
        if rd.get("crosses") is not None:
            crosses_list.append(float(rd["crosses"]))

        fills_c = int(_num(r.get("fills_count")))
        p = _num(r.get("net_pnl"))
        if bool(r.get("traded") or fills_c > 0 or abs(p) > 1e-9):
            traded_cnt += 1
            pnl_sum += p
            if p > 1e-4:
                wins_cnt += 1
            elif p < -1e-4:
                losses_cnt += 1

    if not scores:
        return None

    n = len(scores)
    avg_score = round(max(1.0, min(10.0, sum(scores) / n)), 1)
    lvl, lvl_txt = classify_difficulty_score(avg_score)
    hard_n = counts["headwind"] + counts["severe"]

    return {
        "windows": n,
        "score": avg_score,
        "level": lvl,
        "level_text": lvl_txt,
        "counts": counts,
        "hard_pct": round(hard_n / n * 100.0, 0),
        "avg_max_loser_pct": round(sum(max_losers) / len(max_losers), 0) if max_losers else None,
        "avg_sweet_s": round(sum(sweets) / len(sweets), 0) if sweets else None,
        "avg_crosses": round(sum(crosses_list) / len(crosses_list), 1) if crosses_list else None,
        "traded": traded_cnt,
        "wins": wins_cnt,
        "losses": losses_cnt,
        "pnl": round(pnl_sum, 4),
    }


def _format_duration_zh(minutes: int) -> str:
    m = int(minutes)
    if m <= 0:
        return "0分钟"
    if m < 60:
        return f"{m}分钟"
    h, rem = divmod(m, 60)
    return f"{h}小时{rem}分" if rem else f"{h}小时"


def _build_single_day_difficulty_grid(day_rows: list, day_start_dt: datetime.datetime, now_ts: float, tz, ledger_dir=None) -> dict:
    """Build a strict 288-slot (5m x 288 = 24h) per-round profitability difficulty view for one calendar day."""
    day_start_ts = day_start_dt.timestamp()
    day_key = day_start_dt.strftime("%Y-%m-%d")
    day_label = day_start_dt.strftime("%m/%d")

    slot_map = {}
    scored_items = []
    for st_ts, r in day_rows:
        idx = int((st_ts - day_start_ts) // 300.0)
        if idx < 0 or idx >= 288:
            continue
        rd = _resolve_round_difficulty(r, ledger_dir=ledger_dir)
        if rd is None or rd.get("score") is None:
            continue
        slot_map[idx] = (r, rd, st_ts)

    for idx in sorted(slot_map.keys()):
        r, rd, _ = slot_map[idx]
        scored_items.append((r, rd))

    overall = _score_difficulty_rows(scored_items)

    cells = []
    for idx in range(288):
        slot_st = day_start_ts + idx * 300.0
        slot_en = slot_st + 300.0
        h_s, m_s = divmod(idx * 5, 60)
        h_e, m_e = divmod((idx + 1) * 5, 60)
        t_s = f"{h_s:02d}:{m_s:02d}"
        t_e = "24:00" if idx == 287 else f"{h_e:02d}:{m_e:02d}"
        is_cur = (slot_st <= now_ts < slot_en)

        if idx in slot_map:
            r, rd, _ = slot_map[idx]
            sc = round(float(rd["score"]), 1)
            lvl = rd.get("level") or classify_difficulty_score(sc)[0]
            lvl_txt = rd.get("level_text") or classify_difficulty_score(sc)[1]
            fills_c = int(_num(r.get("fills_count")))
            pnl = _num(r.get("net_pnl"))
            is_traded = bool(r.get("traded") or fills_c > 0 or abs(pnl) > 1e-9)
            cells.append({
                "idx": idx,
                "start_ts": int(slot_st),
                "label": f"{t_s}~{t_e}",
                "score": sc,
                "level": lvl,
                "level_text": lvl_txt,
                "pattern": rd.get("pattern") or "",
                "max_loser_pct": rd.get("max_loser_pct"),
                "crosses": rd.get("crosses"),
                "spot_crosses": rd.get("spot_crosses"),
                "sweet_s": rd.get("sweet_s"),
                "win_edge_s": rd.get("win_edge_s"),
                "peak_win_edge_pct": rd.get("peak_win_edge_pct"),
                "false_trap_s": rd.get("false_trap_s"),
                "traded": is_traded,
                "pnl": round(pnl, 4) if is_traded else 0.0,
                "is_current": is_cur,
            })
        else:
            cells.append({
                "idx": idx,
                "start_ts": int(slot_st),
                "label": f"{t_s}~{t_e}",
                "score": None,
                "level": "empty",
                "is_current": is_cur,
            })

    # Whole-day duration summary by color/level (how long each color lasted across the day)
    counts = (overall or {}).get("counts") or {"tailwind": 0, "neutral": 0, "headwind": 0, "severe": 0}
    total_settled = sum(counts.values())
    level_meta = [
        ("tailwind", "好赚", "1–3"),
        ("neutral", "一般", "4–5"),
        ("headwind", "偏难", "6–7"),
        ("severe", "极难", "8–10"),
    ]
    duration_bars = []
    for lvl_k, lbl_zh, rng_txt in level_meta:
        cnt = int(counts.get(lvl_k, 0))
        mins = cnt * 5
        pct = round((cnt / total_settled) * 100.0, 1) if total_settled > 0 else 0.0
        duration_bars.append({
            "level": lvl_k,
            "label": lbl_zh,
            "range": rng_txt,
            "count": cnt,
            "minutes": mins,
            "duration_text": _format_duration_zh(mins),
            "pct": pct,
        })

    return {
        "day_key": day_key,
        "day_label": day_label,
        "day_start_ts": int(day_start_ts),
        "total_slots": 288,
        "settled_slots": total_settled,
        "settled_duration_text": _format_duration_zh(total_settled * 5),
        "overall": overall,
        "duration_bars": duration_bars,
        "cells": cells,
    }


def _build_market_difficulty_24h(recent_rows: list, anchor_ts: float, tz, ledger_dir=None) -> dict:
    """Build whole-day 288-cell (5m each) per-round profitability difficulty matrix & duration bar."""
    anchor_dt = datetime.datetime.fromtimestamp(float(anchor_ts), tz)
    today_start = anchor_dt.replace(hour=0, minute=0, second=0, microsecond=0)
    yest_start = today_start - datetime.timedelta(days=1)
    today_start_ts = today_start.timestamp()
    yest_start_ts = yest_start.timestamp()
    tomorrow_start_ts = (today_start + datetime.timedelta(days=1)).timestamp()

    today_rows = []
    yest_rows = []
    for r in (recent_rows or []):
        st_ts = _num(r.get("start"))
        if st_ts <= 0:
            slug_s = str(r.get("slug") or "")
            if slug_s.rsplit("-", 1)[-1].isdigit():
                st_ts = float(slug_s.rsplit("-", 1)[-1])
        if today_start_ts <= st_ts < tomorrow_start_ts:
            today_rows.append((st_ts, r))
        elif yest_start_ts <= st_ts < today_start_ts:
            yest_rows.append((st_ts, r))

    today_rows.sort(key=lambda x: x[0])
    yest_rows.sort(key=lambda x: x[0])

    today_pack = _build_single_day_difficulty_grid(today_rows, today_start, float(anchor_ts), tz, ledger_dir=ledger_dir)
    days = [{"id": "today", "title": f"今日 ({today_pack['day_label']})", **today_pack}]

    if yest_rows:
        yest_pack = _build_single_day_difficulty_grid(yest_rows, yest_start, float(anchor_ts), tz, ledger_dir=ledger_dir)
        days.append({"id": "yesterday", "title": f"昨日 ({yest_pack['day_label']})", **yest_pack})

    return {
        "anchor_ts": round(anchor_ts, 1),
        "mode": "day_grid_288",
        "day_key": today_pack["day_key"],
        "overall": today_pack["overall"],
        "duration_bars": today_pack["duration_bars"],
        "cells": today_pack["cells"],
        "days": days,
    }


def _match_record_filter(rec: dict, ledger_dir: Path, flt: str, today_only: bool, today_cal: str, tz, date_filter: str = "") -> bool:
    target_day = date_filter or (today_cal if today_only else "")
    if target_day:
        ts = _num(rec.get("start")) or _num(rec.get("end"))
        day_k = datetime.datetime.fromtimestamp(ts, tz).strftime("%Y-%m-%d") if ts > 0 else ""
        if day_k != target_day:
            return False
    if flt == "all":
        return True
    fills_c = int(_num(rec.get("fills_count")))
    pnl = _num(rec.get("net_pnl"))
    is_traded = bool(rec.get("traded") or fills_c > 0 or abs(pnl) > 1e-9)
    if flt == "traded":
        return is_traded
    if flt == "win":
        return pnl > 1e-4
    if flt == "loss":
        return pnl < -1e-4
    if not is_traded:
        return False
    e_mode = rec.get("entry_mode") or _infer_entry_mode(ledger_dir, rec)
    if e_mode:
        rec["entry_mode"] = e_mode
    if flt == "flip":
        return e_mode == "flip" or (_num(rec.get("pos_up")) > 1e-6 and _num(rec.get("pos_down")) > 1e-6)
    if flt == "taker":
        return e_mode in ("taker", "mode_b")
    if flt == "maker":
        return e_mode == "maker"
    return True


def _read_records_page_reverse(
    summary_file: Path,
    ledger_dir: Path,
    offset: int = 0,
    limit: int = 200,
    flt: str = "all",
    today_only: bool = False,
    today_cal: str = "",
    date_filter: str = "",
) -> dict:
    """Stream summary.jsonl backwards in 256KB chunks to serve arbitrary pages across 100k+ rounds in O(1) RAM."""
    tz = _display_tz()
    if not summary_file.exists():
        return {"records": [], "offset": offset, "limit": limit, "has_more": False}

    matched = []
    skipped = 0
    has_more = False
    chunk_size = 262144
    try:
        with open(summary_file, "rb") as fh:
            fh.seek(0, os.SEEK_END)
            pos = fh.tell()
            leftover = b""
            done = False
            while pos > 0 and not done:
                read_sz = min(chunk_size, pos)
                pos -= read_sz
                fh.seek(pos)
                buf = fh.read(read_sz) + leftover
                lines = buf.split(b"\n")
                leftover = lines[0] if pos > 0 else b""
                iter_lines = lines[1:] if pos > 0 else lines
                for raw_ln in reversed(iter_lines):
                    if not raw_ln.strip():
                        continue
                    try:
                        rec = json.loads(raw_ln.decode("utf-8"))
                    except (UnicodeDecodeError, json.JSONDecodeError, ValueError):
                        continue
                    if not isinstance(rec, dict) or str(rec.get("slug", "")).startswith("test_"):
                        continue
                    if not _match_record_filter(rec, ledger_dir, flt, today_only, today_cal, tz, date_filter=date_filter):
                        continue
                    if skipped < offset:
                        skipped += 1
                        continue
                    if len(matched) < limit:
                        if not rec.get("entry_mode"):
                            em = _infer_entry_mode(ledger_dir, rec)
                            if em:
                                rec["entry_mode"] = em
                        matched.append(rec)
                    else:
                        has_more = True
                        done = True
                        break
            if not done and leftover.strip():
                try:
                    rec = json.loads(leftover.decode("utf-8"))
                    if isinstance(rec, dict) and not str(rec.get("slug", "")).startswith("test_"):
                        if _match_record_filter(rec, ledger_dir, flt, today_only, today_cal, tz, date_filter=date_filter):
                            if skipped >= offset:
                                if len(matched) < limit:
                                    if not rec.get("entry_mode"):
                                        em = _infer_entry_mode(ledger_dir, rec)
                                        if em:
                                            rec["entry_mode"] = em
                                    matched.append(rec)
                                else:
                                    has_more = True
                except (UnicodeDecodeError, json.JSONDecodeError, ValueError):
                    pass
    except OSError:
        return {"records": [], "offset": offset, "limit": limit, "has_more": False}
    return {"records": matched, "offset": offset, "limit": limit, "has_more": has_more}


def _read_detail(ledger_dir, slug):
    if not _is_safe_segment(slug):
        return {}
    path = ledger_dir / "windows" / f"{slug}.json.gz"
    if not path.exists():
        return {}
    try:
        stat = path.stat()
    except OSError:
        return {}
    key = (str(path), stat.st_mtime_ns, stat.st_size)
    with _DETAIL_CACHE_LOCK:
        cached = _DETAIL_CACHE.get(key)
        if cached is not None:
            _DETAIL_CACHE.move_to_end(key)
            return cached
    try:
        with gzip.open(path, "rt", encoding="utf-8") as handle:
            detail = json.load(handle)
    except (OSError, ValueError, json.JSONDecodeError):
        return {}
    with _DETAIL_CACHE_LOCK:
        _DETAIL_CACHE[key] = detail
        _DETAIL_CACHE.move_to_end(key)
        while len(_DETAIL_CACHE) > _DETAIL_CACHE_MAX_ENTRIES:
            _DETAIL_CACHE.popitem(last=False)
    return detail


_LIVE_CACHE = {"key": None, "data": None}
_LIVE_CACHE_LOCK = threading.Lock()


def _read_live():
    live_file = config.CURRENT_LEDGER_DIR / "live.json"
    if not live_file.exists():
        return None
    try:
        st = live_file.stat()
        cache_key = (str(live_file), st.st_mtime_ns, st.st_size)
        with _LIVE_CACHE_LOCK:
            if _LIVE_CACHE["key"] == cache_key and _LIVE_CACHE["data"] is not None:
                return dict(_LIVE_CACHE["data"])
        raw = json.loads(live_file.read_text(encoding="utf-8"))
        if not raw.get("slug"):
            return None
        raw["traded"] = bool(raw.get("fills_count"))
        raw["result"] = "pending"
        raw["net_pnl"] = None
        actions = raw.get("actions", [])
        raw["average_prices"] = _average_prices(actions)
        with _LIVE_CACHE_LOCK:
            _LIVE_CACHE["key"] = cache_key
            _LIVE_CACHE["data"] = raw
        return dict(raw)
    except (OSError, ValueError, json.JSONDecodeError):
        return None


def _get_cached_storage(max_age_s: float = 30.0, force: bool = False) -> dict:
    now = time.time()
    min_refresh_s = 10.0 if force else max_age_s
    with _STORAGE_LOCK:
        if _STORAGE_CACHE["data"] is not None and (now - _STORAGE_CACHE["t"]) < min_refresh_s:
            return dict(_STORAGE_CACHE["data"])
    data = get_storage_breakdown()
    with _STORAGE_LOCK:
        _STORAGE_CACHE["t"] = now
        _STORAGE_CACHE["data"] = data
    return dict(data)


def _read_host_memory() -> dict:
    """Read host RAM & Swap usage without external dependencies (Linux + Windows)."""
    out = {
        "mem_total_mb": None,
        "mem_used_mb": None,
        "mem_used_pct": None,
        "swap_total_mb": None,
        "swap_used_mb": None,
        "swap_used_pct": None,
    }
    try:
        if sys.platform.startswith("linux") and Path("/proc/meminfo").exists():
            kv = {}
            for ln in Path("/proc/meminfo").read_text(encoding="utf-8", errors="ignore").splitlines():
                parts = ln.split(":")
                if len(parts) == 2:
                    nums = parts[1].strip().split()
                    if nums and nums[0].isdigit():
                        kv[parts[0].strip()] = int(nums[0])  # KiB
            mt = kv.get("MemTotal", 0)
            ma = kv.get("MemAvailable", kv.get("MemFree", 0))
            st = kv.get("SwapTotal", 0)
            sf = kv.get("SwapFree", 0)
            if mt > 0:
                mu = max(0, mt - ma)
                out["mem_total_mb"] = round(mt / 1024.0, 1)
                out["mem_used_mb"] = round(mu / 1024.0, 1)
                out["mem_used_pct"] = round((mu / mt) * 100.0, 1)
            if st > 0:
                su = max(0, st - sf)
                out["swap_total_mb"] = round(st / 1024.0, 1)
                out["swap_used_mb"] = round(su / 1024.0, 1)
                out["swap_used_pct"] = round((su / st) * 100.0, 1)
            else:
                out["swap_total_mb"] = 0.0
                out["swap_used_mb"] = 0.0
                out["swap_used_pct"] = 0.0
        elif sys.platform == "win32":
            import ctypes

            class _MEMORYSTATUSEX(ctypes.Structure):
                _fields_ = [
                    ("dwLength", ctypes.c_ulong),
                    ("dwMemoryLoad", ctypes.c_ulong),
                    ("ullTotalPhys", ctypes.c_ulonglong),
                    ("ullAvailPhys", ctypes.c_ulonglong),
                    ("ullTotalPageFile", ctypes.c_ulonglong),
                    ("ullAvailPageFile", ctypes.c_ulonglong),
                    ("ullTotalVirtual", ctypes.c_ulonglong),
                    ("ullAvailVirtual", ctypes.c_ulonglong),
                    ("ullAvailExtendedVirtual", ctypes.c_ulonglong),
                ]

            ms = _MEMORYSTATUSEX()
            ms.dwLength = ctypes.sizeof(_MEMORYSTATUSEX)
            if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(ms)):
                mb = 1024.0 * 1024.0
                mt = ms.ullTotalPhys / mb
                mu = (ms.ullTotalPhys - ms.ullAvailPhys) / mb
                out["mem_total_mb"] = round(mt, 1)
                out["mem_used_mb"] = round(mu, 1)
                out["mem_used_pct"] = round((mu / mt) * 100.0, 1) if mt > 0 else 0.0
                pf_tot = max(0.0, (ms.ullTotalPageFile - ms.ullTotalPhys) / mb)
                pf_used = max(0.0, ((ms.ullTotalPageFile - ms.ullAvailPageFile) - (ms.ullTotalPhys - ms.ullAvailPhys)) / mb)
                out["swap_total_mb"] = round(pf_tot, 1)
                out["swap_used_mb"] = round(min(pf_tot, pf_used), 1)
                out["swap_used_pct"] = round((min(pf_tot, pf_used) / pf_tot) * 100.0, 1) if pf_tot > 0 else 0.0
    except Exception:
        pass
    return out


def _get_system_status(active=None, force_storage: bool = False) -> dict:
    """Collect cross-platform server health, disk, memory, and pipeline heartbeat status."""
    now = time.time()
    mem = _read_host_memory()

    disk_total_gb = disk_used_gb = disk_free_gb = disk_used_pct = None
    try:
        du = shutil.disk_usage(config.DATA_DIR)
        gb = 1024.0 ** 3
        disk_total_gb = round(du.total / gb, 2)
        disk_used_gb = round(du.used / gb, 2)
        disk_free_gb = round(du.free / gb, 2)
        disk_used_pct = round((du.used / du.total) * 100.0, 1) if du.total > 0 else 0.0
    except Exception:
        pass

    load_1m = load_5m = None
    try:
        if hasattr(os, "getloadavg"):
            l1, l5, _ = os.getloadavg()
            load_1m = round(l1, 2)
            load_5m = round(l5, 2)
    except OSError:
        pass

    uptime_s = round(max(0.0, now - _SERVER_START_T), 1)
    host_uptime_s = None
    try:
        if sys.platform.startswith("linux") and Path("/proc/uptime").exists():
            raw_up = Path("/proc/uptime").read_text(encoding="utf-8").split()[0]
            host_uptime_s = round(float(raw_up), 1)
    except Exception:
        pass

    pipe_pid = None
    pipe_running = False
    try:
        if PID_FILE.exists():
            pid_val = int(PID_FILE.read_text(encoding="utf-8").strip())
            pipe_pid = pid_val
            pipe_running = bool(is_pid_running(pid_val) or pid_val == os.getpid())
    except Exception:
        pass

    live_data = active if active is not None else _read_live()
    hb_age = None
    if live_data and live_data.get("now"):
        hb_age = round(max(0.0, now - _num(live_data.get("now"))), 1)

    if hb_age is not None and hb_age <= 15.0:
        svc_status = "online"
    elif pipe_running and (hb_age is None or hb_age <= 60.0):
        svc_status = "lagging"
    else:
        svc_status = "offline"

    storage = _get_cached_storage(force=force_storage)
    guard = get_disk_guard_state()
    guard["raw_recording_allowed"] = is_raw_recording_allowed()
    return {
        "service_status": svc_status,
        "pipeline_running": pipe_running,
        "pipeline_pid": pipe_pid,
        "heartbeat_age_s": hb_age,
        "web_uptime_s": uptime_s,
        "host_uptime_s": host_uptime_s,
        "cpu_count": os.cpu_count() or 1,
        "load_1m": load_1m,
        "load_5m": load_5m,
        "platform": platform.system(),
        "disk_total_gb": disk_total_gb,
        "disk_used_gb": disk_used_gb,
        "disk_free_gb": disk_free_gb,
        "disk_used_pct": disk_used_pct,
        "storage": storage,
        "disk_guard": guard,
        "retention": {
            "record_raw_market": bool(config.PARAMS.get("RECORD_RAW_MARKET", True)),
            "market_days": int(config.PARAMS.get("MARKET_RETENTION_DAYS", 3)),
            "replay_days": int(config.PARAMS.get("WINDOW_REPLAY_RETENTION_DAYS", 7)),
            "min_keep_replays": int(config.PARAMS.get("MIN_KEEP_REPLAY_FILES", 30)),
            "log_days": int(config.PARAMS.get("RUNTIME_LOG_RETENTION_DAYS", 7)),
            "cleanup_interval_s": float(config.PARAMS.get("CLEANUP_INTERVAL_S", 1800.0)),
            "max_data_dir_mb": float(config.PARAMS.get("MAX_DATA_DIR_MB", 4096.0)),
            "min_free_disk_gb": float(config.PARAMS.get("MIN_FREE_DISK_GB", 3.0)),
            "disk_soft_limit_pct": float(config.PARAMS.get("DISK_SOFT_LIMIT_PCT", 75.0)),
            "disk_hard_limit_pct": float(config.PARAMS.get("DISK_HARD_LIMIT_PCT", 85.0)),
            "disk_critical_pause_pct": float(config.PARAMS.get("DISK_CRITICAL_PAUSE_PCT", 93.0)),
        },
        **mem,
    }


def _display_tz() -> datetime.timezone:
    """Return display timezone (defaults to UTC+8 Beijing time for consistent daily stats)."""
    try:
        offset_h = float(os.environ.get("PM_TZ_OFFSET_HOURS", "8"))
    except ValueError:
        offset_h = 8.0
    return datetime.timezone(datetime.timedelta(hours=offset_h))


def _compute_daily_summary(traded_records: list, max_days: int = 14) -> tuple:
    """Aggregate traded rounds by calendar day in display timezone (UTC+8 default)."""
    tz = _display_tz()
    today_key = datetime.datetime.now(tz).strftime("%Y-%m-%d")
    daily_map = {}
    for w in traded_records:
        ts = _num(w.get("end", w.get("start")))
        day_k = datetime.datetime.fromtimestamp(ts, tz).strftime("%Y-%m-%d") if ts > 0 else today_key
        b = daily_map.setdefault(day_k, {"date": day_k, "pnl": 0.0, "traded": 0, "wins": 0, "losses": 0})
        p = _num(w.get("net_pnl"))
        b["pnl"] = round(b["pnl"] + p, 4)
        b["traded"] += 1
        if p > 1e-9:
            b["wins"] += 1
        elif p < -1e-9:
            b["losses"] += 1
    daily_summary = [daily_map[k] for k in sorted(daily_map.keys(), reverse=True)[:max_days]]
    today_bucket = daily_map.get(today_key, {"pnl": 0.0, "traded": 0, "wins": 0, "losses": 0})
    return today_key, today_bucket, daily_summary


class _AuthRateLimiter:
    """Sliding-window brute-force protection for HTTP Basic Auth."""

    def __init__(self, max_failures: int = 10, window_s: float = 300.0, ban_s: float = 900.0):
        self.max_failures = max_failures
        self.window_s = window_s
        self.ban_s = ban_s
        self._lock = threading.Lock()
        self._fails = {}     # ip -> deque[monotonic_ts]
        self._banned = {}    # ip -> unban_monotonic_ts
        self._last_log = {}  # ip -> monotonic_ts

    def check_banned(self, ip: str, now: float = None) -> float:
        """Return remaining ban seconds (>0 if banned), else 0.0."""
        t = time.monotonic() if now is None else float(now)
        with self._lock:
            until = self._banned.get(ip, 0.0)
            if until > t:
                return round(until - t, 1)
            if until > 0.0:
                self._banned.pop(ip, None)
            return 0.0

    def record_failure(self, ip: str, now: float = None) -> float:
        """Record one auth failure; returns ban duration (>0) if threshold crossed."""
        t = time.monotonic() if now is None else float(now)
        should_log = False
        ban_left = 0.0
        with self._lock:
            q = self._fails.setdefault(ip, deque())
            cutoff = t - self.window_s
            while q and q[0] < cutoff:
                q.popleft()
            q.append(t)
            if len(q) >= self.max_failures:
                self._banned[ip] = t + self.ban_s
                q.clear()
                ban_left = self.ban_s
                should_log = True
            elif (t - self._last_log.get(ip, 0.0)) >= 10.0:
                self._last_log[ip] = t
                should_log = True
            # Cap map size against spoofed-source floods
            if len(self._fails) > 2048:
                self._fails.pop(next(iter(self._fails)), None)
            if len(self._banned) > 2048:
                self._banned.pop(next(iter(self._banned)), None)
            if len(self._last_log) > 2048:
                self._last_log.pop(next(iter(self._last_log)), None)
        if should_log:
            if ban_left > 0:
                print(f"[WebAuth] BANNED {ip} for {int(ban_left)}s after {self.max_failures} failed login attempts.")
            else:
                print(f"[WebAuth] Failed Basic Auth attempt from {ip}.")
        return ban_left

    def record_success(self, ip: str):
        with self._lock:
            self._fails.pop(ip, None)
            self._banned.pop(ip, None)
            self._last_log.pop(ip, None)


_AUTH_LIMITER = _AuthRateLimiter()


def _check_basic_auth(auth_header: str) -> bool:
    """Validate optional HTTP Basic Auth when PM_WEB_PASS is configured."""
    expected_pass = os.environ.get("PM_WEB_PASS", "")
    if not expected_pass:
        return True
    expected_user = os.environ.get("PM_WEB_USER", "admin")
    if not auth_header or not auth_header.startswith("Basic "):
        return False
    try:
        decoded = base64.b64decode(auth_header[6:].strip()).decode("utf-8")
        user, pwd = decoded.split(":", 1)
    except Exception:
        return False
    return hmac.compare_digest(user, expected_user) and hmac.compare_digest(pwd, expected_pass)


class _HardenedHTTPServer(ThreadingHTTPServer):
    """ThreadingHTTPServer with bounded concurrency and scanner-disconnect noise suppression."""
    request_queue_size = 32
    daemon_threads = True
    max_concurrent_requests = 16

    def __init__(self, *args, **kwargs):
        self._req_sem = threading.BoundedSemaphore(self.max_concurrent_requests)
        super().__init__(*args, **kwargs)

    def process_request(self, request, client_address):
        if not self._req_sem.acquire(blocking=False):
            try:
                # Never let a zero-window scanner block the main accept() loop on sendall()
                request.settimeout(0.5)
                request.sendall(
                    b"HTTP/1.1 503 Service Unavailable\r\n"
                    b"Content-Type: text/plain; charset=utf-8\r\n"
                    b"Content-Length: 11\r\n"
                    b"Connection: close\r\n\r\nServer busy"
                )
            except OSError:
                pass
            self.shutdown_request(request)
            return
        try:
            super().process_request(request, client_address)
        except Exception:
            self._req_sem.release()
            raise

    def process_request_thread(self, request, client_address):
        try:
            super().process_request_thread(request, client_address)
        finally:
            self._req_sem.release()

    def handle_error(self, request, client_address):
        exc = sys.exc_info()[1]
        if isinstance(exc, (ConnectionResetError, BrokenPipeError, TimeoutError, OSError)):
            return
        super().handle_error(request, client_address)


class QuantHandler(BaseHTTPRequestHandler):
    # Prevent Slowloris / public port-scanner idle sockets from leaking worker threads
    timeout = 10

    def log_message(self, format, *args):
        pass

    def end_headers(self):
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "same-origin")
        super().end_headers()

    def _client_ip(self) -> str:
        peer_ip = (self.client_address[0] if self.client_address else "") or "unknown"
        # Trust forwarding headers ONLY when connection originates from local reverse proxy (Caddy/Nginx)
        if peer_ip in ("127.0.0.1", "::1"):
            # Only trust X-Real-IP when explicitly enabled (e.g. Caddy forced overwrite) to prevent header spoofing
            if os.environ.get("PM_TRUST_X_REAL_IP", "").strip() in ("1", "true", "yes"):
                real_ip = (self.headers.get("X-Real-IP") or "").strip()
                if real_ip:
                    return real_ip
            xff = (self.headers.get("X-Forwarded-For") or "").strip()
            if xff:
                # 取最右侧由本地反代追加的真实来源 IP，防止客户端伪造左侧 XFF 绕过防爆破
                return xff.split(",")[-1].strip() or peer_ip
        return peer_ip

    def _require_auth(self) -> bool:
        expected_pass = os.environ.get("PM_WEB_PASS", "")
        if not expected_pass:
            return True
        ip = self._client_ip()
        ban_left = _AUTH_LIMITER.check_banned(ip)
        if ban_left > 0:
            body = b"Too Many Requests"
            self.send_response(429)
            self.send_header("Retry-After", str(max(1, int(math.ceil(ban_left)))))
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return False
        auth_hdr = self.headers.get("Authorization", "")
        if _check_basic_auth(auth_hdr):
            _AUTH_LIMITER.record_success(ip)
            return True
        # Only count requests that actually attempted credentials against brute-force ban;
        # initial browser challenges (no Authorization header) must not lock out legitimate users.
        if auth_hdr.strip():
            ban_now = _AUTH_LIMITER.record_failure(ip)
            if ban_now > 0:
                body = b"Too Many Requests"
                self.send_response(429)
                self.send_header("Retry-After", str(max(1, int(math.ceil(ban_now)))))
                self.send_header("Content-Type", "text/plain; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return False
        body = b"Unauthorized"
        self.send_response(401)
        self.send_header("WWW-Authenticate", 'Basic realm="PM-Quant"')
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)
        return False

    def _send_json_bytes(self, body: bytes, status: int = 200, gz_body: bytes = None):
        accept_enc = (self.headers.get("Accept-Encoding") or "").lower()
        use_gzip = "gzip" in accept_enc and len(body) > 1024
        payload = (gz_body if gz_body is not None else gzip.compress(body, compresslevel=5)) if use_gzip else body
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(payload)))
        self.send_header("Cache-Control", "no-cache, no-store, must-revalidate")
        self.send_header("Vary", "Accept-Encoding")
        if use_gzip:
            self.send_header("Content-Encoding", "gzip")
        self.end_headers()
        self.wfile.write(payload)

    def send_json(self, data, status=200):
        body = json.dumps(data, ensure_ascii=False).encode("utf-8")
        self._send_json_bytes(body, status=status)

    def _check_same_origin(self) -> bool:
        """CSRF protection for mutating POST endpoints across Origin, Referer, and Sec-Fetch-Site."""
        host = (self.headers.get("Host") or "").strip().lower()
        sec_fetch = (self.headers.get("Sec-Fetch-Site") or "").strip().lower()
        if sec_fetch and sec_fetch not in ("same-origin", "same-site", "none"):
            return False
        origin = (self.headers.get("Origin") or "").strip()
        if origin:
            if not host:
                return False
            try:
                return (urlparse(origin).netloc or "").lower() == host
            except Exception:
                return False
        referer = (self.headers.get("Referer") or "").strip()
        if referer:
            if not host:
                return False
            try:
                return (urlparse(referer).netloc or "").lower() == host
            except Exception:
                return False
        return True

    def do_POST(self):
        global _LAST_MANUAL_CLEANUP_MONO
        if not self._require_auth():
            return
        if not self._check_same_origin():
            self.send_json({"error": "Cross-origin POST rejected"}, status=403)
            return
        parsed = urlparse(self.path)
        if parsed.path == "/api/cleanup":
            now_m = time.monotonic()
            with _CLEANUP_API_LOCK:
                if _LAST_MANUAL_CLEANUP_MONO > 0.0 and (now_m - _LAST_MANUAL_CLEANUP_MONO) < 30.0:
                    self.send_json(
                        {"error": "Cleanup cooldown active, retry in 30s", "system": _get_system_status()},
                        status=429,
                    )
                    return
                _LAST_MANUAL_CLEANUP_MONO = now_m
            res = cleanup_old_data()
            sys_state = _get_system_status(force_storage=True)
            self.send_json({"cleanup": res, "system": sys_state})
        else:
            self.send_json({"error": "Not found"}, status=404)

    def do_GET(self):
        parsed = urlparse(self.path)
        path = parsed.path

        # Unauthenticated minimal liveness probe for external monitors (UptimeRobot / Healthchecks).
        # Exposes NO PnL, positions, or internals; returns 503 if heartbeat stale > 60s or API schema paused.
        if path == "/healthz":
            live_data = _read_live()
            hb_age = None
            if live_data and live_data.get("now"):
                hb_age = round(max(0.0, time.time() - _num(live_data.get("now"))), 1)
            api_guard = (live_data.get("api_schema_guard") or {}) if isinstance(live_data, dict) else {}
            api_paused = bool(api_guard.get("paused", False))
            healthy = (hb_age is not None and hb_age <= 60.0 and not api_paused)
            status_str = "paused_api_changed" if api_paused else ("ok" if healthy else "offline")
            payload = {
                "status": status_str,
                "heartbeat_age_s": hb_age,
            }
            if api_paused:
                payload["api_source"] = str(api_guard.get("source") or "")
            self.send_json(payload, status=200 if healthy else 503)
            return

        if not self._require_auth():
            return

        if path == "/api/fx":
            qs = parse_qs(parsed.query)
            force_fx = qs.get("refresh", ["0"])[0] in ("1", "true", "yes")
            if force_fx:
                now_fx_m = time.monotonic()
                with _FX_CACHE_LOCK:
                    last_f = float(_FX_CACHE.get("last_http_force_mono", 0.0) or 0.0)
                    if last_f > 0.0 and (now_fx_m - last_f) < 15.0:
                        force_fx = False
                    else:
                        _FX_CACHE["last_http_force_mono"] = now_fx_m
            self.send_json(_get_usd_cny_fx(force_refresh=force_fx))
            return

        if path == "/api/health":
            live_data = _read_live()
            hb_age = round(max(0.0, time.time() - _num(live_data.get("now"))), 1) if (live_data and live_data.get("now")) else None
            self.send_json({
                "status": "ok",
                "service_status": "online" if (hb_age is not None and hb_age <= 15.0) else ("lagging" if (hb_age is not None and hb_age <= 60.0) else "offline"),
                "heartbeat_age_s": hb_age,
                "batch_id": config.BATCH_ID,
                "time": time.time(),
            })
        elif path == "/api/system":
            qs = parse_qs(parsed.query)
            force = qs.get("refresh", ["0"])[0] in ("1", "true", "yes")
            self.send_json(_get_system_status(force_storage=force))
        elif path == "/api/batches":
            available = (
                sorted([
                    d.name for d in config.LEDGERS_DIR.iterdir()
                    if d.is_dir()
                    and not d.name.startswith(".")
                    and "_archive_" not in d.name
                    and (d.name.startswith(("v", "s")) or (d / "summary.jsonl").exists() or (d / "live.json").exists())
                ])
                if config.LEDGERS_DIR.exists() else []
            )
            self.send_json({"batches": available, "current_batch": config.BATCH_ID})
        elif path == "/api/live":
            active = _read_live()
            feats = _strategy_features()
            if active:
                payload = dict(active, server_time=time.time(), strategy_features=feats)
            else:
                payload = {
                    "status": "idle",
                    "batch_id": config.BATCH_ID,
                    "server_time": time.time(),
                    "strategy_features": feats,
                    "message": "当前没有进行中的轮次",
                }
            self.send_json(payload)
        elif path == "/api/window":
            qs = parse_qs(parsed.query)
            slug = qs.get("slug", [""])[0]
            target_batch = qs.get("batch", [config.BATCH_ID])[0]
            ledger_dir = _resolve_ledger_dir(target_batch)
            if not _is_safe_segment(slug) or ledger_dir is None:
                self.send_json({"error": "Invalid slug or batch"}, status=400)
                return
            detail = _read_detail(ledger_dir, slug)
            summary_file = ledger_dir / "summary.jsonl"
            rec = _lookup_summary_record(summary_file, slug)
            if not detail:
                active = _read_live() if target_batch == config.BATCH_ID else None
                if active and active.get("slug") == slug:
                    detail = dict(active)
                elif rec:
                    detail = dict(rec)
                    detail["archive_pruned"] = True
                    detail.setdefault("actions", [])
                    detail.setdefault("fills", [])
                    detail.setdefault("price_history", [])
                else:
                    self.send_json({"error": "Window not found"}, status=404)
                    return
            else:
                detail = dict(detail)
            # Authoritative tail-first O(1)-RAM overlay from summary.jsonl guarantees 100% consistency
            if rec:
                for key in ("open_px", "close_px", "winner", "winner_source", "proceeds", "net_pnl", "result", "traded"):
                    if rec.get(key) is not None:
                        detail[key] = rec[key]

            # Enrich actions with decisions reasons and micro-prices
            raw_actions = detail.get("actions") or []
            decisions = detail.get("decisions") or []
            fills = detail.get("fills") or []
            enriched = []
            for a in raw_actions:
                item = _clean_action(a)
                t_val = item["t"]
                # Match closest decision for reason
                if not item.get("reason") and decisions:
                    closest_d = min(decisions, key=lambda d: abs(_num(d.get("t")) - t_val), default=None)
                    if closest_d and abs(_num(closest_d.get("t")) - t_val) < 2.0:
                        item["reason"] = closest_d.get("reason", "")
                # Match closest fill for micro prices (only for actual executed fills)
                if item.get("action") in ("fill", "taker_partial") and (item.get("poly_up") is None or item.get("spot_price") is None) and fills:
                    closest_f = min(fills, key=lambda f: abs(_num(f.get("t")) - t_val), default=None)
                    if closest_f and abs(_num(closest_f.get("t")) - t_val) < 2.0:
                        for k in ("poly_up", "poly_down", "spot_price", "tau_s"):
                            if closest_f.get(k) is not None:
                                item[k] = closest_f[k]
                enriched.append(item)
            detail["actions"] = enriched
            self.send_json(detail)
        elif path == "/api/records":
            qs = parse_qs(parsed.query)
            target_batch = qs.get("batch", [config.BATCH_ID])[0]
            ledger_dir = _resolve_ledger_dir(target_batch)
            if ledger_dir is None:
                self.send_json({"error": "Invalid batch"}, status=400)
                return
            try:
                offset = max(0, min(50000, int(qs.get("offset", ["0"])[0])))
            except ValueError:
                offset = 0
            try:
                limit = max(20, min(500, int(qs.get("limit", ["200"])[0])))
            except ValueError:
                limit = 200
            flt = str(qs.get("filter", ["all"])[0] or "all").strip().lower()
            if flt not in ("all", "traded", "win", "loss", "taker", "maker", "flip"):
                flt = "all"
            today_only = qs.get("today_only", ["0"])[0] in ("1", "true", "yes")
            date_filter = str(qs.get("date", [""])[0] or "").strip()
            if date_filter and not re.match(r"^\d{4}-\d{2}-\d{2}$", date_filter):
                date_filter = ""
            today_cal = datetime.datetime.now(_display_tz()).strftime("%Y-%m-%d")
            summary_file = ledger_dir / "summary.jsonl"
            page = _read_records_page_reverse(
                summary_file,
                ledger_dir,
                offset=offset,
                limit=limit,
                flt=flt,
                today_only=today_only,
                today_cal=today_cal,
                date_filter=date_filter,
            )
            page["batch_id"] = target_batch
            page["filter"] = flt
            page["today_only"] = today_only
            page["date"] = date_filter
            page["today_date"] = today_cal
            self.send_json(page)
        elif path == "/api/history":
            qs = parse_qs(parsed.query)
            target_batch = qs.get("batch", [config.BATCH_ID])[0]
            ledger_dir = _resolve_ledger_dir(target_batch)
            if ledger_dir is None:
                self.send_json({"error": "Invalid batch"}, status=400)
                return
            include_details = qs.get("include_details", ["0"])[0] in ("1", "true", "yes")
            max_hist_lim = 500 if include_details else 5000
            raw_limit = qs.get("limit", ["300"])[0].strip().lower()
            if raw_limit in ("0", "all"):
                record_limit = max_hist_lim
            else:
                try:
                    record_limit = max(20, min(max_hist_lim, int(raw_limit)))
                except ValueError:
                    record_limit = min(300, max_hist_lim)
            curve_range = str(qs.get("curve_range", ["all"])[0] or "all").strip().lower()
            if curve_range not in ("all", "24h", "7d", "30d"):
                curve_range = "all"
            period = str(qs.get("period", ["all"])[0] or "all").strip().lower()
            if period not in ("all", "today", "week", "month", "year"):
                period = "all"
            summary_file = ledger_dir / "summary.jsonl"
            try:
                st = summary_file.stat()
                sum_sig = (st.st_mtime_ns, st.st_size, getattr(st, "st_ino", 0))
            except OSError:
                sum_sig = (0, 0, 0)

            active = _read_live() if target_batch == config.BATCH_ID else None
            active_cost = 0.0
            active_sig = None
            if active:
                pos_up = active.get("pos_up") or {}
                pos_dn = active.get("pos_down") or {}
                active_unwind_pnl = _num(active.get("realized_unwind_pnl"))
                active_reserved = max(0.0, _num(active.get("reserved_orders_cost")))
                # 与 runner.py 的 live.json 口径保持 100% 一致：持仓净成本 + 挂单/在途冻结资金
                active_cost = round(
                    max(0.0, _num(pos_up.get("cash")) + _num(pos_dn.get("cash")) - active_unwind_pnl) + active_reserved,
                    4,
                )
                active_sig = (
                    active.get("slug"),
                    active.get("open_px"),
                    round(_num(pos_up.get("shares")), 4),
                    round(_num(pos_dn.get("shares")), 4),
                    active_cost,
                    round(active_reserved, 4),
                    round(active_unwind_pnl, 4),
                    int(active.get("fills_count") or 0),
                    len(active.get("actions") or []),
                )
            available_batches = (
                tuple(sorted([
                    d.name for d in config.LEDGERS_DIR.iterdir()
                    if d.is_dir()
                    and not d.name.startswith(".")
                    and "_archive_" not in d.name
                    and (d.name.startswith(("v", "s")) or (d / "summary.jsonl").exists() or (d / "live.json").exists())
                ]))
                if config.LEDGERS_DIR.exists() else ()
            )
            today_cal = datetime.datetime.now(_display_tz()).strftime("%Y-%m-%d")
            feats = _strategy_features()
            feats_sig = tuple(sorted(feats.items()))
            # Bucket time to 60s for sliding 24h/7d/30d curve windows, and 300s for 24h difficulty slots
            now_ref_ts = time.time()
            range_time_bucket = int(now_ref_ts // 60) if curve_range != "all" else int(now_ref_ts // 300)
            hist_cache_key = (
                target_batch, include_details, record_limit, curve_range, period, range_time_bucket,
                sum_sig, active_sig, available_batches, today_cal, feats_sig,
            )
            if not include_details:
                with _HISTORY_CACHE_LOCK:
                    cached_pair = _HISTORY_CACHE.get(hist_cache_key)
                    if cached_pair is not None:
                        _HISTORY_CACHE.move_to_end(hist_cache_key)
                        self._send_json_bytes(cached_pair[0], gz_body=cached_pair[1])
                        return

            # 增量聚合（纯追加 O(1) 读尾 / 尾部对账 128KB 断点重扫），避免 1 年 10 万行反复全扫与 OOM
            agg = _get_or_update_ledger_agg(target_batch, ledger_dir, summary_file, sum_sig, today_cal)

            total_rounds = agg["total_rounds"]
            total_pnl = agg["total_pnl"]
            total_won = agg["total_won"]
            total_lost = agg["total_lost"]
            turnover = agg["turnover"]
            wins = agg["wins"]
            losses = agg["losses"]
            flats = agg["flats"]
            paired_rounds = agg["paired_rounds"]
            total_fills = agg["total_fills"]
            peak_pnl = agg["peak_pnl"]
            max_drawdown = agg["max_drawdown"]
            count = agg["count"]
            regime_stats = agg["regime_stats"]
            daily_summary = agg["daily_summary"]
            today_bucket = agg["today_bucket"]
            if record_limit <= len(agg["rev_recent"]):
                page_records = agg["rev_recent"][:record_limit]
            else:
                page_records = _read_records_page_reverse(
                    summary_file, ledger_dir, offset=0, limit=record_limit, flt="all", today_only=False, today_cal=today_cal
                )["records"]
            eff_range, curve_compact, curve_peak_pnl, curve_max_dd, curve_base_pnl = _build_curve_view(
                agg["equity_curve_raw"], curve_range, now_ref_ts
            )
            last_rec_end = float(agg.get("last_end_ts") or 0.0)
            diff_anchor_ts = (
                now_ref_ts
                if (target_batch == config.BATCH_ID or last_rec_end <= 0 or (now_ref_ts - last_rec_end) <= 86400.0)
                else last_rec_end
            )
            market_difficulty_24h = _build_market_difficulty_24h(
                agg["rev_recent"], diff_anchor_ts, _display_tz(), ledger_dir=ledger_dir
            )
            today_key = today_cal

            if include_details:
                latest = agg["rev_recent"][:20]
                rounds = [
                    _public_round(w, _read_detail(ledger_dir, w.get("slug", "")))
                    for w in latest
                ]
            else:
                rounds = list(agg["base_rounds_50"])
            if active and not any(r.get("slug") == active.get("slug") for r in rounds):
                rounds.insert(0, _public_round(active, active, active=True))

            decisive = wins + losses
            win_rate = round((wins / decisive) * 100.0, 1) if decisive else 0.0

            INITIAL_CAPITAL = float(config.PARAMS.get("INITIAL_CAPITAL_USD", 100.0))
            daily_map_all = agg.get("daily_map_all") or {}
            period_reports = _build_period_reports(daily_map_all, INITIAL_CAPITAL)
            period_pack = _build_period_overview(
                daily_map_all, agg["equity_curve_raw"], period, now_ref_ts, INITIAL_CAPITAL, _display_tz()
            )
            available_capital = round(INITIAL_CAPITAL + total_pnl, 4)
            roi_pct = round((total_pnl / INITIAL_CAPITAL) * 100.0, 2)
            turnover_roi_pct = round((total_pnl / turnover) * 100.0, 2) if turnover > 1e-4 else 0.0

            free_capital = round(max(0.0, available_capital - active_cost), 4)

            exp_start_ts = float(agg.get("first_start_ts") or 0.0)
            if exp_start_ts <= 0 and active:
                exp_start_ts = _num(active.get("start"))
            if exp_start_ts > 0:
                end_ref_ts = now_ref_ts if (active and active.get("slug")) else max(float(agg.get("last_end_ts") or 0.0), exp_start_ts)
                elapsed_s = max(0.0, end_ref_ts - exp_start_ts)
            else:
                elapsed_s = 0.0
            elapsed_h = elapsed_s / 3600.0
            if exp_start_ts > 0 and count > 0:
                eff_h = max(1.0, elapsed_h)
                hourly_pnl = round(total_pnl / eff_h, 4)
                hourly_projected = elapsed_h < 1.0
                if elapsed_h >= 24.0:
                    daily_pnl = round(total_pnl / (elapsed_h / 24.0), 4)
                    daily_projected = False
                else:
                    daily_pnl = round(hourly_pnl * 24.0, 4)
                    daily_projected = True
            else:
                hourly_pnl = 0.0
                daily_pnl = 0.0
                hourly_projected = True
                daily_projected = True

            payload_obj = {
                "batch_id": target_batch,
                "current_batch": config.BATCH_ID,
                "available_batches": list(available_batches),
                "initial_capital": INITIAL_CAPITAL,
                "available_capital": available_capital,
                "active_cost": active_cost,
                "free_capital": free_capital,
                "roi_pct": roi_pct,
                "turnover_roi_pct": turnover_roi_pct,
                "total_pnl": round(total_pnl, 4),
                "peak_pnl": round(peak_pnl, 4),
                "max_drawdown": round(max_drawdown, 4),
                "curve_range": eff_range,
                "curve_peak_pnl": curve_peak_pnl,
                "curve_max_drawdown": curve_max_dd,
                "curve_base_pnl": curve_base_pnl,
                "total_won": round(total_won, 4),
                "total_lost": round(total_lost, 4),
                "today_date": today_key,
                "today_pnl": round(today_bucket["pnl"], 4),
                "today_traded": today_bucket["traded"],
                "today_wins": today_bucket["wins"],
                "today_losses": today_bucket["losses"],
                "daily_summary": daily_summary,
                "turnover": round(turnover, 4),
                "win_rate": win_rate,
                "win_rate_all": round((wins / count) * 100, 1) if count else 0.0,
                "avg_pnl": round(total_pnl / count, 4) if count else 0.0,
                "avg_win": round(total_won / wins, 4) if wins else 0.0,
                "avg_loss": round(total_lost / losses, 4) if losses else 0.0,
                "wins": wins,
                "losses": losses,
                "flats": flats,
                "traded_rounds": count,
                "paired_rounds": paired_rounds,
                "total_fills": total_fills,
                "total_rounds": total_rounds,
                "records_total": total_rounds,
                "records_truncated": total_rounds > len(page_records),
                "equity_curve": curve_compact,
                "records": page_records,
                "rounds": rounds,
                "regime_stats": regime_stats,
                "brier_count": agg.get("brier_count", 0),
                "brier_model": agg.get("brier_model"),
                "brier_market": agg.get("brier_market"),
                "execution_breakdown": agg.get("execution_breakdown") or {},
                "strategy_features": feats,
                "experiment_start_ts": exp_start_ts if exp_start_ts > 0 else None,
                "elapsed_seconds": round(elapsed_s, 1),
                "elapsed_hours": round(elapsed_h, 2),
                "hourly_pnl": hourly_pnl,
                "hourly_projected": hourly_projected,
                "daily_pnl": daily_pnl,
                "daily_projected": daily_projected,
                "pnl_trend": agg.get("pnl_trend", "pending"),
                "trend_slope": agg.get("trend_slope", 0.0),
                "market_difficulty_24h": market_difficulty_24h,
                "period": period_pack["period"],
                "period_label": period_pack["period_label"],
                "period_metrics": period_pack["metrics"],
                "period_reports": period_reports,
            }
            raw_bytes = json.dumps(payload_obj, ensure_ascii=False).encode("utf-8")
            gz_bytes = gzip.compress(raw_bytes, compresslevel=5) if len(raw_bytes) > 1024 else None
            if not include_details:
                with _HISTORY_CACHE_LOCK:
                    _HISTORY_CACHE[hist_cache_key] = (raw_bytes, gz_bytes)
                    _HISTORY_CACHE.move_to_end(hist_cache_key)
                    while len(_HISTORY_CACHE) > _HISTORY_CACHE_MAX_ENTRIES:
                        _HISTORY_CACHE.popitem(last=False)
            self._send_json_bytes(raw_bytes, gz_body=gz_bytes)
        else:
            rel_path = path.lstrip("/")
            if rel_path.startswith("static/"):
                rel_path = rel_path[len("static/"):]
            if rel_path in ("m", "m/", "mobile", "mobile/"):
                self.send_response(302)
                self.send_header("Location", "/")
                self.end_headers()
                return
            if not rel_path or rel_path == "index.html":
                file_path = STATIC_DIR / "index.html"
            else:
                file_path = STATIC_DIR / rel_path

            try:
                file_path = file_path.resolve()
                file_path.relative_to(STATIC_DIR.resolve())
            except (ValueError, OSError):
                self.send_error(403)
                return

            if file_path.exists() and file_path.is_file():
                try:
                    st = file_path.stat()
                except OSError:
                    self.send_error(404)
                    return
                etag = f'W/"{st.st_mtime_ns:x}-{st.st_size:x}"'
                if self.headers.get("If-None-Match") == etag:
                    self.send_response(304)
                    self.send_header("ETag", etag)
                    self.send_header("Cache-Control", "no-cache")
                    self.end_headers()
                    return
                mime, _ = mimetypes.guess_type(str(file_path))
                mime = mime or "application/octet-stream"
                cache_key = (str(file_path), st.st_mtime_ns, st.st_size)
                with _STATIC_CACHE_LOCK:
                    cached_st = _STATIC_CACHE.get(cache_key)
                    if cached_st is not None:
                        _STATIC_CACHE.move_to_end(cache_key)
                if cached_st is None:
                    raw_body = file_path.read_bytes()
                    is_compressible = len(raw_body) > 1024 and (
                        "text" in mime or "javascript" in mime or "json" in mime or "svg" in mime or "css" in mime
                    )
                    gz_body = gzip.compress(raw_body, compresslevel=5) if is_compressible else None
                    cached_st = (raw_body, gz_body)
                    with _STATIC_CACHE_LOCK:
                        _STATIC_CACHE[cache_key] = cached_st
                        _STATIC_CACHE.move_to_end(cache_key)
                        while len(_STATIC_CACHE) > _STATIC_CACHE_MAX_ENTRIES:
                            _STATIC_CACHE.popitem(last=False)
                raw_body, gz_body = cached_st
                accept_enc = (self.headers.get("Accept-Encoding") or "").lower()
                use_gzip = gz_body is not None and "gzip" in accept_enc
                payload = gz_body if use_gzip else raw_body
                self.send_response(200)
                self.send_header("Content-Type", f"{mime}; charset=utf-8" if "text" in mime or "javascript" in mime else mime)
                self.send_header("Content-Length", str(len(payload)))
                self.send_header("ETag", etag)
                self.send_header("Cache-Control", "no-cache")
                self.send_header("Vary", "Accept-Encoding")
                if use_gzip:
                    self.send_header("Content-Encoding", "gzip")
                self.end_headers()
                self.wfile.write(payload)
            else:
                self.send_error(404)


def _resolve_bind_host(host=None) -> str:
    if host:
        return str(host)
    return os.environ.get("PM_WEB_HOST", "127.0.0.1").strip() or "127.0.0.1"


def _validate_bind_security(bind_host: str):
    """拒绝弱密码/占位密码，且在非回环地址或 PM_REQUIRE_AUTH=1 时强制要求配置强密码。"""
    pwd = os.environ.get("PM_WEB_PASS", "").strip()
    require_auth = (
        bind_host not in ("127.0.0.1", "localhost", "::1")
        or os.environ.get("PM_REQUIRE_AUTH", "").strip().lower() in ("1", "true", "yes")
    )
    if require_auth and not pwd:
        raise RuntimeError(
            f"Refusing to start dashboard on '{bind_host}' without PM_WEB_PASS configured. "
            f"Set a strong PM_WEB_PASS (>= 8 chars) in /etc/pm-quant.env."
        )
    if pwd and (len(pwd) < 8 or pwd.lower() in _WEAK_PASSWORDS):
        raise RuntimeError(
            f"Refusing to start dashboard on '{bind_host}' with a weak/placeholder PM_WEB_PASS. "
            f"Use a strong password (>= 8 chars, not a default placeholder)."
        )


def start_server_in_background(port=8900, host=None):
    """Start investor dashboard HTTP server in a daemon background thread."""
    bind_host = _resolve_bind_host(host)
    _validate_bind_security(bind_host)
    server_address = (bind_host, port)
    try:
        httpd = _HardenedHTTPServer(server_address, QuantHandler)
    except OSError as e:
        print(f"[Web] 端口 {port} 已被占用 ({e})，复用既有看板服务。")
        return None
    threading.Thread(target=_get_usd_cny_fx, daemon=True, name="FxWarmup").start()
    t = threading.Thread(target=httpd.serve_forever, daemon=True)
    t.start()
    return httpd


def run(port=8900, host=None):
    # Defaults to loopback-only (127.0.0.1). Set PM_WEB_HOST=0.0.0.0 and PM_WEB_PASS=...
    # on a remote server to enable password-protected mobile/remote access.
    bind_host = _resolve_bind_host(host)
    _validate_bind_security(bind_host)
    server_address = (bind_host, port)
    httpd = _HardenedHTTPServer(server_address, QuantHandler)
    threading.Thread(target=_get_usd_cny_fx, daemon=True, name="FxWarmup").start()
    disp_host = "127.0.0.1" if bind_host == "0.0.0.0" else bind_host
    auth_note = " [BasicAuth 已开启]" if os.environ.get("PM_WEB_PASS") else ""
    print(f"PM-Quant investor dashboard: http://{disp_host}:{port}/{auth_note}")

    def _graceful_term(_sig, _frame):
        threading.Thread(target=httpd.shutdown, daemon=True).start()

    if hasattr(signal, "SIGTERM") and threading.current_thread() is threading.main_thread():
        try:
            signal.signal(signal.SIGTERM, _graceful_term)
        except Exception:
            pass
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        print("\nServer stopped.")
        httpd.server_close()


if __name__ == "__main__":
    run(int(sys.argv[1]) if len(sys.argv) > 1 else 8900)
