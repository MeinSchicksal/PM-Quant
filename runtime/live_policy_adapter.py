"""Bridge pm-live's pure strategy core into the pm-quant paper simulator (v3.7).

No exchange / OMS / redeem dependencies. The adapter only translates state:
  pm-quant SpotState / OrderBook / Position / params  ->  pm-live strategy types
  pm-live Signal / auto-exit tuple                   ->  pm-quant Decision

The original core/policy.py stays intact as an A/B control. Set
`PM_USE_LIVE_STRATEGY=0` to fall back to it; all paper ledgers remain v3.7.
"""
from __future__ import annotations

from collections import deque
from typing import Any, Dict, Optional, Tuple

from config import PARAMS
from core.types import Decision, OrderBook, Position, SpotState
from sim.matcher import is_books_consistent
from strategy.config import build_strategy_config
from strategy.policy import evaluate_auto_exit, evaluate_signal, is_stop_loss_zone
from strategy.types import (
    OrderBook as LiveOrderBook,
    Position as LivePosition,
    SpotSnapshot,
    WindowContext,
)


def _f(value: Any, default: float = 0.0) -> float:
    try:
        v = float(value)
        return v if v == v and abs(v) != float("inf") else default
    except (TypeError, ValueError):
        return default


def _live_book(book: OrderBook) -> LiveOrderBook:
    return LiveOrderBook(
        bids=[(float(p), float(s)) for p, s in (getattr(book, "bids", None) or [])],
        asks=[(float(p), float(s)) for p, s in (getattr(book, "asks", None) or [])],
        source_ts=_f(getattr(book, "source_t", 0.0)),
        received_ts=_f(getattr(book, "received_at", 0.0)),
    )


def _live_position(pos: Position) -> LivePosition:
    return LivePosition(shares=_f(pos.shares), cash=_f(pos.cash))


def _live_spot(spot: SpotState, now: float) -> SpotSnapshot:
    poly = getattr(spot, "poly_price", None)
    poly_fresh = bool(poly is not None and _f(poly) > 0.0 and now - _f(getattr(spot, "timestamp", 0.0)) <= 10.0)
    return SpotSnapshot(
        price=_f(spot.price),
        timestamp=_f(getattr(spot, "timestamp", now)),
        open_price=_f(spot.open_price),
        spot_open_price=_f(getattr(spot, "binance_open_price", None), _f(spot.open_price)),
        realized_vol_bps=_f(getattr(spot, "realized_vol_bps", 14.0), 14.0),
        velocity_bps=_f(getattr(spot, "velocity_bps", 0.0)),
        perp_velocity_bps=None,  # pm-quant has no perpetual feed; pm-live treats None as zero
        is_stale=bool(getattr(spot, "is_stale", False)),
        basis_ema=getattr(spot, "basis_ema", None),
        twap_realized_60s=getattr(spot, "twap_realized_60s", None),
        poly_spot=_f(poly) if poly_fresh else None,
        poly_spot_fresh=poly_fresh,
    )


