# V2 架构与状态

契约上游：`arbitrage-research/docs/integration/strategy_bundle_v1.md`。V2不修改该文档及共享核心。发布包附带构建时契约副本；规则及源码哈希以实际核心为准。

## 模块

| 模块 | 职责 |
| --- | --- |
| `core.py` | 定位真实共享包、严格JSON导入、版本和源码哈希检查、直接调用probe/decide |
| `marketdata.py` | Gamma当前场次、Token映射、CLOB盘口与官方结果、币安spot及已收盘K线、共享FeatureState持久化 |
| `pricing.py` | 平台费率报价回调、双时间新鲜度；不含策略方向或触发逻辑 |
| `capital.py` | 纯资金计划、逐档限额预检、明确建议草稿，不授权订单 |
| `risk.py` | 全局净亏/回撤与下一单全损投影，启用/签名/发送共用 |
| `readiness.py` | 同一份结构化执行检查驱动总状态、开启、签名与发送，无网络或策略判断 |
| `trade_reconciliation.py` | 兼容省略成交关联列表，以回执ID和账户成交核对精确taker订单；失败保持冻结 |
| `accounting.py` | 实际含费投入、轮次记录、追加式旧账迁移，历史审计不改写 |
| `order_rules.py` | FOK BUY最低份额严格/提示模式、tick与固定SDK精度，独立于1U理论探测 |
| `execution_retry.py` | 原机会的有限执行重试；只接受明确FOK零成交，不修改共享首次信号或档位 |
| `engine.py` | 独立实例、观察状态、风控门、订单关联、成交去重、结算与资金模型反馈 |
| `transport.py` | 固定官方SDK边界，签名、一次发送、只读核对和显式撤单 |
| `sdk_compat.py` | 核验本包exe/SDK清单并选择精确版本元数据，兼容覆盖升级残留；源码环境严格检查实际安装版本 |
| `credential_bootstrap.py` | 用户明确触发的固定CLOB认证端点、官方L1签名及响应解析，显式代理与校时，无交易或链上操作 |
| `account_setup.py` | 内存账户设置任务、并发互斥、结果原子应用与脱敏状态；不持久化凭据 |
| `store.py` | 独占写锁、SQLite WAL/FULL、原子账户与事件提交、审计哈希链 |
| `server.py` | 仅本机HTTP、端口占用自动回退、Host/Origin/CSRF校验、有界JSON接口与静态页面 |
| `cli.py` | 独立进程、公共行情任务、1秒决策格、串行订单工作队列及优雅停止 |

所有外部I/O只在V2适配器内。纸上网页轮询、研究服务和历史文件均不是实盘信号源。行情重连采用1–30秒退避，盘口重连时清空旧盘口；源时间回退不覆盖新值。完整盘口快照以前不接受增量初始化，bid更新不刷新ask年龄。

## 核心语义

每个新的1秒格先处理反馈，再在允许剩余时间及健康时钟下调用共用probe，然后调用共用decide。被EMA拒绝的首次机会同样持久化；相同场次恢复不清除探针和attempted。换场清除市场级状态，断档按gapReset分段。真实执行使用`order_delay_us=0`；观察保留300000微秒意图时序，但不模拟成交。运行哈希显式包含金额覆盖、风险配置、FAK、真实费率来源和执行时序。

指标适配仅验证OHLC、已收盘、周期边界和真实收到时间，然后交由共用FeatureState。REST回补的receivedUs是本次实际收到时刻，不伪装成历史当时已收到。当前未收盘一分钟K线只可提供精确开盘锚点，不能输入收盘指标。

## 订单状态

`INTENT → SUBMITTING → ACKNOWLEDGED → PARTIAL → FILLED/PARTIAL_FILLED`

签名前/发送前明确拒绝可到`REJECTED`；发送超时到`UNKNOWN`；撤单请求到`CANCEL_REQUESTED`，随后仍查成交。权威确认零成交并结束才到`CANCELED`。FAK只有确认成交的实际数量产生持仓，不能按请求预算虚构整笔成功。

