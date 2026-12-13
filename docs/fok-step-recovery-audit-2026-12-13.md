# FOK未成交会不会跳过11档：代码与Mock核查

核查日期：2026-12-13（北京时间）。核查当前V2 0.2.13源码及固定`polymarket-client==0.22.0`；本轮只新增测试和本文，不改变运行代码、供应商核心、用户数据、保存的盘口占用配置，也不推送、打包或发布。

## 结论

未发现“明确零成交／拒单、深度拦截、请求超时或恢复操作把未成交算成一次输、错误推进倍投”的缺陷。下一笔预算仍为`baseAmount × 2^step`，不是按拒单次数，也不是按上笔实际花费翻倍。

“本次机会不再重试”和“跳过一个倍投金额”是两件事。原共享核心会持久化`attempted`、首次`probes`，窗口策略另有`window/seenTrigger`。一次扩量或执行失败后，本场同方向不补单；下一次符合策略的机会仍用原档位。不能通过清空这些字段来补找更好的盘口。

| 路径 | 订单／资金结果 | 档位与后续行为 |
| --- | --- | --- |
| SDK明确返回`fok_not_filled`等拒单 | `REJECTED`，释放该单reserve，清除pending，无成交／持仓 | 不算输；保留step、轮次、损益；本场不补单 |
| 签名前／签名后深度不足 | 本地`REJECTED`，POST次数为0 | 不算输、不升档；保留已尝试记录 |
| 真实扩量失败／初次执行门控不通过 | 可能尚未创建订单；扩量失败另计`noFills` | 不升档；扩量失败和真实亏损分开 |
| POST超时／无法确定的回执 | `UNKNOWN`，保留reserve和pending，撤销实盘授权 | 不升档、不重发；不能把查不到挂单当作零成交 |
| 重启时`INTENT/PREPARED` | 尚未进入发送边界，可以本地拒绝并释放reserve | 不升档；首次机会与去重记录保留 |
| 重启时`SUBMITTING/ACKNOWLEDGED/PARTIAL/UNKNOWN` | 转`UNKNOWN`；已确认成交、实际成本、持仓、剩余reserve保留 | 默认观察；核对前不得继续发送 |
| UNKNOWN核对出明确零成交终态 | `CANCELED`，释放reserve，清除pending | 原档位不变，下次机会仍是原金额 |
| UNKNOWN核对出已确认真实成交 | 按实际数量、本金、费用记账 | 此时仍不升档；等匹配市场的官方结算 |
| 已确认成交后官方判输 | 仅结算一次 | `step<10`时加1；第11档输后归档并置`failureStopped`，禁止第12单 |
| 已确认成交后官方判赢 | 归档赢后轮次，包括可能仍为负的轮次净收益 | 按原规则恢复首档 |

源码位置：`engine.py`初始化恢复、`tick/_register/_send_review/_reject_send/_submit/_clear_pending/apply_report/_settle`；`transport.py`的`submit/reconcile`；共享`runtime.py`只生成订单意图，不确认输赢或推进档位。

## 重启与断档必须区分

引擎构造／启动本身不清零档位。启动后第一次tick若距离上次超过10秒，或发生其他定义内的数据连续性中断，可能触发原来的`_gap`：

- `gapReset=false`：保留step、cycleId、未完成轮次损益和实际投入。T073_A5_NONE当前注册表即为false（只读核对）。
- `gapReset=true`且无未决／持仓：按策略原定义以`gap`归档，并清零档位；历史亏损仍留在账本，不是把零成交当作输。
- `gapReset=true`且有未决／持仓：保留资金占用，设置`gapPending`，核对和官方结算后才处理归档；不取消真实成交事实。

本次测试分别证明“重启构造后档位未变”和“后续gapReset策略有意归零”。不能笼统宣称任何策略在任何长时间断线后都绝不归零。

## 部分回报与重复回报

一个FOK整单可能跨多个价位、包含多条交易以及异步链上确认。`PARTIAL`中间状态不代表允许部分订单继续买；保留已确认实际成本及剩余reserve，等待所有关联回报。

