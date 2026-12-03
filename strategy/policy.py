"""PM-Live 纯 Taker FAK 策略决策引擎（精准提纯自 v3.5 / s1.0 最优核）。

零 Maker 包袱、零历史实验开关、100% 纯函数确定性输出：
1. 开盘校准（前 20s）→ 早盘试探（20~60s，硬限 5 股禁加仓，线性早盘边际溢价）
   → 中盘错价加仓（60~270s，净敞口上限 10 股，价格 <=$0.65，允许 P* 容差 <=6%）
   → 尾盘收官（最后 30s 停新开仓/加仓，仅留 Flip 逃生）→ 最后 15s 全线冻结。
2. 下单前基于可见 L2 深度逐档计算 VWAP 与原生 FAK 限价上限（硬锁正净边际 + 预算 + Flip 保本）。
3. 终局保本反转调仓（Flip）：一次买够 5~12 整数股（单窗最多 1 次，总投入 <=$14，价格 <=$0.64），
   并强制锁定翻后方向 `last_flip_side`，杜绝任何部分成交场景下买回已弃方向。
"""
from __future__ import annotations

from dataclasses import replace
import math
from typing import Optional, Tuple

from .config import FAK_SLIPPAGE_HARD_CAP_TICKS, StrategyConfig
from .estimator import estimate_p_fair
from .fees import buy_expected_edge, buy_net_shares_factor, taker_fee_per_share
from .types import OrderBook, Position, Side, Signal, SpotSnapshot, WindowContext


def _fee(
    price: float,
    cfg: StrategyConfig,
    fee_rate_override: Optional[float] = None,
    fee_exp_override: Optional[float] = None,
) -> float:
    if fee_rate_override is not None and math.isfinite(float(fee_rate_override)) and float(fee_rate_override) >= 0.0:
        return taker_fee_per_share(
            price,
            fee_rate=float(fee_rate_override),
            model=cfg.fee_model,
            v2_quadratic_rate=cfg.v2_quadratic_rate,
            exponent=fee_exp_override,
        )
    return taker_fee_per_share(
        price,
        fee_rate=cfg.taker_fee_rate,
        model=cfg.fee_model,
        v2_quadratic_rate=cfg.v2_quadratic_rate,
    )


def _cash_per_share(
    price: float,
    cfg: StrategyConfig,
    fee_rate_override: Optional[float] = None,
    fee_exp_override: Optional[float] = None,
) -> float:
    """买入 1 毛股的实际现金占用（buy_fee_in_shares=True 时仅占 pUSD=price，不再额外扣现金费）。"""
    p = float(price)
    if cfg.buy_fee_in_shares:
        return p
    return p + _fee(p, cfg, fee_rate_override, fee_exp_override)


def _breakeven_cost_per_share(
    price: float,
    cfg: StrategyConfig,
    fee_rate_override: Optional[float] = None,
    fee_exp_override: Optional[float] = None,
) -> float:
    """终局保本核算下每股等效成本：buy_fee_in_shares=True 时为 p + fee/p（含扣股损耗），否则为 p + fee。"""
    p = max(0.01, float(price))
    f = _fee(p, cfg, fee_rate_override, fee_exp_override)
    if cfg.buy_fee_in_shares:
        return p + (f / p)
    return p + f


def required_entry_edge(
    price: float,
    tau_s: float,
    base_edge: float,
    vol_bps: float,
    cfg: StrategyConfig,
) -> float:
    """动态净边际门槛 = 基础边际 + 高价坡度溢价 + 早盘溢价 + 高波溢价。"""
    px_prem = max(0.0, float(price) - cfg.price_edge_pivot) * max(0.0, cfg.price_edge_slope)
    if tau_s > cfg.early_tau_pivot_s and cfg.early_tau_max_premium > 0.0:
        span = max(1.0, cfg.entry_max_tau_s - cfg.early_tau_pivot_s)
        tau_prem = min(1.0, (tau_s - cfg.early_tau_pivot_s) / span) * cfg.early_tau_max_premium
    else:
        tau_prem = 0.0
    if vol_bps > cfg.vol_edge_pivot_bps and cfg.vol_edge_slope > 0.0:
        vol_prem = min(cfg.vol_edge_max_premium, (vol_bps - cfg.vol_edge_pivot_bps) * cfg.vol_edge_slope)
    else:
        vol_prem = 0.0
    return float(base_edge) + px_prem + tau_prem + vol_prem


def effective_adverse_shock_bps(live_vol_bps: float, cfg: StrategyConfig) -> float:
    """方向性防接飞刀 2.5s 阈值（单一清晰基线 + 5m 实时波动平滑缩放并封顶）。"""
    base = max(0.0, float(cfg.entry_max_adverse_spot_bps))
    if not cfg.vol_adaptive_shock:
        return base
    sigma_2p5 = max(0.0, float(live_vol_bps)) * math.sqrt(2.5 / 300.0)
    return max(base, min(cfg.vol_adaptive_shock_cap_bps, 1.05 * sigma_2p5))


def walk_ask_vwap(book: OrderBook, size: float) -> Tuple[float, float, float]:
    """发单前扫描可见 L2 卖盘，返回 (可成交股数, 成交均价 VWAP, 最差成交档位)。"""
    if not math.isfinite(size) or size <= 0.0:
        return 0.0, 0.0, 0.0
    filled = 0.0
    notional = 0.0
    worst = 0.0
    for px, sz in book.asks:
        if filled >= size - 1e-9:
            break
        fpx, fsz = float(px), float(sz)
        if not (math.isfinite(fpx) and math.isfinite(fsz)) or not (0.0 < fpx < 1.0) or fsz <= 0.0:
            continue
        take = min(size - filled, fsz)
        filled += take
        notional += take * fpx
        worst = fpx
    if filled <= 1e-9:
        return 0.0, 0.0, 0.0
    return filled, notional / filled, worst


def is_books_consistent(book_up: OrderBook, book_down: OrderBook, tol: float) -> bool:
    """校验 Up/Down 双边盘口无倒挂/错乱（容忍 1 tick 异步 WS 抖动）。"""
    au, ad = book_up.best_ask, book_down.best_ask
    bu, bd = book_up.best_bid, book_down.best_bid
    if au is None or ad is None or bu is None or bd is None:
        return False
    return (
        (au + ad >= 1.0 - tol - 1e-9)
        and (bu + bd <= 1.0 + tol + 1e-9)
        and (bu < au)
        and (bd < ad)
    )


def resolve_fak_slippage_ticks(
    sig_px: float,
    p_side: float,
    base_edge: float,
    tau_s: float,
    live_vol_bps: float,
    cfg: StrategyConfig,
    use_dynamic_edge: bool = True,
    fee_rate_override: Optional[float] = None,
    fee_exp_override: Optional[float] = None,
) -> float:
    """按「发单瞬间净边际余量」分档给出 FAK 限价缓冲上限（单位 USD/股）。

    - 普通信号：维持 cfg.taker_ioc_slippage_ticks（默认 +2¢），行为与旧版一致；
    - 净边际高出动态门槛 >= L1（默认 5 个百分点）：放宽到 +3¢；
    - 高出 >= L2（默认 10 个百分点）：放宽到 +4¢；
    - 任何档位、任何误配都受 FAK_SLIPPAGE_HARD_CAP_TICKS(4¢) 绝对硬顶封死。

    净边际与门槛都在 sig_px(eff_ask) 处、用与 evaluate_signal 完全相同的
    fee / buy_expected_edge / required_entry_edge 复算，保证分档判定与入场判定同源。
    注意：本函数只放宽「搜索上界」，最终成交价仍由 _ok_at 逐 tick 硬锁正净边际，
    因此放宽缓冲绝不会放行负边际单。
    """
    hard = float(FAK_SLIPPAGE_HARD_CAP_TICKS)
    base = max(0.0, min(hard, float(cfg.taker_ioc_slippage_ticks)))
    # 反向买模式下 p_eff - ask 天然偏大，不触发 L1/L2 放宽，锁回基础滑点缓冲防止每笔自动追高 +4¢
    if cfg.invert_signals:
        return base
    l1 = max(base, min(hard, float(cfg.taker_slippage_ticks_l1)))
    l2 = max(l1, min(hard, float(cfg.taker_slippage_ticks_l2)))
    if not (math.isfinite(sig_px) and math.isfinite(p_side) and math.isfinite(base_edge)) or sig_px <= 0.0:
        return base

    fee = _fee(sig_px, cfg, fee_rate_override, fee_exp_override)
    edge = buy_expected_edge(p_side, sig_px, fee, cfg.buy_fee_in_shares)
    req = (
        required_entry_edge(sig_px, tau_s, base_edge, live_vol_bps, cfg)
        if use_dynamic_edge
        else float(base_edge)
    )
    headroom = edge - req
    if not math.isfinite(headroom):
        return base

    h1, h2 = float(cfg.taker_slippage_headroom_l1), float(cfg.taker_slippage_headroom_l2)
    if (not math.isfinite(h2)) or (not math.isfinite(h1)):
        return base
    if headroom >= h2 - 1e-9:
        return min(hard, l2)
    if headroom >= h1 - 1e-9:
        return min(hard, l1)
    return base


