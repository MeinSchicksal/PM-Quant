"""亚式 60s TWAP 结算胜率定价模型 P*、双周期波动率与微观形态归因。

100% 保真迁移自已验证的 Student-t(df=5) 胖尾定价内核：
- 使用跨链基差校准后的现货价 `spot - basis_ema` 估计 Chainlink 实时价
- 防跨链基差滞后引起的方向反转幻觉
- 最后 60 秒无缝融合已锁定的 Chainlink 轨迹均价与剩余时间亚式解析方差
- 快慢双周期（20s / 5m 取大）EWMA 波动率 + 0.9s 降采样防盘口跳动虚高
"""
from __future__ import annotations

import math
from typing import List, Optional, Tuple

from .types import OrderBook, RegimeInfo, SpotSnapshot


def student_t5_cdf(x: float) -> float:
    """精确闭式 Student-t (df=5) 累积分布函数（防 BTC 胖尾跳变过拟合）。

    注：标准 t(df=5) 标准差为 sqrt(5/3) ≈ 1.291，v3.5 的波动地板与边际参数均在此口径下联合标定，
    保持尺度不变以避免破坏历史验证胜率。
    """
    fx = float(x)
    if not math.isfinite(fx):
        if math.isnan(fx):
            return 0.5
        return 1.0 if fx > 0 else 0.0
    t = fx / math.sqrt(5.0)
    theta = math.atan(t)
    c = 1.0 / math.sqrt(1.0 + t * t)
    s = t * c
    return 0.5 + (theta + s * c * (1.0 + (2.0 / 3.0) * c * c)) / math.pi


def estimate_fair_prob(spot: float, open_price: float, tau_s: float, vol_bps: float) -> float:
    """单链胖尾胜率估计 P(S_T >= S_0)。"""
    if not all(math.isfinite(float(v)) for v in (spot, open_price, tau_s, vol_bps)):
        return 0.50
    if tau_s <= 0.5:
        return 0.99 if spot >= open_price else 0.01
    if open_price <= 0.0 or spot <= 0.0:
        return 0.50
    sigma_tau = max(1e-5, (max(0.0, vol_bps) / 10000.0) * math.sqrt(tau_s / 300.0))
    d = math.log(spot / open_price) / sigma_tau
    prob = student_t5_cdf(d)
    if not math.isfinite(prob):
        return 0.50
    return max(0.01, min(0.99, round(prob, 4)))


def estimate_p_fair(spot: SpotSnapshot, tau_s: float, min_vol_bps: float = 14.0) -> float:
    """估计 Chainlink 60s TWAP 结算价 >= 开盘基准价的公平概率 P*(Up)。"""
    vol_bps = max(float(min_vol_bps), float(spot.realized_vol_bps or min_vol_bps))
    spot_px = float(spot.price or 0.0)
    open_px = float(spot.open_price or 0.0)
    spot_open = float(spot.spot_open_price or 0.0)
    basis_ema = spot.basis_ema
    realized_60 = spot.twap_realized_60s
    poly_px = spot.poly_spot if spot.poly_spot_fresh else None

    if basis_ema is not None and spot_px > 0.0 and open_px > 0.0:
        cl_est = max(1e-6, spot_px - float(basis_ema))
        # 防基差回撤引发的方向符号反转幻觉
        if poly_px is not None and poly_px > 0.0 and spot_open > 0.0:
            s_diff = spot_px - spot_open
            p_diff = poly_px - open_px
            c_diff = cl_est - open_px
            if (s_diff > 0 and p_diff > 0 and c_diff < 0) or (s_diff < 0 and p_diff < 0 and c_diff > 0):
                cl_est = open_px

        if tau_s <= 0.5:
            final_est = float(realized_60) if (realized_60 and realized_60 > 0.0) else cl_est
            return 0.99 if final_est >= open_px else 0.01

        if tau_s <= 60.0:
            u = max(0.0, 60.0 - max(0.0, tau_s))
            avg_realized = float(realized_60) if (realized_60 and realized_60 > 0.0) else cl_est
            expected_close = (u * avg_realized + tau_s * cl_est) / 60.0
            sigma_5m = vol_bps / 10000.0
            std_close = max(1e-5, sigma_5m * math.sqrt((max(0.0, tau_s) / 300.0) / 3.0) * (max(0.0, tau_s) / 60.0))
            prob = student_t5_cdf(math.log(max(1e-6, expected_close) / open_px) / std_close)
            return max(0.01, min(0.99, round(prob, 4)))

        eff_tau = max(10.0, tau_s - 40.0)
        return estimate_fair_prob(cl_est, open_px, eff_tau, vol_bps)

    ref_open = spot_open if spot_open > 0.0 else open_px
    if ref_open > 0.0 and spot_px > 0.0:
        if tau_s <= 0.5:
            return 0.99 if spot_px >= ref_open else 0.01
        if tau_s <= 60.0:
            sigma_5m = vol_bps / 10000.0
            std_close = max(1e-5, sigma_5m * math.sqrt((max(0.0, tau_s) / 300.0) / 3.0) * (max(0.0, tau_s) / 60.0))
            prob = student_t5_cdf(math.log(max(1e-6, spot_px) / ref_open) / std_close)
            return max(0.01, min(0.99, round(prob, 4)))
        eff_tau = max(10.0, tau_s - 40.0)
        return estimate_fair_prob(spot_px, ref_open, eff_tau, vol_bps)
    return 0.50


