# 0.2.18 本金固定、所有档位手续费另计

状态：本地实现已验收，随后已推送并随0.2.18发布Windows包；见[Windows发行验收](windows-0.2.18-acceptance-2026-12-14.md)。以下为软件实现阶段的验收记录。仅修改arbitrage-live-v2目录；未读取用户密钥、连接真实账户、启动真实交易、发单或做链上操作。

## 操作方式

暂停新增实盘，先核对未决订单与持仓。在“设置与风控 → 运行金额与上限 → 订单金额口径”选择“本金固定，所有档位手续费另计”，点击“预检当前草稿”。审阅每档本金、费用预留、总风险及阻断原因后保存。保存不提高原硬上限、不自动开启实盘。若需要完整11档资金建议，先明确点击预填，审阅提高的每项金额再保存；建议保留所选金额口径。

已有未完成轮次不能切换本金/含费口径或首档，避免中途改掉原资金规则。暂停、断线和重启均保留轮次；不得通过删除账本/新建实例隐藏旧损失或解冻UNKNOWN。现有含费配置升级后仍为含费总预算，只有用户明确保存才会切换新模式。

本金模式保证本地计算与固定SDK的签名本金不因预留费用而减小，不保证平台一定接受1U。CLOB最低份额、价格tick、编码精度、深度、网络与平台校验仍独立生效。“仅提示交平台判断”的原选项保留；严格最低份额选项仍会拦截不足份额。

## 金额与记账

- 运行配置新增amountMode=total|principal、amountPolicyVersion=1，计入配置hash。旧字段缺失时补为total/1，另记迁移事件及原hash；不重写订单和历史审计，不释放旧UNKNOWN冻结。
- amounts.py为纯计算模块。total保留旧含费预算算法。principal将每档设定金额向下保留2位作为签名本金；按本金/合法限价和SDK tick映射向下编码份额。SDK amount用签名本金，max_spend用本金+费用预留，签名前后核验maker/taker整数。最终份额在限价内可跨档成交。
- 更低实际成交价可能减少实际本金；签名本金是上限，未用金额不追买。quote.principal为签名本金，expectedPrincipal为当前盘口下预计本金，quantity/shares为最终编码份额，cost为盘口预计实际本金+费用；不可把expectedPrincipal再作为SDK amount。
- 费用来自新鲜真实市场参数rate/exponent，不硬编码纸上费率。预留按SDK未取整amount/cap乘以允许价格范围内的最高单份费用，非零费用加0.00001取整余量，再向上保留分。单份费用峰值取min(cap,0.5)，同时覆盖cap>0.5时更低价格的费用。费用为零时不加预留。该值是保守预估，不是平台返回的收费承诺；若实际累计成本超过保存预算，沿用异常停机和实际入账保护。
- order.budget/reserve始终为含费最大总风险；nominalAmount保存原档设定金额，amountMode/feeReserve独立保存。未决、余额、授权、日亏、回撤和单笔硬上限都按总风险检查。签名前与发送前不允许提高保存预算；fee/tick/最低份额变化会拒绝旧意图。
- 零成交重试保存原nominalAmount，每次重新计算一次费用，不把已含费总预算再当本金，不重复加费。仅原有明确FOK零成交才可重试。超时UNKNOWN仍冻结核对；零成交不推进，重复回执不重复扣款，部分成交按确认本金+费用记一次，保留其余冻结。
- 实际扣款仍完全来自确认fills。费用预留不作为额外费用入账，不在结算时再加一遍。待赎回权益不进入真实可用现金；已冻结订单在费用快照变化后仍按保存风险展示，不虚增一笔“下一单”。

以合成参数rate=0.07、exponent=1、cap=0.50、tick=0.01为例：1U签名本金+0.04U费用预留=1.04U总风险；1024U签名本金+35.85U预留=1059.85U；完整11笔本金2047U、费用预留71.75U、总风险2118.75U。真实值使用当前市场参数，不能把此示例当固定费用。原100/10/25/10/20U限额保持，仍不能覆盖完整11档。

## 与共享策略的接口