def compute_fak_limit_price(
    sig_px: float,
    p_side: float,
    base_edge: float,
    tau_s: float,
    live_vol_bps: float,
    max_cap_px: float,
    cfg: StrategyConfig,
    use_dynamic_edge: bool = True,
    min_sweep_px: Optional[float] = None,
    max_cost_per_share: Optional[float] = None,
    max_breakeven_cost_per_share: Optional[float] = None,
    fee_rate_override: Optional[float] = None,
    fee_exp_override: Optional[float] = None,
) -> Optional[float]:
    """发单前精确计算 1¢ 步长的原生 FAK 最差价格封顶，硬锁正净边际与预算/保本。"""
    if not (math.isfinite(sig_px) and math.isfinite(p_side) and math.isfinite(max_cap_px)):
        return None
    if sig_px <= 0.0 or max_cap_px < 0.01:
        return None
    if min_sweep_px is not None and (not math.isfinite(min_sweep_px) or min_sweep_px > max_cap_px + 1e-6):
        return None

    cap_tick = max(0.01, min(0.99, math.floor(max_cap_px * 100.0 + 1e-9) / 100.0))
    floor_px = max(sig_px, float(min_sweep_px or 0.0))
    # 绝对硬顶：限价相对信号价最多 +4¢，向下取整到 1¢ tick（禁止向上进位越界）。
    # 若 min_sweep_px 要求的扫单下界本身已越过硬顶，直接拒单，绝不绕过封顶去抬 cap。
    hard_cap_tick = max(
        0.01,
        min(0.99, math.floor((sig_px + FAK_SLIPPAGE_HARD_CAP_TICKS) * 100.0 + 1e-9) / 100.0),
    )
    if floor_px > hard_cap_tick + 1e-6:
        return None
    floor_tick = max(
        0.01,
        min(0.99, cap_tick, hard_cap_tick, math.ceil(floor_px * 100.0 - 1e-9) / 100.0),
    )
    if floor_px > cap_tick + 1e-6:
        return None
    # 普通档沿用原有 round(sig + 2¢) 语义，行为与旧版完全一致；
    # 放宽档同样按 round 计算，但一律由 hard_cap_tick 夹住，绝不越过 4¢ 硬顶。
    slip_ticks = resolve_fak_slippage_ticks(
        sig_px, p_side, base_edge, tau_s, live_vol_bps, cfg,
        use_dynamic_edge=use_dynamic_edge,
        fee_rate_override=fee_rate_override,
        fee_exp_override=fee_exp_override,
    )
    slip_cap = min(hard_cap_tick, round(sig_px + slip_ticks, 2))
    cap = max(floor_tick, min(0.99, cap_tick, hard_cap_tick, slip_cap))
    c_hi = int(math.floor(cap * 100.0 + 1e-9))
    c_lo = max(1, int(math.ceil(floor_tick * 100.0 - 1e-9)))

    def _ok_at(p: float) -> bool:
        if p > max_cap_px + 1e-6:
            return False
        f_p = _fee(p, cfg, fee_rate_override, fee_exp_override)
        cash_u = p if cfg.buy_fee_in_shares else (p + f_p)
        if max_cost_per_share is not None and (cash_u > max_cost_per_share + 1e-6):
            return False
        if max_breakeven_cost_per_share is not None:
            be_u = _breakeven_cost_per_share(p, cfg, fee_rate_override, fee_exp_override)
            if be_u > max_breakeven_cost_per_share + 1e-6:
                return False
        req = required_entry_edge(p, tau_s, base_edge, live_vol_bps, cfg) if use_dynamic_edge else base_edge
        edge_p = buy_expected_edge(p_side, p, f_p, cfg.buy_fee_in_shares)
        return edge_p >= req - 1e-6

    for c in range(c_hi, c_lo - 1, -1):
        p = c / 100.0
        if _ok_at(p):
            return p

    if _ok_at(floor_tick):
        return round(floor_tick, 2)
    return None


def _effective_lot_size(ctx: WindowContext, cfg: StrategyConfig) -> float:
    """获取本窗基础单手整数股数（未覆写时回退 cfg.lot_size=5）。"""
    min_sh = int(round(cfg.min_order_shares))
    if ctx.lot_size_override is not None and math.isfinite(float(ctx.lot_size_override)) and float(ctx.lot_size_override) >= min_sh - 1e-6:
        return float(max(min_sh, int(round(float(ctx.lot_size_override)))))
    return float(max(min_sh, int(round(float(cfg.lot_size)))))


def _resolve_order_size(
    target_lot: float,
    book: OrderBook,
    max_px: float,
    live_vol: float,
    ctx: WindowContext,
    cfg: StrategyConfig,
) -> float:
    """在已放大手数(>5股)时执行非叠加微观逆风缩手 + L2 有效深度自适应截断（四舍五入取整，保底 5 股）。"""
    min_sh = int(round(cfg.min_order_shares))
    want = int(round(float(target_lot)))
    if want <= min_sh:
        return float(min_sh)

    # 若本窗尚未在切窗层面缩过手，且实时遇到高波动(>45bps)或宽点差(>$0.06)，单次乘 0.70 四舍五入（绝不叠加）
    if (not ctx.sizing_already_throttled) and (
        live_vol > float(ctx.micro_high_vol_bps) or book.spread > float(ctx.micro_wide_spread) + 1e-6
    ):
        want = max(min_sh, int(round(want * float(ctx.micro_headwind_scale))))

    # L2 有效卖盘深度自适应截断（仅统计 <= max_px 的卖盘深度，防大单买不进或扫穿滑点）
    avail_depth = sum(
        float(sz)
        for px, sz in book.asks
        if math.isfinite(float(px)) and math.isfinite(float(sz)) and 0.0 < float(px) <= max_px + 1e-6 and float(sz) > 0.0
    )
    if avail_depth > 0.0:
        depth_cap = int(round(avail_depth * float(ctx.depth_fill_ratio)))
        if depth_cap < want:
            want = max(min_sh, min(want, depth_cap))
    return float(max(min_sh, want))


