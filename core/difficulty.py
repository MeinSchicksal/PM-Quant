"""Objective per-round profitability difficulty scoring (1.0 - 10.0).

Evaluates every 5-minute binary prediction round independently from its actual
intraday probability curve (`price_history`) and settled winner — completely
independent of the strategy's own PnL — then aggregates per-round scores into
variable-length regimes and an overall 24h composite score.

Why probability-curve profitability difficulty instead of raw BTC volatility?
- A low-volatility round where BTC drifts steadily +2.5 bps and probability rises
  smoothly from 0.50 -> 0.70 -> 0.99 with zero reversal is EASY to profit from.
- A high-volatility round where the losing side spikes to 85% and backstabs in the
  final minute is EXTREMELY HARD (lethal trap), even though BTC moved a lot.
"""

from __future__ import annotations

import statistics
from typing import Any, Optional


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


def score_round_profit_difficulty(
    price_history: list[dict[str, Any]],
    winner: str,
    start_ts: float,
) -> Optional[dict[str, Any]]:
    """Compute a 1.0..10.0 profitability difficulty score for one 5-minute round.

    Dimensions (all purely objective market/curve mechanics, zero strategy feedback):
      1. Trap & late-reversal hazard (0..5.0): how strongly and how long the losing
         side led during [15s, 275s], plus late backstab severity in [180s, 280s].
      2. Curve chop & whipsaw (0..2.8): excess total variation of 5s-smoothed
         probability trajectory beyond a clean monotonic move, plus 50% crossings.
      3. Entry opportunity scarcity (0..3.2): whether the round stayed dead near
         50/50 coinflip or jumped instantly >0.76 with almost no affordable
         sweet-spot window [0.52, 0.74].
    """
    if not price_history or winner not in ("Up", "Down"):
        return None
    try:
        st = float(start_ts)
    except (TypeError, ValueError):
        return None
    if st <= 0:
        return None

    # Downsample to 1-second grid to remove tick-rate / polling-frequency bias
    sec_p: dict[int, float] = {}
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
        if rel_t < 0.0 or rel_t > 300.0:
            continue
        p_win = p_up if winner == "Up" else (1.0 - p_up)
        sec_p[int(rel_t)] = max(0.0, min(1.0, p_win))

    if len(sec_p) < 12:
        return None

    secs = sorted(sec_p.keys())
    mid_ps = [sec_p[s] for s in secs if 15 <= s <= 275]
    if not mid_ps:
        mid_ps = [sec_p[s] for s in secs]

    min_p_win = min(mid_ps)
    max_loser = max(0.0, min(1.0, 1.0 - min_p_win))

    # Duration metrics (sampling-rate-invariant: integrate actual elapsed dt between points)
    wrong_lead_s = 0.0
    sweet_s = 0.0
    dead_s = 0.0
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
        if s <= 260 and 0.52 <= pv <= 0.74:
            sweet_s += dt
        if 0.45 <= pv <= 0.55:
            dead_s += dt

    early_ps = [sec_p[s] for s in secs if 15 <= s <= 90]
    early_med = statistics.median(early_ps) if early_ps else 0.5

    late_ps = [sec_p[s] for s in secs if 180 <= s <= 280]
    late_min = min(late_ps) if late_ps else 0.5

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

    # 1. Reversal / trap hazard (0..5.0)
    trap_depth = max(0.0, (max_loser - 0.52) / 0.43)
    wrong_dur = min(1.0, wrong_lead_s / 115.0)
    late_trap = max(0.0, (0.50 - late_min) / 0.45)
    c_trap = min(5.0, 2.5 * trap_depth + 1.2 * wrong_dur + 1.6 * late_trap)

    # 2. Curve chop / whipsaw (0..2.8)
    excess_tv = max(0.0, tv - 0.65)
    c_chop = min(2.8, (excess_tv / 1.8) * 1.7 + min(1.1, crosses * 0.38))

    # 3. Entry opportunity scarcity (0..3.2)
    sweet_deficit = max(0.0, (35.0 - sweet_s) / 35.0)
    runaway_pen = (
        max(0.0, (early_med - 0.76) / 0.18) * 1.8
        if sweet_s < 18
        else 0.0
    )
    dead_ratio = min(1.0, dead_s / 130.0)
    c_opp = min(3.2, 1.4 * dead_ratio + 1.1 * sweet_deficit + runaway_pen)

    score = round(max(1.0, min(10.0, 1.0 + c_trap + c_chop + c_opp)), 1)
    lvl, lvl_txt = classify_difficulty_score(score)

    # Intuitive round pattern classification
    if max_loser >= 0.72 or late_min <= 0.38:
        pattern = "诱杀反转"
    elif crosses >= 2 or tv >= 2.0:
        pattern = "拉锯震荡"
    elif dead_s >= 100:
        pattern = "贴线纠结"
    elif sweet_s < 15 and early_med >= 0.76:
        pattern = "抢跑偏贵"
    elif score < 3.5:
        pattern = "单边顺风"
    else:
        pattern = "温和回踩"

    return {
        "score": score,
        "level": lvl,
        "level_text": lvl_txt,
        "pattern": pattern,
        "max_loser_pct": int(round(max_loser * 100.0)),
        "crosses": int(crosses),
        "sweet_s": int(sweet_s),
        "tv": round(tv, 2),
        "source": "curve",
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

    # Estimate reversal/surprise from market Brier score:
    # - brier_m <= 0.05 -> clean monotonic winner (market already >=78% right)
    # - brier_m == 0.25 -> 50/50 coinflip at midpoint
    # - brier_m >= 0.45 -> market leaned >67% wrong at midpoint -> trap/reversal!
    if brier_m is not None:
        if brier_m <= 0.25:
            # 0.04 -> ~2.4, 0.12 -> ~3.6, 0.25 -> ~5.5
            score = 1.8 + (brier_m / 0.25) * 3.7
        else:
            # 0.25 -> 5.5, 0.55 -> 8.8, 0.80+ -> 10.0
            score = 5.5 + min(1.0, (brier_m - 0.25) / 0.45) * 4.5
        if ret_bps is not None and ret_bps < 2.0 and brier_m >= 0.20:
            score += 0.6
        est_max_loser = int(round(min(98.0, max(5.0, (brier_m ** 0.5) * 100.0))))
        if brier_m >= 0.36:
            pattern = "诱杀反转"
        elif brier_m >= 0.20:
            pattern = "贴线纠结"
        elif brier_m <= 0.04:
            pattern = "单边顺风"
        else:
            pattern = "温和回踩"
    else:
        # Only open/close available
        if ret_bps is not None and ret_bps < 3.0:
            score = 6.2
            pattern = "贴线纠结"
        elif ret_bps is not None and ret_bps < 10.0:
            score = 4.2
            pattern = "温和回踩"
        else:
            score = 2.6
            pattern = "单边顺风"
        est_max_loser = 50

    score = round(max(1.0, min(10.0, score)), 1)
    lvl, lvl_txt = classify_difficulty_score(score)
    return {
        "score": score,
        "level": lvl,
        "level_text": lvl_txt,
        "pattern": pattern,
        "max_loser_pct": est_max_loser,
        "crosses": None,
        "sweet_s": None,
        "tv": None,
        "source": "fallback",
    }
