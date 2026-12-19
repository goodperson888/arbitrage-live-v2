# 纸上／实盘共用的候选策略内核

这个目录只有 Python 标准库依赖，可以完整复制到独立应用中作为
`portable_strategy` 包导入，也可以通过 `arb_research.portable_strategy` 导入。
它包含当前 T087 注册表 81 条 BTC 五分钟候选的全部 12 种模式：
A5、A6、A7、C、D1、F、P、S1、S3、S13、window、engulfing。
旧六组 `CandidateEngine` 只复用其中的盘口报价工具，不等于已经迁移了旧六组的策略状态机。

## T121 独立协议 v1（2026-12-19，纸上与 V2 对接约定）

**V2 同步通知（2026-12-19，E741 修复后定稿）：** 请从纸上源同步 `t121.py`、`t121_catalog.py`、`t121_bundle.py`，勿手改副本。`t121.py` 已将 `l` 全部改名为 `low`，并兼容无 `cycleTrades` 的宿主以 `step` 检查断档。此前的开发中间哈希不能用于导入，测试包请从纸上重新导出。

```text
t121 sourceHash             d49a21b892733dce54b3d83fd9984389e439aa3b2dfff7a077140db714eec59b
T121_S147_H4 definitionHash 7d4404246304f816cf765c0f22080c951fc334a4bafce528e4e2359ae3ae8e4f
t121-v1 registryFingerprint 30d7a9bec1f3f20664433e06138bb242ddd1a32a74e9d116037d1983a71d46fc
```

- 保留原 `inventory` 的七个 `.py`、`bundle` 入口、哈希算法及历史包，`sourceHash=444776785f9df3f8894f095ee7e4a91d3ef15c9fadbe7d28c30db13c89b97a55`。T121 新增 `t121.py`（运行）、`t121_catalog.py`（冻结白名单）、`t121_bundle.py`（导入导出）。独立应用复制整个包的 `.py`，保持 LF；不需要纸上工程、数据库、t121.json 或联网。不要改 inventory 哈希清单或把旧包升级成新哈希。
- `from portable_strategy import t121, t121_bundle`。`t121_bundle.runtime_descriptor()` 为 `family="t121", apiVersion=1, version="1.0.0", sourceHash=…`，哈希同原算法，顺序为 `bundle.HASHED_RUNTIME_FILES + ("t121.py", "t121_catalog.py", "t121_bundle.py")`；以配套源文件实时算出的值精确匹配。新宿主可统一用 `t121_bundle.load_bundle(raw)` / `validate_bundle(obj)`，仅分派 `inventory`（原校验器）及 `t121`；原 `bundle.load_bundle` 仍只认 inventory。拒绝未知核心和旧 `.paper.json`，不要按文件名猜类型。
- 标准 `arbitrage.strategy` schemaVersion 1，沿用双哈希、`executionReference` 和 `sizing_definition("martin11")`。`provenance.source` 与 `strategy.definitionVersion` 均为 `t121-v1`，`accountId=paper-batch-v1:t121-v1:{id}:martin11`。`t121_bundle.build_bundle("T121_S147_H4")` 从本地冻结白名单生成。`strategy.definition` 即 spec，字段 `id,name,mode="t121",signal,group,params`（六项原始条件数组）、`action`（顺/反）、`horizon`（整数 0…5）、`minRemaining=60,maxRemaining=300,askMin=0,askMax=0.5,strictCap=true,lagMs=1000,gapReset=true`。`requiredData` 保留原 300 秒、featureSchemaVersion=1、四个非 Spot feeds，另有 `klines={symbol:"BTCUSDT",intervalSeconds:60,count:105,volumeUnit:"BTC"}`。不要要求 ATR/EMA/Spot。纸上对照选同 ID、同方向、同场、原 `t121-v1` 11 档账户；不是原81 FOK 或 REST 批次。
- 每个行情源维护 `buf=t121.CandleBuffer()`；`buf.accept(bar, received_us)` 或 `buf.accept_bar(bar, received_us)`，`bar={openUs,endUs,open,high,low,close,volume}`，右开收盘时刻，UTC 微秒，`volume` 为 BTC 基础币量，非成交额。传 `data={"t121":buf}`。只用本场开盘前连续 105 根已收盘 1m，合成 21 根 5m，最早 `max(startUs+1秒,全部真实接收时间)`，补历史不能倒填收到时间。`buf.history(startUs)` 返回 `(bars,readyUs,count)`，新到旧。`t121.direction(spec,market,feed,data,now,trail)` 返回 `(side或None,reason,features)`，为**本场新信号**，不是持有窗口；阳线/涨锥为正，阴线/跌锥为负，顺同向、反翻转一次。S147 H4 是中位量1.5倍阳线顺向 UP、4 场。
- `t121.probe`、`t121.decide` 签名与下方 inventory 同名函数一致，`probe` 恒返回 None、无需 1U 探针；`decide` 每个新秒调用，先处理结算和断档。仅 `[startUs,endUs-60秒)`、校时有效；执行也排除恰好剩 60 秒。新信号在 K 线可用后每场只处理一次，**即使没有命中、已有窗口、持仓或待执行单，也要消费本场检查**。旧窗口不靠新 K 线续命且不因本场缺 K 而失效。窗口方向固定，`targetStartUs` 为触发场，`expiresUs=startUs+H*300秒`（H0 为 `2**63-1`）；到期只清窗口不重置档位。当前档完整报价不足可继续等；限价严格 `<0.50`，不做 1U 扩量，首个合格意图每场仅一次，不论方向和执行结果。实盘注入自己的 `quote_budget`、`base_amount`、`order_delay_us`；执行和风控不由核心承担。
- 除下方账户字段，持久化 `seenTrigger`（已检查的 marketId，含未命中）、`lastAttempt`（首次意图 marketId，初始 None），以及 `window/pending/position/step/gapPending`。`WINDOW_ENDED/TRIGGER_SEEN/ATTEMPT/BANKROLL_STOP` 后保存，意图不是成交。原纸上已有批次级 processed，不改账本。`t121.is_gap(last_tick_us,now,changed,last_end_us,start_us)`：间隔 **>10秒** 或切场不连续。断档清窗口，不清同场检查和尝试；未发意图取消，真实未决先对账，持仓置 gapPending 后结算，无持仓结束 gap 轮并归零。不要将单次 K 线缺失等同于断档。
- `t121.round_result(step, won, gap_pending=False)` 用零基档位，返回字典 `kind`（`win/failure/gap` 或 None）、`step`（下一档）、`clearWindow`、`stop`。赢则结束本轮重置首档，非终档输保留窗口升档；第11档输归档停止，不产生第12档；断档持仓先按赢/封顶处理，否则结束 gap 轮。仅确认结算后调用，宿主仍负责资金、真实订单对账、独立风控与持久化。未成交不升档。