def compute_flip_shares(
    held_leg_cost: float,
    committed: float,
    opp_shares: float,
    held_total_shares: float,
    opp_book: OrderBook,
    available_cap: float,
    window_budget: float,
    max_net_shares_cap: float,
    cfg: StrategyConfig,
    max_order_notional_usd: float = 15.0,
    fee_rate_override: Optional[float] = None,
    fee_exp_override: Optional[float] = None,
    lot_size_override: Optional[float] = None,
    flip_max_shares_override: Optional[float] = None,
    flip_max_window_cost_override: Optional[float] = None,
) -> float:
    """计算终局导向动态整数股反手（默认 5..12 股，大资金档位联动放大至最高 1000 股，同步校验 worst_px 保本）。"""
    ask0 = opp_book.best_ask
    if ask0 is None or not (0.0 < ask0 < 0.99):
        return 0.0

    eff_lot = float(lot_size_override) if (lot_size_override is not None and lot_size_override >= cfg.min_order_shares - 1e-6) else float(cfg.lot_size)
    eff_flip_max_sh = float(flip_max_shares_override) if (flip_max_shares_override is not None and flip_max_shares_override >= cfg.min_order_shares - 1e-6) else float(cfg.flip_max_shares)
    eff_flip_max_cost = float(flip_max_window_cost_override) if (flip_max_window_cost_override is not None and flip_max_window_cost_override > 0.0) else float(cfg.flip_max_total_window_cost)

    be_u0 = _breakeven_cost_per_share(float(ask0), cfg, fee_rate_override, fee_exp_override)
    unit_profit = max(0.05, 1.0 - be_u0)
    base_cost = max(held_leg_cost, committed)
    target_cost = base_cost + max(0.0, float(cfg.flip_target_profit_usd))
    need_payout = max(0.0, target_cost - opp_shares)
    min_sh = int(math.ceil(cfg.min_order_shares - 1e-9))
    q_target = max(min_sh, int(math.ceil(need_payout / unit_profit - 1e-9)))
    max_sh = max(min_sh, int(round(eff_flip_max_sh)))

    eff_budget = min(window_budget, eff_flip_max_cost)
    rem_cash = max(0.0, min(available_cap, eff_budget - committed))
    order_cap = max(1.0, float(max_order_notional_usd))
    vis_depth = sum(float(sz) for _, sz in opp_book.asks)
    side_tol = 0.30 * eff_lot * cfg.max_lots_per_side
    net_tol = 0.30 * eff_lot
    max_side_total = eff_lot * cfg.max_lots_per_side + side_tol
    q_upper = min(
        max_sh,
        int(math.floor(vis_depth + 1e-6)),
        int(math.floor(max(0.0, max_side_total - opp_shares) + 1e-6)),
        int(math.floor(max(0.0, held_total_shares + max_net_shares_cap + net_tol - opp_shares) + 1e-6)),
    )
    if q_upper < min_sh:
        return 0.0

    if cfg.flip_require_breakeven:
        for q in range(max(min_sh, q_target), q_upper + 1):
            vis_filled, vis_vwap, worst_px = walk_ask_vwap(opp_book, float(q))
            if vis_filled < float(q) - 1e-6:
                continue
            if not (cfg.flip_min_price - 1e-6 <= vis_vwap <= cfg.flip_max_price + 1e-6):
                continue
            worst_tick = math.ceil(worst_px * 100.0 - 1e-9) / 100.0
            if worst_tick > cfg.flip_max_price + 1e-6:
                continue
            need_cash = float(q) * _cash_per_share(vis_vwap, cfg, fee_rate_override, fee_exp_override)
            worst_cash = float(q) * _cash_per_share(worst_tick, cfg, fee_rate_override, fee_exp_override)
            if need_cash > rem_cash + 1e-9 or (float(q) * worst_tick) > order_cap + 1e-9:
                break
            if worst_cash > rem_cash + 1e-9:
                continue
            # 同时校验按 worst_tick 扫单时仍能满足终局保本（含扣股损耗与目标利润），防后续 compute_fak_limit_price 返回 None 误杀
            net_factor_vwap = buy_net_shares_factor(vis_vwap, _fee(vis_vwap, cfg, fee_rate_override, fee_exp_override), cfg.buy_fee_in_shares)
            net_factor_worst = buy_net_shares_factor(worst_tick, _fee(worst_tick, cfg, fee_rate_override, fee_exp_override), cfg.buy_fee_in_shares)
            ok_vwap = (opp_shares + float(q) * net_factor_vwap) >= (target_cost + need_cash - 1e-6)
            ok_worst = (opp_shares + float(q) * net_factor_worst) >= (target_cost + worst_cash - 1e-6)
            if ok_vwap and ok_worst:
                return float(q)
        return 0.0

    for q in range(min(q_target, q_upper), min_sh - 1, -1):
        vis_filled, vis_vwap, worst_px = walk_ask_vwap(opp_book, float(q))
        if vis_filled >= float(q) - 1e-6 and cfg.flip_min_price - 1e-6 <= vis_vwap <= cfg.flip_max_price + 1e-6:
            need_cash = float(q) * _cash_per_share(vis_vwap, cfg, fee_rate_override, fee_exp_override)
            if need_cash <= rem_cash + 1e-9 and (float(q) * worst_px) <= order_cap + 1e-9:
                return float(q)
    return 0.0


def _check_book_microstructure(
    side: Side,
    book: OrderBook,
    size: float,
    max_cap_px: float,
    cfg: StrategyConfig,
) -> Optional[str]:
    """Polymarket L2 盘口防毒门控：拦截极薄一碰就碎盘口，以及买盘抽空+卖盘压顶的甩卖毒单。"""
    if not book.asks:
        return f"卖盘为空 ({side})"
    ask1_sz = float(book.asks[0][1])
    if cfg.min_entry_ask1_shares > 0.0 and ask1_sz < float(cfg.min_entry_ask1_shares) - 1e-6:
        return f"薄盘过滤 ({side} 卖一={ask1_sz:.1f}股 < {cfg.min_entry_ask1_shares:.0f}股)"

    if cfg.min_entry_ask_depth > 0.0:
        valid_ask_depth = sum(
            float(sz)
            for px, sz in book.asks
            if math.isfinite(float(px)) and math.isfinite(float(sz)) and 0.0 < float(px) <= float(max_cap_px) + 1e-6 and float(sz) > 0.0
        )
        req_depth = max(float(cfg.min_entry_ask_depth), float(size) * 1.15)
        if valid_ask_depth < req_depth - 1e-6:
            return f"有效卖盘深度不足 ({side} {valid_ask_depth:.1f}股 < {req_depth:.0f}股)"

    bid_3 = sum(float(sz) for _, sz in book.bids[:3] if math.isfinite(float(sz)) and float(sz) > 0.0)
    ask_3 = sum(float(sz) for _, sz in book.asks[:3] if math.isfinite(float(sz)) and float(sz) > 0.0)
    if cfg.min_obi_bid_depth > 0.0 and bid_3 < float(cfg.min_obi_bid_depth) - 1e-6:
        return f"买盘枯竭防毒 ({side} 买3档={bid_3:.1f}股 < {cfg.min_obi_bid_depth:.0f}股)"
    if cfg.max_obi_ask_bid_ratio > 0.0 and ask_3 > 50.0 and (ask_3 / max(1e-6, bid_3)) > float(cfg.max_obi_ask_bid_ratio):
        return f"盘口卖压失衡防毒 ({side} 卖/买={ask_3:.0f}/{bid_3:.0f})"
    return None


def _is_adverse_shock(side: Side, spot: SpotSnapshot, thresh_bps: float, *, invert: bool = False) -> bool:
    """方向性防接飞刀：主现货源或 Binance 永续先导任一反向急砸超阈值即拦截逆势买单（反向买模式下同步取反）。"""
    vel = float(spot.velocity_bps or 0.0)
    perp_v = spot.perp_velocity_bps
    eff_side: Side = ("Down" if side == "Up" else "Up") if invert else side
    if eff_side == "Up":
        return vel <= -thresh_bps or (perp_v is not None and float(perp_v) <= -thresh_bps)
    return vel >= thresh_bps or (perp_v is not None and float(perp_v) >= thresh_bps)


def _resolve_post_flip_side_lock(ctx: WindowContext, net_gap: float) -> Optional[Side]:
    if ctx.last_flip_side in ("Up", "Down"):
        return ctx.last_flip_side
    if abs(net_gap) > 1e-4:
        return "Up" if net_gap > 0 else "Down"
    return None


def _notional_price_cap(size: float, max_order_notional_usd: float) -> float:
    """将单笔名义上限折算为 1¢ 步长限价封顶，避免策略生成被风控一刀切拦截的超限委托。"""
    if size <= 1e-9 or not math.isfinite(max_order_notional_usd) or max_order_notional_usd <= 0.0:
        return 0.99
    return min(0.99, math.floor((float(max_order_notional_usd) / float(size)) * 100.0 + 1e-9) / 100.0)


def _pyramid_constraints(
    *,
    side: Side,
    p_side: float,
    side_avg: float,
    locked_side: Optional[Side],
    ctx: WindowContext,
    cfg: StrategyConfig,
    base_max_px: float = 0.99,
    base_max_spread: float = 1.0,
) -> Optional[Tuple[float, float, float, float]]:
    """统一校验中盘/翻后加仓约束，返回 (min_px, max_px, max_spread, base_edge)；不满足返回 None。"""
    if locked_side is not None and side != locked_side:
        return None
    if p_side < cfg.pyramid_min_prob:
        return None
    if ctx.active_leg_entry_prob is not None and (ctx.active_leg_entry_prob - p_side) > cfg.pyramid_max_prob_drop + 1e-6:
        return None
    max_px = min(base_max_px, cfg.pyramid_max_price)
    if side_avg > 1e-6:
        max_px = min(max_px, side_avg + cfg.pyramid_max_above_avg)
    max_spread = min(base_max_spread, cfg.pyramid_max_spread)
    return cfg.pyramid_min_price, max_px, max_spread, cfg.pyramid_min_taker_edge


