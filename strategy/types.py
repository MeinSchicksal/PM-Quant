"""PM-Live 纯策略核心强类型数据结构（零 IO、零副作用）。"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import List, Literal, Optional, Tuple

Side = Literal["Up", "Down"]
ActionKind = Literal["wait", "buy"]
IntentKind = Literal["", "entry_lead", "pyramid_add", "reversal_flip"]


@dataclass
class OrderBook:
    """L2 订单簿快照（bids 降序，asks 升序，价格范围 (0, 1)）。"""

    bids: List[Tuple[float, float]] = field(default_factory=list)
    asks: List[Tuple[float, float]] = field(default_factory=list)
    source_ts: float = 0.0
    received_ts: float = 0.0

    @property
    def best_bid(self) -> Optional[float]:
        return self.bids[0][0] if self.bids else None

    @property
    def best_ask(self) -> Optional[float]:
        return self.asks[0][0] if self.asks else None

    @property
    def mid(self) -> Optional[float]:
        if self.best_bid is not None and self.best_ask is not None:
            return round((self.best_bid + self.best_ask) / 2.0, 4)
        return self.best_ask if self.best_ask is not None else self.best_bid

    @property
    def spread(self) -> float:
        if self.best_bid is not None and self.best_ask is not None:
            return max(0.0, self.best_ask - self.best_bid)
        return 1.0


@dataclass
class SpotSnapshot:
    """当前时刻现货与 Chainlink 校准状态。"""

    price: float
    timestamp: float
    open_price: float                    # 官方 Chainlink 60s TWAP 开盘基准价
    spot_open_price: float               # 现货源开盘价（与 Chainlink 严格分轨）
    realized_vol_bps: float = 14.0       # 快慢双周期取大后的 5m 波动率（bps）
    velocity_bps: float = 0.0            # 主源近 [2s, 5s] 带符号涨跌幅（bps）
    perp_velocity_bps: Optional[float] = None  # Binance 永续先导速度（用于提前拦截逆势接飞刀）
    is_stale: bool = False
    basis_ema: Optional[float] = None    # spot - chainlink 基差 EMA
    twap_realized_60s: Optional[float] = None  # 最后 60s 已锁定 Chainlink 均价
    poly_spot: Optional[float] = None    # 最新 Chainlink 实时价
    poly_spot_fresh: bool = False

    @property
    def return_bps(self) -> float:
        if self.spot_open_price > 0 and self.price > 0:
            return ((self.price - self.spot_open_price) / self.spot_open_price) * 10000.0
        return 0.0


@dataclass
class Position:
    """单侧持仓（含手续费的总现金投入）。"""

    shares: float = 0.0
    cash: float = 0.0

    @property
    def avg_price(self) -> float:
        return (self.cash / self.shares) if self.shares > 1e-6 else 0.0


@dataclass
class WindowContext:
    """单 5 分钟窗口内决策所需的全部显式上下文（杜绝隐式全局状态）。"""

    tau_s: float
    available_capital_usd: float
    committed_cost_usd: float
    window_budget_usd: float
    max_order_notional_usd: float = 15.0
    entries_count: int = 0
    flips_used: int = 0
    last_flip_side: Optional[Side] = None
    active_leg_entry_prob: Optional[float] = None
    seconds_since_last_entry: float = 9999.0
    basis_ready: bool = True
    basis_anomaly_active: bool = False
    basis_dev_usd: float = 0.0
    extreme_div_up_s: float = 0.0
    extreme_div_down_s: float = 0.0
    peak_prob_up: float = 0.0
    peak_prob_down: float = 0.0
    prob_chg_30s_up: Optional[float] = None
    prob_chg_30s_down: Optional[float] = None
    require_strike_and_basis: bool = True
    circuit_breaker_active: bool = False
    circuit_breaker_reason: str = ""
    hard_halt_active: bool = False
    market_fee_rate: Optional[float] = None
    market_fee_exponent: Optional[float] = None
    # 动态阶梯放大覆写字段（未解锁/未传入时 100% 回退 StrategyConfig 默认 5 股口径）
    lot_size_override: Optional[float] = None
    flip_max_shares_override: Optional[float] = None
    flip_max_window_cost_override: Optional[float] = None
    sizing_already_throttled: bool = False
    micro_headwind_scale: float = 0.70
    micro_high_vol_bps: float = 45.0
    micro_wide_spread: float = 0.06
    depth_fill_ratio: float = 0.85


@dataclass
class Signal:
    """纯策略引擎输出的可执行决策信号（仅纯 Taker FAK 买单或观望）。"""

    action: ActionKind = "wait"
    side: Optional[Side] = None
    signal_price: Optional[float] = None
    limit_price: Optional[float] = None
    size: Optional[float] = None
    net_edge: float = 0.0
    intent: IntentKind = ""
    reason: str = ""


@dataclass(frozen=True)
class RegimeInfo:
    """微观市场形态归因（仅统计与看板展示，不直接拦截开仓）。"""

    regime: str
    snr: float
    displacement_bps: float
    spread: float