def _live_context(
    tau_s: float,
    p: Dict[str, Any],
    cb_active: bool,
    cb_reason: str,
) -> WindowContext:
    first_prob = p.get("ACTIVE_LEG_ENTRY_PROB", p.get("ENTRY_SIDE_PROB"))
    return WindowContext(
        tau_s=float(tau_s),
        available_capital_usd=_f(p.get("AVAILABLE_CAPITAL"), 100.0),
        committed_cost_usd=_f(p.get("COMMITTED_WINDOW_COST")),
        window_budget_usd=_f(p.get("MAX_WINDOW_LOSS_USD"), 100.0),
        max_order_notional_usd=_f(p.get("MAX_ORDER_NOTIONAL_USD"), 15.0),
        entries_count=int(p.get("ENTRIES_COUNT", 0) or 0),
        flips_used=int(p.get("FLIPS_USED", 0) or 0),
        last_flip_side=p.get("LAST_FLIP_SIDE"),
        active_leg_entry_prob=_f(first_prob) if first_prob is not None else None,
        seconds_since_last_entry=_f(p.get("SECONDS_SINCE_LAST_ENTRY"), 9999.0),
        basis_ready=bool(p.get("BASIS_READY", True)),
        basis_anomaly_active=bool(p.get("BASIS_ANOMALY_ACTIVE", False)),
        basis_dev_usd=_f(p.get("BASIS_DEV_USD")),
        extreme_div_up_s=_f(p.get("EXTREME_DIV_UP_S")),
        extreme_div_down_s=_f(p.get("EXTREME_DIV_DOWN_S")),
        peak_prob_up=_f(p.get("PEAK_PROB_UP")),
        peak_prob_down=_f(p.get("PEAK_PROB_DOWN")),
        prob_chg_30s_up=p.get("PROB_CHG_30S_UP"),
        prob_chg_30s_down=p.get("PROB_CHG_30S_DOWN"),
        require_strike_and_basis=bool(p.get("REQUIRE_STRIKE_AND_BASIS", False)),
        circuit_breaker_active=bool(cb_active),
        circuit_breaker_reason=str(cb_reason or ""),
        hard_halt_active=bool(p.get("HARD_HALT_ACTIVE", False)),
    )


def _buy_decision(signal, p_fair: float) -> Decision:
    if signal.action != "buy" or not signal.side or signal.size is None:
        return Decision(action="wait", reason=signal.reason or "pm-live strategy: wait")
    return Decision(
        action="taker_buy",
        side=signal.side,
        price=signal.signal_price if signal.signal_price is not None else p_fair,
        size=float(signal.size),
        limit_price=signal.limit_price,
        intent=str(signal.intent or ""),
        reason=signal.reason,
    )


