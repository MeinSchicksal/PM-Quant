# PM-Quant 真钱实盘上线前准备清单 (Live Launch Checklist)

> **当前版本基线**：`s1.0`（**v3.5 强壮策略核 + s1.0 实盘安全外壳**：纯 Taker IOC `+2¢` 滑点 + 稳健 `14.0 bps` 波动地板 + 首仓 `<= $0.74` + 错价加仓 `<= $0.65` + 终局保本反转调仓 `<= $0.64`；叠加部分成交 Flip 方向锁修复、`\$50` 日亏熔断、连亏 3 次转模拟、盘口 WS 持续断连告警、`LiveExecutor` 与 `KILL_SWITCH`；双进程隔离：`pm-quant-engine` + `pm-quant-web`）  
> **文档状态**：作战手册持续维护中（按步骤逐项核验勾选，底部预留「后续补充与验证记录区」）  
> **最后更新**：2026-11-30

---

## 一、上线总原则与两步实战节奏

不再死等纸面攒满长周期样本，直接用**极小资金真钱探路 + 边跑边迭代**拿到最真实的成交率与滑点数据：

1. **阶段一 · 极小资金实盘探路（立即推进，独立热钱包 `\$50 ~ \$100`，单笔起步 5 股）**
   - **核心目标**：跑通真钱下单、成交回报、余额对账、资金回笼与硬风控闭环，直接实测 **“真钱 vs 纸面”的真实成交率、滑点衰减与逆向筛选偏差**；
   - **允许随时迭代**：根据真钱实盘反馈随时调整策略与参数，但每次改动做好变更记录并保留影子对照数据，避免改坏了不知道回退到哪一版。
2. **阶段二 · 对账通过后小步放量**
   - 确认真钱扣完真实滑点、拒单与手续费后仍为正期望，且资金回笼与风控运转稳定，再逐步放开加仓或按盘口深度容量扩资金。

---

## 二、服务器选址与网络延迟拓扑（实盘避坑必看）

> **核心结论**：**爱尔兰（AWS `eu-west-1` 都柏林）是当前“Coinbase 主源 + Polymarket 下单”组合的综合最优解**；**严禁直接使用英国（伦敦）、德国（法兰克福）、新加坡机房跑真钱开新单！**

### 1. 各方核心机房与地理限制现状
| 节点 / 平台 | 核心机房位置 | 对本策略的意义与限制 |
|---|---|---|
| **Polymarket CLOB 撮合引擎** | **AWS `eu-west-2`（英国伦敦）**（前挂 Cloudflare） | 下单终点；**但英国（UK）IP 在 Polymarket 属于 Website + API 双重 Close-Only（禁开新仓）**，纸面读盘口通不代表真钱能发单！ |
| **Coinbase 现货 WS（当前默认主源）** | **AWS `us-east-1`（美国弗吉尼亚州北部）** | 跨大西洋光缆直连欧洲的登陆点正是爱尔兰与英国 |
| **Binance 现货 WS（备选/副源）** | **AWS `ap-northeast-1`（日本东京）** | 到伦敦物理单程约 110~125ms；即便接 Binance，服务器仍应贴近 Polymarket 降下单/查单 RTT |

### 2. 推荐机房排序
1. **首选：爱尔兰（AWS `eu-west-1` 都柏林）**
   - 到 Polymarket 伦敦撮合引擎（`eu-west-2`）走 AWS 骨干网，RTT 仅 **11~20ms**；
   - 位于 Coinbase（美东）→ Polymarket（伦敦）跨大西洋光缆的最短直线上，接 Coinbase 延迟比阿姆斯特丹/法兰克福更低约 **5~10ms**；
   - 爱尔兰在 Polymarket 属仅网页端受限、**CLOB API 放行**地区（仍需实盘前用单笔真单实测确认）。
2. **次选：荷兰阿姆斯特丹（`eu-west-4` 等）**
   - 到伦敦 RTT 仅 **10~18ms**，同样属 CLOB API 放行地区；到 Coinbase 比爱尔兰多 ~5ms。
