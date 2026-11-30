"""Objective strategy-aligned per-round profitability difficulty scoring (1.0 - 10.0).

Evaluates every 5-minute binary prediction round independently from its actual
intraday spot + probability curves (`price_history`) and settled winner — strictly
independent of the strategy's own fills or PnL — aligned to our spot-vs-book
mispricing Taker strategy:

  1. Trap & false-signal hazard (0..4.8): how strongly/long the losing side led,
     late backstab severity in [180s, 280s], and whether spot-vs-book offered a
     siren-song false edge on the LOSER inside actionable prices [$0.20, $0.66].
  2. Chop & whipsaw hazard (0..2.2): excess total variation of 5s-smoothed
     probability trajectory, 50% axis crossings, and live spot open-price crossings
     (>= 1.5 bps deadband, matching v3.6 Live Chop Guard).
  3. Winner mispricing edge scarcity (0..3.4): whether the market actually offered
     actionable positive post-fee net edge (`P_ref_win - poly_win - fee >= 3.5%`)
     on the WINNER inside [$0.20, $0.66] during [20s, 270s]. A smooth monotonic
     round where market makers tracked spot perfectly with zero mispricing is
     scored as neutral (~4.4, "no edge") rather than falsely labelled "easy money".
"""

from __future__ import annotations

import math
import statistics
from typing import Any, Optional

from core.estimator import student_t5_cdf
from core.execution import taker_fee_per_share

DIFFICULTY_ALGO_VERSION = 4


def classify_difficulty_score(score: float) -> tuple[str, str]:
    """Map a 1.0..10.0 profitability difficulty score to (level_key, zh_label)."""
    s = float(score)
    if s < 3.5:
        return "tailwind", "好赚"
    if s < 5.5:
        return "neutral", "一般"
    if s < 7.5:
        return "headwind", "偏难"
    return "severe", "极难"


def _estimate_round_vol_bps(sec_rb: dict[int, float], secs: list[int]) -> float:
    """Estimate objective 5-minute spot volatility (bps) from 5s return_bps steps."""
    rb_5s: list[tuple[int, float]] = []
    for b in range(0, 295, 5):
        vals = [sec_rb[k] for k in secs if b <= k < b + 5 and k in sec_rb]
        if vals:
            rb_5s.append((b, statistics.median(vals)))
    var_1s: list[float] = []
    for i in range(1, len(rb_5s)):
        dt = rb_5s[i][0] - rb_5s[i - 1][0]
        if 1 <= dt <= 15:
            dr = rb_5s[i][1] - rb_5s[i - 1][1]
            var_1s.append((dr * dr) / dt)
    if len(var_1s) >= 5:
        vol_5m = math.sqrt((sum(var_1s) / len(var_1s)) * 300.0)
        return max(8.0, min(35.0, vol_5m))
    return 11.0