最终确认数量不足原始整单数量时，当前V2保留实际成交、标记`FOK_QUANTITY_MISMATCH`并停止新增交易，不伪装整单成功、不补足。若该实际持仓最终官方判输，按实际成本结算一次，推进一次档位。重复成交ID、重复终态及重复官方结果不会多扣现金或多推进档位。

## 纸上“对齐V2执行条件”批次应采用的字段

新批次用户选择不加80%余量，也不增加独立最大滑点限制。应明确标成“策略限价＋SDK编码＋整单条件”观察，不能宣称所有V2风控／账户执行条件完全一致。V2保存的80%配置继续保持；不为本次核查改成100%。

| 字段 | 采用方式 |
| --- | --- |
| `contentHash/runtime.sourceHash/definitionHash`、`configHash/cycleId/decisionId` | 保留规则版本、运行配置、轮次、机会来源；独立纸上账户不能直接复制实盘账户检查点 |
| `budget` | 含费预算；由本批次首档与当前step产生，不是一定全部花掉的金额 |
| `strategyCap`、`cap` | 前者为共享策略上限，后者为向下对齐合法tick后的实盘上限；只使用`0<ask<=cap`的可成交卖盘，可跨多个价位 |
| `execution.rules` | `orderType=FOK`、`side=BUY`、`tickSize/minShares/rate/exponent`；最小份额来自CLOB book／clob-market，不拿其他单位的金额限制替代 |
| `quote.principal/quantity/fee/cost` | 完整预算报价，用于原1U理论探测、一次真实扩量及执行前深度预检；`quote.quantity`不是最终签名份额 |
| `execution.principal/shares/makerAmount/takerAmount` | 本地SDK编码预检结果；金额／份额均按固定精度，禁止暗中加额凑最小值 |
| `prepared.makerAmount/takerAmount/orderType` | 实际SDK签名成功后，优先使用这份无签名秘密的整数证据；必须与execution预检一致，否则V2拒绝发送 |
| `market.conditionId/tokenByOutcome`、`side/tokenId` | 正确市场、方向、Token映射；不能只比较页面名称 |
| `confirmedQuantity/confirmedCost`、真实fills、官方settlement | 仅这些反馈改变实际账本；ACK或POST返回matched不等于资金已经确认结算 |

BUY整数单位固定为六位：`makerAmount/10^6`是签名费前金额，`takerAmount/10^6`是要求的整单份额。整单模拟应对该最终份额扫允许价位；任一剩余未满足则整单零成交，不能保留前面扫到的部分，也不能为了用完预算额外买份额。

当前`order_rules.check`与固定SDK纯函数对照的编码计算：

```text
B = budget（含费）
c = floor(strategyCap / tickSize) * tickSize
f(p) = rate * (p * (1-p)) ** exponent
requested = floor_2dp(quote.principal)
amount = floor_2dp(min(requested, B / (1 + f(c)/c)))
shares = floor_n_dp(amount / c)
makerAmount = amount * 10^6；takerAmount = shares * 10^6（均为整数）
```

份额小数位n：tick`0.1→3`、`0.01→4`、`0.005→5`、`0.0025→6`、`0.001→5`、`0.0001→6`。拒绝不支持的tick、非正金额／份额、价格保护编码失败，以及`shares<minShares`。真实SDK编码必须再次与本地结果精确核对，不能用浮点近似忽略差异。无额外builder费。

策略严格小于0.50的上限在tick=0.01时映射为0.49，不能向上抬到0.50。这里是原策略上限的合法编码，不是新增独立滑点限制。

确认成交时按每条实际fill价格及份额计算本金，费用以该成交回报的费率和市场exponent计算；V2当前每条交易费用按`0.00001U/ROUND_HALF_UP`入账。报价阶段费用不先这样取整。纸上模拟没有真实成交切分时应注明费用估计差异；含费cost不可再次加费用。

**可复现1U示例**（本地Mock盘口，不是平台成交承诺）：