3. **零限制备选：瑞士（苏黎世）/ 瑞典（斯德哥尔摩）/ 西班牙（马德里）**
   - 若担心爱尔兰/荷兰云商 IP 后续被扩大封锁，可迁往完全不在限制列表内的欧洲节点，到伦敦 RTT 约 **18~30ms**。
4. **绝对避坑区（API 级禁止开新仓）**：**英国（伦敦）、德国（法兰克福）、新加坡、美国、法国**。

### 3. 上线前机房网络验收
- [ ] 在目标服务器执行 `curl -s https://polymarket.com/api/geoblock` 核验 IP 归属与状态（并以真实 1 笔 5 股 `POST /order` 下单成功为准）
- [ ] 执行 `python main.py probe` 实测该机房到 Polymarket CLOB 与 Coinbase / Binance / OKX / Kraken WS 的真实 RTT

---

## 三、上实盘前先修的 4 处策略与安全配置

- [x] **真 Maker 留存评审**：连续 3 日实测真 Maker 全亏（合计 `-$7.80`，`+10s Markout = -5.56¢`），已在 `v3.5` 正式设 `ENABLE_MAKER_ENTRY = False`；终局反转调仓上限设 `FLIP_MAX_PRICE = 0.64`
- [x] **打开账户级硬熔断 + 连亏转模拟（已落地）**：`config.py` 已设 `ENABLE_CIRCUIT_BREAKER = True`、`MAX_DAILY_DRAWDOWN_USD = 50.0`、`MAX_WINDOW_LOSS_USD = 50.0`（与日亏持平，单窗投入实际由仓位上限/`FLIP_MAX_TOTAL_WINDOW_COST($14)` 物理约束，不独立截断）。连亏风控改为 **paper 冷却模式**：`LOSS_STREAK_COOLING = 3`、`COOLING_MODE = "paper"`、`COOLING_RELEASE_PROFITS = 1` —— **连亏 3 次后自动把实盘切为模拟（信号照常、成交走模拟，不停交易），模拟盈利 1 次后自动恢复实盘**；日亏硬熔断仍优先（达 `$50` 直接 reduce-only 停开仓，次日恢复）。状态机已在 `core/circuit_breaker.py` 实现并经测试，`get_status()` 暴露 `trading_mode`（`live`/`paper`/`halted`）供 `live_executor` 消费；**真钱↔模拟的实际下单路由切换需待 `runtime/live_executor.py` 建成后接入**（当前系统仍为纯纸面）。
- [x] **回归 v3.5 强壮策略核（经 7 日 564 场真实 L2 回放验证）**：7 日同数据回放证明 `v3.5`（`+$342.68`、MaxDD `-$33.06`、BetROI `+23.17%`）显著优于 `v3.6` 过度收紧补丁（`+$266.24`、MaxDD `-$45.76`）。`s1.0` 正式采用 **`v3.5` 策略核**（`ENTRY_MAX_PRICE = 0.74`、`PYRAMID_MAX_PRICE = 0.65`、`FLIP_MAX_PRICE = 0.64`、`TAKER_IOC_SLIPPAGE_TICKS = 0.02`、`TAKER_REJECT_COOLDOWN_S = 0.30`、固定 `14.0 bps` 地板、保留中盘错价加仓）+ **完整 `s1.0` 实盘安全外壳**（部分成交 Flip 方向锁 Bug 修复、`\$50` 日亏熔断、连亏 3 次转模拟、WS 60s 断连告警、`LiveExecutor` 与 `KILL_SWITCH`）。
- [ ] **费率暂留 `0.07` 当安全垫**：`TAKER_FEE_RATE = 0.07` 首日先不调低，待打出前 5 笔真钱单核对交易所实际扣费后再对准官方真实费率
- [x] **清理仓库明文凭据防护**：已将 `data/remote_*/` 加入 `.gitignore`，防止本地远程抓取脚本与凭据被误提交（建议同步清理本地临时目录中的明文密码）

---

## 四、快速上实盘的 5 步最小可行落地路线（MVP）

