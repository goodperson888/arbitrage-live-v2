# V2 0.2.38 · 独立行情与入场对照

## 同一场两端不一致时

1. V2「历史排查」选择北京时间，时间范围覆盖完整的五分钟场次和前后各一分钟，选择「全部排查事件」并展开该场。先看启停与模式，确认策略、资金模式和档位可比。然后看方向、时间门槛、指标收盘、ATR、Spot、开盘价和距离分数。A7 使用 60 秒参照，场次开盘不是它计算距离的分母。
2. 看实际方向的卖一和合法 tick 限价内总份额。`probeQuotePassed=false` 表示当次实际调用了首次 1U 报价但未满足完整报价，不代表发过订单。该字段缺失不能推断探测失败；可能还没到探测步骤、没有方向、盘口过期、已锁定首次机会，或策略使用跟随窗口。`probeAtUs` 是锁定的首次机会，`probeAllowed` 表示当时的 EMA 判断。
3. 区分真实档位扩额失败、意图、风控和两次复核、平台回执、已确认成交。候选预检和可见份额不能证明交易所收到订单时仍有同样的对手盘。`ORDER_SUBMITTING` 仅证明本地进入发送阶段，UNKNOWN 仍需核对。实际订单继续使用原有 `comparisonEvidence` 和关联事件。
4. 选择「导出时段脱敏报告」，与纸上同场采样离线比对。长时段事件会合并，缺失记录不能视为没信号。不要提供数据库、密钥或钱包信息。当前版本不会给旧订单和旧判断伪造证据。

两个程序独立订阅，各自运行；没有共享服务、策略回调、影子账户或新增外网轮询。即便同机、同策略，收包时刻、校时、备用快照、账户路径和真实成交都可能不同。

## 行情诊断和恢复

首页「行情与执行条件 → 行情稳定性」以及本机诊断 JSON `streamHealth.windows` 新增本次进程近 600、3600 秒窗口。沿用原有 30 分钟连接统计及最近 60 秒分方向数据。窗口内约每秒一次采样，按单调时间过期，内存有界。计划休眠单列；非休眠样本中双侧均有效才计入 `valid`，其中 `wsOnly` 表示两侧有效证据均为推送，`restAssisted` 表示至少一侧采用核验完整快照。这不是请求成功率，也不表示中间每一刻都有效。窗口使用公共行情 2 秒标准，用户设置更严格时仍以实际下单门控为准。

- `sellDelay`：卖盘增量来源到收包的时间差（含校时误差），无可测增量的区间不算 0。不会将静止盘口、心跳、买盘更新当成卖盘延迟样本。
- `processing`：收包返回后到 JSON 解析、更新盘口完成的本机耗时，不含到达 Python 前的排队。以上两项取各采样区间最高值，再给出中位数、P95、最大值，单位微秒。
- `samplerLate`：两次监测间隔超出 1 秒的部分；`missingEstimate` 为按间隔估计的缺采秒数。它们能提示本机调度迟滞，不能确诊网络拥堵。`blockedSeconds` 和 `unsentRounds` 沿用方向达标后数据受阻的口径，仅核对窗口内相同实例和场次，不能换算成漏单损失。
- 恢复策略 v4：保留原持续延迟规则。若当前推送已经取得基线，距切场超过 8 秒，同一侧卖盘延迟持续超过 6 秒、至少 12 个递增版本跨越至少 5 秒，且该侧连续采样不可用至少 5 秒，可提前仅重订阅盘口。新鲜快照可用、校时异常、重复版本、缺采中断、正在恢复或 120 秒冷却期内不会触发这条提前路径。重新订阅清空旧代次，必须重新取得双侧基线。签名前、发送前均按原规则复核，不放宽 FOK、资金、档位、盘口时效或 UNKNOWN 冻结。

## 离线数据契约

新增 `decisionTrace.schemaVersion=1`，位于 `ENTRY_CHECK` 本地详情、已有 `observations` 压缩 JSON 顶层以及 `entryHistory.slots[].events[]` 的 `ENTRY_CHECK` 中。事件按原因变化和原周期记录，不以价格或来源每次改变为写入条件。逐秒观察约保留 24 小时，提前退出路径可能只有事件。观察仅保存每方向前 20 档，`totalAskLevels` 记截断前档数，汇总份额来自完整输入。未取得的字段缺省。

- `atUs,marketStartUs,marketEndUs,mode,side,sizing,level,budget,amountMode,stage`。时刻为 UTC 微秒，`level` 从 1 起，`budget` 是策略档位金额，按本金或含费解释。阶段为 `signal/probe/resize/intent/preflight/observe/risk/retry/hold`，只能辅助解释；真实提交与否看订单事件。
- `probeAtUs,probeAllowed,probeQuotePassed,spot,spotSourceUs,anchor,barEndUs,atr,score,askMin,strategyCap,feeRate,feeExponent`。不额外调用共享信号或探测。`probeQuotePassed` 仅来自本次 `probe()` 的实际回调，窗口策略不使用该探测。
- `book` 只描述当时方向：`state` 为 `missing/stale/empty/below_min/above_cap/in_range`；`freshnessSource` 为 `market_stream/clob_rest_snapshot`。`sourceUs/receivedUs` 为有效性判断使用的时间，`rawSourceUs/rawReceivedUs` 为原始盘口时间，`verifiedUs` 为完整核验返回时间，`wsSourceUs/wsReceivedUs` 为最近推送卖盘回执。`bestAsk/bestAskShares/tickSize/cap/availableShares/levels` 分别为卖一、该价份额、价格步长、合法限价、限价内可见份额及档数。价格/金额/份额用十进制字符串。
- `strategyId,definitionHash,sourceHash,configHash,instanceId` 仅在本地证据保留，不进入脱敏报告。比较时须先确认对应配置和账户路径，不能仅按时间相近就认定是同一次机会。

## 验收（2026-12-19）

- Python 离线全套 1,071 项通过；随后追加两项专测通过：最终读取事务时盘口变化不得发单、早期未平仓记录与 UNKNOWN 保留及事件事务回滚。Ruff 和两个修改的脚本 `node --check` 通过。
- 本机临时 HTTP、模拟数据、浏览器检查两个统计窗口、查询、展开和导出；7,750 字节样例报告回读成功，未携带账户或订单身份。模拟卖一 0.48、限价内 1.1 份正确显示首次报价不足。该样例不是对过去某笔真实订单的复原。
- 本机 Python 3.12，100 档同价单档更新，5 组各 10,000 次，组均值的中位数从 15.57 降至 1.25 微秒。两版各 15 个临时 SQLite 账本、每次预置 100 条相同结构的模拟终态拒单，Mock `prepare/submit`，`recognitionToSendUs` 中位数从 86.73 降至 64.81 毫秒。保留 `synchronous=FULL`、订单意图与提交前持久化。耗时不含机会出现到策略采样的等待，不代表 Windows 机器、真实签名、网络或交易所撮合表现。
- 未连接账户、未实盘、未构建或发布 Windows 包。现场请用新版本的两个窗口、下单耗时分段和时段报告复核，并留意实际代理与机器负载。