def _is_pyramid_pullback_falling(
    side: Side,
    eff_ask: float,
    ctx: WindowContext,
    cfg: StrategyConfig,
) -> bool:
    """高位大幅回撤 + 近 30s 仍在阴跌时暂停加仓（不拦首仓、不拦 Flip，盘口企稳后自动恢复允许）。"""
    if not cfg.enable_pyramid_pullback_guard:
        return False
    peak = float(ctx.peak_prob_up if side == "Up" else ctx.peak_prob_down)
    chg_30 = ctx.prob_chg_30s_up if side == "Up" else ctx.prob_chg_30s_down
    if chg_30 is None or not (math.isfinite(peak) and math.isfinite(float(chg_30)) and math.isfinite(eff_ask)):
        return False
    return (
        peak >= cfg.pyramid_pullback_peak_prob - 1e-9
        and (peak - float(eff_ask)) >= cfg.pyramid_pullback_min_dd - 1e-9
        and float(chg_30) <= -cfg.pyramid_pullback_30s_drop + 1e-9
    )


def _plan_inventory_management(
    *,
    held_side: Side,
    held_shares: float,
    held_total_shares: float,
    held_basis: float,
    held_leg_cost: float,
    opp_side: Side,
    opp_shares: float,
    held_book: OrderBook,
    opp_book: OrderBook,
    p_held: float,
    spot: SpotSnapshot,
    ctx: WindowContext,
    cfg: StrategyConfig,
    books_ok: bool,
) -> Signal:
    """有单边敞口时的持仓管理：1) 中盘控均价加仓；2) 确认反转终局保本 Flip。"""
    tau_s = ctx.tau_s
    live_vol = float(spot.realized_vol_bps or cfg.min_model_vol_bps)
    adverse_thresh = effective_adverse_shock_bps(live_vol, cfg)
    is_storm = live_vol > cfg.max_entry_vol_bps
    # 兼容 CLOB V2 按美元预算扫单的价格优化轻微超买（如 5.2 股）与 BUY 扣股损耗（如 4.87 股），
    # 既避免价格优化封杀中盘第 2 手加仓，又严格拦住第 3 手超仓
    eff_lot = _effective_lot_size(ctx, cfg)
    eff_flip_max_cost = float(ctx.flip_max_window_cost_override) if (ctx.flip_max_window_cost_override is not None and ctx.flip_max_window_cost_override > 0.0) else float(cfg.flip_max_total_window_cost)
    full_lot_floor = cfg.min_order_shares * 0.90
    net_tol = 0.30 * eff_lot
    side_tol = 0.30 * eff_lot * cfg.max_lots_per_side
    max_side_shares = eff_lot * cfg.max_lots_per_side
    max_net_shares = eff_lot * cfg.max_net_lots
    basis_ok = (not ctx.require_strike_and_basis) or (ctx.basis_ready and spot.open_price > 0.0)
    fee_r, fee_e = ctx.market_fee_rate, ctx.market_fee_exponent

    if ctx.hard_halt_active or ctx.circuit_breaker_active:
        return Signal(
            reason=f"风控/熔断 reduce-only ({ctx.circuit_breaker_reason or 'halt'}): 持有 {held_shares:.1f} 股 {held_side}，禁止加仓/反手"
        )
    if ctx.basis_anomaly_active:
        return Signal(reason=f"基差脱锚暂停加仓/调仓 (偏离=${ctx.basis_dev_usd:.1f})")
    if (
        ctx.entries_count >= cfg.max_entries_per_window
        or tau_s > cfg.entry_max_tau_s
        or spot.is_stale
        or not books_ok
        or not basis_ok
    ):
        return Signal(reason=f"持有 {held_shares:.1f} 股 {held_side} @ ${held_basis:.2f} (P*={p_held:.2f})")

    is_post_flip_inv = (opp_shares > 1e-4) or (ctx.flips_used > 0)
    eff_pyr_cooldown = max(cfg.secondary_entry_cooldown_s, cfg.reentry_cooldown_s) if is_post_flip_inv else cfg.secondary_entry_cooldown_s
    pullback_blocked_note = ""

    # 1) 中盘优质控均价加仓（反向买模式下关闭，杜绝越逆势越加仓）
    if (
        cfg.enable_pyramid_add
        and not cfg.invert_signals
        and held_shares >= full_lot_floor - 1e-4
        and (cfg.pyramid_allow_after_flip or (opp_shares < 1e-4 and ctx.flips_used == 0))
        and (held_shares + cfg.min_order_shares) <= max_net_shares + net_tol + 1e-4
        and (held_total_shares + cfg.min_order_shares) <= max_side_shares + side_tol + 1e-4
        and cfg.pyramid_min_tau_s <= tau_s <= min(cfg.pyramid_max_tau_s, cfg.early_phase_min_tau_s)
        and ctx.seconds_since_last_entry >= eff_pyr_cooldown - 1e-6
        and not is_storm
    ):
        locked = _resolve_post_flip_side_lock(ctx, net_gap=0.0) if ctx.flips_used > 0 else None
        pyr_lim = _pyramid_constraints(
            side=held_side,
            p_side=p_held,
            side_avg=held_basis,
            locked_side=locked,
            ctx=ctx,
            cfg=cfg,
        )
        adverse_held = _is_adverse_shock(held_side, spot, adverse_thresh, invert=cfg.invert_signals)
        if pyr_lim is not None and not adverse_held:
            p_min, p_max, p_spread, p_edge = pyr_lim
            add_target = min(
                eff_lot,
                max(cfg.min_order_shares, float(int(round(max_net_shares + net_tol - held_shares)))),
                max(cfg.min_order_shares, float(int(round(max_side_shares + side_tol - held_total_shares)))),
            )
            add_sz = _resolve_order_size(add_target, held_book, p_max, live_vol, ctx, cfg)
            p_max = min(p_max, _notional_price_cap(add_sz, ctx.max_order_notional_usd))
            ask = held_book.best_ask
            micro_bad = _check_book_microstructure(held_side, held_book, add_sz, p_max, cfg)
            if micro_bad is not None:
                pullback_blocked_note = micro_bad
            if (
                micro_bad is None
                and (held_shares + add_sz) <= max_net_shares + net_tol + 1e-4
                and (held_total_shares + add_sz) <= max_side_shares + side_tol + 1e-4
                and ask is not None
                and held_book.spread <= p_spread + 1e-6
                and p_min <= ask <= p_max + 1e-6
            ):
                vis_filled, eff_ask, worst_px = walk_ask_vwap(held_book, add_sz)
                held_div = ctx.extreme_div_up_s if held_side == "Up" else ctx.extreme_div_down_s
                div_bad = (not cfg.invert_signals) and (p_held - eff_ask) > cfg.max_plausible_edge + 1e-9 and held_div >= cfg.max_plausible_edge_persist_s - 1e-6
                pullback_bad = _is_pyramid_pullback_falling(held_side, eff_ask, ctx, cfg)
                if pullback_bad:
                    pk_v = ctx.peak_prob_up if held_side == "Up" else ctx.peak_prob_down
                    c30_v = ctx.prob_chg_30s_up if held_side == "Up" else ctx.prob_chg_30s_down
                    pullback_blocked_note = (
                        f"高位回落阴跌暂停加仓 ({held_side} 峰值={pk_v:.2f} -> ask=${eff_ask:.2f}, 30s={float(c30_v or 0.0):+.2f})"
                    )
                if vis_filled >= add_sz - 1e-6 and p_min <= eff_ask <= p_max + 1e-6 and not div_bad and not pullback_bad:
                    fee = _fee(eff_ask, cfg, fee_r, fee_e)
                    need_cash = add_sz * _cash_per_share(eff_ask, cfg, fee_r, fee_e)
                    tk_edge = buy_expected_edge(p_held, eff_ask, fee, cfg.buy_fee_in_shares)
                    req_edge = required_entry_edge(eff_ask, tau_s, p_edge, live_vol, cfg)
                    if (
                        tk_edge >= req_edge - 1e-9
                        and ctx.available_capital_usd + 1e-9 >= need_cash
                        and ctx.committed_cost_usd + need_cash <= ctx.window_budget_usd + 1e-9
                    ):
                        rem_cash = max(0.0, min(ctx.available_capital_usd, ctx.window_budget_usd - ctx.committed_cost_usd))
                        lim = compute_fak_limit_price(
                            eff_ask, p_held, p_edge, tau_s, live_vol, p_max, cfg,
                            use_dynamic_edge=True, min_sweep_px=worst_px, max_cost_per_share=rem_cash / add_sz,
                            fee_rate_override=fee_r, fee_exp_override=fee_e,
                        )
                        if lim is not None:
                            return Signal(
                                action="buy",
                                side=held_side,
                                signal_price=round(eff_ask, 4),
                                limit_price=lim,
                                size=add_sz,
                                net_edge=round(tk_edge, 4),
                                intent="pyramid_add",
                                reason=f"中盘控均价加仓 FAK ({add_sz:.0f}股): {held_side} ask=${eff_ask:.2f} (限价=${lim:.2f}, P*={p_held:.2f}, 净边际={tk_edge:+.3f})",
                            )

    # 2) 终局保本反转调仓（Flip）
    p_opp = 1.0 - p_held
    adverse_opp = _is_adverse_shock(opp_side, spot, adverse_thresh, invert=cfg.invert_signals)
    if (
        cfg.enable_reversal_flip
        and not adverse_opp
        and ctx.flips_used < cfg.max_flips_per_window
        and opp_shares < 1e-4
        and ctx.seconds_since_last_entry >= cfg.flip_cooldown_s - 1e-6
        and p_held <= cfg.flip_max_held_prob
        and p_opp >= cfg.flip_min_opp_prob
        and opp_book.spread <= cfg.flip_max_spread + 1e-6
    ):
        ask = opp_book.best_ask
        if ask is not None and cfg.flip_min_price - 1e-6 <= ask <= cfg.flip_max_price + 1e-6:
            eff_net_cap = eff_lot if tau_s > cfg.early_phase_min_tau_s else max_net_shares
            flip_sz = compute_flip_shares(
                held_leg_cost=held_leg_cost,
                committed=ctx.committed_cost_usd,
                opp_shares=opp_shares,
                held_total_shares=held_total_shares,
                opp_book=opp_book,
                available_cap=ctx.available_capital_usd,
                window_budget=ctx.window_budget_usd,
                max_net_shares_cap=eff_net_cap,
                cfg=cfg,
                max_order_notional_usd=ctx.max_order_notional_usd,
                fee_rate_override=fee_r,
                fee_exp_override=fee_e,
                lot_size_override=eff_lot,
                flip_max_shares_override=ctx.flip_max_shares_override,
                flip_max_window_cost_override=eff_flip_max_cost,
            )
            if flip_sz >= cfg.min_order_shares - 1e-4:
                vis_filled, eff_ask, worst_px = walk_ask_vwap(opp_book, flip_sz)
                opp_div = ctx.extreme_div_up_s if opp_side == "Up" else ctx.extreme_div_down_s
                div_bad = (not cfg.invert_signals) and (p_opp - eff_ask) > cfg.max_plausible_edge + 1e-9 and opp_div >= cfg.max_plausible_edge_persist_s - 1e-6
                if vis_filled >= flip_sz - 1e-6 and cfg.flip_min_price - 1e-6 <= eff_ask <= cfg.flip_max_price + 1e-6 and not div_bad:
                    fee = _fee(eff_ask, cfg, fee_r, fee_e)
                    need_cash = flip_sz * _cash_per_share(eff_ask, cfg, fee_r, fee_e)
                    tk_edge = buy_expected_edge(p_opp, eff_ask, fee, cfg.buy_fee_in_shares)
                    eff_budget = min(ctx.window_budget_usd, eff_flip_max_cost)
                    if (
                        tk_edge >= cfg.flip_min_taker_edge - 1e-9
                        and ctx.available_capital_usd + 1e-9 >= need_cash
                        and ctx.committed_cost_usd + need_cash <= eff_budget + 1e-9
                    ):
                        rem_cash = max(0.0, min(ctx.available_capital_usd, eff_budget - ctx.committed_cost_usd))
                        cost_cap = rem_cash / flip_sz
                        be_cap: Optional[float] = None
                        if cfg.flip_require_breakeven:
                            base_cost = max(held_leg_cost, ctx.committed_cost_usd) + max(0.0, float(cfg.flip_target_profit_usd))
                            be_cap = (opp_shares + flip_sz - base_cost) / flip_sz
                        flip_px_cap = min(cfg.flip_max_price, _notional_price_cap(flip_sz, ctx.max_order_notional_usd))
                        lim = compute_fak_limit_price(
                            eff_ask, p_opp, cfg.flip_min_taker_edge, tau_s, live_vol, flip_px_cap, cfg,
                            use_dynamic_edge=False, min_sweep_px=worst_px,
                            max_cost_per_share=cost_cap, max_breakeven_cost_per_share=be_cap,
                            fee_rate_override=fee_r, fee_exp_override=fee_e,
                        )
                        if lim is not None:
                            return Signal(
                                action="buy",
                                side=opp_side,
                                signal_price=round(eff_ask, 4),
                                limit_price=lim,
                                size=flip_sz,
                                net_edge=round(tk_edge, 4),
                                intent="reversal_flip",
                                reason=f"终局保本反转调仓 FAK ({flip_sz:.0f}股): {opp_side} ask=${eff_ask:.2f} (限价=${lim:.2f}, 对侧P*={p_opp:.2f}, 净边际={tk_edge:+.3f})",
                            )

    if pullback_blocked_note:
        return Signal(reason=f"{pullback_blocked_note}；持有 {held_shares:.1f} 股 {held_side} @ ${held_basis:.2f}")
    return Signal(reason=f"持有 {held_shares:.1f} 股 {held_side} @ ${held_basis:.2f} 至结算 (P*={p_held:.2f})")


