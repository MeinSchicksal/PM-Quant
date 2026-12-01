"""Minimal, Hard-Guarded Polymarket CLOB Live Executor (FAK Taker Only, s1.0).

Safety-by-default design:
- Strictly disabled unless PM_LIVE_TRADING=1 (or explicit enabled=True).
- Zero import-time dependency on py-clob-client so paper mode & tests run standalone.
- Hardcoded bottom-line guardrails (persisted across restarts):
  1. Single-order notional cap: size * limit_price <= $15.0 (non-overridable ceiling),
     finite bounds checks (size >= 5.0, 0.01 <= limit_price <= 0.99, notional >= $1.00).
  2. Daily live notional cap: default $250.0 (env PM_LIVE_MAX_DAILY_NOTIONAL can only lower),
     persisted to disk using the same timezone as CircuitBreaker (PM_TZ_OFFSET_HOURS).
  3. 1-second Kill Switch: presence of data/4_runtime/KILL_SWITCH blocks all new orders.
  4. Timeout / 5xx / parse-error / uncertain-status idempotency lock: NEVER blindly retry
     on uncertain submit or ambiguous exchange response; immediately persists uncertain_halt
     AND writes KILL_SWITCH file until manually audited.
  5. Strict 6-decimal USDC.e collateral balance & allowance reconciliation (fail-closed on
     repeated errors or low balance).
  6. Rolling 20-order execution degradation guard: halts live orders if real reject rate
     > 70% or average positive fill slippage > $0.025 (persisted across restarts).
  7. Shadow comparison log: every live attempt writes a JSONL line to
     data/4_runtime/shadow_live.jsonl for honest paper-vs-live slippage/fill audit.
"""
from collections import deque
from dataclasses import dataclass
import datetime
import json
import math
import os
from pathlib import Path
import time
from typing import Any, Deque, Dict, Optional, Tuple

import config
from core.execution import taker_fee_per_share
from runtime.alerts import notify as send_alert

HARD_MAX_ORDER_NOTIONAL_USD = 15.0
HARD_MAX_DAILY_NOTIONAL_USD = 250.0
MIN_CLOB_ORDER_NOTIONAL_USD = 1.0
EXEC_DEGRADE_WINDOW = 20
EXEC_MAX_REJECT_RATE = 0.70
EXEC_MAX_AVG_SLIPPAGE = 0.025
_UNCERTAIN_ORDER_STATUSES = {"delayed", "live", "matched", "pending", "open", "submitted"}


def _exec_tz() -> datetime.timezone:
    try:
        offset_h = float(os.environ.get("PM_TZ_OFFSET_HOURS", "8"))
    except ValueError:
        offset_h = 8.0
    return datetime.timezone(datetime.timedelta(hours=offset_h))


def _parse_finite_float(val: Any) -> Optional[float]:
    """Safely parse numeric or numeric-string value; reject None, empty string, NaN, Inf."""
    if val is None or isinstance(val, bool):
        return None
    if isinstance(val, str) and not val.strip():
        return None
    try:
        f = float(val)
        return f if math.isfinite(f) else None
    except (TypeError, ValueError):
        return None


@dataclass
class LiveOrderResult:
    filled_shares: float = 0.0
    avg_price: float = 0.0
    fee_usd: Optional[float] = None
    fee_estimated: bool = False
    reject_reason: Optional[str] = None
    order_id: str = ""
    latency_ms: float = 0.0
    status: str = "rejected"  # filled / partial / rejected / uncertain / blocked
    uncertain: bool = False


def is_kill_switch_active(kill_switch_path: Optional[Path] = None) -> bool:
    """Return True if the 1-second emergency KILL_SWITCH file exists."""
    p = Path(kill_switch_path) if kill_switch_path is not None else (config.RUNTIME_DIR / "KILL_SWITCH")
    try:
        return p.exists()
    except OSError:
        return True  # Fail-safe on unexpected filesystem error


