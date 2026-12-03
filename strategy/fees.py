"""Polymarket 5m 加密市场 Taker 手续费计算模块。

对齐 Polymarket CLOB V2 最新官方规则：
1. 生产线性抛物线公式：Fee(USD) = shares * feeRate * (p * (1 - p))^exponent，5m BTC 市场标准为 rate=0.05, exponent=1。
2. BUY 订单扣费口径：Taker 手续费不额外扣除 pUSD 现金，而是从买到的 Outcome Shares 中扣除等值股数 fee_shares = Fee(USD) / p。
"""
from __future__ import annotations

import math
from typing import Optional


def taker_fee_per_share(
    price: float,
    fee_rate: float = 0.05,
    model: str = "linear_conservative",
    v2_quadratic_rate: float = 0.25,
    exponent: Optional[float] = None,
) -> float:
    """计算每股 Taker 手续费等值美元（USD/股）。"""
    if not (math.isfinite(float(price)) and math.isfinite(float(fee_rate))):
        return 0.0
    p = max(0.0, min(1.0, float(price)))
    pq = p * (1.0 - p)
    if exponent is not None and math.isfinite(float(exponent)) and float(exponent) >= 0.0:
        r = max(0.0, float(fee_rate))
        return max(0.0, r * (pq ** float(exponent)))
    if model == "clob_v2_quadratic":
        r = max(0.0, float(v2_quadratic_rate))
        return max(0.0, r * pq * pq)
    return max(0.0, float(fee_rate) * pq)


def buy_fee_shares(gross_shares: float, price: float, fee_usd: float) -> float:
    """计算 BUY 订单从所得 Outcome Shares 中扣除的手续费股数。"""
    if not (math.isfinite(gross_shares) and math.isfinite(price) and math.isfinite(fee_usd)):
        return 0.0
    if gross_shares <= 0.0 or price <= 1e-6 or fee_usd <= 0.0:
        return 0.0
    return min(float(gross_shares), max(0.0, float(fee_usd) / float(price)))


def buy_net_shares_factor(price: float, fee_usd_per_share: float, fee_in_shares: bool = True) -> float:
    """买入 1 毛股在扣费后实际到手的净股数比例（fee_in_shares=True 时为 1 - fee/p）。"""
    if not fee_in_shares:
        return 1.0
    p = max(0.01, float(price))
    return max(0.0, 1.0 - max(0.0, float(fee_usd_per_share)) / p)


def buy_expected_edge(p_side: float, price: float, fee_usd_per_share: float, fee_in_shares: bool = True) -> float:
    """计算买入 1 毛股的真实扣费净期望边际（USD/毛股）。

    - fee_in_shares=True：EV = P* * (1 - fee/p) - p
    - fee_in_shares=False：EV = P* - (p + fee)
    """
    p = float(price)
    f = max(0.0, float(fee_usd_per_share))
    if fee_in_shares:
        return float(p_side) * buy_net_shares_factor(p, f, True) - p
    return float(p_side) - (p + f)
