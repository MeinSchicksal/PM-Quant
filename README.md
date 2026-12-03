# PM-Quant (`v3.7` · 纯纸面 / pm-live 策略核)

面向 **Polymarket BTC 5 分钟 Up/Down 二元预测市场**的自动化纸面（Paper）量化研究与监控系统。`v3.7` 在 `v3.6` 的拟真撮合与账本底座上，接入 `pm-live` 的**纯策略核**（分档动态 FAK 缓冲、微观结构防毒门控、盘中自动止盈/止损，仅正买），**不含任何实盘下单、核单、赎回代码**。所有交易记录均基于真实实时行情或录制历史事件流的拟真撮合结果，可在独立服务器上直接观察策略表现。

> 策略来源：`D:/pm-live/strategy/{types,estimator,fees,policy}.py`（纯函数、零 IO）。其 exchange / oms / risk / redeem 模块**未移植**。原 `core/policy.py` 保留作 A/B 对照，设 `PM_USE_LIVE_STRATEGY=0` 即回退。

## 1. 核心设计目标

1. **真实性优先（零自欺欺人）**：撮合与记账严格对齐 Polymarket 官方规则——最小下单量 5 股、按真实 RTT 动态建模的网络+引擎延迟（无 600ms 人工削峰）、下单前基于可见 L2 深度精确计算原生 IOC 限价（彻底移除到达后事后拒单/闪崩反悔）、毫秒级时钟校验与 `signal_minus_venue_ms` 相对延迟差监测、以及每窗独立记录 **Brier Score（模型 `P*` vs 盘口 `mid`）** 与 **客观单轮盈利难度评分（`core/difficulty.py`）**。
2. **单一内核**：回放（`sim/replay.py`）与实时纸面（`runtime/pipeline.py`）共用同一套策略决策与执行状态机（`core/` 与 `runtime/runner.py`）。
3. **版本与账本隔离**：所有策略参数与版本身份统一由 `config.py` 定义，账本按版本隔离存储在 `data/2_ledgers/<VERSION>/`。
4. **轻量 7×24 运行**：极简依赖（仅 `requests` 与 `websockets`），面向低配 Linux 服务器（2C / 1G~2G RAM / 30G 硬盘）长期无人值守运行，自带 Web 监控看板（含总览周期切换、独立收益账单与 288 格全天难度矩阵）、数据自动保留清理与可选手机告警。

## 2. 策略概览（v3.6 对照核 + v3.7 pm-live 策略增强）

- **定价模型（`core/estimator.py`）**：基于实时现货（默认 Coinbase BTC/USD）、跨链基差 EMA 校准与最后 60 秒已锁定均值，采用胖尾 Student-t（`df=5`）估计到期 Chainlink 60s TWAP 胜率 `P*`，并叠加快慢双周期（20s / 5m 取大）实时波动率与**慢降自适应波动地板（`7.5 ~ 14.0 bps`，快升慢降包络）**。
- **纯 Taker IOC 执行与风控（`core/policy.py`, `core/execution.py`）**：
  - 关闭实盘长期负收益的被动 Maker 挂单（`ENABLE_MAKER_ENTRY = False`），聚焦原生 Taker IOC 吃单（基础扣费净边际 `≥ 3.5%`，动态叠加高价坡度、早盘溢价、高波溢价与穿线溢价）；
  - **盘中实时绞肉机探测（Live Chop Guard，零未来函数）**：统计本轮基差校正后现货带 `±1.5 bps` 死区穿越开盘价次数，`≥ 2` 次禁止顺势加仓（保留 Flip 逃生通道），`≥ 3` 次新开仓所需边际抬高 `+2.5%`；
  - 统一首仓与加仓价格上限至 `≤ $0.66`，IOC 滑点上限放宽至 `+4¢`（仍逐 tick 硬锁正净边际、预算及 Flip 终局保本），拒单重估冷却 `0.15s`；
  - 维持方向性防接飞刀（逆向 `≥ 1.5 bps` 拦截、顺势放行）、极端波动风暴暂停（`> 75 bps/5m`）、基差脱锚熔断与持续极端分歧拦截。
- **时间节奏控仓与终局保本反手**：
  - **开盘校准（前 20s）→ 早盘轻仓试探（20~60s，硬限 5 股禁加仓）→ 中盘顺势加码（60~270s）→ 尾盘收官（最后 30s 停开新仓/加仓，最后 15s 全线冻结）**；
  - **真·顺势加仓**：仅当己侧 `P* ≥ 首仓 P* + 2%`（严禁下跌摊平）、`Live Chop < 2`、加仓价 `≤ $0.66` 且 `≤ 均价 + $0.15` 时允许加至 10 股；
  - **终局导向动态整数股反手（Flip）**：确认反转且对侧具备独立正 EV（价格 `≤ $0.64`）时，一次性买入 **5~12 整数股**确保终局保本，受单窗最多 1 次翻面、单窗累计成本 `$14` 封顶与保本滑点硬锁约束。

