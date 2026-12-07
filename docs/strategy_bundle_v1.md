# 纸上策略包与实盘 V2 接口约定

状态：2026-12-06 首版实现。纸上端负责本文件、`arb_research/portable_strategy/`、导出 API 和按钮；实盘会话只负责根目录 `arbitrage-live-v2/`。旧 `arbitrage-live/`、历史账本、策略注册表与指纹保留。双方需要变更契约时先更新本文并核对兼容，不能各自复制修改一套规则。

## 交付边界

策略源码由纸上项目维护，`arb_research.portable_strategy` 是纯标准库模块，不是服务。实盘开发时可引用该包；独立发布时由构建脚本取该目录及最小命名空间文件，记录源码哈希，不携带研究输出、全部历史数据、凭据或整个研究依赖。导入文件是数据 JSON，不执行用户上传的 Python。已有执行模块经验证后可迁入实盘 V2。

首版支持原81候选及使用相同模板的已启用新批次，12种 mode：S1、F、P、C、D1、S3、S13、A5、A6、A7、window、engulfing。旧六组及原成熟策略仍由旧引擎维护，不能伪装成支持相同运行时；页面明确提示尚未适配。市场为 BTC 五分钟。连续局数 threshold 只支持1～7；批次配置虽然曾允许更大值，导出器必须拒绝8～20，不能声称已验证。

## 数据包

文件扩展名 `.strategy.json`，UTF-8，最大256KiB。严格 JSON，不接受重复键、NaN、Infinity、未知顶层字段。导出文件没有余额、持仓、订单、倍投档位、私钥或API密钥，不含其他策略或历史收益明细。

```json
{
  "schemaVersion": 1,
  "packageType": "arbitrage.strategy",
  "createdAt": "2026-12-06T00:00:00Z",
  "runtime": {"family": "inventory", "apiVersion": 1, "version": "1.0.0", "sourceHash": "sha256"},
  "strategy": {"id": "T071_D1", "name": "策略名", "definitionVersion": "T087-v1", "definition": {}},
  "sizing": {"mode": "fixed", "baseAmount": "1", "maxLevels": 1, "multiplier": "1"},
  "requiredData": {"marketDurationSeconds": 300, "featureSchemaVersion": 1, "feeds": []},
  "executionReference": {"model": "full-budget-delay300-age2000-fee0.07-v1", "orderDelayMs": 300, "maxAgeMs": 2000, "feeRate": "0.07", "fullBudget": true, "settlementHoldSeconds": 60},
  "provenance": {"source": "inventory", "accountId": "原账户ID", "registryFingerprint": "原指纹"},
  "definitionHash": "sha256",
  "contentHash": "sha256"
}
```

`strategy.definition` 为唯一选中策略的完整运行参数，移除 historical/classification/study/variant/group 等研究展示字段；id/name/mode/所有实际参数保留。对照纸上原 definitionVersion 和 registryFingerprint，不能导出后静默改变边界。`requiredData.feeds` 由实际规则生成；始终包含 polymarket_book、polymarket_settlement、clock_sync，需要时增加 binance_closed_klines、binance_spot。

`definitionHash` 是 `{"runtime": runtime, "strategy": strategy, "sizing": sizing}` 的 canonical JSON SHA-256。`contentHash` 是去掉 contentHash 后整个包的 canonical JSON SHA-256。canonical JSON：`json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':'), allow_nan=False).encode('utf-8')`。哈希用于一致性检查，不是作者签名或平台盈利认证。导入端调用共用 `bundle.validate_bundle`，严格核对 runtime family/apiVersion/version/sourceHash 和各类参数；不支持的版本拒绝启动。

`sourceHash` 固定顺序覆盖 `__init__.py`、`candles.py`、`features.py`、`liquidity.py`、`runtime.py`、`signals.py`、`bundle.py` 七个文件。每个文件追加 `文件名ASCII + NUL + 内容字节长度ASCII + NUL + 内容原始字节`，整体SHA-256。README和缓存不参与；换行变化也会改变源码哈希，仓库`.gitattributes`将该目录Python源码固定为LF，构建应直接按字节复制。包中版本为1.0.0，API与特征格式均为1。增加信号参数必须同步验证器和回归，未知原规则字段拒绝导出；不能默默丢弃新规则。

固定金额 sizing 为 mode=fixed/baseAmount=1/maxLevels=1/multiplier=1；倍投为 mode=martin11/baseAmount=1/maxLevels=11/multiplier=2。实盘改金额属于新运行配置，须显式记录覆盖项和运行配置哈希，不能改写策略包或继承纸上档位。首次1U可成交机会是原策略信号的一部分，不随实盘资金档位改变；完整预算只resize一次。真实费用由实盘获取，executionReference 只是历史纸上假设。

## 共用运行核心 API

`signals.py` 提供 direction/trigger/ema_allows/row_at，`features.py` 提供 Trend，`liquidity.py` 提供 fresh/buy_budget（后者是冻结纸上报价器）。`runtime.py` 提供：

