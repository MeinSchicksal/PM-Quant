"""Minimal, Hard-Guarded Polymarket CLOB Live Executor (FAK Taker Only, s1.0).

Safety-by-default design:
- Strictly disabled unless PM_LIVE_TRADING=1 (or explicit enabled=True).
- Zero import-time dependency on py-clob-client so paper mode & tests run standalone.
- Hardcoded bottom-line guardrails:
  1. Single-order notional cap: size * limit_price <= $15.0 (non-overridable ceiling).
  2. Daily live notional cap: default $250.0 (env PM_LIVE_MAX_DAILY_NOTIONAL can only lower).
  3. 1-second Kill Switch: presence of data/4_runtime/KILL_SWITCH blocks all new orders.
  4. Timeout / 5xx idempotency lock: NEVER blindly retry on uncertain submit; immediately
     halts new live orders and pushes an error alert until manually verified.
  5. Rolling 20-order execution degradation guard: halts live orders if real reject rate
     > 70% or average positive fill slippage > $0.025.
  6. Shadow comparison log: every live attempt writes a JSONL line to
     data/4_runtime/shadow_live.jsonl for honest paper-vs-live slippage/fill audit.
"""
from collections import deque
from dataclasses import dataclass
import datetime
import json
import os
from pathlib import Path
import time
from typing import Any, Deque, Dict, Optional, Tuple

import config
from core.execution import taker_fee_per_share
from runtime.alerts import notify as send_alert