def _evaluate_forward_signal(
    pos_up: Position,
    pos_down: Position,
    book_up: OrderBook,
    book_down: OrderBook,
    spot: SpotSnapshot,
    ctx: WindowContext,
    cfg: StrategyConfig,
    p_up: Optional[float] = None,
) -> Signal:
    """原正向纯 Taker FAK 决策核心：基于真实模型胜率与盘口净边际决定是否出手。"""
    p_fair_up = estimate_p_fair(spot, ctx.tau_s, min_vol_bps=cfg.min_model_vol_bps) if p_up is None else float(p_up)
    p_fair_down = 1.0 - p_fair_up
    tau_s = ctx.tau_s

    if tau_s < cfg.entry_min_tau_s:
        return Signal(reason=f"尾盘全线冻结 (tau {tau_s:.0f}s < {cfg.entry_min_tau_s:.0f}s)，持仓等待结算")

    books_ok = is_books_consistent(book_up, book_down, cfg.book_consistency_tolerance)
    u_sh, d_sh = pos_up.shares, pos_down.shares
    net_gap = round(u_sh - d_sh, 4)
    full_lot_floor = cfg.min_order_shares * 0.90

    # 若已有满手单边敞口（兼容 BUY 扣股后约 4.72~4.98 净股），进入持仓管理（中盘加仓 / 终局保本 Flip）
    if abs(net_gap) >= full_lot_floor - 1e-4:
        held_side: Side = "Up" if net_gap > 0 else "Down"
        opp_side: Side = "Down" if held_side == "Up" else "Up"
        return _plan_inventory_management(
            held_side=held_side,
            held_shares=abs(net_gap),
            held_total_shares=u_sh if held_side == "Up" else d_sh,
            held_basis=pos_up.avg_price if held_side == "Up" else pos_down.avg_price,
            held_leg_cost=pos_up.cash if held_side == "Up" else pos_down.cash,
            opp_side=opp_side,
            opp_shares=d_sh if held_side == "Up" else u_sh,
            held_book=book_up if held_side == "Up" else book_down,
            opp_book=book_down if held_side == "Up" else book_up,
            p_held=p_fair_up if held_side == "Up" else p_fair_down,
            spot=spot,
            ctx=ctx,
            cfg=cfg,
            books_ok=books_ok,
        )

    # 无满手净敞口时的新开仓/部分成交补仓/翻后顺势加仓门控
    if ctx.hard_halt_active or ctx.circuit_breaker_active:
        return Signal(reason=f"风控拦截新开仓: {ctx.circuit_breaker_reason or 'halt'}")

    is_post_flip = (u_sh > 1e-4 and d_sh > 1e-4) or ctx.flips_used > 0
    locked_side: Optional[Side] = None
    if is_post_flip:
        if not cfg.pyramid_allow_after_flip or not cfg.enable_pyramid_add:
            return Signal(reason="反手调仓已完成，持有至结算")
        locked_side = _resolve_post_flip_side_lock(ctx, net_gap=net_gap)
        if not (cfg.pyramid_min_tau_s <= tau_s <= min(cfg.pyramid_max_tau_s, cfg.early_phase_min_tau_s)):
            return Signal(reason=f"翻后再加仓受中盘时间窗约束 (tau={tau_s:.0f}s)")

    if ctx.entries_count >= cfg.max_entries_per_window:
        return Signal(reason=f"本窗出手次数已达上限 ({ctx.entries_count}/{cfg.max_entries_per_window})")

    cd = max(cfg.reentry_cooldown_s, cfg.secondary_entry_cooldown_s) if is_post_flip else cfg.reentry_cooldown_s
    if ctx.entries_count > 0 and ctx.seconds_since_last_entry < cd - 1e-6:
        return Signal(reason=f"再入场冷却中 ({ctx.seconds_since_last_entry:.1f}s < {cd:.1f}s)")

    eff_lot = _effective_lot_size(ctx, cfg)
    net_tol = 0.30 * eff_lot
    side_tol = 0.30 * eff_lot * cfg.max_lots_per_side
    max_side_shares = eff_lot * cfg.max_lots_per_side
    max_net_shares = eff_lot * cfg.max_net_lots
    if u_sh >= max_side_shares - 1e-4 or d_sh >= max_side_shares - 1e-4:
        return Signal(reason="单侧仓位已满，持有至结算")

    live_vol = float(spot.realized_vol_bps or cfg.min_model_vol_bps)
    if live_vol > cfg.max_entry_vol_bps:
        return Signal(reason=f"极端波动风暴暂停 (5m波动 {live_vol:.1f} > {cfg.max_entry_vol_bps:.0f} bps)")
    if tau_s > cfg.entry_max_tau_s:
        return Signal(reason=f"开盘校准观察期 (tau {tau_s:.0f}s > {cfg.entry_max_tau_s:.0f}s)")
    if tau_s < cfg.late_no_new_entry_tau_s:
        return Signal(reason=f"尾盘收官期停止新开仓 (tau {tau_s:.0f}s < {cfg.late_no_new_entry_tau_s:.0f}s)")
    if ctx.require_strike_and_basis and (not ctx.basis_ready or spot.open_price <= 0.0):
        return Signal(reason="等待官方开盘基准价与基差校准完成")
    if spot.is_stale:
        return Signal(reason="现货行情陈旧，暂停开仓")
    if ctx.basis_anomaly_active:
        return Signal(reason=f"基差瞬变脱锚暂停 (偏离=${ctx.basis_dev_usd:.1f})")
    if not books_ok:
        return Signal(reason="双边盘口不完整或倒挂，跳过")

    vel_signed = float(spot.velocity_bps or 0.0)
    adverse_thresh = effective_adverse_shock_bps(live_vol, cfg)
    eff_net_cap = eff_lot if tau_s > cfg.early_phase_min_tau_s else max_net_shares
    fee_r, fee_e = ctx.market_fee_rate, ctx.market_fee_exponent
    best: Optional[Tuple[float, Side, float, float, float, bool]] = None  # (edge, side, eff_ask, lim, size, is_add_like)
    block_reason = ""

    for side, p_side, tb in (("Up", p_fair_up, book_up), ("Down", p_fair_down, book_down)):
        if p_side < cfg.entry_min_prob:
            continue

        # 任意部分成交残仓（含 <1 股）的反向信号必须走终局保本 Flip 通道，禁止固定 5 股锁亏并漏设方向锁
        if (u_sh > 1e-4 and d_sh < 1e-4 and side == "Down") or (d_sh > 1e-4 and u_sh < 1e-4 and side == "Up"):
            hs: Side = "Up" if u_sh > d_sh else "Down"
            os_: Side = "Down" if hs == "Up" else "Up"
            sig_pr = _plan_inventory_management(
                held_side=hs, held_shares=abs(net_gap),
                held_total_shares=u_sh if hs == "Up" else d_sh,
                held_basis=pos_up.avg_price if hs == "Up" else pos_down.avg_price,
                held_leg_cost=pos_up.cash if hs == "Up" else pos_down.cash,
                opp_side=os_, opp_shares=d_sh if hs == "Up" else u_sh,
                held_book=book_up if hs == "Up" else book_down,
                opp_book=book_down if hs == "Up" else book_up,
                p_held=p_fair_up if hs == "Up" else p_fair_down,
                spot=spot, ctx=ctx, cfg=cfg, books_ok=books_ok,
            )
            if sig_pr.action == "buy":
                return sig_pr
            continue

        # 同向已有部分成交残仓（< 满手）时，同样归入加仓约束（防绕过 pyramid_max_price / 阴跌护栏用 0.74 追高）
        is_partial_same_add = (not is_post_flip) and (
            (side == "Up" and u_sh > 1e-4) or (side == "Down" and d_sh > 1e-4)
        )
        is_add_like = is_post_flip or is_partial_same_add
        if is_partial_same_add:
            if cfg.invert_signals or not cfg.enable_pyramid_add:
                continue
            if not (cfg.pyramid_min_tau_s <= tau_s <= min(cfg.pyramid_max_tau_s, cfg.early_phase_min_tau_s)):
                continue

        min_px, max_px = cfg.entry_min_price, cfg.entry_max_price
        max_spread, base_edge = cfg.max_taker_spread, cfg.min_taker_edge
        if is_add_like:
            side_avg = pos_up.avg_price if side == "Up" else pos_down.avg_price
            pyr_lim = _pyramid_constraints(
                side=side,
                p_side=p_side,
                side_avg=side_avg,
                locked_side=locked_side,
                ctx=ctx,
                cfg=cfg,
                base_max_px=max_px,
                base_max_spread=max_spread,
            )
            if pyr_lim is None:
                continue
            min_px, max_px, max_spread, base_edge = pyr_lim

        size = _resolve_order_size(eff_lot, tb, max_px, live_vol, ctx, cfg)
        max_px = min(max_px, _notional_price_cap(size, ctx.max_order_notional_usd))

        side_after = (u_sh + size) if side == "Up" else (d_sh + size)
        net_after = abs((u_sh + size - d_sh) if side == "Up" else (u_sh - (d_sh + size)))
        eff_net_lim = eff_net_cap + (net_tol if is_add_like else 0.0)
        if side_after > max_side_shares + side_tol + 1e-4 or net_after > eff_net_lim + 1e-4:
            continue

        adverse = _is_adverse_shock(side, spot, adverse_thresh, invert=cfg.invert_signals)
        if adverse:
            p_tag = f", 永续={spot.perp_velocity_bps:+.1f}bps" if spot.perp_velocity_bps is not None else ""
            block_reason = f"逆向急跌防接飞刀 ({side}, 现货={vel_signed:+.1f}bps{p_tag})"
            continue

        ask = tb.best_ask
        if ask is None or not (min_px <= ask <= max_px + 1e-6) or tb.spread > max_spread + 1e-6:
            continue
        micro_bad = _check_book_microstructure(side, tb, size, max_px, cfg)
        if micro_bad is not None:
            block_reason = micro_bad
            continue

        vis_filled, eff_ask, worst_px = walk_ask_vwap(tb, size)
        if vis_filled < size - 1e-6 or not (min_px <= eff_ask <= max_px + 1e-6):
            continue
        if is_add_like and _is_pyramid_pullback_falling(side, eff_ask, ctx, cfg):
            block_reason = f"高位回落阴跌暂停加仓 ({side} ask=${eff_ask:.2f})"
            continue

        div_dur = ctx.extreme_div_up_s if side == "Up" else ctx.extreme_div_down_s
        if (not cfg.invert_signals) and (p_side - eff_ask) > cfg.max_plausible_edge + 1e-9 and div_dur >= cfg.max_plausible_edge_persist_s - 1e-6:
            block_reason = f"持续极端分歧防灾拦截 ({side} P*={p_side:.2f} vs ask=${eff_ask:.2f})"
            continue

        fee = _fee(eff_ask, cfg, fee_r, fee_e)
        need_cash = size * _cash_per_share(eff_ask, cfg, fee_r, fee_e)
        edge = buy_expected_edge(p_side, eff_ask, fee, cfg.buy_fee_in_shares)
        req_edge = required_entry_edge(eff_ask, tau_s, base_edge, live_vol, cfg)
        if edge < req_edge - 1e-9:
            continue
        if ctx.available_capital_usd + 1e-9 < need_cash:
            block_reason = f"可用资金不足 (${ctx.available_capital_usd:.2f} < ${need_cash:.2f})"
            continue
        if ctx.committed_cost_usd + need_cash > ctx.window_budget_usd + 1e-9:
            block_reason = f"单窗成本包络已满 (${ctx.committed_cost_usd:.2f}/${ctx.window_budget_usd:.2f})"
            continue

        rem_cash = max(0.0, min(ctx.available_capital_usd, ctx.window_budget_usd - ctx.committed_cost_usd))
        lim = compute_fak_limit_price(
            eff_ask, p_side, base_edge, tau_s, live_vol, max_px, cfg,
            use_dynamic_edge=True, min_sweep_px=worst_px, max_cost_per_share=rem_cash / size,
            fee_rate_override=fee_r, fee_exp_override=fee_e,
        )
        if lim is not None and (best is None or edge > best[0]):
            best = (edge, side, eff_ask, lim, size, is_add_like)

    if best is not None:
        edge, side, eff_ask, lim, best_size, is_add_like = best
        p_side = p_fair_up if side == "Up" else p_fair_down
        intent = "pyramid_add" if is_add_like else "entry_lead"
        tag = ("翻后顺势加仓 FAK" if is_post_flip else "残仓控均价加仓 FAK") if is_add_like else "净边际吃单 FAK"
        inv_prefix = "[反向买] " if cfg.invert_signals else ""
        return Signal(
            action="buy",
            side=side,
            signal_price=round(eff_ask, 4),
            limit_price=lim,
            size=best_size,
            net_edge=round(edge, 4),
            intent=intent,
            reason=f"{inv_prefix}{tag} ({best_size:.0f}股): {side} ask=${eff_ask:.2f} (限价=${lim:.2f}, P*={p_side:.2f}, 扣费净边际={edge:+.3f})",
        )

    if block_reason:
        return Signal(reason=block_reason)
    return Signal(
        reason=f"盘口无足够净边际 (P*(Up)={p_fair_up:.2f}, Up={book_up.best_bid}/{book_up.best_ask}, Dn={book_down.best_bid}/{book_down.best_ask})"
    )