资金占用分为未决订单剩余预算、实际持仓成本、官方结果应收权益、平台核对后的可用余额。任何成功确认或结算都会使旧钱包快照过期。新单须同时满足实例可分配资金、近期实际余额/授权、单笔上限、总敞口、当日亏损和已实现回撤限制。外部未纳入账本的订单阻止新增发送。

首次订单幂等键来自实例ID、marketId与方向。发送状态事务提交后才进入SDK，同一签名/POST不会自动重发。显式开启执行规则v2的FOK零成交重试时，用原rootOrderId＋attempt生成新幂等键，保留decisionId、预算、cycleId和档位；每次重新核对信号、资金、深度并重新签名。默认不重试，UNKNOWN只对账；暂停/重启/换场终止原重试计划。相同远端ID不能关联两个本地订单；同一成交ID内容冲突会拒绝记账。

## 数据与运维

只创建所指定V2数据目录内的`live-v2.sqlite3`、WAL/SHM和writer.lock。金融状态、成交、持仓、探针、窗口、运行覆盖和事件永久保留；1秒观察快照压缩并只保留24小时，每侧最多20档。重要探针和订单事件包含对应规则证据；观察快照不是完整交易所档案。状态和审计事件同事务提交，磁盘错误时不得发送未可靠保存的意图。

订单、成交、持仓、实例和策略包按记录独立保存，事务只更新有变化的记录。工作集包含全部未决订单、全部未结算敞口和最近100条订单/持仓；完整历史不清理。只读分页接口为`GET /api/history/orders`、`positions`、`fills`、`instances`，每页最多100条，使用响应的`nextCursor`传入`?cursor=`继续读取。页内资金总额使用独立累计账和全部未决敞口，不依赖历史展示条数。

真实SDK异常只记录异常类型及安全说明，不落完整请求、认证头、私钥或签名。本机凭据表单认证或手工保存成功后清空；校时异常或请求失败时输入仅暂留本页遮罩框，最后编辑 5 分钟后、刷新、离页或手动清空时移除，不写浏览器存储，不自动提交，后端仅保存在当前进程内存，读接口和审计仅返回配置状态；也可从V2专用环境变量初始化。`POST /api/credentials`受Host/Origin/CSRF保护，暂停且无未结敞口和正在执行的账户任务时才可更新或清除；变更后余额快照失效，不自动连接。

SDK 0.22.0 的 `_create` 是已审查但非稳定公共入口。其`validate_credentials=True`在已有凭据无效时会转入派生流程，因此宿主使用`False`且显式传入完整已有凭据及钱包，再调用只读`fetch_api_keys`核验；失败拒绝连接。版本锁定的HTTP适配层在首个认证GET前为全部SDK transport装入显式代理及`trust_env=False`，保留其签名和认证头解析器，不改写系统或进程代理变量。未保存时默认跟随系统静态 HTTP(S) 代理，支持`--proxy`、`ARB_V2_PROXY`及`--no-proxy`。升级前须重新核验这些私有边界；不能直接改用公共`create/ place_*`。

从0.2.7起，独立的`POST /api/credentials/bootstrap`允许用户在页面确认后用私钥和官网交易钱包地址生成／恢复L2凭据。请求字段仅`PRIVATE_KEY/WALLET/mode/confirmation`，两项留空可沿用已在进程中保存的值。`mode=create_or_recover`按固定SDK认证实现仅POST一次`/auth/api-key`，仅HTTP400转为GET`/auth/derive-api-key`；`mode=recover`只有GET。nonce固定0，已有非零nonce凭据仍可手工填写。没有delete/revoke、Builder/Relayer、RPC、部署、approve、赎回或订单调用。新操作不改变常规connect的“认证失败拒绝、不派生”行为。

认证使用SDK 0.22.0 的`sign_api_key_auth`、`build_l1_auth_headers`、`ApiKeyCreds.parse_response`，chainId137，目标固定`https://clob.polymarket.com`，不跟随重定向、不使用环境代理。调用前检查SDK已知EOA/Proxy/Safe/Deposit Wallet的所有者与交易地址对应关系；任意session key不可用本入口。每次签名前和响应后检查应用校时新鲜度及generation，失败丢弃结果。SDK私有入口或地址推导规则变化须重新审查。