```python
probe(spec, market, books, feed, data, now, trail, probes, quote_budget=buy_budget)
decide(account, spec, market, books, feed, data, now, trail, probes,
       *, emit, finish_chain, quote_budget=buy_budget,
       base_amount='1', order_delay_us=300000)
```

probe 返回 `{key, probe}` 或 None。decide 返回当前原因并原地更新运行状态；emit(kind, **details)、finish_chain(reason)由宿主提供。paper/live 都使用同一个决定函数；实盘传自己的真实费用报价器及适当执行时序。具体必填账户字段和返回效果见模块 README，由核心实现维护。

`features.FeatureState` 共用已收盘一分钟聚合、ATR、Supertrend与EMA，网络预热、接收时间、持久化和锁由宿主提供。`bundle.load_bundle(raw)` 解析最大256KiB的UTF-8文本并返回已校验独立字典；`validate_bundle(dict)` 校验已有对象并返回副本；`runtime_descriptor()` 返回当前可信核心描述。导入器必须同时使用加载器和当前可信核心，不从用户文件中加载代码。

market：marketId/startUs/endUs/tokenByOutcome；books：UP/DOWN 的 asks/sourceUs/receivedUs/clockUncertaintyUs；feed：timeSync/spot/opens；data：已收盘 rows/ema/five，保留 barEndUs/receivedUs 与 lag 的因果约束；trail：本场Spot轨迹。全部时间单位为UTC微秒，展示北京时间。资料不足必须等待，不用当前未收盘K线代替已收盘信号，不靠纸上网页轮询转发实盘信号。

该核心包括首1U探测、EMA拒绝不再找、窗口/seenTrigger/attempted等入场状态。订单、可用资金、已成交持仓和结算反馈由宿主管理。实盘必须持久化运行状态、探测状态和订单关联，UNKNOWN先对账，部分成交不能当整笔成交/未成交，策略切换不能丢掉原实例未决订单。官方结算、赢后重置、失败停止、断档处理和资金释放必须有明确实盘状态转移及测试；不能复制纸上余额或当前档位。

## API 与接入

纸上导出：`GET /api/strategy-export?source=inventory&strategyId=策略ID&sizing=fixed`；source也可为已启用批次ID，sizing=fixed/martin11。返回 application/json 下载响应；未知来源/策略/未适配模板返回明确错误，不接受任意文件路径或用户源码。

实盘 V2 首先离线校验导入、展示完整规则与兼容性，默认观察模式，一次激活一个策略。用户明确开启实盘前不能发真实订单。需要有独立账本、行情、风控和恢复，不依赖纸上服务存活。本任务是开发软件，不授权真实资金测试。

双方分别对同一快照做契约/决策对照；任一端修改策略核心，版本/哈希和一致性检查应同步。旧历史账本不重写，已有候选的 ID/MODEL/FINGERPRINT 不改变。

## 操作与版本交付

纸上页面进入“策略观察”→“原81条保留参数”或新批次，选择固定/11级倍投，展开单条策略，点击“导出实盘策略包”。实盘导入该`.strategy.json`后显示参数和依赖，独立创建账户，先观察再由用户启用。固定金额与倍投的`definitionHash`不同，两个导出不能混用。

源码只有纸上目录一份权威版本。实盘独立包的构建器从该目录复制七个文件和最小命名空间，计算同一个哈希并做离线导入验收；实盘运行时不需要纸上程序在线。核心改动后需重新构建实盘包；旧策略包若哈希不匹配，重新导出再导入，不能关闭校验或现场手改供应商副本。纸上Windows发布的现有源码白名单已覆盖该包，研究文档仍不进客户包。

纸上会话负责核心、纸上适配、导出与一致性回归；“实盘 V2：策略包接入与独立执行”会话负责`arbitrage-live-v2/`中的行情、执行、风控、对账和独立发布。双方变更先对照本契约。导出包不代表实盘成交、手续费或净收益与模拟一致，实盘成交差异另外记录。

## 纸上端验收记录（2026-12-06）

- 81条×两种资金模式×23类场景的3,726组入场状态/事件/原因，与抽取前冻结摘要完全一致。
- 相关257项Python回归、43项Node测试通过，包含全部81条双模式导出、参数/版本/哈希拒绝、HTTP下载和新批次来源校验。
- Windows客户目录复制测试确认七个源码文件齐全，独立`-I -S`导入仅使用标准库，源码哈希与开发目录相同。
- 实际浏览器固定/倍投两模式下载成功，下载状态经轮询保留；390px窄屏文档宽390，无控制台错误。截图见根目录`output/playwright/strategy-export-mobile-20261206.png`。
- 原81账本、原六组账本、指标检查点、监控快照四个文件的SHA-256与改动前一致。未启动采集或真实交易，临时模拟预览已关闭。

以上是纸上端与契约验收。实盘V2的成交、恢复、对账及独立构建由实盘会话另行交付，不能将这组测试当作真实资金验收。