**v3.7 默认启用的 pm-live 策略增强（`strategy/policy.py`，纯纸面执行）**：

- 分档动态 FAK 缓冲：净边际高出动态门槛 5/10 个百分点时，限价缓冲由 `+2¢` 放宽到 `+3¢/+4¢`，代码级硬顶 `4¢`，逐 tick 正边际硬锁不变；
- 仅正买：pm-live 的反向买分支已从策略核中移除，模型看涨买 Up、看跌买 Down，不提供反向买开关；
- 微观结构防毒门控：卖一挂单量/有效深度/买盘支撑/买卖失衡比四重门槛 + 可选错价持续确认，滤掉薄盘一触即碎的毒单；
- 盘中自动止盈（冲高回落 / 现货反向急冲 / 尾盘贴线三种苗头锁利）与有耐心的自动止损（持仓 50s 后 + 连续 15s 劣势 + 仍有残值才割），以 `taker_unwind` 在模拟中真实卖出；
- CLOB V2 真实性：固定美元预算 FAK（更便宜的成交会买到 >5 股）、按扣股口径计算净边际、可选跨洲延迟情景。

## 3. 目录结构

```text
pm-quant/
├── config.py                 # 全局唯一参数与版本真理源（v3.7）
├── main.py                   # 统一命令行入口
├── requirements.txt          # Python 依赖（requests, websockets）
├── core/                     # 纯策略与风控内核
│   ├── types.py              # 核心数据结构（OrderBook, SpotState, Position, Order, Decision）
│   ├── estimator.py          # 胖尾 Student-t(5) 亚式 TWAP 定价与慢降自适应波动地板
│   ├── difficulty.py         # 每 5 分钟轮次客观盈利难度评分（1~10 分，与策略盈亏独立）
│   ├── policy.py             # 纯 Taker IOC 决策、Live Chop Guard 与终局导向持仓管理引擎
│   ├── execution.py          # 5 股离散化、手续费与挂单生命周期管理
│   ├── circuit_breaker.py    # 账户级日度回撤与连亏冷却看门狗
│   └── regime.py             # 市场形态归因分类（仅统计与展示，不拦截开仓）
├── strategy/                 # v3.7: 从 pm-live 移植的纯策略核（零 IO / 零实盘依赖）
│   ├── config.py             # StrategyConfig（与 pm-live 生产默认一致）+ 代码级 4¢ 硬顶
│   ├── types.py              # 强类型策略数据结构（SpotSnapshot / WindowContext / Signal）
│   ├── estimator.py          # Student-t(5) 亚式 TWAP 定价与双周期波动率
│   ├── fees.py               # CLOB V2 扣股手续费与净边际计算
│   └── policy.py             # 分档 FAK 缓冲 / 防毒门控 / 自动止盈止损（仅正买）
├── sim/                      # 拟真撮合、历史回放、压力测试与科学体检
│   ├── matcher.py            # 动态 RTT 延迟 + FIFO 排队 + 逐档 VWAP + CLOB V2 预算 FAK 撮合
│   ├── replay.py             # 事件驱动历史回放器（含 Walk-Forward 按日分片与多延迟对比）
│   ├── audit.py              # 账本科学体检引擎（t统计量 / Brier Score / 校准度 / 结构拆解）
│   └── stress.py             # 合成行情压力测试套件
├── runtime/                  # 实时行情、纸面执行、运维清理与告警
│   ├── ws_feeds.py           # 多源低延迟现货（Binance/Kraken/Coinbase/OKX/auto）+ Polymarket L2 WS
│   ├── trade_stream.py       # Polymarket RTDS 逐笔成交流 WebSocket
│   ├── market_feed.py        # 多源行情聚合、REST 兜底、时钟监测与接口协议守卫
│   ├── runner.py             # 单窗状态机、原子账本落盘与官方结算对账
│   ├── live_policy_adapter.py # v3.7: 模拟状态 <-> pm-live 策略上下文/决策转换
│   ├── pipeline.py           # 5 分钟全自动轮转守护驱动
│   ├── retention.py          # 过期原始行情/回放定期清理与磁盘水位保护
│   ├── alerts.py             # 轻量非阻塞手机告警（Telegram / Bark / Webhook）
│   └── supervisor.py         # 版本代码快照封存（seal）
├── web/                      # 零重型依赖投资人监控看板
│   ├── server.py             # HTTP API、Basic Auth 鉴权与 /healthz 探针
│   └── static/               # 响应式前端（index.html, style.css, app.js）
├── deploy/                   # Ubuntu 7×24 生产部署脚本、systemd 与 Caddy 反代模板
├── tests/                    # 单元测试与回归测试套件
└── data/                     # 运行数据（不纳入版本控制）
    ├── 1_market/             # 原始行情流与官方结算记录（定期滚动清理）
    ├── 2_ledgers/            # 分版本账本（summary.jsonl 永久保留、live.json、windows/*.json.gz）
    ├── 3_reports/            # 离线回放与压测报告
    └── 4_runtime/            # 进程锁、PID 与运行状态
```

