# 纸上与实盘对照证据

本功能只增加审计证据和只读查询。不会接收纸上程序的下单指令，不改变发送、资金、确认成交或官方结算规则。当前尚未实现“同一实盘意图驱动影子模拟”，`shadowImplemented`固定为`false`。独立纸上账户与实盘策略同名、方向相同，不能据此认定执行表现可以直接比较。

## 一次决策的关联

新产生的`ATTEMPT`获得`decisionId`，由V2实例、live/observe模式、市场、方向和决策时间生成，并写入pending。进入真实订单后，`ORDER_INTENT`、订单实体、发送阶段、`ORDER_ACK`、确认成交、持仓和官方结算沿用该ID；未通过风控的决策或观察意图仍能保留关联，但不会因此变成真实订单。内部orderId、平台remoteId和成交ID仍分别保留。

`decisionId`不等于“已下单”或“已成交”，也不会自动出现在已有纸上日志中。只有纸上证据也明确记录同一个共同产生的ID，且规则、资金状态与输入可核对时，才能升级为精确关联。旧数据缺字段时保持缺失，不回填伪造ID、不改写旧事件或审计哈希。

新订单的可选`comparisonEvidence`包含：

| 字段 | 含义 |
|---|---|
| schemaVersion、decisionId、instanceId、mode | 证据格式与决策所属实例；观察和实盘分别标识 |
| strategyId、definitionHash、sourceHash、contentHash、configHash | 策略定义、核心源码、导出包与实例配置来源 |
| provenance.source/accountId/registryFingerprint | 原纸上来源及账户；不导入其余额或倍投档位 |
| market | marketId、slug、conditionId、startUs、endUs、tokenByOutcome；缺失标识保持null |
| sizing、step、initialCapital、budget、cap | 当前资金模型、决策前档位、实例分配上限、实际预算与限价 |
| accountBefore、accountStateHash | decide前关键运行状态及摘要；摘要排除各程序独立账户ID，仍须逐字段核对。不是完整账户快照哈希 |
| decisionUs、dueUs | 共用核心产生的决策与计划执行时间，UTC微秒 |
| submittedUs | 本机发送前的持久化边界，不证明网络调用或交易所接收已发生 |
| transportCallStartedUs、transportReturnedUs | 本机调用transport前及返回/异常后的观察时间；在调用完成后追加持久化，崩溃窗口可能缺失 |
| acknowledgedUs | 本机观察到submit返回的时间；拒绝或缺有效远端ID也可能有本地返回，不代表交易所接受 |
| confirmedUs、firstConfirmedObservedUs、lastConfirmedObservedUs | 本机首次/最近观察到唯一CONFIRMED成交的时间，不是交易所撮合时间 |
| exchangeExecutionUs | 当前SDK适配没有可靠的对应执行时间，保持null |
| decisionSnapshot、submissionSnapshot | 决策和发送前的盘口、报价、费率、校时、Spot及信号特征证据 |

盘口分别保存UP和DOWN的前20档卖盘、总档数、来源/接收时间和`coverage`。超过20档标记`top20_only`，不宣称完整深度已保存。订单的`quote`和发送快照的`fullBudgetQuote`保存使用完整当时盘口得到的预算报价摘要，但不包含20档外逐档消耗明细。决策中的报价还可从pending.decisionVwap与ORDER_INTENT订单.quote查到。

特征摘录按深度、条数和数据节点数限制，只保留JSON数据，过滤凭据类键，不保存任意对象或异常原文。`featureCoverage=bounded_excerpt_not_full_core_input`表示不能据此声称全部策略输入完全一致。证据解析失败标`coverage=unavailable`和错误类型，保持明确证据缺口；它不会额外发送、补单或改变资金计算。

## 长期与增量读取

订单与关键转换事件写入原SQLite实体和哈希审计链，长期保留。证据不依赖只保存24小时的秒级observations缓存。旧链验证方式和旧事件正文保持不变。

旧`GET /api/events`继续返回最近事件的倒序数组。新增同一路径的增量形式：

```text
GET /api/events?afterSeq=0&limit=100
```