HARD_MAX_ORDER_NOTIONAL_USD = 15.0
HARD_MAX_DAILY_NOTIONAL_USD = 250.0
EXEC_DEGRADE_WINDOW = 20
EXEC_MAX_REJECT_RATE = 0.70
EXEC_MAX_AVG_SLIPPAGE = 0.025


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

        if self.enabled and self._client is None:
            self._client = self._init_clob_client_from_env()

    def _init_clob_client_from_env(self) -> Any:
        """Lazily initialize official py-clob-client from /etc/pm-quant.env credentials."""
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
        day = datetime.datetime.fromtimestamp(now, tz=datetime.timezone.utc).strftime("%Y-%m-%d")
        if day != self._daily_date:
            self._daily_date = day
            self._daily_notional_usd = 0.0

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

    def reconcile_balance(self, min_usdc_usd: float = 10.0) -> Optional[float]:
        """Query live exchange USDC.e collateral balance before each window; halt if < min_usdc_usd."""
        if not self.enabled or self._client is None:
            return None
        bal_usd: Optional[float] = None
        try:
            if hasattr(self._client, "get_usdc_balance"):
                bal_usd = float(self._client.get_usdc_balance())
            elif hasattr(self._client, "get_balance_allowance"):
                from py_clob_client.clob_types import AssetType, BalanceAllowanceParams
                resp = self._client.get_balance_allowance(BalanceAllowanceParams(asset_type=AssetType.COLLATERAL))
                if isinstance(resp, dict) and resp.get("balance") is not None:
                    raw = float(resp["balance"])
                    # Polygon USDC.e uses 6 decimals when returned as integer micro-units
                    bal_usd = (raw / 1e6) if raw >= 10000.0 else raw
        except Exception as exc:
            send_alert(
                "live_balance_check_err",
                "实盘开窗余额查询失败",
                f"无法核对钱包 USDC.e 余额，已保持安全态: {type(exc).__name__}: {str(exc)[:140]}",
                level="warn",
                cooldown_s=300.0,
            )
            return None

        if bal_usd is None:
            return None
        self.last_usdc_balance = round(bal_usd, 4)
        if bal_usd < float(min_usdc_usd) - 1e-6:
            self.balance_halt = True
            self.balance_halt_reason = f"可用余额 ${bal_usd:.2f} < 下限 ${float(min_usdc_usd):.2f}"
            send_alert(
                "live_low_balance",
                "实盘钱包 USDC.e 余额不足已停开仓",
                f"当前可用余额 ${bal_usd:.2f} 低于安全线 ${float(min_usdc_usd):.2f}，请先 Redeem 或补充资金。",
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
        """Pre-cache tick_size and neg_risk on window rollover so submit path makes zero extra calls."""
        if not self.enabled or self._client is None:
            return
        for tid in (token_up, token_down):
            if not tid or tid in self._token_meta:
                continue
            meta: Dict[str, Any] = {"tick_size": "0.01", "neg_risk": False}
            try:
                if hasattr(self._client, "get_tick_size"):
                    ts = self._client.get_tick_size(str(tid))
                    if ts:
                        meta["tick_size"] = str(ts)
                if hasattr(self._client, "get_neg_risk"):
                    meta["neg_risk"] = bool(self._client.get_neg_risk(str(tid)))
            except Exception:
                pass
            self._token_meta[str(tid)] = meta
        # Keep cache bounded to recent windows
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
        slip = round(result.avg_price - signal_price, 4) if result.filled_shares > 1e-6 else None
        row = {
            "ts": round(now, 3),
            "slug": slug,
            "side": side,
            "intent": intent,
            "signal_price": round(signal_price, 4),
            "limit_price": round(limit_price, 4),
            "want_shares": round(want_shares, 4),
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
        slip = (avg_price - signal_price) if is_filled else None
        self._recent_outcomes.append((is_filled, slip))
        if len(self._recent_outcomes) < EXEC_DEGRADE_WINDOW:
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

    def _submit_raw_fak_buy(self, token_id: str, size: float, limit_price: float) -> Dict[str, Any]:
        """Submit a native FAK limit buy order through the configured CLOB client."""
        if self._client is None:
            raise RuntimeError("LiveExecutor CLOB client is not initialized")

        # Support injected test / adapter clients with a direct submit_fak_buy method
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
        order_args = OrderArgs(
            token_id=str(token_id),
            price=round(float(limit_price), 2),
            size=round(float(size), 4),
            side=BUY,
        )
        opts = PartialCreateOrderOptions(
            tick_size=str(meta.get("tick_size", "0.01")),
            neg_risk=bool(meta.get("neg_risk", False)),
        )
        signed = self._client.create_order(order_args, opts)
        return self._client.post_order(signed, OrderType.FAK)

    def _parse_exchange_response(self, resp: Any, want_shares: float, limit_price: float) -> Tuple[float, float, Optional[float], str, Optional[str]]:
        """Parse CLOB FAK response into (filled_shares, avg_price, fee_usd, order_id, reject_reason)."""
        if not isinstance(resp, dict):
            return 0.0, 0.0, None, "", f"unexpected exchange response: {type(resp).__name__}"

        order_id = str(resp.get("orderID") or resp.get("order_id") or resp.get("id") or "")
        err_msg = str(resp.get("errorMsg") or resp.get("error") or "").strip()
        if resp.get("success") is False and err_msg:
            return 0.0, 0.0, None, order_id, f"CLOB rejected: {err_msg[:140]}"

        # Direct numeric fields (custom adapter or normalized response)
        filled = float(resp.get("filled_shares") or resp.get("size_matched") or resp.get("takingAmount") or 0.0)
        avg_px = float(resp.get("avg_price") or resp.get("price") or 0.0)
        if filled > 1e-6 and avg_px <= 1e-6:
            making = float(resp.get("makingAmount") or 0.0)
            avg_px = (making / filled) if making > 1e-6 else limit_price
        fee_raw = resp.get("fee_usd")
        fee_usd = float(fee_raw) if fee_raw is not None else None
        if filled <= 1e-6:
            reason = err_msg or str(resp.get("status") or "FAK unfilled (no liquidity within limit)")
            return 0.0, 0.0, None, order_id, reason
        return min(want_shares, filled), max(0.01, min(0.99, avg_px)), fee_usd, order_id, None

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

        notional = float(size) * float(limit_price)
        if notional > self.max_order_notional_usd + 1e-9:
            res = LiveOrderResult(
                reject_reason=f"单笔金额 ${notional:.2f} 超过底层硬上限 ${self.max_order_notional_usd:.2f}",
                status="blocked",
            )
            self._record_shadow_log(
                now=ts, slug=slug, side=side, intent=intent,
                signal_price=signal_price, limit_price=limit_price, want_shares=size, result=res,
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
                signal_price=signal_price, limit_price=limit_price, want_shares=size, result=res,
            )
            return res

        if not token_id:
            res = LiveOrderResult(reject_reason="missing CLOB token_id", status="blocked")
            self._record_shadow_log(
                now=ts, slug=slug, side=side, intent=intent,
                signal_price=signal_price, limit_price=limit_price, want_shares=size, result=res,
            )
            return res

        t0 = time.perf_counter()
        try:
            resp = self._submit_raw_fak_buy(token_id, size, limit_price)
            lat_ms = (time.perf_counter() - t0) * 1000.0
        except Exception as exc:
            lat_ms = (time.perf_counter() - t0) * 1000.0
            # Timeout / 5xx / network exception: NEVER blindly retry! Lock new entries & alert.
            self.uncertain_halt = True
            self.uncertain_reason = f"{type(exc).__name__}: {str(exc)[:140]}"
            send_alert(
                "live_order_uncertain",
                "实盘下单超时/异常已自动锁停",
                f"窗口 {slug} {side} {size:.1f}股 @<=${limit_price:.2f} 发单异常，严禁盲重发，已暂停新开仓: {self.uncertain_reason}",
                level="error",
                cooldown_s=60.0,
            )
            res = LiveOrderResult(
                reject_reason=f"uncertain submit halted: {self.uncertain_reason}",
                latency_ms=lat_ms,
                status="uncertain",
                uncertain=True,
            )
            self._record_shadow_log(
                now=ts, slug=slug, side=side, intent=intent,
                signal_price=signal_price, limit_price=limit_price, want_shares=size, result=res,
            )
            return res

        filled, avg_px, fee_usd, order_id, reject_reason = self._parse_exchange_response(resp, size, limit_price)
        fee_estimated = False
        if filled > 1e-6:
            self._daily_notional_usd += filled * avg_px
            if fee_usd is None:
                fee_usd = round(filled * taker_fee_per_share(avg_px, float(config.PARAMS.get("TAKER_FEE_RATE", 0.07))), 4)
                fee_estimated = True
            status = "filled" if filled + 1e-4 >= size else "partial"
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
        self._update_execution_health(filled, avg_px, signal_price)
        self._record_shadow_log(
            now=ts, slug=slug, side=side, intent=intent,
            signal_price=signal_price, limit_price=limit_price, want_shares=size, result=res,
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