## 4. 常用命令

```bash
# 安装依赖
pip install -r requirements.txt

# 运行全部单元测试（唯一官方入口；legacy 回归固定跑 v3.6 对照核，v3.7 套件单测 pm-live 策略）
python main.py test
# 也可从仓库根目录跑标准发现（tests/__init__.py 会固定 legacy 对照核）
python -m unittest discover

# 启动完整系统（交易引擎 + Web 看板 :8900）
python main.py start 8900 --no-browser

# 双进程分别启动（推荐生产环境）
python main.py run
python main.py web 8900 --no-browser

# 查看当前版本与参数 / 一键网络测速 / 账本科学体检 / 手动清理过期行情 / 历史回放 / 压力测试
python main.py status
python main.py probe
python main.py audit [账本目录或.tar.gz]
python main.py cleanup --dry-run
python main.py replay --latencies=0.05,0.20,0.50
python main.py stress

# 现货源当前默认 Coinbase (BTC/USD) 实测验证；可用环境变量切换 (binance / coinbase / okx / kraken / auto)
PM_SPOT_WS_PROVIDER=binance python main.py run
```

### v3.7 策略实验开关（独立服务器跑分用）

默认即为正买口径（pm-live 策略核已移除反向买）；账本写入 `data/2_ledgers/v3.7/`，与 v3.6 完全隔离。

**成本口径（v3.7 统一）**：账本与策略共用 CLOB V2 口径——`rate=0.05`，BUY 现金只付毛股金额、手续费从到手股数里扣（`fee_shares = fee_usd / price`），SELL 从美元回款里扣费。旧的 0.07 现金扣费 + 毛股入账口径已移除，因为它系统性低估 PnL 并扭曲自动止盈/止损的价格基准。A/B 对照（`PM_USE_LIVE_STRATEGY=0`）只比较决策规则，成本口径保持一致。

**定价口径**：生产路径的 `p_fair` 始终来自 `core/estimator.py`（v3.6 校准的 Student-t 模型），`strategy/estimator.py` 随策略包一并移植但未接入决策链。因此这是「pm-live 决策规则 + v3.6 定价核」的组合，不是 pm-live 的完整复刻；A/B 对比时需把这层差异考虑进去。`perp_velocity_bps` 同理：pm-quant 没有永续行情源，适配层传 `None`（pm-live 视为 0），永续先导防毒信号不生效。

| 环境变量 | 默认 | 含义 |
| --- | --- | --- |
| `PM_USE_LIVE_STRATEGY` | `1` | `0` = 回退到 v3.6 原 `core/policy.py`（A/B 对照） |
| `PM_LIVE_AUTO_EXIT` | `1` | 盘中自动止盈/有耐心止损（模拟里以 `taker_unwind` 卖出实现） |
| `PM_LIVE_TAKER_FEE_RATE` | `0.05` | CLOB V2 费率；必须与账本 `TAKER_FEE_RATE` 一致，否则启动校验拒绝 |
| `PM_SIM_FAK_BUDGET` | `1` | `1` = 按 FAK 美元预算撮合（成交更便宜会买到 >5 股）；`0` = 旧股数撮合 |
| `PM_SIM_LATENCY` | `rtt` | `cross_continent` = 复现 pm-live 实测跨洲延迟（中位 1.225s / p90 3.57s / max 5.81s） |
| `PM_LIVE_SIGNAL_PERSIST_S` | `0.7` | pm-live 生产 Anti-Pulse 确认秒数；`0` = 关闭，信号需连续稳定才发单 |

策略侧 `entry_max_price` 已从 pm-live 默认 `0.74` 收回 v3.6 校准值 `0.66`（11/29 实盘 >$0.65 首仓胜率 33% 净亏）；`LIVE_STRATEGY` 中的费率与价格上限均受 `config.validate_params()` 约束，不允许 override 突破校准边界。

示例（单独服务器跑："pm-live 策略 + 跨洲延迟"压力场景）：

```bash
PM_LIVE_AUTO_EXIT=1 PM_SIM_FAK_BUDGET=1 PM_SIM_LATENCY=cross_continent \
  python main.py run
```

## 5. Linux 服务器生产部署

Ubuntu 22.04 / 24.04（2C / 1G~2G RAM / 30G 硬盘）的完整部署步骤、双进程 systemd 服务、Caddy HTTPS 反代、自动备份与告警配置，见 [deploy/README_LINUX.md](deploy/README_LINUX.md)。