返回`{schemaVersion,items,nextAfterSeq,hasMore,latestSeq}`，items按seq升序，包含`seq/atUs/type/details/previousHash/hash`。afterSeq必须为非负整数，limit为1至500；参数不合法返回400。继续用nextAfterSeq读取，空页保持原游标；查询无写操作，不改变交易授权。这里只提供已有本地控制台的只读分页能力，没有新增远程监听、跨站访问或自动同步任务。

## 对照边界

先核对definitionHash、核心sourceHash、资金模型、配置覆盖、预算、档位、可用资金、已消耗机会及场次标识。不同初始本金、预算或资金轨迹，不应混成“成交滑点造成的收益差”。实际部分成交、拒单、UNKNOWN、未完成结算都单列。

日志可用于比较已有成交的数量、真实费用、方向、延迟、跳过原因和最终收益。独立采集行情下，旧纸上记录缺统一决策ID或完整输入时，只能标为候选匹配；无法证明策略漏单来自何处或“真实下单本来一定能成交”。要严格拆分信号差异与执行差异，后续需实现同源意图的shadow与共享行情/快照关联。

原81候选及已适配的同模板批次可通过现有策略包衔接。新63条`mode=NEW`仍只有纸上观察运行时，尚未实盘适配；新增审计接口不会绕过导出器的明确拒绝。

## 入场动能

- 运行概览显示最近 2 秒内本实例、本市场的判断方向。动能只读程序已经收到的 Binance BTC 成交价与 Polymarket 同方向卖盘。每秒按原决策时点取样，内存只留 11 帧；无需新订阅、拉取或等待下一帧。切场、换实例、断线、切换时钟/盘口代次、丢失整秒或重启后重新积累。端点陈旧、接收时间在判断之后或窗口间隔偏差超过 350 毫秒时标缺测。BTC 和盘口分别计算，旧记录不回填。
- 1、3、5、10 秒各显示当前减历史的 BTC 美元价差、合约卖一价差、按策略限价向下对齐 tick 后可买的全部卖单份额变化。两个端点限价不同不比较深度。BTC 方向按买涨为正、买跌取反，`signedBps` 为相对原价的顺向变化乘 10000。分组用 3 秒变化：绝对值小于 0.5 基点为横盘，达到 3 基点为强，否则为弱。最近 1 秒与此前 2 秒方向相反且各至少 0.5 基点时优先归为短期反转。阈值仅供描述，不能据此推断收益或调整档位。合约涨价表示买入变贵，和 BTC 顺势分开看。
- 统计入口：历史排查 → 入场动能统计。展开或点刷新才通过 `GET /api/entry-motion?instance=实例ID` 读取本机审计账本，独立只读连接，不持有引擎锁。当前实例累计，不跟随时段筛选；同一模式、市场和方向只算首次 `ATTEMPT` 或 `RESIZE_REJECTED`。纯等待、尚未通过首次理论探测、手动试单不计。FOK 重试沿用原 `decisionId` 和原动能；每个机会多笔成交只算一次。订单拒绝、结果未知、待核对均不凭空推进档位或确认输赢。
- 机会成交率的分母为全部实盘机会（包括本地拦截和未决），分子为至少一笔确认成交；观察单单列。方向胜率和组内最长连负按入场顺序只看该组有官方结算的实盘单，净损益直接累计 `OFFICIAL_SETTLEMENT.pnl`，不重复扣费。未成交不为统计额外请求官方结算；不推演过滤后整条倍投路径。与交易明细的「平台已知结果成交率」分母不同。
- `comparisonEvidence.entryMotion` 版本 1 保存 `atUs`、`side`、`spot`、`group`、`bestAsk`、`depth`、`cap` 和 `windows`。窗口键为秒数字符串，值含 `btcDelta`、`signedBps`、`askDelta`、`depthDelta`、`elapsedMs`，缺测为 null。时段脱敏报告按白名单导出；订单类型来自执行规则，拦截阶段、局部深度、发送前快照及回执分别取证。`submittedUs` 是本机发送前记录，不能证明交易所收到。缺少明确拒绝证据时，不能仅凭行情变化或回执时间认定 FOK 零成交。
