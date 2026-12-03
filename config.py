"""PM-Quant Configuration & Single Source of Truth (v3.7).

All model parameters, version identity, and filesystem layout are derived here.
No version logic or branching should exist in downstream modules.
"""
import os
from pathlib import Path

# Semantic Version Identity (v<Major>.<Minor>)
VERSION = "v3.7"
BATCH_ID = VERSION

# Root Directory
ROOT = Path(__file__).resolve().parent


def _env_float(name: str, default: float) -> float:
    raw = os.environ.get(name)
    if raw is None or not str(raw).strip():
        return default
    try:
        val = float(raw)
        return val if val >= 0.0 else default
    except ValueError:
        return default


def _env_bool(name: str, default: bool) -> bool:
    raw = os.environ.get(name)
    if raw is None or not str(raw).strip():
        return default
    return str(raw).strip().lower() in ("1", "true", "yes", "on")


def _env_str(name: str, default: str) -> str:
    raw = os.environ.get(name)
    return str(raw).strip() or default if raw is not None else default


# Core Physical & Economic Parameters (v3.3: Weighted Maker/Taker Routing + Paced Inventory + Payoff-Driven Flip)
PARAMS = {
    # 1. Discrete Physical & Lot Constraints
    "LOT_SIZE": 5.0,                  # Base entry unit (5 shares); flips support exact integer shares >= 5
    "MIN_ORDER_SHARES": 5.0,          # Hard Polymarket CLOB rule: every placed order must be >= 5.0 shares
    "MIN_LOTS": 1,                    # Minimum entry lots (1 lot = 5 shares)
    "MAX_LOTS": 4,                    # Per-side cumulative cap (20 shares) to prevent whipsaw fee-churn
    "MAX_NET_LOTS": 2,                # Max net directional exposure |Up - Down| = 10 shares (unlocked only in mid-phase)
    "INITIAL_CAPITAL_USD": 100.0,     # Paper account starting bankroll
    # Calibrated dynamic wire+engine latency: tracks real measured Polymarket RTT/2 +
    # signing/CLOB matching overhead (110ms) with a conservative 150ms floor and +-15%
    # real-world jitter in live paper mode (deterministic 180ms fallback in offline replay).
    # LATENCY_MAX_S=2.50 ensures high-RTT environments are modeled honestly, never capped at 600ms.
    "LATENCY_S": _env_float("PM_LATENCY_S", 0.18),
    "CANCEL_LATENCY_S": _env_float("PM_CANCEL_LATENCY_S", 0.18),
    "LATENCY_DYNAMIC_FROM_RTT": True,
    "LATENCY_ENGINE_OVERHEAD_MS": 110.0,
    "LATENCY_MIN_S": 0.15,
    "LATENCY_MAX_S": 2.50,
    "LATENCY_JITTER_PCT": 0.15,
    # v3.7: align the ledger with the real CLOB V2 / pm-live accounting:
    #   BUY  -> pay gross_shares * price in cash, deduct the fee from the RECEIVED shares
    #   SELL -> deduct the fee from USD proceeds
    # The old v3.6 ledger used 0.07 cash-deducted fees and gross shares; that made
    # PnL systematically pessimistic and distorted the ported TP/SL price basis.
    "TAKER_FEE_RATE": 0.05,           # CLOB V2 5m crypto taker rate: rate * p * (1-p); makers pay zero
    "TAKER_FEE_IN_SHARES": True,      # True = CLOB V2 fee-in-shares on BUY; False = legacy v3.6 cash-deducted fee
    "TAKER_IOC_SLIPPAGE_TICKS": 0.04, # v3.6: 放宽至 +$0.04 滑点上限（仍由 _compute_ioc_buy_limit 逐 tick 硬锁正净边际与价格上限，抓回厚边际顺风飞单）
    "TAKER_REJECT_COOLDOWN_S": 0.15,  # v3.6: Taker IOC 拒单重估冷却由 0.50s 缩短至 0.15s，防快行情干等半秒错失二次入场
    "QUEUE_CANCEL_CONSERVATIVE_MULT": 1.03,  # Conservative 3% buffer on physical L2 depth cap (never looser than reality)
    "BOOK_CONSISTENCY_TOLERANCE": 0.015,     # Allow 1-tick async WS frame jitter across Up/Down streams (still blocks arb/cross)

    # 2. v3.3 Clean Entry Engine (Taker-First + Calm Maker Fallback + Calibrated Raw t5)
    "MODEL_T5_UNIT_VARIANCE": False,  # 关闭 sqrt(5/3) 放大：避免中段 P* 虚高 +3%~+5.5% 击穿 0.035 边际导致开盘抢跑与卡点早加仓
    "ENABLE_MAKER_ENTRY": False,      # v3.5: 连续3日伦敦实测真Maker均亏(v3.3 -$2.60 / 旧v3.4 -$0.55 / 新v3.4 -$4.65, +10s Markout -5.56¢)，关闭被动挂单切换纯Taker+顺势加仓
    "DIRECTIONAL_ANTI_TOXICITY": True,# Only block adverse moves; ALLOW Taker IOC in the direction of spot momentum
    "ENTRY_MIN_TAU_S": 15.0,          # Tail freeze cutoff (tau < 15s: cancel resting quotes, hold inventory)
    "LATE_NO_NEW_ENTRY_TAU_S": 30.0,  # Final 30s: stop opening fresh positions / adds (allow payoff-driven flip rescue only)
    "EARLY_PHASE_MIN_TAU_S": 240.0,   # First 60s (tau > 240s): light probe phase capped at 5 shares (block early noise overload)
    "ENTRY_MAX_TAU_S": 280.0,         # Entry active window: start 20s after open (tau in [15s, 280s])
    "ENTRY_MIN_PROB": 0.53,           # Primary leading-side probability threshold
    "ENTRY_MIN_PRICE": 0.20,          # Avoid deep out-of-the-money lottery tickets
    "ENTRY_MAX_PRICE": 0.66,          # v3.6: 与加仓上限统一收紧至 $0.66，剔除 >$0.66 低赔率高价陷阱（实盘 11/29 >$0.65 首仓胜率 33% 净亏）
    "MIN_MAKER_EDGE": 0.055,          # Thick safety cushion for zero-fee Maker bids (strictly > MIN_TAKER_EDGE)
    "MIN_HOLD_MAKER_EDGE": 0.020,     # Pull resting Maker quote if live edge decays below 2.0%
    "MIN_TAKER_EDGE": 0.035,          # Post-fee Taker IOC net-edge threshold (v3.2 baseline)
    # Mild Odds-Skew Protection (v3.2 baseline):
    "PRICE_EDGE_PIVOT": 0.55,         # No extra price premium at or below $0.55
    "PRICE_EDGE_SLOPE": 0.05,         # +0.5% required edge per +$0.10 above $0.55
    "EARLY_TAU_PIVOT_S": 240.0,
    "EARLY_TAU_MAX_PREMIUM": 0.025,   # 4日429场L2实证(+$246.26->+$248.77, MaxDD -$44.69->-$41.15, 翻面亏损-$12.79->-$4.79): 前60s线性+2.5%边际过滤早盘高价噪音单
    # v3.4 Volatility-Adaptive Physics (zero change in calm <=25bps regime; smooth protection in storms):
    "VOL_EDGE_PIVOT_BPS": 25.0,       # <=25 bps (~85% of session): zero extra vol edge premium
    "VOL_EDGE_SLOPE": 0.0008,         # +0.8% required edge per +10 bps realized vol above pivot
    "VOL_EDGE_MAX_PREMIUM": 0.030,    # Cap vol edge premium at +3.0%
    "MAKER_MAX_VOL_BPS": 35.0,        # Pause passive Maker bids when 5m vol > 35 bps (avoid toxic sweeps)
    "VOL_ADAPTIVE_SHOCK": True,       # Scale adverse-spot threshold with 2.5s physical sigma (floored at base)
    "VOL_ADAPTIVE_SHOCK_CAP_BPS": 3.5,# Cap adapted adverse-spot threshold aligned with TOXICITY_SHOCK_BPS=3.5 (no inversion)
    "MAKER_MAX_ASK_IMBALANCE": 4.0,   # Skip passive Maker bid when top-5 ask wall >= 4x bid depth & >= 200 shares
    "MAKER_MIN_WALL_SHARES": 200.0,
    "MAX_ENTRY_VOL_BPS": 75.0,        # Extreme liquidation cascade storm guard (pause new entries when 5m vol > 75 bps)
    "MAX_QUOTE_ATTEMPTS": 99,         # Unrestricted maker quote attempts per window (protected by 2.5s requote cooldown)
    "MIN_REQUOTE_AGE_S": 2.5,         # Minimum order age (s) before allowing price-chase requote
    "MAX_BID_RETREAT_CANCEL": 0.029,  # Cancel resting quote if market best_bid retreats >= 3 ticks ($0.03)
    "MAX_QUEUE_WAIT_S": 8.0,          # Shorter Maker queue wait (8s) so stale quotes don't hang
    "QUEUE_HEAD_PROTECT_SHARES": 25.0,# Protect resting Maker quote if remaining queue_ahead <= 25 shares at best_bid
    "ANTI_TOXICITY_SHOCK_BPS": 2.5,   # Pull resting maker quotes when 2-3s spot move >= 2.5 bps
    # Pre-trade knife-drop & anomaly/desync guards (zero look-ahead):
    "ENABLE_BOOK_DROP_GUARD": False,  # 默认关闭：单看盘口跌3¢不结合现货方向易误杀正常折价好单，保留开关备研
    "BOOK_DROP_GUARD_WINDOW_S": 5.0,  # 盘口急砸回望窗口（秒）
    "BOOK_DROP_GUARD_MAX": 0.03,      # 5s 内盘口跌幅 >= $0.03 触发阈值
    "ENTRY_MAX_ADVERSE_SPOT_BPS": 1.5,# 方向性防接飞刀：现货 2-3s 已反向急跌超 1.5 bps 时禁止逆势开仓
    "BASIS_ANOMALY_MAX_USD": 80.0,    # 基差瞬变脱锚熔断：热身后 |inst_basis - basis_ema| > $80 暂停开仓/加仓
    "BASIS_ANOMALY_RECOVER_USD": 50.0,# 基差脱锚恢复回滞线：偏离回落至 <= $50 并稳定后自动恢复
    "BASIS_ANOMALY_RECOVER_S": 5.0,   # 基差脱锚稳定恢复所需连续秒数
    "MAX_PLAUSIBLE_EDGE": 0.24,       # 持续性极端分歧拦截：P* - ask > 24% 持续超 3s 视为数据源异常/知情大单压盘
    "MAX_PLAUSIBLE_EDGE_PERSIST_S": 3.0, # 放行 0~3s 瞬时极速现货滞后套利，仅拦截持续不收敛的异常分歧

    # 3. Position Management (v3.4: Trend-Confirming Add + Breakeven-Gated Dynamic Flip + Post-Flip Trend Add)
    "ALLOW_REENTRY_AFTER_PAIR": True, # 4日512场L2实证(+$332.8->+$376.8, MaxDD -$38.1->-$30.9, 4/4日全胜): 保本反手后若新方向确认且过10s冷却，允许顺势加仓放大胜果（仍受单窗4笔/净敞口10股硬上限）
    "REENTRY_COOLDOWN_S": 10.0,
    "ENABLE_PYRAMID_ADD": True,       # 开启中盘顺势加仓（防下跌摊平 + 前 60s 禁加仓）
    "PYRAMID_ALLOW_AFTER_FLIP": True, # 保本反手站稳后允许顺势加仓 1 笔将救命局转为反败为胜（仍锁死最多翻 1 次）
    "PYRAMID_ALLOW_MAKER": False,     # 加仓仅使用 Taker IOC
    "PYRAMID_USE_DYNAMIC_EDGE": True, # 与开仓使用统一动态净边际标准
    "SECONDARY_ENTRY_COOLDOWN_S": 6.0,# 加仓冷却 6s，避免同帧信号机械翻倍
    "PYRAMID_MAX_TAU_S": 240.0,       # 早盘前 60s 严禁加仓到 10 股，释放 60s 后中盘趋势加仓窗口
    "PYRAMID_MIN_TAU_S": 30.0,        # 尾盘最后 30s 禁止顺势加仓
    "PYRAMID_MIN_PROB": 0.54,         # 己侧概率保持健康（防反转低价送钱）
    "PYRAMID_MAX_PROB_DROP": 0.0,     # v3.6: 严禁下跌途中逆势摊平（旧 0.06 允许概率跌 6% 仍加仓）
    "PYRAMID_MIN_PROB_GAIN": 0.02,    # v3.6: 真·顺势加仓：要求当前 P* 至少比首仓开仓 P* 提升 +2%，确认走顺浮盈再加码
    "PYRAMID_MIN_PRICE": 0.20,
    "PYRAMID_MAX_PRICE": 0.66,        # v3.6: 与 ENTRY_MAX_PRICE=$0.66 对齐，消除“能开首仓不能加仓”的规则割裂并守住赔率底线
    "PYRAMID_MAX_ABOVE_AVG": 0.15,    # 允许合理顺势加仓（防极端追高但不误杀趋势确认加仓）
    "PYRAMID_MAX_SPREAD": 0.08,
    "PYRAMID_MIN_MAKER_EDGE": 0.06,
    "PYRAMID_MIN_TAKER_EDGE": 0.035,  # 与开仓基础边际一致，消除伪精度碎步微调
    "ENABLE_REVERSAL_FLIP": True,     # 3日伦敦反事实铁证(116场反手净增量+$67.72, 3/3日全正, 猜中率64.5%) + 4日429场L2回放(+$228.99->+$250.67, t=4.07->5.07, 胜率66.8%->73.8%)：开启终局保本反转调仓
    "FLIP_ALLOW_MAKER": False,        # 反转仅使用 Taker IOC
    "FLIP_ALLOW_MULTI": False,        # 单窗最多完整翻面 1 次，防 V 型双杀
    "MAX_FLIPS_PER_WINDOW": 1,
    "FLIP_COOLDOWN_S": 8.0,
    "FLIP_MAX_HELD_PROB": 0.42,
    "FLIP_MIN_OPP_PROB": 0.58,
    "FLIP_MAX_PAIR_COST": 2.00,
    "FLIP_MIN_PRICE": 0.20,
    "FLIP_MAX_PRICE": 0.64,           # v3.5: 3日伦敦反事实拆解 <=$0.64(122笔)净增量+$70.22，>$0.64(16笔)净亏-$2.50，锁定反手上限$0.64拒接高价负赔率单
    "FLIP_MAX_SPREAD": 0.10,
    "FLIP_MIN_MAKER_EDGE": 0.055,
    "FLIP_MIN_TAKER_EDGE": 0.035,     # 与基础 Taker 边际对齐
    "FLIP_USE_DYNAMIC_EDGE": False,   # 反手不再叠加高价动态边际惩罚，避免错过最佳翻面时机
    "FLIP_PAYOFF_SIZING": True,       # 终局导向动态整数股（支持 5~12 股一次买够，不再死守 5 股）
    "FLIP_REQUIRE_BREAKEVEN": True,   # 硬护栏：上限内若无法达到终局保本则放弃反手，杜绝半吊子锁仓
    "FLIP_TARGET_PROFIT_USD": 0.0,    # 终局目标仅求保本，不强行多买额外敞口
    "FLIP_MAX_SHARES": 12.0,          # 单次反手上限 12 股（可完整覆盖 10 股中盘仓位翻面）
    "FLIP_MAX_TOTAL_WINDOW_COST": 14.0,# 含反手单窗总投入上限 $14.00（与 10 股持仓翻面保本配平）
    # v3.4 Phase 2: Extreme Take-Profit Unwind (OFF by default: 8-day 1004-win reversal 4.1% < 6.4% cost; 4-day L2 hold-to-expiry +$321.83 > TP +$298.68)
    "ENABLE_EXTREME_TAKE_PROFIT": False, # 经 8 天 1004 场与 4 天全量 L2 实证：默认关闭提前卖出，完整保留持有至结算的正期望收益
    "TAKE_PROFIT_MIN_BID": 0.94,         # 保留开关与硬底价逻辑供未来研究（默认关闭不触发）
    "TAKE_PROFIT_MIN_TAU_S": 30.0,       # 仅在剩余 >=30s 仍有翻车风险时落袋（最后 30s TWAP 已大半锁定，持有至结算）
    "TAKE_PROFIT_MIN_PROB": 0.90,        # 模型同步确认大幅领先（防买一偶发异常高价误触）
    "ALLOW_REENTRY_AFTER_UNWIND": False, # 止盈落袋后本窗彻底收工，严禁二次开仓反复磨损

    # 4. Realism & Data Integrity Guards (Zero Self-Deception)
    "STRICT_BOOK_CONSISTENCY": True,  # Reject inconsistent/crossed snapshots instead of shifting prices artificially
    "TAKER_REAL_DELAY_CHECK": True,   # Wait wire latency and match natively on live post-delay book (no post-arrival reject)
    "POLY_PRICE_MAX_AGE_S": 10.0,     # Ignore cached Chainlink TWAP older than 10s
    "BASIS_MAX_AGE_S": 120.0,         # Expire spot-Chainlink basis EMA if TWAP silent > 120s
    # 现货 WebSocket 数据源: 固定默认 coinbase (BTC/USD，服务器延迟最低且权威)；支持 PM_SPOT_WS_PROVIDER 环境变量覆盖
    "SPOT_WS_PROVIDER": os.environ.get("PM_SPOT_WS_PROVIDER", "coinbase").strip().lower() or "coinbase",
    "MIN_MODEL_VOL_BPS": 14.0,        # 高波/冷启动默认 5 分钟 BTC 波动率下限 (~14 bps); prevents Phi(d) saturation
    # v3.6 Slow Adaptive Volatility Floor (Fast-Attack, Slow-Decay Envelope):
    # - 向上零延迟：盘中实时波动飙升立刻走 realized_vol_bps (max(live_vol, eff_floor))
    # - 向下慢半拍：仅当过去 1 小时 (12 窗，至少 6 窗热身) 真实跨窗 RMS 持续低迷时，才平滑下探至 7.5 bps
    #   贴合低波市真实物理波动率（11/29 12窗中位 RMS 仅 6.83 bps），释放被压扁的单边顺风局，高波时自动锁回 14.0 bps 防抢跑
    "ENABLE_ADAPTIVE_VOL_FLOOR": True,
    "ADAPTIVE_VOL_FLOOR_MIN_BPS": 7.5,
    "ADAPTIVE_VOL_FLOOR_WINDOW": 12,
    "ADAPTIVE_VOL_FLOOR_MIN_WINDOWS": 6,
    "ADAPTIVE_VOL_FLOOR_MULT": 1.15,
    # v3.6 Live Chop Guard (盘中实时穿线绞肉机探测，零未来函数):
    # 实时统计本轮现货（基差校正后）带死区穿越开盘价次数：
    # - >=2 次：确认进入拉锯战，直接禁止顺势加仓（精准砍掉极难局双倍人头，保留保本 Flip 逃生通道）
    # - >=3 次：确认进入绞肉机模式，新开仓所需净边际额外抬高 +2.5%
    "ENABLE_LIVE_CHOP_GUARD": True,
    "CHOP_DEADBAND_BPS": 1.5,
    "CHOP_BLOCK_PYRAMID_CROSSINGS": 2,
    "CHOP_ENTRY_EDGE_CROSSINGS": 3,
    "CHOP_ENTRY_EDGE_PREMIUM": 0.025,

    # 5. Lifecycle & Account-Level Watchdog Boundaries (纸面验证阶段关闭熔断，完整暴露策略原生下限)
    "ENABLE_CIRCUIT_BREAKER": False,
    "MAX_ENTRIES_PER_WINDOW": 4,      # 合理控制单窗最多 4 笔（首仓+质量加仓+最多1次终局反手），杜绝锯齿刷单
    "MAX_WINDOW_LOSS_USD": 100.00,    # 纸面验证不设额外预算截断
    "MAX_DAILY_DRAWDOWN_USD": 100.00, # 熔断关闭，不拦截当日回撤
    "LOSS_STREAK_COOLING": 999999,    # 关闭连亏冷却
    "COOLING_ROUNDS": 0,
    "DEADMAN_TIMEOUT_S": 3.0,

    # 6. Market-Regime Classification (attribution / dashboard only)
    "MIN_ENTRY_TAU_S": 15.0,
    "TOXICITY_SHOCK_BPS": 3.5,
    "SNR_TREND_THRESHOLD": 1.8,
    "SNR_RANGE_THRESHOLD": 1.2,
    "SNR_RANGE_CONFIDENT": 1.0,
    "MAX_RANGE_DISPLACEMENT_BPS": 8.0,
    "MAX_ORDERBOOK_SPREAD": 0.06,
    "MAX_TAKER_SPREAD": 0.10,
    "ALLOW_INCREASED_RANGE_SIZE": False,
    "MIN_MARKET_MID_BALANCED": 0.42,
    "MAX_MARKET_MID_BALANCED": 0.58,

    # 7. Data Retention & Disk-Full Auto-Guard (summary.jsonl is NEVER deleted)
    "RECORD_RAW_MARKET": True,          # Master toggle for raw data/1_market recording (auto-paused if disk critical)
    "COMPRESS_AGED_MARKET_JSONL": True, # Auto-gzip completed past-day 1_market/*.jsonl (85-90% size reduction; replay reads .jsonl.gz natively)
    "MARKET_RETENTION_DAYS": 14,        # Keep recent 14 days of raw data/1_market/{events,oracle,books,spot} (gzipped past days)
    "WINDOW_REPLAY_RETENTION_DAYS": 7,  # Keep recent 7 days of windows/*.json.gz detail replays
    "MIN_KEEP_REPLAY_FILES": 30,        # Under disk pressure, still try to keep at least 30 newest replay files
    "RUNTIME_LOG_RETENTION_DAYS": 7,    # Keep recent 7 days of runtime logs
    "CLEANUP_INTERVAL_S": 1800.0,       # Check disk capacity & run retention cleanup every 30 minutes
    "DISK_SOFT_LIMIT_PCT": 75.0,        # Target disk usage % to stop pressure eviction
    "DISK_HARD_LIMIT_PCT": 85.0,        # Trigger emergency oldest-first cleanup when disk usage >= 85%
    "DISK_CRITICAL_PAUSE_PCT": 93.0,    # Pause raw 1_market writes if disk usage still >= 93% after cleanup
    "MIN_FREE_DISK_GB": 3.0,            # Trigger emergency cleanup if free disk drops below 3.0 GB
    "CRITICAL_FREE_DISK_GB": 0.8,       # Pause raw 1_market writes if free disk still < 0.8 GB after cleanup
    "MAX_DATA_DIR_MB": 4096.0,          # Rolling quota cap (4 GB) for the entire data/ directory
    "MAX_TODAY_MARKET_MB": 1536.0,      # Same-day raw market volume cap (1.5 GB) before auto-pausing recording

    # 10. v3.7 pm-live strategy in pure-paper mode ------------------------------------
    # v3.7 keeps the pm-quant simulator/ledger but routes decisions through the
    # pure strategy core ported from pm-live. No exchange/OMS/redeem code exists.
    "USE_LIVE_STRATEGY": _env_bool("PM_USE_LIVE_STRATEGY", True),
    "LIVE_STRATEGY": {
        # pm-live production values, forward-buy only (inverted-buy path removed in v3.7).
        "taker_fee_rate": _env_float("PM_LIVE_TAKER_FEE_RATE", 0.05),
        "buy_fee_in_shares": True,
        "fee_model": "linear_conservative",
        "taker_ioc_slippage_ticks": 0.02,
        "taker_slippage_headroom_l1": 0.05,
        "taker_slippage_ticks_l1": 0.03,
        "taker_slippage_headroom_l2": 0.10,
        "taker_slippage_ticks_l2": 0.04,
        "taker_reject_cooldown_s": 0.80,
        # pm-live production build_config uses 0.70s anti-pulse confirmation.
        "signal_persist_s": _env_float("PM_LIVE_SIGNAL_PERSIST_S", 0.70),
        # v3.6 calibration: >$0.65 first entries had 33% win rate / net loss on
        # 11/29 live data. The pm-live default 0.74 re-opened that losing zone.
        "entry_max_price": 0.66,
        "pyramid_max_price": 0.65,
        "max_taker_spread": 0.04,
        "pyramid_max_spread": 0.04,
        "flip_max_spread": 0.05,
        "auto_exit_enabled": _env_bool("PM_LIVE_AUTO_EXIT", True),
        "auto_tp_min_hold_s": 8.0,
        "auto_tp_min_profit_usd": 0.15,
        "auto_tp_min_profit_pct": 0.35,
        "auto_tp_trail_drawdown": 0.07,
        "auto_tp_adverse_vel_bps": 6.0,
        "auto_tp_near_line_tau_s": 75.0,
        "auto_tp_near_line_min_bid": 0.75,
        "auto_tp_near_line_max_gap_usd": 15.0,
        "auto_sl_min_hold_s": 50.0,
        "auto_sl_max_tau_s": 130.0,
        "auto_sl_max_prob": 0.25,
        "auto_sl_min_loss_usd": 0.15,
        "auto_sl_persist_s": 15.0,
        "auto_sl_min_bid": 0.12,
        "auto_sl_max_bid": 0.28,
        "auto_exit_floor_slip_ticks": 0.03,
        "auto_exit_max_attempts": 2,
        # Paper realism (v3.7 only): emulate CLOB V2 fixed-notional FAK buys.
        "sim_fak_budget_pricing": _env_bool("PM_SIM_FAK_BUDGET", True),
        "sim_latency_scenario": _env_str("PM_SIM_LATENCY", "rtt"),
    },
}