def calculate_ewma_vol_bps(
    spot_history: List[Tuple[float, float]],
    baseline_vol_bps: float = 14.0,
    half_life_s: float = 20.0,
) -> float:
    """计算按 0.9s 降采样的 EWMA 实现波动率（折算为 5 分钟 bps）。"""
    valid = [
        (float(t), float(px))
        for t, px in spot_history
        if t is not None and px is not None and math.isfinite(float(t)) and math.isfinite(float(px)) and float(px) > 0.0
    ]
    if len(valid) < 5 or (valid[-1][0] - valid[0][0]) < 5.0:
        return baseline_vol_bps

    sampled = [valid[0]]
    for pt in valid[1:-1]:
        if (pt[0] - sampled[-1][0]) >= 0.9:
            sampled.append(pt)
    if (valid[-1][0] - sampled[-1][0]) >= 0.9:
        sampled.append(valid[-1])
    elif len(sampled) >= 2 and (valid[-1][0] - sampled[-2][0]) >= 0.9:
        sampled[-1] = valid[-1]
    if len(sampled) >= 5:
        valid = sampled

    t_end = valid[-1][0]
    decay = math.log(2.0) / max(1.0, half_life_s)
    w_var = 0.0
    w_sum = 0.0
    for i in range(1, len(valid)):
        dt = valid[i][0] - valid[i - 1][0]
        if dt <= 0.0:
            continue
        r = math.log(valid[i][1] / valid[i - 1][1])
        age = max(0.0, t_end - valid[i][0])
        w = math.exp(-decay * age)
        w_var += w * ((r * r) / dt)
        w_sum += w
    if w_sum < 1e-6:
        return baseline_vol_bps
    vol_1s = math.sqrt(max(1e-12, w_var / w_sum))
    return max(2.0, min(300.0, round(vol_1s * math.sqrt(300.0) * 10000.0, 2)))


def calculate_dual_horizon_vol_bps(
    spot_history: List[Tuple[float, float]],
    baseline_vol_bps: float = 14.0,
) -> float:
    """快（20s）与慢（300s）双周期 EWMA 波动率取保守极大值（与 pm-quant 完全一致）。"""
    if not spot_history:
        return baseline_vol_bps
    v_fast = calculate_ewma_vol_bps(spot_history, baseline_vol_bps=baseline_vol_bps, half_life_s=20.0)
    v_slow = calculate_ewma_vol_bps(spot_history, baseline_vol_bps=baseline_vol_bps, half_life_s=300.0)
    return round(max(v_fast, v_slow), 2)


def classify_regime(
    spot: SpotSnapshot,
    tau_s: float,
    book_up: OrderBook,
    book_down: OrderBook,
) -> RegimeInfo:
    """计算用于看板归因的微观市场形态（8 类标签，仅展示与统计）。"""
    ref_px = spot.poly_spot if (spot.poly_spot_fresh and spot.poly_spot) else spot.price
    ref_open = spot.open_price if spot.open_price > 0 else spot.spot_open_price
    disp_bps = ((ref_px - ref_open) / ref_open * 10000.0) if (ref_open > 0 and ref_px > 0) else 0.0
    vol = max(14.0, float(spot.realized_vol_bps or 14.0))
    elapsed = max(15.0, 300.0 - max(0.0, tau_s))
    expected_move = max(1.0, vol * math.sqrt(elapsed / 300.0))
    snr = abs(disp_bps) / expected_move
    spread = max(book_up.spread, book_down.spread)

    if tau_s < 15.0:
        tag = "tail_freeze"
    elif abs(spot.velocity_bps) >= 3.5:
        tag = "toxic"
    elif spread > 0.06:
        tag = "wide_spread"
    elif snr > 1.8:
        tag = "trending_up" if disp_bps >= 0 else "trending_down"
    elif abs(disp_bps) <= 8.0 and snr < 1.2:
        tag = "range_bound"
    elif snr >= 1.2:
        tag = "skewed_drift"
    else:
        tag = "normal_oscillation"
    return RegimeInfo(regime=tag, snr=round(snr, 2), displacement_bps=round(disp_bps, 2), spread=round(spread, 4))