```json
{
  "budget": "1", "cap": "0.50", "tick": "0.01", "minShares": "1",
  "feeRate": "0.07", "exponent": "1", "asks": [["0.40", "1000"]],
  "quote": {"quantity": "2.39", "principal": "0.956", "cost": "0.996152"},
  "execution": {"principal": "0.95", "shares": "1.9000",
                "makerAmount": "950000", "takerAmount": "1900000"},
  "simulatedFillAt0_40": {"quantity": "1.9000", "principal": "0.76000",
                           "fee": "0.03192", "cost": "0.79192"}
}
```

因此整单成功既不代表买2.39份，也不代表花满1U。下一档仍按策略首档×2，而不是按0.79192U翻倍。若本市场最小5份，这个真实订单应拒绝；但不能把5份最小限制塞进共享1U理论探测，使更高首档也永远没有机会。

纸上需要保留顺序：共享原1U理论探测 → 当前档位一次扩量 → 合法cap／真实最小订单／SDK取整 → 按最终签名份额模拟FOK → 实际成本／份额记账 → 官方结算反馈。不添加80%余量；若市场深度足以成交签名份额但不足原完整预算报价，应记录是哪一层失败，不能混称平台FOK拒单。

对照日志里的`comparisonEvidence`只保留前20档，有`coverage=top20_only`／`totalAskLevels`时不能据此重建全部盘口并断言同一FOK一定成功。`submittedUs`为本机发送前落盘边界，`confirmedUs`为本机首次确认观察时间；未知交易所实际执行时间保持空。

## 实测证据与复现

新增`tests/test_fok_step_audit.py`，114项全部通过（2.07秒）：

- 45项：A5／window／engulfing × 第1／4／11档 × 明确FOK零成交、其他拒单、签名前深度不足、签名后深度不足、POST超时；金额、轮次、档位、实际损益保持，失败同场不补单。
- 8项：1U理论成立但当前档位扩量失败，或实际最低份额／80%初始门控拒绝，不推进档位，不改理论探测。
- 10项：第4／11档的INTENT、PREPARED、SUBMITTING、ACKNOWLEDGED、UNKNOWN持久化状态关闭后重新打开同一临时SQLite，恢复行为正确。
- 6项：超时重启后缺少远端ID继续冻结；明确关联Mock ID核对为零成交／真实输／真实赢，重复回报和结算不重复推进。
- 20项：确认零成交后下一个市场仍按原第1／4／11档预算发送；包含fixed回归，不漏过该金额。
- 4项：非首档已确认部分回报跨重启保留，最终整单／异常部分实际记账，重复回执和官方判输只推进一次。
- 2项：零成交本身不归零；重启构造不归零；后续gapReset=false保留、true按gap归档，分别验证。
- 18项：3种预算×6种tick，与SDK的费用保护及整数编码纯函数一致；证明理论报价份额与最终签名份额不同。
- 1项：SDK实际`parse_order_response`识别标准FOK未完全成交错误，适配器只返回明确拒单，不重复POST。

本文件每项测试都禁用socket connect/connect_ex和DNS，意外联网尝试会使测试失败。所有`allow_live/real`标记仅限临时测试进程的MockTransport，不连接真实SDK账户、没有用户凭据，也没有真实网络订单。

完整Python回归：**502 passed in 13.08s**。包含原全11档连续亏损／禁止第12单、fixed、共享包导入、对照证据、风险与恢复等回归。`ruff check src/arbitrage_live_v2 tests/test_fok_step_audit.py`通过。

```sh
cd /Users/laochen/Documents/lianghua/arbitrage-design/arbitrage-live-v2
.venv/bin/python -m pytest -q tests/test_fok_step_audit.py
.venv/bin/python -m pytest -q
.venv/bin/python -m ruff check src/arbitrage_live_v2 tests/test_fok_step_audit.py
```

本轮共享核心sourceHash仍为`444776785f9df3f8894f095ee7e4a91d3ef15c9fadbe7d28c30db13c89b97a55`。恢复测试构造不同落盘边界并重新打开SQLite，不是对真实账户／生产进程做断电测试。实际平台撮合、网络超时后远端证据取得、链上确认和赎回均未现场资金验收；本结论限定为当前代码与上述离线证据。