def validate_params(params=None):
    """Fail fast when risk parameters contradict each other."""
    p = PARAMS if params is None else params
    errors = []
    max_px = p["ENTRY_MAX_PRICE"]
    lot_size = p["LOT_SIZE"]
    budget = p["MAX_WINDOW_LOSS_USD"]
    min_lot_cost = lot_size * max_px * p["MIN_LOTS"]
    net_lots = int(p.get("MAX_NET_LOTS", p["MAX_LOTS"]))
    max_pair_cost = lot_size * net_lots * 1.00
    if budget + 1e-9 < min_lot_cost:
        errors.append(
            f"MAX_WINDOW_LOSS_USD={budget:.2f} cannot fund one minimum lot at "
            f"max_entry_price={max_px:.2f} "
            f"({lot_size:.1f} x {max_px:.2f} = {min_lot_cost:.2f})"
        )
    if budget + 1e-9 < max_pair_cost:
        errors.append(
            f"MAX_WINDOW_LOSS_USD={budget:.2f} cannot cover max net directional "
            f"{lot_size * net_lots:.0f}-share exposure (${max_pair_cost:.2f})"
        )
    if p["MAX_DAILY_DRAWDOWN_USD"] > p["INITIAL_CAPITAL_USD"]:
        errors.append(
            f"MAX_DAILY_DRAWDOWN_USD={p['MAX_DAILY_DRAWDOWN_USD']:.2f} exceeds "
            f"INITIAL_CAPITAL_USD={p['INITIAL_CAPITAL_USD']:.2f}; the breaker can never trip"
        )
    if budget > p["MAX_DAILY_DRAWDOWN_USD"]:
        errors.append(
            f"MAX_WINDOW_LOSS_USD={p['MAX_WINDOW_LOSS_USD']:.2f} exceeds "
            f"MAX_DAILY_DRAWDOWN_USD={p['MAX_DAILY_DRAWDOWN_USD']:.2f}"
        )
    if p["MIN_LOTS"] > p["MAX_LOTS"]:
        errors.append("MIN_LOTS exceeds MAX_LOTS")
    if p["ENTRY_MIN_PRICE"] > p["ENTRY_MAX_PRICE"]:
        errors.append("ENTRY_MIN_PRICE exceeds ENTRY_MAX_PRICE")
    if float(p.get("PYRAMID_MIN_PRICE", 0.20)) > float(p.get("PYRAMID_MAX_PRICE", 0.66)):
        errors.append("PYRAMID_MIN_PRICE exceeds PYRAMID_MAX_PRICE")
    if float(p.get("FLIP_MIN_PRICE", 0.20)) > float(p.get("FLIP_MAX_PRICE", 0.64)):
        errors.append("FLIP_MIN_PRICE exceeds FLIP_MAX_PRICE")
    if float(p.get("FLIP_MAX_SHARES", 10.0)) < float(p.get("MIN_ORDER_SHARES", 5.0)):
        errors.append("FLIP_MAX_SHARES is below MIN_ORDER_SHARES")
    max_side_shares = float(p.get("LOT_SIZE", 5.0)) * int(p.get("MAX_LOTS", 4))
    if float(p.get("FLIP_MAX_SHARES", 10.0)) > max_side_shares + 1e-6:
        errors.append(
            f"FLIP_MAX_SHARES={p.get('FLIP_MAX_SHARES')} exceeds MAX_LOTS*LOT_SIZE={max_side_shares:.1f}"
        )
    if float(p.get("MIN_MODEL_VOL_BPS", 14.0)) <= 0.0:
        errors.append("MIN_MODEL_VOL_BPS must be positive")
    af_min = float(p.get("ADAPTIVE_VOL_FLOOR_MIN_BPS", 7.5))
    af_base = float(p.get("MIN_MODEL_VOL_BPS", 14.0))
    if af_min <= 0.0 or af_min > af_base + 1e-9:
        errors.append(f"ADAPTIVE_VOL_FLOOR_MIN_BPS={af_min} must lie in (0, MIN_MODEL_VOL_BPS={af_base}]")
    if float(p.get("CHOP_DEADBAND_BPS", 1.5)) < 0.0:
        errors.append("CHOP_DEADBAND_BPS must be non-negative")
    if int(p.get("CHOP_BLOCK_PYRAMID_CROSSINGS", 2)) < 1:
        errors.append("CHOP_BLOCK_PYRAMID_CROSSINGS must be >= 1")
    if int(p.get("CHOP_ENTRY_EDGE_CROSSINGS", 3)) < 1:
        errors.append("CHOP_ENTRY_EDGE_CROSSINGS must be >= 1")
    if float(p.get("CHOP_ENTRY_EDGE_PREMIUM", 0.025)) < 0.0:
        errors.append("CHOP_ENTRY_EDGE_PREMIUM must be non-negative")
    if float(p.get("TAKER_REJECT_COOLDOWN_S", 0.15)) < 0.0:
        errors.append("TAKER_REJECT_COOLDOWN_S must be non-negative")
    af_win = int(p.get("ADAPTIVE_VOL_FLOOR_WINDOW", 12))
    af_min_win = int(p.get("ADAPTIVE_VOL_FLOOR_MIN_WINDOWS", 6))
    if af_min_win < 1 or af_win < af_min_win:
        errors.append(f"ADAPTIVE_VOL_FLOOR_WINDOW={af_win} must be >= ADAPTIVE_VOL_FLOOR_MIN_WINDOWS={af_min_win} >= 1")
    if float(p.get("ADAPTIVE_VOL_FLOOR_MULT", 1.15)) < 1.0 - 1e-9:
        errors.append("ADAPTIVE_VOL_FLOOR_MULT must be >= 1.0")
    if float(p.get("VOL_EDGE_PIVOT_BPS", 25.0)) < 0.0:
        errors.append("VOL_EDGE_PIVOT_BPS must be non-negative")
    if float(p.get("MAX_PLAUSIBLE_EDGE", 0.0) or 0.0) < 0.0:
        errors.append("MAX_PLAUSIBLE_EDGE must be non-negative")
    if float(p.get("VOL_ADAPTIVE_SHOCK_CAP_BPS", 3.5)) > float(p.get("TOXICITY_SHOCK_BPS", 3.5)) + 1e-6:
        errors.append("VOL_ADAPTIVE_SHOCK_CAP_BPS exceeds TOXICITY_SHOCK_BPS")
    pyr_min_t = float(p.get("PYRAMID_MIN_TAU_S", 30.0))
    pyr_max_t = float(p.get("PYRAMID_MAX_TAU_S", 240.0))
    if pyr_min_t > pyr_max_t:
        errors.append(f"PYRAMID_MIN_TAU_S={pyr_min_t} exceeds PYRAMID_MAX_TAU_S={pyr_max_t}")
    min_tau = float(p.get("ENTRY_MIN_TAU_S", 15.0))
    late_tau = float(p.get("LATE_NO_NEW_ENTRY_TAU_S", 0.0) or 0.0)
    max_tau = float(p.get("ENTRY_MAX_TAU_S", 280.0))
    if late_tau > 0.0 and not (min_tau <= late_tau <= max_tau):
        errors.append(f"LATE_NO_NEW_ENTRY_TAU_S={late_tau} must lie in [{min_tau}, {max_tau}]")
    b_max = float(p.get("BASIS_ANOMALY_MAX_USD", 0.0) or 0.0)
    b_rec = float(p.get("BASIS_ANOMALY_RECOVER_USD", 0.0) or 0.0)
    if b_max > 0.0 and b_rec > b_max:
        errors.append(f"BASIS_ANOMALY_RECOVER_USD={b_rec} exceeds BASIS_ANOMALY_MAX_USD={b_max}")
    tp_bid = float(p.get("TAKE_PROFIT_MIN_BID", 0.94))
    if not (0.50 <= tp_bid <= 0.99):
        errors.append(f"TAKE_PROFIT_MIN_BID={tp_bid} must lie in [0.50, 0.99]")
    # v3.7: the pm-live strategy overrides must agree with the simulator's
    # single source of truth. Divergent fee/price caps make PnL measured on a
    # cost basis different from the one the strategy optimised against.
    live = p.get("LIVE_STRATEGY") or {}
    if isinstance(live, dict) and live:
        if abs(float(live.get("taker_fee_rate", p["TAKER_FEE_RATE"])) - float(p["TAKER_FEE_RATE"])) > 1e-9:
            errors.append("LIVE_STRATEGY.taker_fee_rate must equal TAKER_FEE_RATE (one cost basis)")
        fee_in_shares = bool(p.get("TAKER_FEE_IN_SHARES", False))
        if bool(live.get("buy_fee_in_shares", fee_in_shares)) != fee_in_shares:
            errors.append("LIVE_STRATEGY.buy_fee_in_shares must equal TAKER_FEE_IN_SHARES")
        for key, limit_key in (
            ("entry_max_price", "ENTRY_MAX_PRICE"),
            ("pyramid_max_price", "PYRAMID_MAX_PRICE"),
            ("flip_max_price", "FLIP_MAX_PRICE"),
        ):
            limit = float(p.get(limit_key, 1.0))
            if float(live.get(key, limit)) > limit + 1e-9:
                errors.append(f"LIVE_STRATEGY.{key}={live[key]} exceeds calibrated {limit_key}={limit}")
        persist_s = float(live.get("signal_persist_s", 0.0))
        if not (0.0 <= persist_s <= 5.0):
            errors.append(f"LIVE_STRATEGY.signal_persist_s={persist_s} must lie in [0, 5]")
    if errors:
        raise ValueError("Inconsistent risk parameters: " + "; ".join(errors))
    return True


# Derived Filesystem Paths
DATA_DIR = ROOT / "data"
MARKET_DIR = DATA_DIR / "1_market"
LEDGERS_DIR = DATA_DIR / "2_ledgers"
CURRENT_LEDGER_DIR = LEDGERS_DIR / VERSION
REPORTS_DIR = DATA_DIR / "3_reports"
RUNTIME_DIR = DATA_DIR / "4_runtime"
LOGS_DIR = RUNTIME_DIR / "logs"

for _p in (CURRENT_LEDGER_DIR, RUNTIME_DIR, LOGS_DIR, REPORTS_DIR):
    _p.mkdir(parents=True, exist_ok=True)