未修改portable_strategy源码、供应商快照、策略JSON、导入校验或哈希。probe和decide的首次固定1U理论报价仍使用原含费quote_budget，不受真实最低订单限制或新本金模式影响。按当前契约，decide在首次理论报价成功后append attempted，再单次按当前档位扩额。宿主回调只在这个已标记阶段使用本金模式，并覆盖首档同样等于1U的情况；不靠金额是否等于1区分两阶段，不重新找信号。

该适配依赖当前已校验核心的状态转移顺序；升级核心必须重跑契约回归。共享策略哈希保持444776785f9df3f8894f095ee7e4a91d3ef15c9fadbe7d28c30db13c89b97a55。FOK、80%余量开关、拒单重试保存值及原gapReset、赢后回首档、11档失败停止均保留。

API沿用/api/config/preview和/api/config，接受amountMode；预检不保存。capital.plan增加amountMode、amountsReady、principalRound、feeReserveRound、nextAmount、nextPrincipal及各档nominalAmount/principal/feeReserve；原nextBudget/fullRound/maxOrder/remainingWorst始终表达总风险。未知费率或不兼容tick时金额为本金下界，完整兼容和建议标为不可用。ENTRY_CHECK与匿名诊断区分策略档位金额和候选总风险，comparisonEvidence另含liveExecutionAmount。本机旧事件缺失字段不伪造新模式证据。

## 核验来源

固定polymarket-client==0.22.0本地源码为编码核验依据：polymarket/_internal/actions/orders/market.py中的adjust_buy_amount_for_fees、_compute_market_order_amounts、protected BUY价格保护；context.py中的tick取整映射。验收直接调用这些纯函数，不创建账户客户端或签名真实订单。

官方参考入口为[费用说明](https://docs.polymarket.com/trading/fees)和[下单说明](https://docs.polymarket.com/trading/orders/create)。本轮公开文档抓取超时/搜索无结果，未据此新增或宣称重新核实平台最低金额规则；金额保留与编码由上述固定SDK实际纯函数校验。实际字段仍以当前市场元数据及固定SDK为准，不将网页端一次成功或一次最低金额错误泛化为所有类型的规则。

## 离线验收与未验收边界

使用临时SQLite、MockTransport、固定SDK纯编码和本机HTTP。新增金额测试禁止外部socket，涵盖全部6类tick、首档及1024U、fee=0、cap>0.5、11档表与非整分输入、所有当前策略回调阶段、固定模式、跨盘口完整编码份额、硬限额/真实余额、签名前与发送前费用变化、下一单全损日亏投影、重试不重复加费、UNKNOWN重启、部分成交及重复确认、旧配置迁移、未完成轮次禁止换口径、未知费用不得保存完整计划、第11档输后不发第12单，以及赢后归首档但整轮仍负收益。

浏览器使用output/playwright/amount-policy-20261214/serve.py临时服务，allow_live=False。已验证草稿不保存、明确保存后金额口径生效、默认五项限额100/10/25/10/20不变、仍为观察模式；1280和390px均无页面横向溢出，控制台无错误/警告。示例预检显示1.00/0.04/1.04U及2047/71.75/2118.75U，最低5份仍仅提示，不宣称1U已被平台接受。

最终验证：全量710 passed（78.09秒，含新增51项金额模式用例）；Ruff、Node语法检查通过。launch.py --self-check确认0.2.18、SDK0.22.0、amountPolicyVersion=1、principalAmountSelfCheck=true及上述共享核心哈希。独立源码打包及无research路径回归也通过。软件实现阶段未构建Windows EXE；后续Windows构建结果见上述发行记录。

浏览器另验证“预填完整计划建议”仅把草稿单笔上限填为1059.85、分配额填为2118.75；已保存的10/100不变，dirty=true、live=false。测试浏览器已关闭，临时服务端口58897正常停止，退出确认Mock POST=0、临时账本删除，端口无监听。

合成数据截图：[桌面资金计划](../output/playwright/amount-policy-20261214/desktop-capital.png)、[手机资金计划](../output/playwright/amount-policy-20261214/mobile-capital.png)。

未进行真实资金撮合、现场代理测试、用户已有UNKNOWN实际对账，软件实现阶段未制作新的Windows冻结包；后续Windows检查见上述发行记录，真实资金撮合仍不属于验收结论。平台真实1U接受情况仍待用户现场验证，本轮不能宣称已实盘成交。