def _evaluate_inverted_signal(
    pos_up: Position,
    pos_down: Position,
    book_up: OrderBook,
    book_down: OrderBook,
    spot: SpotSnapshot,
    ctx: WindowContext,
    cfg: StrategyConfig,
    p_up: Optional[float] = None,
) -> Signal:
    """方案 A 反向买决策：严格按原正向策略触发的信号反手买对侧。

    原则：
    1. 绝不翻转模型胜率制造假边际：原正向策略不出手的地方（例如单边 $0.80 悬殊盘），反买绝不凭空抄 $0.20 彩票底；
    2. 每轮最多出手 1 笔（不逆势加仓、不反手 Flip），下单后持有至结算或手动平仓；
    3. 翻转到对侧后，重新校验对侧真实盘口点差、微观深度、可用余额、单笔名义额与单窗预算，并锁死基础 +2¢ 滑点。
    """
    raw_p_up = estimate_p_fair(spot, ctx.tau_s, min_vol_bps=cfg.min_model_vol_bps) if p_up is None else float(p_up)
    tau_s = ctx.tau_s
    if tau_s < cfg.entry_min_tau_s:
        return Signal(reason=f"尾盘全线冻结 (tau {tau_s:.0f}s < {cfg.entry_min_tau_s:.0f}s)，持仓等待结算")

    u_sh, d_sh = pos_up.shares, pos_down.shares
    if u_sh >= 0.01 or d_sh >= 0.01:
        held_side: Side = "Up" if u_sh >= d_sh else "Down"
        held_sh = u_sh if held_side == "Up" else d_sh
        held_avg = pos_up.avg_price if held_side == "Up" else pos_down.avg_price
        p_real_held = raw_p_up if held_side == "Up" else (1.0 - raw_p_up)
        return Signal(
            reason=f"[反向买] 持有 {held_sh:.1f} 股 {held_side} @ ${held_avg:.2f} 至结算 (本轮限1笔, 真实P*={p_real_held:.2f})"
        )
    if ctx.entries_count >= 1:
        return Signal(reason=f"[反向买] 本窗出手次数已达上限 ({ctx.entries_count}/1)")

    # 1) 完整运行原正向策略：只有原策略明确决定买入时，反买才触发
    cfg_fwd = replace(cfg, invert_signals=False)
    orig_sig = _evaluate_forward_signal(
        Position(), Position(), book_up, book_down, spot, ctx, cfg_fwd, p_up=raw_p_up
    )
    if orig_sig.action != "buy" or orig_sig.side is None:
        return orig_sig

    # 2) 将原策略买入方向翻转至对侧，并按对侧真实盘口与资金边界严格核验
    orig_side: Side = orig_sig.side
    inv_side: Side = "Down" if orig_side == "Up" else "Up"
    inv_book = book_down if inv_side == "Down" else book_up
    live_vol = float(spot.realized_vol_bps or cfg.min_model_vol_bps)
    fee_r, fee_e = ctx.market_fee_rate, ctx.market_fee_exponent

    inv_ask = inv_book.best_ask
    if inv_ask is None or inv_ask <= 0.0 or inv_book.spread > cfg.max_taker_spread + 1e-6:
        return Signal(
            reason=f"[反向买] 原策略触发买 {orig_side}@${orig_sig.signal_price:.2f}，但对侧 {inv_side} 盘口过宽/无卖盘 (spread={inv_book.spread:.2f})"
        )

    inv_max_px = 0.90
    inv_size = _resolve_order_size(orig_sig.size, inv_book, inv_max_px, live_vol, ctx, cfg)
    micro_bad = _check_book_microstructure(inv_side, inv_book, inv_size, inv_max_px, cfg)
    if micro_bad is not None:
        return Signal(reason=f"[反向买] 原策略买 {orig_side}，对侧 {inv_side} 未过盘口检查: {micro_bad}")

    vis_filled, inv_eff_ask, inv_worst_px = walk_ask_vwap(inv_book, inv_size)
    if vis_filled < inv_size - 1e-6 or not (0.05 <= inv_eff_ask <= inv_max_px + 1e-6):
        return Signal(
            reason=f"[反向买] 原策略买 {orig_side}@${orig_sig.signal_price:.2f}，但对侧 {inv_side} 深度不足或价位异常 (ask=${inv_eff_ask:.2f})"
        )

    need_cash = inv_size * _cash_per_share(inv_eff_ask, cfg, fee_r, fee_e)
    if ctx.available_capital_usd + 1e-9 < need_cash:
        return Signal(
            reason=f"[反向买] 对侧 {inv_side} 可用资金不足 (${ctx.available_capital_usd:.2f} < ${need_cash:.2f})"
        )
    if ctx.committed_cost_usd + need_cash > ctx.window_budget_usd + 1e-9:
        return Signal(
            reason=f"[反向买] 对侧 {inv_side} 超单窗预算 (${ctx.committed_cost_usd + need_cash:.2f} > ${ctx.window_budget_usd:.2f})"
        )

    rem_cash = max(0.0, min(ctx.available_capital_usd, ctx.window_budget_usd - ctx.committed_cost_usd))
    notional_cap_px = _notional_price_cap(inv_size, ctx.max_order_notional_usd)
    cash_cap_px = rem_cash / inv_size
    if inv_worst_px > min(notional_cap_px, cash_cap_px) + 1e-6:
        return Signal(
            reason=f"[反向买] 对侧 {inv_side} 名义额超限 (ask=${inv_eff_ask:.2f} × {inv_size:.0f}股 > 上限 ${ctx.max_order_notional_usd:.2f})"
        )

    # 锁死基础滑点缓冲（默认 +2¢），不触发 L1/L2 放宽
    base_slip = max(0.0, min(float(FAK_SLIPPAGE_HARD_CAP_TICKS), float(cfg.taker_ioc_slippage_ticks)))
    raw_lim = min(0.95, notional_cap_px, cash_cap_px, round(inv_eff_ask + base_slip, 2))
    inv_lim = math.floor(raw_lim * 100.0 + 1e-9) / 100.0
    if inv_lim < inv_worst_px - 1e-6 or inv_lim < 0.01:
        return Signal(
            reason=f"[反向买] 对侧 {inv_side} 扫单需 >=${inv_worst_px:.2f}，超过限价封顶 ${inv_lim:.2f}"
        )

    orig_p_side = raw_p_up if orig_side == "Up" else (1.0 - raw_p_up)
    return Signal(
        action="buy",
        side=inv_side,
        signal_price=round(inv_eff_ask, 4),
        limit_price=round(inv_lim, 2),
        size=inv_size,
        net_edge=orig_sig.net_edge,
        intent="entry_lead",
        reason=(
            f"[反向买] 原策略买 {orig_side}@${orig_sig.signal_price:.2f}"
            f"(P*={orig_p_side:.2f},边际={orig_sig.net_edge:+.3f}) -> "
            f"反手吃单 {inv_side} ask=${inv_eff_ask:.2f} (限价=${inv_lim:.2f}, {inv_size:.0f}股)"
        ),
    )