因策略已为纯 Taker IOC（无被动 Maker 挂单队列），按以下 5 步即可在 1 天内搭完安全可控的真钱探路闭环：

### 第 1 步：热钱包、授权与服务器底座（约 1 小时）
- [ ] 新建**独立专用 Polygon 热钱包**，仅转入 **\$50 ~ \$100 `USDC.e`**（注意 Polymarket CLOB 使用 Polygon `USDC.e`，勿转错原生 USDC）+ **\$3 ~ \$5 `POL`** 作为链上 Gas
- [ ] 完成 Polymarket CTF Exchange 与 NegRisk Exchange 的 `USDC.e` 授权（`set_allowance`），生成/派生 CLOB API Key / Secret / Passphrase
- [ ] 私钥与 API 凭据**仅存服务器 `/etc/pm-quant.env`**（`chmod 600`），严禁写入 Git
- [ ] 在 `/etc/pm-quant.env` 配通 `runtime/alerts.py` 手机告警通道（Telegram / Bark / 飞书 / 钉钉 / Discord），实测 30 秒内必达手机
- [ ] 安装并校验 **`chrony`** 毫秒级时钟同步（`chronyc tracking` 误差 `±10ms` 内，`live.json` 中 `network.clock_offset_s` 保持在 `±0.05s` 内，防 CLOB `401 Timestamp Expired` 拒单）

### 第 2 步：开发最小真钱执行器 `runtime/live_executor.py`（核心底座已落地）
- [ ] 在生产环境安装官方 `py-clob-client`（`pip install py-clob-client`；纸面模式零依赖）
- [x] **预热降延迟**：切窗时通过 `LiveExecutor.prewarm_tokens()` 预缓存新 `token_up`/`token_down` 的 `tick_size` 与 `neg_risk`，发单路径不临时查询
- [x] **原生 `FAK`（Fill-And-Kill）限价买单**：复用 `_compute_ioc_buy_limit` 限价，通过 `OrderType.FAK` 发送
- [x] **最底层硬编码资金护栏**：底层硬上限 `size * limit_price <= \$15.0`、单日总下单额硬上限 `\$250.0`（可由 `PM_LIVE_MAX_DAILY_NOTIONAL` 调低），且必须显式设 `PM_LIVE_TRADING=1` 才激活真钱（默认永远 Paper）
- [x] **发单超时幂等锁停**：发单超时或 5xx 严禁盲重发，自动置 `uncertain_halt=True` 暂停开新仓并推最高级告警
- [x] **切窗前真实余额对账**：每轮开窗前自动调用 `LiveExecutor.reconcile_balance()` 查询钱包真实可用 `USDC.e`；余额 `< \$10` 自动暂停开新仓并推手机告警，补充/Redeem 后自动恢复

### 第 3 步：接入 `runner.py` Taker 入口 + 影子对照日志 + 1 秒急停（已落地）
- [x] 在 `runtime/runner.py` 的 `taker_buy` / `taker_hedge` 分支接入 `LiveExecutor`：Live 模式下跳过纸面 `QueueMatcher`，以交易所返回的真实成交股数、真实均价、真实手续费与发单耗时更新持仓与账本
- [x] **落盘影子对照日志（Shadow Comparison）**：每笔真单自动写入 `data/4_runtime/shadow_live.jsonl`，记录信号价、IOC 限价、真实成交均价、真实股数、滑点、真实手续费、端到端耗时 ms 与状态
- [x] **1 秒急停开关（Kill Switch）**：每步检查 `data/4_runtime/KILL_SWITCH`，文件存在即立刻切入“只撤不开新仓”安全态，SSH `touch data/4_runtime/KILL_SWITCH` 1 秒刹停
- [x] **执行恶化自动熔断**：滚动 20 笔真实拒单率 `> 70%` 或成交均滑点 `> \$0.025` 时自动暂停开新仓并推告警
- [x] **接入连亏模拟冷却路由**：发单前读取 `circuit_breaker.trading_mode()`——`paper` 走模拟、`halted` 停新仓、`live` 才发真单（且受 `PM_LIVE_TRADING=1` 约束）

