# PM-Quant (`v3.6`)

面向 **Polymarket BTC 5 分钟 Up/Down 二元预测市场**的自动化纸面（Paper）量化研究与监控系统。当前版本仅包含纸面仿真执行器，不含实盘下单适配器，所有交易记录均基于真实实时行情或录制历史事件流的拟真撮合结果。

## 1. 核心设计目标

1. **真实性优先（零自欺欺人）**：撮合与记账严格对齐 Polymarket 官方规则——最小下单量 5 股、按真实 RTT 动态建模的网络+引擎延迟（无 600ms 人工削峰）、下单前基于可见 L2 深度精确计算原生 IOC 限价（彻底移除到达后事后拒单/闪崩反悔）、毫秒级时钟校验与 `signal_minus_venue_ms` 相对延迟差监测、以及每窗独立记录 **Brier Score（模型 `P*` vs 盘口 `mid`）** 与 **客观单轮盈利难度评分（`core/difficulty.py`）**。
2. **单一内核**：回放（`sim/replay.py`）与实时纸面（`runtime/pipeline.py`）共用同一套策略决策与执行状态机（`core/` 与 `runtime/runner.py`）。
3. **版本与账本隔离**：所有策略参数与版本身份统一由 `config.py` 定义，账本按版本隔离存储在 `data/2_ledgers/<VERSION>/`。
4. **轻量 7×24 运行**：极简依赖（仅 `requests` 与 `websockets`），面向低配 Linux 服务器（2C / 1G~2G RAM / 30G 硬盘）长期无人值守运行，自带 Web 监控看板（含总览周期切换、独立收益账单与 288 格全天难度矩阵）、数据自动保留清理与可选手机告警。

## 2. 策略概览（`v3.6`：慢降自适应波动地板 + 实时穿线防绞肉 + 真顺势加仓 + 保本翻面）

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

## 3. 目录结构

```text
pm-quant/
├── config.py                 # 全局唯一参数与版本真理源（v3.6）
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
├── sim/                      # 拟真撮合、历史回放、压力测试与科学体检
│   ├── matcher.py            # 动态 RTT 延迟 + FIFO 排队消耗 + 逐档 VWAP 撮合器
│   ├── replay.py             # 事件驱动历史回放器（含 Walk-Forward 按日分片与多延迟对比）
│   ├── audit.py              # 账本科学体检引擎（t统计量 / Brier Score / 校准度 / 结构拆解）
│   └── stress.py             # 合成行情压力测试套件
├── runtime/                  # 实时行情、纸面执行、运维清理与告警
│   ├── ws_feeds.py           # 多源低延迟现货（Binance/Kraken/Coinbase/OKX/auto）+ Polymarket L2 WS
│   ├── trade_stream.py       # Polymarket RTDS 逐笔成交流 WebSocket
│   ├── market_feed.py        # 多源行情聚合、REST 兜底、时钟监测与接口协议守卫
│   ├── runner.py             # 单窗状态机、原子账本落盘与官方结算对账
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

# 运行全部单元测试
python main.py test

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

## 5. Linux 服务器生产部署

Ubuntu 22.04 / 24.04（2C / 1G~2G RAM / 30G 硬盘）的完整部署步骤、双进程 systemd 服务、Caddy HTTPS 反代、自动备份与告警配置，见 [deploy/README_LINUX.md](deploy/README_LINUX.md)。