## inventory 边界

- `features.py`：`Trend` 和 `FeatureState`，已收盘一分钟聚合为 5／15／60 分钟，
  Wilder ATR、确认后的 Supertrend 方向／翻转，以及 15／60 分钟 EMA20。
- `candles.py`、`signals.py`：纯方向、吞没和精确连续方向触发；
  保留收盘发布延迟、真实收到时间、完整连续边界和指标新鲜度限制。
- `liquidity.py`：来源／接收双时间新鲜度、价格边界和冻结的纸上预算报价模型。
- `runtime.py`：首次可成交探针、EMA 首次拒绝、本场去重、窗口生命周期、
  一次扩量检查与订单意图。纸上引擎实际调用这些函数，没有维护第二份入场实现。
- `bundle.py`：定义版本化导出／校验接口；运行应用应使用包中的描述及源码哈希核对版本。

决策和特征内核不连网、不读写文件、不读取私钥、不提交订单，也不读取研究输出。
`bundle.runtime_descriptor()`只读取上述可信源码文件来计算构建哈希，不读取账户或行情。
`FeatureState` 没有内部锁，宿主应串行调用并自行保存检查点。

## 输入格式

所有时间为整数 UTC Unix 微秒；方向只能为 `UP`、`DOWN` 或空。

| 对象 | 必需内容 |
|---|---|
| `spec` | 原注册表规则对象；其 ID 和原有参数不改写 |
| `market` | `marketId`、`startUs`、`endUs`，交易适配层另保留 token 映射 |
| `books` | 按方向分组；每侧包含十进制字符串的 `asks=[[price,size],…]`、`sourceUs`、`receivedUs`；可含 `clockUncertaintyUs` |
| `feed` | `timeSync.status`；距离策略另需 `spot` 和 `opens[str(startUs)]` 精确本场开盘价及收到时间 |
| `data` | `rows['timeframe:period:factor']`、`ema['15'/'60']`、`five[str(openUs)]`；由 `FeatureState` 或已校对的同格式适配层提供 |
| `trail` | 最多保留约 65 秒的新鲜 Spot；A7 需要本场约 60 秒前、误差不超过 2 秒的点 |
| `probes` | 持久化的 `{ruleId+'|'+side: {side,atUs,allowed,features}}`；换市场时清空 |