class LiveExecutor:
    """Minimal FAK Taker live executor for Polymarket CLOB."""

    def __init__(
        self,
        enabled: Optional[bool] = None,
        client: Any = None,
        kill_switch_path: Optional[Path] = None,
        shadow_log_path: Optional[Path] = None,
        state_path: Optional[Path] = None,
        max_order_notional_usd: float = HARD_MAX_ORDER_NOTIONAL_USD,
        max_daily_notional_usd: Optional[float] = None,
    ):
        if enabled is None:
            env_flag = str(os.environ.get("PM_LIVE_TRADING", "") or "").strip().lower()
            self.enabled = env_flag in ("1", "true", "yes")
        else:
            self.enabled = bool(enabled)

        self.kill_switch_path = (
            Path(kill_switch_path) if kill_switch_path is not None else (config.RUNTIME_DIR / "KILL_SWITCH")
        )
        self.shadow_log_path = (
            Path(shadow_log_path) if shadow_log_path is not None else (config.RUNTIME_DIR / "shadow_live.jsonl")
        )
        if state_path is not None:
            self.state_path = Path(state_path)
        else:
            self.state_path = self.shadow_log_path.parent / "live_guard_state.json"

        # Hardcoded ceilings can never be raised above module constants
        self.max_order_notional_usd = min(HARD_MAX_ORDER_NOTIONAL_USD, max(1.0, float(max_order_notional_usd)))
        env_daily = os.environ.get("PM_LIVE_MAX_DAILY_NOTIONAL")
        req_daily = max_daily_notional_usd
        if req_daily is None and env_daily:
            try:
                req_daily = float(env_daily)
            except ValueError:
                req_daily = HARD_MAX_DAILY_NOTIONAL_USD
        self.max_daily_notional_usd = min(
            HARD_MAX_DAILY_NOTIONAL_USD,
            max(10.0, float(req_daily if req_daily is not None else HARD_MAX_DAILY_NOTIONAL_USD)),
        )

        self._client = client
        self._token_meta: Dict[str, Dict[str, Any]] = {}
        self._daily_date: str = ""
        self._daily_notional_usd: float = 0.0
        self._recent_outcomes: Deque[Tuple[bool, Optional[float]]] = deque(maxlen=EXEC_DEGRADE_WINDOW)
        self._recent_latencies_ms: Deque[float] = deque(maxlen=EXEC_DEGRADE_WINDOW)
        self.uncertain_halt: bool = False
        self.uncertain_reason: str = ""
        self.degraded_halt: bool = False
        self.degraded_reason: str = ""
        self.balance_halt: bool = False
        self.balance_halt_reason: str = ""
        self.last_usdc_balance: Optional[float] = None
        self._balance_fail_streak: int = 0

        self._load_guard_state()

        if self.enabled and self._client is None:
            self._client = self._init_clob_client_from_env()

    def _load_guard_state(self):
        """Restore persisted daily notional and halt latches across process restarts."""
        if not self.state_path.exists():
            return
        try:
            raw = json.loads(self.state_path.read_text(encoding="utf-8"))
            if not isinstance(raw, dict):
                return
            self._daily_date = str(raw.get("daily_date") or "")
            dn = _parse_finite_float(raw.get("daily_notional_usd"))
            self._daily_notional_usd = max(0.0, dn) if dn is not None else 0.0
            self.uncertain_halt = bool(raw.get("uncertain_halt", False))
            self.uncertain_reason = str(raw.get("uncertain_reason") or "")
            self.degraded_halt = bool(raw.get("degraded_halt", False))
            self.degraded_reason = str(raw.get("degraded_reason") or "")
            for item in (raw.get("recent_outcomes") or [])[-EXEC_DEGRADE_WINDOW:]:
                if isinstance(item, (list, tuple)) and len(item) == 2:
                    self._recent_outcomes.append((bool(item[0]), _parse_finite_float(item[1])))
        except Exception:
            pass

    def _save_guard_state(self):
        """Atomically persist daily notional and halt latches to survive restarts/OOM."""
        payload = {
            "daily_date": self._daily_date,
            "daily_notional_usd": round(self._daily_notional_usd, 4),
            "uncertain_halt": self.uncertain_halt,
            "uncertain_reason": self.uncertain_reason,
            "degraded_halt": self.degraded_halt,
            "degraded_reason": self.degraded_reason,
            "recent_outcomes": [[ok, slip] for ok, slip in self._recent_outcomes],
            "updated_at": round(time.time(), 3),
        }
        try:
            self.state_path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.state_path.with_suffix(".tmp")
            with open(tmp, "w", encoding="utf-8") as fh:
                fh.write(json.dumps(payload, ensure_ascii=False))
                fh.flush()
                try:
                    os.fsync(fh.fileno())
                except OSError:
                    pass
            os.replace(tmp, self.state_path)
        except OSError:
            pass

    def _trip_uncertain_halt(self, reason: str, slug: str = "", side: str = "", order_id: str = ""):
        """Latch uncertain_halt, persist state, and drop KILL_SWITCH so restarts cannot double-buy."""
        self.uncertain_halt = True
        self.uncertain_reason = str(reason)[:180]
        self._save_guard_state()
        try:
            self.kill_switch_path.parent.mkdir(parents=True, exist_ok=True)
            self.kill_switch_path.write_text(
                f"AUTO_UNCERTAIN_HALT ts={time.time():.3f} slug={slug} side={side} order_id={order_id} reason={self.uncertain_reason}\n",
                encoding="utf-8",
            )
        except OSError:
            pass

    def _init_clob_client_from_env(self) -> Any:
        """Lazily initialize official py-clob-client from environment credentials."""
        try:
            from py_clob_client.client import ClobClient
            from py_clob_client.clob_types import ApiCreds
        except ImportError as exc:
            raise RuntimeError(
                "PM_LIVE_TRADING=1 requires py-clob-client (pip install py-clob-client)."
            ) from exc

        host = os.environ.get("PM_CLOB_HOST", "https://clob.polymarket.com").strip()
        chain_id = int(os.environ.get("PM_CHAIN_ID", "137"))
        private_key = os.environ.get("PM_PRIVATE_KEY", "").strip()
        funder = os.environ.get("PM_FUNDER_ADDRESS", "").strip() or None
        sig_type = int(os.environ.get("PM_SIGNATURE_TYPE", "0"))
        if not private_key:
            raise RuntimeError("PM_LIVE_TRADING=1 requires PM_PRIVATE_KEY in environment.")

        client = ClobClient(
            host,
            key=private_key,
            chain_id=chain_id,
            signature_type=sig_type,
            funder=funder,
        )
        api_key = os.environ.get("PM_CLOB_API_KEY", "").strip()
        api_secret = os.environ.get("PM_CLOB_API_SECRET", "").strip()
        api_pass = os.environ.get("PM_CLOB_API_PASSPHRASE", "").strip()
        if api_key and api_secret and api_pass:
            client.set_api_creds(ApiCreds(api_key=api_key, api_secret=api_secret, api_passphrase=api_pass))
        else:
            client.set_api_creds(client.create_or_derive_api_creds())
        return client

    def _reset_daily_if_needed(self, now: float):
        day = datetime.datetime.fromtimestamp(now, tz=_exec_tz()).strftime("%Y-%m-%d")
        # Strictly monotonic forward rollover: stale timestamps must never zero today's notional
        if not self._daily_date:
            self._daily_date = day
        elif day > self._daily_date:
            self._daily_date = day
            self._daily_notional_usd = 0.0
            self._save_guard_state()

    def check_halt(self) -> Tuple[bool, str]:
        """Return (is_halted, reason) across kill-switch, uncertain-order lock, balance guard, and exec degradation."""
        if is_kill_switch_active(self.kill_switch_path):
            return True, f"KILL_SWITCH 已触发 ({self.kill_switch_path.name})"
        if self.uncertain_halt:
            return True, f"真钱发单状态未明已安全锁停: {self.uncertain_reason}"
        if self.balance_halt:
            return True, f"实盘 USDC.e 余额不足已暂停开仓: {self.balance_halt_reason}"
        if self.degraded_halt:
            return True, f"真钱执行质量恶化已自动暂停: {self.degraded_reason}"
        return False, ""

    def debit_local_balance(self, spent_usd: float):
        """Immediately reflect real filled USDC spend in cached live balance within the active window."""
        if self.last_usdc_balance is None:
            return
        sp = _parse_finite_float(spent_usd)
        if sp is not None and sp > 0.0:
            self.last_usdc_balance = round(max(0.0, self.last_usdc_balance - sp), 4)

    def reconcile_balance(self, min_usdc_usd: float = 10.0) -> Optional[float]:
        """Query live exchange USDC.e collateral balance before each window; fail-closed on low balance/errors."""
        if not self.enabled or self._client is None:
            return None
        bal_usd: Optional[float] = None
        allow_usd: Optional[float] = None
        try:
            if hasattr(self._client, "get_usdc_balance"):
                bal_usd = _parse_finite_float(self._client.get_usdc_balance())
            elif hasattr(self._client, "get_balance_allowance"):
                from py_clob_client.clob_types import AssetType, BalanceAllowanceParams
                resp = self._client.get_balance_allowance(BalanceAllowanceParams(asset_type=AssetType.COLLATERAL))
                if isinstance(resp, dict) and resp.get("balance") is not None:
                    raw = _parse_finite_float(resp["balance"])
                    # Official Polymarket CLOB API always returns Polygon USDC.e in 6-decimal atomic micro-units
                    if raw is not None and raw >= 0.0:
                        bal_usd = raw / 1e6
                    # Official API returns plural `allowances` dict (spender -> micro-USDC); also support singular `allowance`
                    allowances_map = resp.get("allowances")
                    if isinstance(allowances_map, dict) and allowances_map:
                        parsed_allows = [
                            v / 1e6 for v in (_parse_finite_float(x) for x in allowances_map.values())
                            if v is not None and v >= 0.0
                        ]
                        if parsed_allows:
                            allow_usd = max(parsed_allows)
                    else:
                        raw_allow = _parse_finite_float(resp.get("allowance"))
                        if raw_allow is not None and raw_allow >= 0.0:
                            allow_usd = raw_allow / 1e6
        except Exception as exc:
            self._balance_fail_streak += 1
            if self._balance_fail_streak >= 2 or self.last_usdc_balance is None:
                self.balance_halt = True
                self.balance_halt_reason = f"余额接口连续失败 ({self._balance_fail_streak} 次)"
            send_alert(
                "live_balance_check_err",
                "实盘开窗余额查询失败",
                f"无法核对钱包 USDC.e 余额（连续失败 {self._balance_fail_streak} 次）: {type(exc).__name__}",
                level="error" if self.balance_halt else "warn",
                cooldown_s=300.0,
            )
            return None

        if bal_usd is None or not math.isfinite(bal_usd) or bal_usd < 0.0:
            self._balance_fail_streak += 1
            if self._balance_fail_streak >= 2 or self.last_usdc_balance is None:
                self.balance_halt = True
                self.balance_halt_reason = "余额接口返回异常值"
            return None

        self._balance_fail_streak = 0
        self.last_usdc_balance = round(bal_usd, 4)
        eff_avail = min(bal_usd, allow_usd) if allow_usd is not None else bal_usd
        if eff_avail < float(min_usdc_usd) - 1e-6:
            self.balance_halt = True
            if allow_usd is not None and allow_usd < bal_usd:
                self.balance_halt_reason = f"USDC.e 授权额度 ${allow_usd:.2f} < 下限 ${float(min_usdc_usd):.2f}"
            else:
                self.balance_halt_reason = f"可用余额 ${bal_usd:.2f} < 下限 ${float(min_usdc_usd):.2f}"
            send_alert(
                "live_low_balance",
                "实盘钱包 USDC.e 余额或授权不足已停开仓",
                f"当前 {self.balance_halt_reason}，请先 Redeem、补充资金或完成授权。",
                level="error",
                cooldown_s=600.0,
            )
        elif self.balance_halt:
            self.balance_halt = False
            self.balance_halt_reason = ""
            send_alert(
                "live_balance_recovered",
                "实盘钱包余额已恢复",
                f"当前可用 USDC.e 余额 ${bal_usd:.2f}，已自动解除低余额暂停。",
                level="info",
                cooldown_s=60.0,
            )
        return self.last_usdc_balance

    def prewarm_tokens(self, token_up: Optional[str], token_down: Optional[str]):
        """Pre-cache tick_size and neg_risk on window rollover; never poison cache on network failure."""
        if not self.enabled or self._client is None:
            return
        for tid in (token_up, token_down):
            if not tid or str(tid) in self._token_meta:
                continue
            try:
                ts_val = "0.01"
                nr_val = False
                if hasattr(self._client, "get_tick_size"):
                    ts = self._client.get_tick_size(str(tid))
                    if ts:
                        ts_val = str(ts)
                if hasattr(self._client, "get_neg_risk"):
                    nr_val = bool(self._client.get_neg_risk(str(tid)))
                self._token_meta[str(tid)] = {"tick_size": ts_val, "neg_risk": nr_val}
            except Exception:
                # Do NOT cache fallback defaults on failure so next retry can succeed
                continue
        if len(self._token_meta) > 32:
            for old_k in list(self._token_meta.keys())[:-16]:
                self._token_meta.pop(old_k, None)

    def _record_shadow_log(
        self,
        *,
        now: float,
        slug: str,
        side: str,
        intent: str,
        signal_price: float,
        limit_price: float,
        want_shares: float,
        result: LiveOrderResult,
    ):
        sig_px = signal_price if math.isfinite(signal_price) else 0.0
        lim_px = limit_price if math.isfinite(limit_price) else 0.0
        w_sh = want_shares if math.isfinite(want_shares) else 0.0
        slip = round(result.avg_price - sig_px, 4) if (result.filled_shares > 1e-6 and math.isfinite(result.avg_price)) else None
        row = {
            "ts": round(now, 3),
            "slug": slug,
            "side": side,
            "intent": intent,
            "signal_price": round(sig_px, 4),
            "limit_price": round(lim_px, 4),
            "want_shares": round(w_sh, 4),
            "filled_shares": round(result.filled_shares, 4),
            "avg_price": round(result.avg_price, 4),
            "slippage": slip,
            "fee_usd": round(result.fee_usd, 4) if result.fee_usd is not None else None,
            "fee_estimated": result.fee_estimated,
            "latency_ms": round(result.latency_ms, 1),
            "status": result.status,
            "order_id": result.order_id,
            "reject_reason": result.reject_reason,
        }
        try:
            self.shadow_log_path.parent.mkdir(parents=True, exist_ok=True)
            with open(self.shadow_log_path, "a", encoding="utf-8") as fh:
                fh.write(json.dumps(row, ensure_ascii=False) + "\n")
        except OSError:
            pass

    def _update_execution_health(self, filled_shares: float, avg_price: float, signal_price: float):
        is_filled = filled_shares > 1e-6
        slip = (avg_price - signal_price) if (is_filled and math.isfinite(avg_price) and math.isfinite(signal_price)) else None
        self._recent_outcomes.append((is_filled, slip))
        if len(self._recent_outcomes) < EXEC_DEGRADE_WINDOW:
            self._save_guard_state()
            return
        rejects = sum(1 for ok, _ in self._recent_outcomes if not ok)
        reject_rate = rejects / len(self._recent_outcomes)
        slips = [s for ok, s in self._recent_outcomes if ok and s is not None]
        avg_slip = (sum(slips) / len(slips)) if slips else 0.0
        if reject_rate > EXEC_MAX_REJECT_RATE:
            self.degraded_halt = True
            self.degraded_reason = f"滚动 {EXEC_DEGRADE_WINDOW} 笔拒单率 {reject_rate * 100:.1f}% > {EXEC_MAX_REJECT_RATE * 100:.0f}%"
            send_alert("live_exec_degraded", "实盘拒单率过高自动暂停", self.degraded_reason, level="error", cooldown_s=300.0)
        elif slips and avg_slip > EXEC_MAX_AVG_SLIPPAGE:
            self.degraded_halt = True
            self.degraded_reason = f"滚动 {EXEC_DEGRADE_WINDOW} 笔成交均滑点 +${avg_slip:.4f} > +${EXEC_MAX_AVG_SLIPPAGE:.3f}"
            send_alert("live_exec_degraded", "实盘滑点恶化自动暂停", self.degraded_reason, level="error", cooldown_s=300.0)
        self._save_guard_state()

    def _submit_raw_fak_buy(self, token_id: str, size: float, limit_price: float) -> Dict[str, Any]:
        """Submit a native FAK limit buy order through the configured CLOB client."""
        if self._client is None:
            raise RuntimeError("LiveExecutor CLOB client is not initialized")

        if hasattr(self._client, "submit_fak_buy"):
            return self._client.submit_fak_buy(
                token_id=str(token_id),
                size=float(size),
                limit_price=float(limit_price),
                meta=self._token_meta.get(str(token_id), {}),
            )

        from py_clob_client.clob_types import OrderArgs, OrderType, PartialCreateOrderOptions
        from py_clob_client.order_builder.constants import BUY

        meta = self._token_meta.get(str(token_id), {})
        tick_str = str(meta.get("tick_size", "0.01"))
        tick_f = _parse_finite_float(tick_str) or 0.01
        if tick_f <= 0.0 or tick_f > 0.1:
            tick_f = 0.01
        q_price = round(math.floor(float(limit_price) / tick_f + 1e-9) * tick_f, 4)
        q_price = max(0.01, min(0.99, q_price))
        q_size = round(float(size), 2)
        order_args = OrderArgs(
            token_id=str(token_id),
            price=q_price,
            size=q_size,
            side=BUY,
        )
        opts = PartialCreateOrderOptions(
            tick_size=tick_str,
            neg_risk=bool(meta.get("neg_risk", False)),
        )
        signed = self._client.create_order(order_args, opts)
        return self._client.post_order(signed, OrderType.FAK)

    def _parse_exchange_response(
        self, resp: Any, want_shares: float, limit_price: float
    ) -> Tuple[float, float, Optional[float], str, Optional[str], bool]:
        """Parse CLOB FAK response into (filled_shares, avg_price, fee_usd, order_id, reject_reason, is_uncertain).

        Safety invariant: NEVER treat an ambiguous / delayed / unparseable response as a clean reject.
        """
        if not isinstance(resp, dict):
            return 0.0, 0.0, None, "", f"unexpected exchange response type: {type(resp).__name__}", True

        order_id = str(resp.get("orderID") or resp.get("order_id") or resp.get("id") or "").strip()
        err_msg = str(resp.get("errorMsg") or resp.get("error") or "").strip()
        raw_status = str(resp.get("status") or "").strip().lower()

        # Explicit exchange rejection (even if errorMsg is empty)
        if resp.get("success") is False:
            return 0.0, 0.0, None, order_id, f"CLOB rejected: {err_msg[:140] or 'success=false'}", False

        # Parse numeric fields strictly without truthy-"0" short-circuiting
        filled: Optional[float] = None
        for key in ("filled_shares", "size_matched", "takingAmount"):
            if key in resp:
                v = _parse_finite_float(resp.get(key))
                if v is not None:
                    filled = v
                    break

        avg_px: Optional[float] = None
        for key in ("avg_price", "price"):
            if key in resp:
                v = _parse_finite_float(resp.get(key))
                if v is not None and v > 0.0:
                    avg_px = v
                    break

        making_amt = _parse_finite_float(resp.get("makingAmount"))
        fee_usd = _parse_finite_float(resp.get("fee_usd"))

        # Detect atomic 6-decimal integer scale (e.g. takingAmount="5000000" for 5 shares)
        if filled is not None and filled > max(want_shares * 100.0, 1000.0):
            filled = filled / 1e6
            if making_amt is not None:
                making_amt = making_amt / 1e6

        if filled is not None and filled > 1e-6:
            if avg_px is None:
                if making_amt is not None and making_amt > 1e-6:
                    avg_px = making_amt / filled
                else:
                    avg_px = limit_price
            # Physical invariant check for BUY: price must be in (0, 1) and never exceed limit_price + 1 tick
            if not math.isfinite(avg_px) or avg_px <= 0.0 or avg_px >= 1.0 or avg_px > limit_price + 0.0101:
                return (
                    0.0, 0.0, None, order_id,
                    f"exchange fill price invariant violated (filled={filled:.4f}, avg_px={avg_px}, lim={limit_price})",
                    True,
                )
            if filled > want_shares + 1e-3:
                return (
                    0.0, 0.0, None, order_id,
                    f"exchange fill shares {filled:.4f} exceeded requested {want_shares:.4f}",
                    True,
                )
            return min(want_shares, filled), round(avg_px, 6), fee_usd, order_id, None, False

        # filled is None or 0: check whether exchange indicates uncertain / in-flight / matched state!
        has_tx = bool(resp.get("transactionsHashes") or resp.get("tradeIDs"))
        if raw_status in _UNCERTAIN_ORDER_STATUSES or has_tx or (resp.get("success") is True and order_id and raw_status not in ("unmatched", "unfilled", "canceled", "cancelled", "rejected")):
            return (
                0.0, 0.0, None, order_id,
                f"ambiguous CLOB response (status={raw_status or 'unknown'}, order_id={order_id}, filled={filled})",
                True,
            )

        reason = err_msg or raw_status or "FAK unfilled (no liquidity within limit)"
        return 0.0, 0.0, None, order_id, reason, False

    def execute_fak_buy(
        self,
        *,
        token_id: str,
        side: str,
        size: float,
        limit_price: float,
        signal_price: float,
        slug: str,
        intent: str = "entry",
        now: Optional[float] = None,
    ) -> LiveOrderResult:
        """Execute a single hard-guarded FAK limit buy order."""
        ts = time.time() if now is None else float(now)
        self._reset_daily_if_needed(ts)

        halted, halt_reason = self.check_halt()
        if halted:
            res = LiveOrderResult(reject_reason=halt_reason, status="blocked")
            self._record_shadow_log(
                now=ts, slug=slug, side=side, intent=intent,
                signal_price=signal_price, limit_price=limit_price, want_shares=size, result=res,
            )
            return res

        # Strict finite & physical bounds validation (blocks NaN/Inf/0/negative/out-of-range bypass)
        sz = _parse_finite_float(size)
        lim = _parse_finite_float(limit_price)
        sig = _parse_finite_float(signal_price)
        min_sh = float(config.PARAMS.get("MIN_ORDER_SHARES", 5.0))
        if sz is None or lim is None or sz < min_sh - 1e-4 or not (0.01 <= lim <= 0.99):
            res = LiveOrderResult(
                reject_reason=f"非法实盘下单参数 (size={size}, limit_price={limit_price})",
                status="blocked",
            )
            self._record_shadow_log(
                now=ts, slug=slug, side=side, intent=intent,
                signal_price=(sig if sig is not None else 0.0),
                limit_price=(lim if lim is not None else 0.0),
                want_shares=(sz if sz is not None else 0.0),
                result=res,
            )
            return res
        sig_clean = sig if sig is not None else lim

        notional = sz * lim
        if notional < MIN_CLOB_ORDER_NOTIONAL_USD - 1e-9:
            res = LiveOrderResult(
                reject_reason=f"单笔金额 ${notional:.2f} 低于 CLOB 最小名义额 ${MIN_CLOB_ORDER_NOTIONAL_USD:.2f}",
                status="blocked",
            )
            self._record_shadow_log(
                now=ts, slug=slug, side=side, intent=intent,
                signal_price=sig_clean, limit_price=lim, want_shares=sz, result=res,
            )
            return res

        if notional > self.max_order_notional_usd + 1e-9:
            res = LiveOrderResult(
                reject_reason=f"单笔金额 ${notional:.2f} 超过底层硬上限 ${self.max_order_notional_usd:.2f}",
                status="blocked",
            )
            self._record_shadow_log(
                now=ts, slug=slug, side=side, intent=intent,
                signal_price=sig_clean, limit_price=lim, want_shares=sz, result=res,
            )
            return res

        if (self._daily_notional_usd + notional) > self.max_daily_notional_usd + 1e-9:
            res = LiveOrderResult(
                reject_reason=(
                    f"当日真钱下单额 ${self._daily_notional_usd + notional:.2f} "
                    f"超过硬上限 ${self.max_daily_notional_usd:.2f}"
                ),
                status="blocked",
            )
            self._record_shadow_log(
                now=ts, slug=slug, side=side, intent=intent,
                signal_price=sig_clean, limit_price=lim, want_shares=sz, result=res,
            )
            return res

        if not token_id:
            res = LiveOrderResult(reject_reason="missing CLOB token_id", status="blocked")
            self._record_shadow_log(
                now=ts, slug=slug, side=side, intent=intent,
                signal_price=sig_clean, limit_price=lim, want_shares=sz, result=res,
            )
            return res

        t0 = time.perf_counter()
        try:
            resp = self._submit_raw_fak_buy(token_id, sz, lim)
            lat_ms = (time.perf_counter() - t0) * 1000.0
            filled, avg_px, fee_usd, order_id, reject_reason, is_uncertain = self._parse_exchange_response(resp, sz, lim)
        except Exception as exc:
            lat_ms = (time.perf_counter() - t0) * 1000.0
            # Timeout / 5xx / parse exception: NEVER blindly retry! Lock new entries & drop KILL_SWITCH.
            err_tag = f"{type(exc).__name__}"
            self._trip_uncertain_halt(err_tag, slug=slug, side=side)
            send_alert(
                "live_order_uncertain",
                "实盘下单超时/解析异常已自动锁停",
                f"窗口 {slug} {side} {sz:.1f}股 @<=${lim:.2f} 发单或解析异常 ({err_tag})，已写入 KILL_SWITCH 暂停新开仓，请人工核对交易所持仓。",
                level="error",
                cooldown_s=60.0,
            )
            res = LiveOrderResult(
                reject_reason=f"uncertain submit halted: {err_tag}",
                latency_ms=lat_ms,
                status="uncertain",
                uncertain=True,
            )
            self._record_shadow_log(
                now=ts, slug=slug, side=side, intent=intent,
                signal_price=sig_clean, limit_price=lim, want_shares=sz, result=res,
            )
            return res

        if is_uncertain:
            self._trip_uncertain_halt(reject_reason or "ambiguous exchange status", slug=slug, side=side, order_id=order_id)
            send_alert(
                "live_order_uncertain",
                "实盘回执状态未明已自动锁停",
                f"窗口 {slug} {side} order={order_id or 'N/A'} 回执状态不明确，已写入 KILL_SWITCH 防止重复下单: {self.uncertain_reason}",
                level="error",
                cooldown_s=60.0,
            )
            res = LiveOrderResult(
                reject_reason=f"uncertain exchange response: {self.uncertain_reason}",
                order_id=order_id,
                latency_ms=lat_ms,
                status="uncertain",
                uncertain=True,
            )
            self._record_shadow_log(
                now=ts, slug=slug, side=side, intent=intent,
                signal_price=sig_clean, limit_price=lim, want_shares=sz, result=res,
            )
            return res

        fee_estimated = False
        if filled > 1e-6:
            spent = filled * avg_px
            self._daily_notional_usd += spent
            if fee_usd is None:
                fee_usd = round(filled * taker_fee_per_share(avg_px, float(config.PARAMS.get("TAKER_FEE_RATE", 0.07))), 4)
                fee_estimated = True
            self.debit_local_balance(spent + (fee_usd or 0.0))
            status = "filled" if filled + 1e-4 >= sz else "partial"
        else:
            status = "rejected"

        res = LiveOrderResult(
            filled_shares=filled,
            avg_price=avg_px,
            fee_usd=fee_usd,
            fee_estimated=fee_estimated,
            reject_reason=reject_reason,
            order_id=order_id,
            latency_ms=lat_ms,
            status=status,
        )
        self._recent_latencies_ms.append(lat_ms)
        self._update_execution_health(filled, avg_px, sig_clean)
        self._record_shadow_log(
            now=ts, slug=slug, side=side, intent=intent,
            signal_price=sig_clean, limit_price=lim, want_shares=sz, result=res,
        )
        return res

    def get_shadow_summary(self) -> Dict[str, Any]:
        """Rolling execution quality summary for live monitoring (fill rate, avg slippage, avg latency)."""
        n = len(self._recent_outcomes)
        filled_n = sum(1 for ok, _ in self._recent_outcomes if ok)
        slips = [s for ok, s in self._recent_outcomes if ok and s is not None]
        lats = list(self._recent_latencies_ms)
        return {
            "orders": n,
            "fill_rate_pct": round(filled_n / n * 100.0, 1) if n else None,
            "avg_slippage": round(sum(slips) / len(slips), 4) if slips else None,
            "avg_latency_ms": round(sum(lats) / len(lats), 1) if lats else None,
        }

    def get_status(self) -> Dict[str, Any]:
        halted, halt_reason = self.check_halt()
        return {
            "enabled": self.enabled,
            "halted": halted,
            "halt_reason": halt_reason,
            "kill_switch": is_kill_switch_active(self.kill_switch_path),
            "uncertain_halt": self.uncertain_halt,
            "balance_halt": self.balance_halt,
            "last_usdc_balance": self.last_usdc_balance,
            "degraded_halt": self.degraded_halt,
            "daily_notional_usd": round(self._daily_notional_usd, 2),
            "max_daily_notional_usd": self.max_daily_notional_usd,
            "max_order_notional_usd": self.max_order_notional_usd,
            "recent_live_orders": len(self._recent_outcomes),
            "shadow_summary": self.get_shadow_summary(),
        }
