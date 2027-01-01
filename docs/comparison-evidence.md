# 纸上与实盘对照证据

本功能只增加审计证据和只读查询。不会接收纸上程序的下单指令，不改变发送、资金、确认成交或官方结算规则。当前尚未实现“同一实盘意图驱动影子模拟”，`shadowImplemented`固定为`false`。独立纸上账户与实盘策略同名、方向相同，不能据此认定执行表现可以直接比较。

## 客户跨电脑对照

1. 客户在 V2「历史排查」选北京时间区间（含开始、不含结束，最长 24 小时），点击「导出客户对照包」。事件类别筛选不会裁去对照记录。若要看入场附近的快照，建议当天导出。
2. 只发送浏览器下载的 `.comparison.json`。浏览器未下载时，使用页面显示的本机副本 `diagnostics/arbitrage-live-v2.comparison.json`。它在所在数据目录中原子替换并回读校验，下次导出会覆盖这个副本。一次只传一份，文件上限 16 MiB，超过时缩短所选时段。
3. 在有客户导入功能的纸上端，进入「实盘对照 → 选择对照来源」，选择文件、按需填客户别名，点「导入并保存」。无需手填策略 ID 或资金模式。包含多个实例时选择想看的实例。新版纸上端已有原 81 和 T121 的对照路径。实际能否配对以纸上端版本、来源及定义核验、对应策略的运行和记录覆盖为准。旧版时段脱敏报告仍走原临时回放入口。

### 归属与时间

- V2 仅在点击时读取独立 SQLite 快照，无外部请求或自动上传。使用订单和事件所属的原实例查找策略包，按实例分开固定金额和 11 档。实例配置代表导出时的值，历史决策保留当时的配置指纹、预算及可用的档位证据。
- 以决策时间选单，缺少决策时间的旧单仅按市场起点归类。排除手动试单；保留未决、零成交和已确认的实际成交、费用及结算。回执可在区间结束后到达，重新导出同一决策区间可更新订单。建议先在客户机确认结算已入账。纸上端按匿名来源和订单去重，重叠区间不累加成交。
- 文件含启停边界、入场判断、风控和拒单等可用证据。逐秒快照只取订单决策、策略意图或拦截前后各 3 秒且仍在本机最近 24 小时内的有效记录；已过期、切场后残留的上一场快照不用于新一场。无快照不代表无信号。两台电脑仍独立取行情，配对成功不保证价格和成交相同。

### 跟随场次与等待证据（V2 0.3.7）

沿用 `clientComparison` v1、`comparisonPolicy.version=2`。选择区间时请多选前一个完整五分钟场，例如查 17:55 从 17:50 开始。订单 `comparisonContext.follow`、`ATTEMPT.details.account.pending.comparisonContext.follow`、`ENTRY_CHECK.details.decisionTrace.follow` 及 `observations[].decisionTrace.follow` 采用同一份可选结构，`version=1`。时间使用 Unix 微秒，时长为微秒。只读取白名单字段，缺失表示缺测。

- `windowStartUs` 是本次跟随起点，`windowEndUs` 为不含的结束时刻，`horizon` 是窗口场数（0 不限且省略结束），`roundIndex` 从 1 起，按经过的五分钟场计算。窗口第 2 场可以仍是倍投第 1 档。`availableUs` 为策略账户的最早释放门槛，不能据此认定平台余额已到账。
- `previousMarketStartUs` 只看同一实盘实例的紧邻上一场，不跨观察模式、不回溯找最近一次开仓。`previousOutcome`：`filled` 已成交、`partial` 部分成交、`fok_zero` 明确 FOK 零成交、`local_blocked` 本地拦截、`rejected` 其他拒绝、`pending` 当时仍待核实、`unknown` 结果不明、`no_order_observed` 有判断记录但包内没看到策略订单（不能证明没有触发）。不完整覆盖上一场或无依据时省略。
- `positions` 的 `labelReceivedUs` 是收到官方结果的时间，`availableUs` 是结果收到与收盘后 60 秒两者的较晚值，`resolvedUs` 是本机实际结算时间。当前判断时上一场已经结算才列 `previousResolvedUs`、`previousAvailableUs`。当前包可以包含较晚才确认的订单结果，不能据此推断早先已经知道结果。
- `waits` 是本场截至本次判断的采样汇总：`positionUs` 持仓或待执行、`settlementUs` 结算后复核余额和授权、`walletUs` 常规余额核对，互斥。`sampledUs` 是全部有效采样间隔之和，`segments` 为连续段数。按前次判断的原因累计到下一次，相隔超过 1.5 秒不计；重启、切换实例或模式、配置或连接代次变化会重新累计。它不是精确阻塞时长，也不证明错过了可成交的机会。只关联同一判断时刻的样本，不从附近快照或旧版稀疏日志补算。

### 不同资金配置的比较口径

纸上和实盘可以使用不同首档资金、分配上限、轮次档位和账户余额。对照包会在顶层的 `comparisonPolicy` 以及每笔订单的 `comparisonContext` 中保留这些维度，并标明 `allowDifferentRuntimeConfig=true`。不同配置不会被自动判成策略错误：报告应把它归入资金、档位或执行条件差异；只有策略包、市场、运行模式、资金模式和费率口径都能核对时，才升级为严格策略比较。

V2 只保存候选附近的轻量证据窗口，默认是决策前 3 秒至决策后 3.000001 秒的阶段和摘要，不保存全天逐秒完整盘口，也不因此增加网络请求。`comparisonContext.evidence` 会明确列出已具备和缺失的证据项。没有纸上证据时必须显示“缺测”，不能推断为“纸上未触发”。

`RISK_REJECTED`、签名前拦截和发送前拦截同时带 `reasonEvidence`，其中 `available` 表示事件是否带有受控原因，`matched` 表示是否能归入脱敏原因标签，`inputCount` 表示原因条数。原因缺失时仍保留拦截事件，但报告应提示需要补充证据，不能只显示一个泛化的 `stage`。

### 脱敏与识别

使用 `clientComparison` v1 UTF-8 JSON，包含策略标识、纸上逻辑账户、来源与版本指纹、匿名关联 ID、交易时间、金额、盈亏与有限盘口证据。排除登录凭证、钱包地址、平台订单号、原始回执和任意备注。匿名来源由数据目录首次导出时随机生成的 `.comparison-source` 派生，不是硬件或钱包标识。升级时保留该文件；删除后会被识别为新来源。不同客户应各用独立数据目录，不能克隆已有来源文件。只分享对照包，不需要发数据库、策略源码或本地配置。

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