def score_round_profit_difficulty(
    price_history: list[dict[str, Any]],
    winner: str,
    start_ts: float,
) -> Optional[dict[str, Any]]:
    """Compute a 1.0..10.0 strategy-aligned profitability difficulty score for one 5m round."""
    if not price_history or winner not in ("Up", "Down"):
        return None
    try:
        st = float(start_ts)
    except (TypeError, ValueError):
        return None
    if st <= 0:
        return None

    # Estimate official Chainlink strike (`open_poly`) and objective spot-vs-Chainlink
    # round basis (`median(price - poly_price)`) so opening anchor gap between Binance/Coinbase
    # spot and Chainlink 60s TWAP never fabricates phantom mispricing edge.
    open_poly = 0.0
    for pt in price_history[:5]:
        if not isinstance(pt, dict):
            continue
        pp = pt.get("poly_price")
        if pp is not None:
            try:
                pp_f = float(pp)
                if math.isfinite(pp_f) and pp_f > 0.0:
                    open_poly = pp_f
                    break
            except (TypeError, ValueError):
                pass
    basis_samples: list[float] = []
    for pt in price_history:
        if not isinstance(pt, dict) or pt.get("poly_stale"):
            continue
        sp = pt.get("price") or pt.get("spot_price")
        pp = pt.get("poly_price")
        if sp is None or pp is None:
            continue
        try:
            sp_f, pp_f = float(sp), float(pp)
            if math.isfinite(sp_f) and math.isfinite(pp_f) and sp_f > 0.0 and pp_f > 0.0:
                basis_samples.append(sp_f - pp_f)
        except (TypeError, ValueError):
            continue
    use_strike_frame = (open_poly > 0.0 and len(basis_samples) >= 5)
    round_basis = statistics.median(basis_samples) if use_strike_frame else 0.0

    # Downsample to 1-second grid to remove tick-rate / polling-frequency bias
    sec_p: dict[int, float] = {}
    sec_rb: dict[int, float] = {}
    for pt in price_history:
        if not isinstance(pt, dict):
            continue
        pu = pt.get("poly_up")
        t_raw = pt.get("t")
        if pu is None or t_raw is None:
            continue
        try:
            rel_t = float(t_raw) - st
            p_up = float(pu)
        except (TypeError, ValueError):
            continue
        if rel_t < 0.0 or rel_t > 300.0 or not math.isfinite(p_up):
            continue
        sec = int(rel_t)
        p_win = p_up if winner == "Up" else (1.0 - p_up)
        sec_p[sec] = max(0.0, min(1.0, p_win))
        if use_strike_frame:
            sp_raw = pt.get("price") or pt.get("spot_price")
            if sp_raw is not None:
                try:
                    sp_f = float(sp_raw)
                    if math.isfinite(sp_f) and sp_f > 0.0:
                        rb_up = (((sp_f - round_basis) - open_poly) / open_poly) * 10000.0
                        sec_rb[sec] = rb_up if winner == "Up" else -rb_up
                except (TypeError, ValueError):
                    pass
        else:
            rb_raw = pt.get("return_bps")
            if rb_raw is not None:
                try:
                    rb_f = float(rb_raw)
                    if math.isfinite(rb_f):
                        sec_rb[sec] = rb_f if winner == "Up" else -rb_f
                except (TypeError, ValueError):
                    pass

    if len(sec_p) < 12:
        return None

    secs = sorted(sec_p.keys())
    has_spot_series = len(sec_rb) >= 12
    vol_5m_bps = _estimate_round_vol_bps(sec_rb, secs) if has_spot_series else 11.0

    mid_ps = [sec_p[s] for s in secs if 15 <= s <= 275]
    if not mid_ps:
        mid_ps = [sec_p[s] for s in secs]

    min_p_win = min(mid_ps)
    max_loser = max(0.0, min(1.0, 1.0 - min_p_win))

    early_ps = [sec_p[s] for s in secs if 15 <= s <= 90]
    early_med = statistics.median(early_ps) if early_ps else 0.5

    late_ps = [sec_p[s] for s in secs if 180 <= s <= 280]
    late_min = min(late_ps) if late_ps else 0.5

    # Duration metrics (sampling-rate-invariant: integrate actual elapsed dt between points)
    wrong_lead_s = 0.0
    sweet_s = 0.0
    affordable_s = 0.0
    dead_s = 0.0
    win_edge_s = 0.0
    lose_trap_edge_s = 0.0
    win_edges: list[float] = []
    lose_edges: list[float] = []

    for idx_s, s in enumerate(secs):
        if s < 15 or s > 275:
            continue
        if idx_s + 1 < len(secs):
            dt = float(min(10, max(1, secs[idx_s + 1] - s)))
        else:
            dt = 1.0
        pv = sec_p[s]
        if pv < 0.42:
            wrong_lead_s += dt
        if s <= 260 and 0.52 <= pv <= 0.66:
            sweet_s += dt
        if 0.45 <= pv <= 0.55:
            dead_s += dt
        if 20 <= s <= 270:
            if 0.45 <= pv <= 0.66 and (not has_spot_series or sec_rb.get(s, -1.0) >= 0.0):
                affordable_s += dt
            if has_spot_series and s in sec_rb:
                tau = max(1.0, 300.0 - float(s))
                eff_tau = max(10.0, tau - 40.0) if tau > 60.0 else max(1.0, tau / 3.0)
                sigma_tau = max(1e-5, (vol_5m_bps / 10000.0) * math.sqrt(eff_tau / 300.0))
                d = (sec_rb[s] / 10000.0) / sigma_tau
                p_ref_win = max(0.01, min(0.99, student_t5_cdf(d, unit_variance=False)))
                p_ref_lose = 1.0 - p_ref_win

                # Actionable positive net edge on the winner inside [$0.20, $0.66]
                if 0.20 <= pv <= 0.66 and p_ref_win >= 0.53:
                    ne_w = p_ref_win - (pv + taker_fee_per_share(pv, 0.07))
                    win_edges.append(ne_w)
                    if ne_w >= 0.035:
                        win_edge_s += dt

                # Siren-song false edge on the loser inside [$0.20, $0.66]
                p_lose = 1.0 - pv
                if 0.20 <= p_lose <= 0.66 and p_ref_lose >= 0.53:
                    ne_l = p_ref_lose - (p_lose + taker_fee_per_share(p_lose, 0.07))
                    lose_edges.append(ne_l)
                    if ne_l >= 0.035:
                        lose_trap_edge_s += dt

    # 5-second median-smoothed probability curve (filters 1c bid-ask jitter)
    p5: list[float] = []
    for b in range(0, 295, 5):
        bucket = [sec_p[k] for k in secs if b <= k < b + 5]
        if bucket:
            p5.append(statistics.median(bucket))

    tv = sum(abs(p5[i] - p5[i - 1]) for i in range(1, len(p5)))

    # 50% axis crossings with 4c hysteresis (0.46 / 0.54)
    state = 0
    crosses = 0
    for p in p5:
        if p >= 0.54:
            if state == -1:
                crosses += 1
            state = 1
        elif p <= 0.46:
            if state == 1:
                crosses += 1
            state = -1

    # Spot crossings with 1.5 bps deadband (aligned with v3.6 Live Chop Guard)
    sp_state = 0
    spot_crosses = 0
    if has_spot_series:
        for s in secs:
            if s not in sec_rb:
                continue
            rb = sec_rb[s]
            if rb >= 1.5:
                if sp_state == -1:
                    spot_crosses += 1
                sp_state = 1
            elif rb <= -1.5:
                if sp_state == 1:
                    spot_crosses += 1
                sp_state = -1

    # Use 2nd-highest positive edge to ignore single-tick glitches
    we_pos = sorted((e for e in win_edges if e > 0.0), reverse=True)
    peak_win_edge = we_pos[1] if len(we_pos) >= 2 else (we_pos[0] if we_pos else 0.0)
    le_pos = sorted((e for e in lose_edges if e > 0.0), reverse=True)
    peak_lose_edge = le_pos[1] if len(le_pos) >= 2 else (le_pos[0] if le_pos else 0.0)

    if has_spot_series:
        # 1. Winner mispricing edge scarcity (0..5.0):
        #    Zero actionable winner edge (runaway expensive or tight MM) lands at ~5.5-6.0 (Headwind: hard to profit)
        #    rather than misleadingly scoring Neutral while strategy cannot enter.
        edge_dur_ok = min(1.0, win_edge_s / 6.0)
        edge_mag_ok = min(1.0, max(0.0, peak_win_edge - 0.018) / 0.050)
        afford_ok = min(1.0, affordable_s / 25.0)
        opp_quality = 0.52 * edge_dur_ok + 0.42 * edge_mag_ok + 0.06 * afford_ok
        c_opp = (1.0 - opp_quality) * 5.0

        # 2. Trap & false-signal hazard (0..4.6):
        #    Moderate mid-round swings that create thick winner mispricing land in Easy/Neutral (2.5-5.4),
        #    while lethal late backstabs and siren-song loser traps push sharply into Severe (7.5-10.0).
        trap_depth = max(0.0, (max_loser - 0.56) / 0.40)
        wrong_dur = min(1.0, wrong_lead_s / 120.0)
        late_trap = max(0.0, (0.48 - late_min) / 0.43)
        false_sig = (
            min(1.0, lose_trap_edge_s / 12.0) * 0.9
            + min(1.0, max(0.0, peak_lose_edge - 0.03) / 0.08) * 0.7
        )
        c_trap = min(4.6, 1.3 * trap_depth + 0.8 * wrong_dur + 1.5 * late_trap + false_sig)

        # 3. Chop & whipsaw hazard (0..1.6)
        excess_tv = max(0.0, tv - 0.90)
        c_chop = min(
            1.6,
            (excess_tv / 2.2) * 0.7
            + min(0.5, max(0, crosses - 1) * 0.22)
            + min(0.5, max(0, spot_crosses - 1) * 0.25),
        )
    else:
        # Graceful probability-curve-only degradation when spot return_bps is unavailable
        trap_depth = max(0.0, (max_loser - 0.52) / 0.43)
        wrong_dur = min(1.0, wrong_lead_s / 115.0)
        late_trap = max(0.0, (0.50 - late_min) / 0.45)
        c_trap = min(5.0, 2.5 * trap_depth + 1.2 * wrong_dur + 1.6 * late_trap)

        excess_tv = max(0.0, tv - 0.65)
        c_chop = min(2.8, (excess_tv / 1.8) * 1.7 + min(1.1, crosses * 0.38))

        sweet_deficit = max(0.0, (35.0 - sweet_s) / 35.0)
        runaway_pen = (
            max(0.0, (early_med - 0.72) / 0.20) * 1.8
            if sweet_s < 18
            else 0.0
        )
        dead_ratio = min(1.0, dead_s / 130.0)
        c_opp = min(3.2, 1.4 * dead_ratio + 1.1 * sweet_deficit + runaway_pen)

    score = round(max(1.0, min(10.0, 1.0 + c_trap + c_chop + c_opp)), 1)
    lvl, lvl_txt = classify_difficulty_score(score)

    # Strategy-intuitive round pattern classification
    if max_loser >= 0.72 or late_min <= 0.38 or (has_spot_series and lose_trap_edge_s >= 10 and max_loser >= 0.60):
        pattern = "诱杀反转"
    elif crosses >= 2 or tv >= 2.0 or (has_spot_series and spot_crosses >= 3):
        pattern = "拉锯震荡"
    elif dead_s >= 100:
        pattern = "贴线纠结"
    elif affordable_s < 15 and early_med >= 0.72:
        pattern = "抢跑偏贵"
    elif has_spot_series and score < 3.5:
        pattern = "顺风有错价"
    elif has_spot_series and win_edge_s < 3 and peak_win_edge < 0.035:
        pattern = "无明显错价"
    elif score < 3.5:
        pattern = "单边顺风"
    else:
        pattern = "温和回踩"

    return {
        "algo_v": DIFFICULTY_ALGO_VERSION,
        "score": score,
        "level": lvl,
        "level_text": lvl_txt,
        "pattern": pattern,
        "max_loser_pct": int(round(max_loser * 100.0)),
        "crosses": int(crosses),
        "spot_crosses": int(spot_crosses) if has_spot_series else None,
        "sweet_s": int(sweet_s),
        "win_edge_s": int(win_edge_s) if has_spot_series else None,
        "peak_win_edge_pct": round(peak_win_edge * 100.0, 1) if has_spot_series else None,
        "false_trap_s": int(lose_trap_edge_s) if has_spot_series else None,
        "tv": round(tv, 2),
        "source": "edge_curve" if has_spot_series else "curve",
    }