趋势行包含 `barEndUs,receivedUs,timeframe,atr,direction,flip`。
EMA 行包含 `barEndUs,receivedUs,timeframe,direction,value,close`。
五分钟 K 线包含 `openUs,endUs,receivedUs,open,high,low,close`。
`FeatureState.accept_bar(bar, received_us)` 接受**已收盘**的一分钟 K 线，
不能把未来收盘值提前传入；回补历史不能伪造其当时已经收到。

## 调用顺序

```python
from portable_strategy.runtime import probe, decide

new_probe = probe(spec, market, books, feed, data, now_us, trail, probes,
                  quote_budget=host_quote)
if new_probe:
    persist_probe(new_probe)

reason = decide(
    account, spec, market, books, feed, data, now_us, trail, probes,
    emit=lambda kind, **details: persist_event(kind, account, details),
    finish_chain=lambda reason: finish_account_cycle(account, reason),
    quote_budget=host_quote,
    base_amount='1',
    order_delay_us=0,  # 实盘由执行器立即接收意图；纸上默认 300000 微秒
)
```

`probe` 只在新的 1 秒决策格、市场允许的剩余时间且校时健康时调用，
每条规则先探针，再对该规则的各账户调用 `decide`，使用同一个 `now_us`。
探针按固定 1U 检查机会；`base_amount` 只缩放实际预算，扩量仍只检查一次。
`probe` 返回新探针并已写入传入字典；没有新机会时返回空。
EMA 拒绝的探针也必须立即保存，重启不能重新寻找更有利的机会。

`decide` 显式修改账户字典，并在相应变化后同步调用 `emit`，
宿主须在回调当时保存账户快照。`ATTEMPT` 和 `account.pending` 是订单意图，
不能计作实盘已下单或成交。执行器以稳定幂等键管理重试，
下单前重新检查校时、价格、深度、剩余时间及持仓约束，并以真实交易所回执记账。

纸上默认 `quote_budget` 是冻结的 `.07 × p × (1-p)` 单份手续费、
`.01` 份精度、预算剩余不超过 `.01U` 的完整成交模型。
实盘必须注入与平台当前费率、精度和最小订单要求相符的报价适配器，
不能把这个冻结历史模型当成平台实际费率。适配器签名是
`quote_budget(asks, Decimal预算, Decimal上限)`，返回含 `vwap` 的报价字典或空。

## 宿主负责的账户状态与反馈

决策使用 `sizing,cash,step,stopped,failureStopped,pending,position,availableUs,`
`window,seenTrigger,attempted,noFills`。其中 `sizing` 是 `fixed` 或 `martin11`。
host 的 `finish_chain` 还负责周期损益等财务字段。新实盘账户必须独立初始化，
不导入纸上的余额、未完成倍投、持仓、订单或账户检查点。

内核不会自行推进倍投档位或确认输赢。宿主负责：

1. 已接受／拒绝／部分或全部成交的真实回执和资金占用，不能把未成交算失败。
2. 取得平台官方结算结果；币安只产生信号，不能替代 Polymarket 官方结算。
3. 原纸上模型按 `max(官方结果收到时间, 市场结束+60秒)` 释放资金；
   实盘按平台余额、持仓和结算回执对账，不能凭定时器假设可用。
4. `martin11` 只允许 `step=0…10`。一次输后推进一步；赢一次恢复首档；
   第 11 次失败必须停止或按已明确选择的失败规则归档，禁止产生第 12 档意图。
5. 窗口在赢一次、触及上限或策略规定的缺口重置后清除；
   数据断档不得把未观察到的市场假设为连续；遗留持仓继续对账。
6. 切换市场时清空 `probes` 和每账户 `attempted`，恢复时保留同场首次机会及去重记录。
7. 先处理成交／结算反馈，再处理下一次决策。回调异常应交由宿主暂停与恢复，
   不能在状态尚未可靠保存时盲目重复提交。

## 兼容性验收

抽取前已冻结 81 规则 × 两种资金模型 × 23 类输入／账户场景，共 3,726 组，
比较原因、探针、事件时序和账户状态的整体摘要。另有盘口滑点、EMA 首次拒绝、
重启、窗口到期、缺口、官方结算和指标历史定义对照测试。
注册表、原 ID、财务模型指纹和历史文件结构保持原样。
实际实盘成交、手续费与延迟差异应独立报告，不能由入场内核一致推导为收益一致。