class LivePolicyAdapter:
    """Stateful per-window adapter; owns auto-exit timing/peak/duration trackers."""

    def __init__(self, overrides: Optional[Dict[str, Any]] = None):
        self.cfg = build_strategy_config(overrides if overrides is not None else PARAMS.get("LIVE_STRATEGY"))
        self.last_tau: Optional[float] = None
        self._reset_window()

    def _reset_window(self) -> None:
        self.peak_bid: float = 0.0
        self.sl_weak_dur_s: float = 0.0
        self.hold_age_s: float = 0.0
        self.auto_exit_attempts: int = 0
        self._first_entry_t: Optional[float] = None
        self._last_t: Optional[float] = None
        self._held_side: Optional[str] = None
        self._last_auto_exit_t: Optional[float] = None
        # Window lock is driven by the runner's `window_unwound` flag, which
        # flips only after the FAK SELL actually fills (pm-live parity: a
        # rejected sell may retry up to auto_exit_max_attempts).
        # Anti-pulse signal persistence (pm-live oms engine).
        self._persist_sig_key: Optional[Tuple[str, str]] = None
        self._persist_sig_since: float = 0.0
        # 5-point smoothed prob tracker feeding pyramid pullback guard.
        self._prob_hist: deque = deque(maxlen=240)
        self._last_prob_sample_t: float = 0.0
        self._peak_prob_up: float = 0.0
        self._peak_prob_down: float = 0.0

    def _tick_window(self, tau_s: float, now: float) -> None:
        # New 5-minute window: tau jumps back from ~0 to ~300.
        if self.last_tau is not None and tau_s > self.last_tau + 30.0:
            self._reset_window()
        self.last_tau = float(tau_s)
        dt = 0.0 if self._last_t is None else max(0.0, float(now) - float(self._last_t))
        self._last_t = float(now)
        self._dt = dt

    def _update_prob_tracker(
        self, now: float, book_up: OrderBook, book_down: OrderBook
    ) -> Tuple[Optional[float], Optional[float]]:
        """Port of pm-live `_push_prob_sample` + `_update_prob_tracker`.

        Only consistent, tight dual books are sampled; peak is a 5-point moving
        average (never a single tick). Returns (prob_chg_30s_up, prob_chg_30s_down).
        """
        mu, md = book_up.mid, book_down.mid
        tol = float(self.cfg.book_consistency_tolerance)
        if (
            mu is not None and md is not None
            and 0.0 < float(mu) < 1.0 and 0.0 < float(md) < 1.0
            and is_books_consistent(book_up, book_down, tol)
            and (book_up.spread or 1.0) <= 0.15 + 1e-6
            and (book_down.spread or 1.0) <= 0.15 + 1e-6
        ):
            if not self._prob_hist or (now - self._last_prob_sample_t) >= 0.5:
                self._prob_hist.append((float(now), float(mu), float(md)))
                self._last_prob_sample_t = float(now)
                if len(self._prob_hist) >= 5:
                    last5 = list(self._prob_hist)[-5:]
                    sm_u = sum(x[1] for x in last5) / 5.0
                    sm_d = sum(x[2] for x in last5) / 5.0
                    self._peak_prob_up = max(self._peak_prob_up, round(sm_u, 4))
                    self._peak_prob_down = max(self._peak_prob_down, round(sm_d, 4))

        if len(self._prob_hist) < 2 or mu is None or md is None:
            return None, None
        if (now - self._prob_hist[0][0]) < 15.0:
            return None, None
        target_t = float(now) - 30.0
        ref = self._prob_hist[0]
        for pt in self._prob_hist:
            if pt[0] <= target_t + 1.0:
                ref = pt
            else:
                break
        ref_age = float(now) - ref[0]
        if not (15.0 <= ref_age <= 40.0):
            return None, None
        return round(float(mu) - ref[1], 4), round(float(md) - ref[2], 4)

    def decide(
        self,
        pos_up: Position,
        pos_down: Position,
        book_up: OrderBook,
        book_down: OrderBook,
        spot: SpotState,
        tau_s: float,
        now: float,
        params: Dict[str, Any],
        cb_active: bool,
        cb_reason: str,
        p_fair: float,
        entries_count: int,
    ) -> Decision:
        self._tick_window(tau_s, now)
        # pm-live parity: after an auto TP/SL FILL the runner sets window_unwound
        # and the whole window is locked (no re-entry until the next 5m slug).
        if bool(params.get("WINDOW_UNWOUND", False)):
            return Decision(action="wait", reason="本轮已自动止盈/止损锁定，下轮自动恢复")

        chg_up, chg_dn = self._update_prob_tracker(now, book_up, book_down)
        p_ctx = dict(
            params,
            ENTRIES_COUNT=entries_count,
            PEAK_PROB_UP=self._peak_prob_up,
            PEAK_PROB_DOWN=self._peak_prob_down,
            PROB_CHG_30S_UP=chg_up,
            PROB_CHG_30S_DOWN=chg_dn,
        )
        ctx = _live_context(tau_s, p_ctx, cb_active, cb_reason)
        signal = evaluate_signal(
            pos_up=_live_position(pos_up),
            pos_down=_live_position(pos_down),
            book_up=_live_book(book_up),
            book_down=_live_book(book_down),
            spot=_live_spot(spot, now),
            ctx=ctx,
            cfg=self.cfg,
            p_up=p_fair,
        )

        decision = _buy_decision(signal, p_fair)
        if decision.action != "taker_buy" or signal.side is None:
            self._persist_sig_key = None
            self._persist_sig_since = 0.0
            return decision

        # Anti-pulse: require the same (side, intent) signal to stay alive for
        # signal_persist_s before firing (pm-live oms engine parity).
        persist_s = float(self.cfg.signal_persist_s)
        if persist_s > 0.0:
            key = (str(signal.side), str(getattr(signal, "intent", "") or ""))
            if key != self._persist_sig_key:
                self._persist_sig_key = key
                self._persist_sig_since = float(now)
            held = max(0.0, float(now) - self._persist_sig_since)
            if held + 1e-6 < persist_s:
                return Decision(
                    action="wait",
                    reason=f"持续错价确认中 ({signal.side} {held:.2f}s/{persist_s:.2f}s)",
                )
        self._persist_sig_key = None
        self._persist_sig_since = 0.0
        return decision

    def auto_exit(
        self,
        pos_up: Position,
        pos_down: Position,
        book_up: OrderBook,
        book_down: OrderBook,
        spot: SpotState,
        tau_s: float,
        now: float,
        p_fair: float,
        cfg_params: Dict[str, Any],
    ) -> Optional[Decision]:
        """Return a taker_unwind Decision when pm-live auto TP/SL fires (paper only)."""
        if not self.cfg.auto_exit_enabled or bool(cfg_params.get("WINDOW_UNWOUND", False)):
            return None
        self._tick_window(tau_s, now)
        dt = getattr(self, "_dt", 0.0)

        up_sh, dn_sh = _f(pos_up.shares), _f(pos_down.shares)
        side = "Up" if up_sh >= 0.01 and dn_sh < 0.01 else ("Down" if dn_sh >= 0.01 and up_sh < 0.01 else None)
        if side is None:
            self._reset_timers()
            return None
        if self._first_entry_t is None:
            self._first_entry_t = float(now)
        # pm-live measures hold age from the LAST entry (a pyramid add restarts
        # the clock). Runner supplies SECONDS_SINCE_LAST_ENTRY; fall back to
        # first-entry tracking for isolated unit tests.
        secs_entry = cfg_params.get("SECONDS_SINCE_LAST_ENTRY")
        if secs_entry is None:
            self.hold_age_s = max(0.0, float(now) - float(self._first_entry_t))
        else:
            self.hold_age_s = max(0.0, _f(secs_entry, self.hold_age_s))
        held_book = book_up if side == "Up" else book_down
        best_bid = held_book.best_bid
        if best_bid is None:
            return None
        self.peak_bid = max(self.peak_bid, float(best_bid))

        held_pos = pos_up if side == "Up" else pos_down
        lspot = _live_spot(spot, now)
        weak = is_stop_loss_zone(
            held_side=side,
            held_avg=held_pos.avg_price,
            best_bid=float(best_bid),
            p_up=p_fair,
            cfg=self.cfg,
        )
        self.sl_weak_dur_s = self.sl_weak_dur_s + dt if weak else 0.0

        if self.auto_exit_attempts >= int(self.cfg.auto_exit_max_attempts):
            return None
        if self._last_auto_exit_t is not None and (float(now) - self._last_auto_exit_t) < 3.0:
            return None
        # Chart price for "near settlement line" TP uses the Chainlink/poly
        # mark when fresh, not the raw spot source (pm-live parity).
        chart_px = lspot.poly_spot if lspot.poly_spot_fresh and lspot.poly_spot else lspot.price
        twap_gap = (
            abs(float(chart_px) - float(lspot.open_price))
            if float(chart_px) > 0.0 and float(lspot.open_price) > 0.0
            else None
        )
        result = evaluate_auto_exit(
            pos_up=_live_position(pos_up),
            pos_down=_live_position(pos_down),
            book_up=_live_book(book_up),
            book_down=_live_book(book_down),
            spot=lspot,
            p_up=p_fair,
            tau_s=tau_s,
            hold_age_s=self.hold_age_s,
            peak_bid=self.peak_bid,
            sl_weak_dur_s=self.sl_weak_dur_s,
            twap_gap_usd=twap_gap,
            cfg=self.cfg,
        )
        if result is None:
            return None
        _intent, out_side, shares, floor_px, reason = result
        self.auto_exit_attempts += 1
        self._last_auto_exit_t = float(now)
        out_shares = min(float(shares), max(0.0, _f(pos_up.shares if out_side == "Up" else pos_down.shares)))
        return Decision(
            action="taker_unwind",
            side=out_side,
            price=float(best_bid),
            size=out_shares,
            limit_price=max(0.01, min(0.99, float(floor_px))),
            intent=str(_intent),
            reason=reason,
        )

    def _reset_timers(self) -> None:
        self._first_entry_t = None
        self.hold_age_s = 0.0
        self.peak_bid = 0.0
        self.sl_weak_dur_s = 0.0