def score_round_fallback(row: dict[str, Any]) -> Optional[dict[str, Any]]:
    """Graceful per-round fallback when full price_history archive is unavailable.

    Uses mid-round market probability error (`brier_market`) and direction clarity
    without falsely penalizing calm monotonic rounds.
    """
    if not isinstance(row, dict):
        return None
    winner = row.get("winner")
    bm_raw = row.get("brier_market")
    mid_m = row.get("mid_mkt_up")
    open_px = row.get("open_px")
    close_px = row.get("close_px")

    brier_m: Optional[float] = None
    if bm_raw is not None:
        try:
            brier_m = max(0.0, min(1.0, float(bm_raw)))
        except (TypeError, ValueError):
            brier_m = None
    elif mid_m is not None and winner in ("Up", "Down"):
        try:
            y_up = 1.0 if winner == "Up" else 0.0
            brier_m = (float(mid_m) - y_up) ** 2
        except (TypeError, ValueError):
            brier_m = None

    ret_bps: Optional[float] = None
    try:
        op = float(open_px or 0.0)
        cp = float(close_px or 0.0)
        if op > 0 and cp > 0:
            ret_bps = abs((cp - op) / op) * 10000.0
    except (TypeError, ValueError):
        ret_bps = None

    if brier_m is None and ret_bps is None:
        return None

    # Without intraday curve we cannot verify positive mispricing edge,
    # so calm monotonic rounds default to neutral (~4.0) rather than overly optimistic "easy".
    if brier_m is not None:
        if brier_m <= 0.25:
            score = 3.6 + (brier_m / 0.25) * 1.9
        else:
            score = 5.5 + min(1.0, (brier_m - 0.25) / 0.45) * 4.5
        if ret_bps is not None and ret_bps < 2.0 and brier_m >= 0.20:
            score += 0.6
        est_max_loser = int(round(min(98.0, max(5.0, (brier_m ** 0.5) * 100.0))))
        if brier_m >= 0.36:
            pattern = "诱杀反转"
        elif brier_m >= 0.20:
            pattern = "贴线纠结"
        elif brier_m <= 0.04:
            pattern = "无明显错价"
        else:
            pattern = "温和回踩"
    else:
        if ret_bps is not None and ret_bps < 3.0:
            score = 6.2
            pattern = "贴线纠结"
        elif ret_bps is not None and ret_bps < 10.0:
            score = 4.6
            pattern = "温和回踩"
        else:
            score = 3.8
            pattern = "无明显错价"
        est_max_loser = 50

    score = round(max(1.0, min(10.0, score)), 1)
    lvl, lvl_txt = classify_difficulty_score(score)
    return {
        "algo_v": DIFFICULTY_ALGO_VERSION,
        "score": score,
        "level": lvl,
        "level_text": lvl_txt,
        "pattern": pattern,
        "max_loser_pct": est_max_loser,
        "crosses": None,
        "spot_crosses": None,
        "sweet_s": None,
        "win_edge_s": None,
        "peak_win_edge_pct": None,
        "false_trap_s": None,
        "tv": None,
        "source": "fallback",
    }