任务使用既有串行工作队列，网络I/O不持有引擎或SQLite锁；开始与应用结果前都检查暂停、任务互斥、全部未决订单、OPEN持仓及已核对的外部订单。期间禁止修改凭据、核对余额、开启实盘。失败保持旧凭据；创建请求超时／中断结果不明时只提示用户随后选择只恢复，不自动重发。成功只将完整五项存入当前进程并使旧余额过期，不自动连接余额或开启实盘。`GET /api/state.accountSetup`只含状态和应用自写提示；HTTP提交只返回`queued=true`。审计记录开始/成功/失败，未含私钥、签名、API值、平台原始错误体。状态随进程重启清除，不迁移或改写旧账本。

当前实现按官方结果入账时的UTC日划分净损益，页面显示北京时间08:00至次日08:00。日亏和高点回撤均加入未决余量、OPEN持仓含费成本及本单新增全损风险；发送前以orderId替换自身已占风险，部分成交不重复计算。全局分配池为分配限额+min(0,累计已实现损益)，不因新实例得到新资金；硬限额同时受当前全局配置和原实例较严者限制。赢单应收不作可用余额；需在平台到账/赎回后只读核对。未经真实账户验收，不将软件交付视为已验证实盘盈利或网络可用性。

资金接口：`POST /api/config/preview`返回未保存的计划、投影、建议与configHash；`POST /api/config`为明确保存。`POST /api/activate`默认复用同包最新实例，`instanceId`可恢复指定旧实例，仅`newInstance:true`明确另建；均回观察，不清全局损失与旧交易。`GET /api/state`新增capital/cycles/payoutReceivable；旧字段保留，`version=0.2.10`、`capital.plan.version=2`，资金风险版本参与运行配置hash。`GET /api/history/cycles`分页读取完整轮次历史。

首页左栏依次显示策略、市场、资金明细、轮次和审计，各卡片独立连续排列；右栏准备检查和行情详情的展开不会推迟左栏轮次记录。1150像素及以下沿用单栏布局。

## 官方接口参考

从0.2.8起，`GET /api/state.readiness`是只读派生信息，schema `version=1`。`checks`含id/label/passed/message/action/target；`blockers`和原`gates`来自同一执行检查。`status`分为blocked、observe_ready、live_waiting；`canEnable`仅代表当前快照可申请开启，`conditionsPassed`不代表信号或成交。`waits`列出持仓、冷却和入场窗口等待；实际方向、首个1U探测与attempted仍由共享核心决定。纯数据检查使用共享signals的已收盘选择器，不重新实现策略判断，已有有效window不强求重新触发。

执行循环用单调时钟监控实际完成的决策格；同秒被跳过的轮询不能清除上一轮异常或刷新成功心跳。超过3秒无完成结果或工作线程退出，开启/签名/发送都会拦截。浏览器按本地performance时钟判断5秒状态过期，8秒接口超时；显示未知并禁用开启确认，后台交易状态不能由页面断线推断。

SDK0.21.0至0.22.0的wheel差异共7个Python文件，认证、钱包推导、签名/费用与数值编码相关实现未变；新增盘口sequence支持和canceled下单响应规范化。宿主仍禁用SDK高级place_*入口；同一POST不重发，v2有限重试只创建经重新核验的新订单。2026-12-14起官方可能省略associate_trades，宿主同时使用回执tradeIDs，并在缺失/不足时分页查询市场/Token账户成交、按精确taker_order_id及市场/Token/BUY/TAKER核验；最多5000条扫描，超过即拒绝完成对账并继续冻结。

- [Polymarket订单生命周期](https://docs.polymarket.com/trading/orders/lifecycle)
- [Polymarket创建订单](https://docs.polymarket.com/trading/orders/create)
- [Polymarket费用](https://docs.polymarket.com/trading/fees)
- [官方Python SDK](https://github.com/Polymarket/py-sdk)
- [Polymarket API认证](https://docs.polymarket.com/getting-started/api#authentication)
- [Polymarket钱包与认证](https://docs.polymarket.com/trading/wallets-auth)
- [OKX钱包备份与私钥](https://web3.okx.com/zh-hans/help/what-is-a-private-key-seed-phrase)
- [Binance Spot WebSocket流](https://developers.binance.com/docs/binance-spot-api-docs/web-socket-streams)