### 第 4 步：资金回笼（Redeem）过渡与后续自动化
- [ ] **首日务实过渡**：热钱包放 `\$100`、起步单笔 5 股，首日可先靠网页手动 Claim 或独立 Redeem 定时脚本回收赢单 `USDC.e`（配合“余额 `< \$10` 自动停开仓+告警”兜底，不阻塞首日上线）
- [ ] **跑稳后集成全自动 Redeem**：将结算后自动调用 Polygon 合约 Redeem 集成进引擎，彻底实现无人值守循环

### 第 5 步：单笔真钱冒烟测试 → 上线盯前 50 笔生死指标（约 1 小时）
- [ ] **单笔手工冒烟测试**：先用 20 行测试脚本对当前 5m 市场打 **1 笔 5 股 `FAK` 真单**（约 `\$2.50`），亲眼核验：无签名/401/地理拦截报错 → 成交回报与实际扣费正确 → 结算后能顺利 Redeem 回 `USDC.e`
- [ ] （可选）重大宏观数据窗口（CPI / 非农 NFP / FOMC）前 10 分钟 ~ 后 15 分钟暂停开新仓
- [ ] （后续强化）接入 **Polymarket User Channel WebSocket** 实时推送个人订单与成交回报，替代轮询查单

---

## 五、实盘探路期核心监控指标（前 30~50 笔生死验收）

开跑 `PM_LIVE_TRADING=1` 后，重点盯紧以下 6 项指标（决定策略是否真能吃肉以及下一步优化方向）：

- [ ] **端到端下单耗时**：从策略触发到交易所返回成交回报多少 ms（对比纸面 188ms 延迟）
- [ ] **真实成交率**：真实 IOC 成交笔数 / 触发信号总笔数（对比纸面约 66%；若跌破 30% 需优先优化网络/信号速度）
- [ ] **真实滑点**：`实际成交均价 - 信号触发时 ask` 均值是否在 `\$0.01` 以内
- [ ] **逆向筛选偏差（最致命红线）**：对比“抢到的单”与“被拒的单”的最终胜率——**若被拒的单胜率 75%+、抢到的单胜率不到 50%，立刻 `touch data/4_runtime/KILL_SWITCH` 停机**（说明好单全被做市商撤走，只吃到了有毒单）
- [ ] **真钱成交 +3s Markout**：纸面为 `+8.23¢`，真钱成交后 `+3s` 盘口 `mid - 成交价` 若仍能稳定在 **`+3¢` 以上**，即证明延迟套利 Alpha 真实可吃
- [ ] **真实手续费与余额/进程健康**：核对真实扣费系数、赢单资金回笼是否顺畅、`pm-quant-engine` 无 OOM/WS 频断、`clock_offset_s` 保持在 `±0.05s` 内

---

## 六、后续补充与实验记录区（预留空间）

### 6.1 纸面与实盘阶段性观察记录
<!-- 在此处记录连续运行期间的关键数据、异常场次、最大回撤、参数调整与市场形态观察 -->
- `日期区间`：待填写
- `总场次 / 交易场次 / 胜率`：待填写
- `总净收益 / 最大回撤 / 场均盈亏`：待填写
- `关键观察与异常记录`：
  - （待补充）

### 6.2 专项回测与迭代结论记录
<!-- 在此处记录：真实 0.05 费率回测、OBI 因子回测、多源防毒回测、延迟衰减测算等参数决策 -->
- （待补充）

### 6.3 真钱小资金灰度对账记录（纸面 vs 实盘）
<!-- 在此处记录：机房位置、起步本金、真实下单耗时、真实成交率、实测平均滑点、真实 +3s Markout、是否通过放量门槛 -->
- （待补充）

### 6.4 新增待办 / 临时灵感与风控补充
<!-- 随时把想到的新需求、新风控点或新市场（如 ETH/SOL 5m/15m）补充在这里 -->
- [ ] （预留待办 1）
- [ ] （预留待办 2）
- [ ] （预留待办 3）
