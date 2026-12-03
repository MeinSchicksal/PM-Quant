"""Pure strategy parameters ported from pm-live (no exchange / ledger dependencies).

The dataclass below is a faithful copy of pm-live `StrategyConfig`. Runtime
overrides live in the single source of truth `config.PARAMS["LIVE_STRATEGY"]`,
so a v3.7 paper run can reproduce the pm-live strategy exactly while keeping
the pm-quant simulator as the execution backend.
"""
from __future__ import annotations

from dataclasses import dataclass, fields
from typing import Any, Dict

# Code-level absolute cap: never overridable by env or config (mirrors pm-live).
FAK_SLIPPAGE_HARD_CAP_TICKS = 0.04


@dataclass
class StrategyConfig:
    """Pure strategy math parameters (v3.5 / s1.0 pure-Taker core + pm-live upgrades)."""

    # 1. Position sizing / integer lots
    lot_size: float = 5.0
    min_order_shares: float = 5.0
    max_lots_per_side: int = 4
    max_net_lots: int = 2
    max_entries_per_window: int = 4

    # 2. Pricing / fees (CLOB V2: fee deducted from outcome shares)
    min_model_vol_bps: float = 14.0
    fee_model: str = "linear_conservative"
    taker_fee_rate: float = 0.05
    v2_quadratic_rate: float = 0.25
    buy_fee_in_shares: bool = True

    # 3. 5-minute phase timing
    entry_max_tau_s: float = 280.0
    early_phase_min_tau_s: float = 240.0
    late_no_new_entry_tau_s: float = 30.0
    entry_min_tau_s: float = 15.0

    # 4. Entry / dynamic net edge / tiered FAK buffer
    # v3.7: forward-buy only. The pm-live inverted-buy branch was removed entirely.
    entry_min_prob: float = 0.53
    entry_min_price: float = 0.20
    entry_max_price: float = 0.74
    min_taker_edge: float = 0.035
    price_edge_pivot: float = 0.55
    price_edge_slope: float = 0.05
    early_tau_pivot_s: float = 240.0
    early_tau_max_premium: float = 0.025
    vol_edge_pivot_bps: float = 25.0
    vol_edge_slope: float = 0.0008
    vol_edge_max_premium: float = 0.030
    max_taker_spread: float = 0.04
    taker_ioc_slippage_ticks: float = 0.02
    taker_slippage_headroom_l1: float = 0.05
    taker_slippage_ticks_l1: float = 0.03
    taker_slippage_headroom_l2: float = 0.10
    taker_slippage_ticks_l2: float = 0.04
    taker_reject_cooldown_s: float = 0.80

    # 5. Pyramid add
    enable_pyramid_add: bool = True
    pyramid_allow_after_flip: bool = True
    pyramid_min_tau_s: float = 30.0
    pyramid_max_tau_s: float = 240.0
    pyramid_min_prob: float = 0.54
    pyramid_max_prob_drop: float = 0.06
    pyramid_min_price: float = 0.20
    pyramid_max_price: float = 0.65
    pyramid_max_above_avg: float = 0.15
    pyramid_max_spread: float = 0.04
    pyramid_min_taker_edge: float = 0.035
    enable_pyramid_pullback_guard: bool = True
    pyramid_pullback_peak_prob: float = 0.80
    pyramid_pullback_min_dd: float = 0.15
    pyramid_pullback_30s_drop: float = 0.05
    secondary_entry_cooldown_s: float = 6.0
    reentry_cooldown_s: float = 10.0

    # 6. Terminal break-even flip
    enable_reversal_flip: bool = True
    max_flips_per_window: int = 1
    flip_cooldown_s: float = 8.0
    flip_max_held_prob: float = 0.42
    flip_min_opp_prob: float = 0.58
    flip_min_price: float = 0.20
    flip_max_price: float = 0.64
    flip_max_spread: float = 0.05
    flip_min_taker_edge: float = 0.035
    flip_max_shares: float = 12.0
    flip_max_total_window_cost: float = 14.0
    flip_require_breakeven: bool = True
    flip_target_profit_usd: float = 0.0

    # 7. Microstructure guards
    min_entry_ask1_shares: float = 12.0
    min_entry_ask_depth: float = 25.0
    min_obi_bid_depth: float = 15.0
    max_obi_ask_bid_ratio: float = 5.0
    signal_persist_s: float = 0.0
    entry_max_adverse_spot_bps: float = 1.5
    anti_toxicity_shock_bps: float = 1.5
    vol_adaptive_shock: bool = True
    vol_adaptive_shock_cap_bps: float = 3.5
    max_entry_vol_bps: float = 75.0
    book_consistency_tolerance: float = 0.015
    basis_anomaly_max_usd: float = 80.0
    basis_anomaly_recover_usd: float = 50.0

    # 8. Auto take-profit / patient stop-loss (FAK SELL, paper only)
    auto_exit_enabled: bool = False
    auto_tp_min_hold_s: float = 8.0
    auto_tp_min_profit_usd: float = 0.15
    auto_tp_min_profit_pct: float = 0.35
    auto_tp_trail_drawdown: float = 0.07
    auto_tp_adverse_vel_bps: float = 6.0
    auto_tp_near_line_tau_s: float = 75.0
    auto_tp_near_line_min_bid: float = 0.75
    auto_tp_near_line_max_gap_usd: float = 15.0
    auto_sl_min_hold_s: float = 50.0
    auto_sl_max_tau_s: float = 130.0
    auto_sl_max_prob: float = 0.25
    auto_sl_min_loss_usd: float = 0.15
    auto_sl_persist_s: float = 15.0
    auto_sl_min_bid: float = 0.12
    auto_sl_max_bid: float = 0.28
    auto_exit_floor_slip_ticks: float = 0.03
    auto_exit_max_attempts: int = 2
    basis_anomaly_recover_s: float = 5.0
    max_plausible_edge: float = 0.24
    max_plausible_edge_persist_s: float = 3.0
    poly_price_max_age_s: float = 10.0
    basis_max_age_s: float = 120.0
    deadman_timeout_s: float = 4.0

    # 9. Paper-only realism knobs (v3.7 additions, not present in pm-live)
    sim_fak_budget_pricing: bool = True   # notional = shares * limit_price; actual shares = notional / fill vwap
    sim_latency_scenario: str = "rtt"     # "rtt" (pm-quant dynamic) | "cross_continent" (pm-live measured p50/p90)


def build_strategy_config(overrides: Dict[str, Any] | None = None) -> StrategyConfig:
    """Build a StrategyConfig, applying lowercase field overrides from config.PARAMS."""
    cfg = StrategyConfig()
    for name, value in (overrides or {}).items():
        if hasattr(cfg, name) and value is not None:
            setattr(cfg, name, value)
    return cfg


def config_to_dict(cfg: StrategyConfig) -> Dict[str, Any]:
    return {f.name: getattr(cfg, f.name) for f in fields(cfg)}