def evaluate_signal(
    pos_up: Position,
    pos_down: Position,
    book_up: OrderBook,
    book_down: OrderBook,
    spot: SpotSnapshot,
    ctx: WindowContext,
    cfg: StrategyConfig,
    p_up: Optional[float] = None,
) -> Signal:
    """主决策入口：给定当前窗口与盘口快照，返回唯一确定性纯 Taker FAK 决策。"""
    if cfg.invert_signals:
        return _evaluate_inverted_signal(pos_up, pos_down, book_up, book_down, spot, ctx, cfg, p_up=p_up)
    return _evaluate_forward_signal(pos_up, pos_down, book_up, book_down, spot, ctx, cfg, p_up=p_up)


def is_stop_loss_zone(
    *,
    held_side: Side,
    held_avg: float,
    best_bid: Optional[float],
    p_up: float,
    cfg: StrategyConfig,
) -> bool:
    """判断单边持仓当前是否落入「深度劣势且仍有残值可救」的止损观察区（供连续持续计时器使用）。"""
    if best_bid is None or best_bid <= 0.0 or held_avg <= 0.0:
        return False
    p_held = float(p_up) if held_side == "Up" else (1.0 - float(p_up))
    loss = held_avg - float(best_bid)
    return (
        p_held <= cfg.auto_sl_max_prob + 1e-9
        and loss >= cfg.auto_sl_min_loss_usd - 1e-9
        and cfg.auto_sl_min_bid - 1e-9 <= float(best_bid) <= cfg.auto_sl_max_bid + 1e-9
    )


def evaluate_auto_exit(
    *,
    pos_up: Position,
    pos_down: Position,
    book_up: OrderBook,
    book_down: OrderBook,
    spot: SpotSnapshot,
    p_up: float,
    tau_s: float,
    hold_age_s: float,
    peak_bid: float,
    sl_weak_dur_s: float,
    twap_gap_usd: Optional[float],
    cfg: StrategyConfig,
) -> Optional[Tuple[str, Side, float, float, str]]:
    """评估盘中自动止盈（防反向翻车）与有耐心的自动止损（只救残值、不误割）。

    返回 (intent, side, shares, floor_px, reason) 或 None：
    - intent: "auto_take_profit" | "auto_stop_loss"
    """
    if not cfg.auto_exit_enabled:
        return None
    if tau_s < cfg.entry_min_tau_s:
        return None

    u_sh = pos_up.shares if pos_up.shares >= 0.01 else 0.0
    d_sh = pos_down.shares if pos_down.shares >= 0.01 else 0.0
    # 仅对单边净仓执行盘中自动平仓（双边已锁仓或空仓不干预）
    if (u_sh > 0.0 and d_sh > 0.0) or (u_sh <= 0.0 and d_sh <= 0.0):
        return None

    held_side: Side = "Up" if u_sh > 0.0 else "Down"
    held_pos = pos_up if held_side == "Up" else pos_down
    held_book = book_up if held_side == "Up" else book_down
    held_shares = round(held_pos.shares, 4)
    held_avg = float(held_pos.avg_price)
    if held_avg <= 0.0 or held_pos.cash <= 0.0:
        return None

    best_bid = held_book.best_bid
    if best_bid is None or best_bid <= 0.0:
        return None

    slip = max(0.01, min(0.05, float(cfg.auto_exit_floor_slip_ticks)))

    # 1) 自动止盈：先确保有像样浮盈，且出现「可能反转」的危险苗头时才卖出锁利
    if hold_age_s >= cfg.auto_tp_min_hold_s - 1e-6:
        profit = float(best_bid) - held_avg
        profit_pct = (profit / held_avg) if held_avg > 1e-6 else 0.0
        tp_armed = (
            profit >= 0.08 - 1e-9
            and (
                profit >= cfg.auto_tp_min_profit_usd - 1e-9
                or profit_pct >= cfg.auto_tp_min_profit_pct - 1e-9
            )
        )
        if tp_armed:
            tp_reason = ""
            # 苗头 A：冲高回落（追踪止盈）
            if peak_bid >= held_avg + 0.12 - 1e-9 and (peak_bid - float(best_bid)) >= cfg.auto_tp_trail_drawdown - 1e-9:
                tp_reason = (
                    f"自动止盈(冲高回落): {held_side} 成本=${held_avg:.2f} 峰值=${peak_bid:.2f} "
                    f"回撤至买一=${best_bid:.2f} (浮盈 +${profit:.2f}/股)"
                )
            # 苗头 B：现货或永续反向急冲（抢跑锁利）
            if not tp_reason:
                vel = float(spot.velocity_bps or 0.0)
                pvel = float(spot.perp_velocity_bps) if spot.perp_velocity_bps is not None else 0.0
                adv_vel = (-min(vel, pvel)) if held_side == "Up" else max(vel, pvel)
                if adv_vel >= cfg.auto_tp_adverse_vel_bps - 1e-9:
                    tp_reason = (
                        f"自动止盈(现货反向急冲): {held_side} 成本=${held_avg:.2f} 买一=${best_bid:.2f} "
                        f"(反向速度 {adv_vel:.1f}bps, 浮盈 +${profit:.2f}/股)"
                    )
            # 苗头 C：尾盘高浮盈但 BTC 贴近开盘基准线（防穿线翻盘；若已甩开基准线则稳拿 $1.00 不卖）
            if (
                not tp_reason
                and tau_s <= cfg.auto_tp_near_line_tau_s + 1e-6
                and float(best_bid) >= cfg.auto_tp_near_line_min_bid - 1e-9
                and twap_gap_usd is not None
                and abs(float(twap_gap_usd)) < cfg.auto_tp_near_line_max_gap_usd - 1e-9
            ):
                tp_reason = (
                    f"自动止盈(尾盘贴线锁利): {held_side} 成本=${held_avg:.2f} 买一=${best_bid:.2f} "
                    f"(剩余 {tau_s:.0f}s, 距基准线仅 ${abs(float(twap_gap_usd)):.1f})"
                )

            if tp_reason:
                floor_px = max(
                    round(held_avg + 0.03, 2),
                    max(0.01, min(0.99, round(float(best_bid) - slip, 2))),
                )
                if floor_px <= float(best_bid) + 1e-6:
                    return ("auto_take_profit", held_side, held_shares, floor_px, tp_reason)

    # 2) 有耐心的自动止损：熬过初期噪音 + 过半程 + 连续持续劣势 + 仍有残值可救（地板价放弃割肉留翻盘彩票）
    if (
        hold_age_s >= cfg.auto_sl_min_hold_s - 1e-6
        and tau_s <= cfg.auto_sl_max_tau_s + 1e-6
        and sl_weak_dur_s >= cfg.auto_sl_persist_s - 1e-6
        and is_stop_loss_zone(held_side=held_side, held_avg=held_avg, best_bid=best_bid, p_up=p_up, cfg=cfg)
    ):
        p_held = float(p_up) if held_side == "Up" else (1.0 - float(p_up))
        loss = held_avg - float(best_bid)
        floor_px = max(0.05, min(0.99, round(float(best_bid) - slip, 2)))
        sl_reason = (
            f"自动止损(持续劣势救残值): {held_side} 成本=${held_avg:.2f} 买一=${best_bid:.2f} "
            f"(浮亏 -${loss:.2f}/股, P*={p_held:.2f}, 持仓 {hold_age_s:.0f}s, 持续劣势 {sl_weak_dur_s:.0f}s)"
        )
        return ("auto_stop_loss", held_side, held_shares, floor_px, sl_reason)

    return None
