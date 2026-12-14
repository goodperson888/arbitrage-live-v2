# Windows 0.2.18发行验收

2026-12-14（北京时间）。用户明确授权“推送并打包”。本次发布[本金固定与手续费另计](principal-fee-acceptance-2026-12-14.md)，并包含此前未单独发布的[0.2.17入场审计与金额拒单处理](entry-audit-acceptance-2026-12-14.md)。

## 发布结果

- 独立仓库`goodperson888/arbitrage-live-v2`，分支`codex/windows-packaging`。
- 构建提交与标签`v0.2.18`：`69572e35fb1e50d78ef4ef5b6ad1947e294a8a9f`。
- [手动构建49245889742](https://github.com/goodperson888/arbitrage-live-v2/actions/runs/49245889742)，事件`workflow_dispatch`，标签与head SHA一致，Windows job成功，耗时4分2秒。工作流仍只允许手动触发。
- [正式发行v0.2.18](https://github.com/goodperson888/arbitrage-live-v2/releases/tag/v0.2.18)，2026-12-14 16:44:05北京时间发布，设为latest。Windows、源码及各自校验文件共4个附件齐全。
- [固定Windows下载](https://github.com/goodperson888/arbitrage-live-v2/releases/latest/download/arbitrage-live-v2-windows-x64.zip)及[固定SHA-256](https://github.com/goodperson888/arbitrage-live-v2/releases/latest/download/arbitrage-live-v2-windows-x64.zip.sha256)。包名`arbitrage-live-v2-windows-x64.zip`和内部`ArbitrageLiveV2/`保持不变。
- Windows ZIP：23,314,206字节，manifest共487个文件，SHA-256 `e97933aed59a1080200f24264fd275afd99660bceca8bb30773fd7a47a46e31a`。
- [独立源码包](https://github.com/goodperson888/arbitrage-live-v2/releases/download/v0.2.18/arbitrage-live-v2-source.zip)：334,217字节，95个manifest文件，SHA-256 `a9ba7b3c3d293b91b99abf5947d4a917458fa3370518c422b993489b72f407c9`。
- Actions artifact `ArbitrageLiveV2-Windows-x64`，ID16731697911，保留30天；正式Release不依赖临时artifact保留期。

## 验证

| 检查 | 结果 |
| --- | --- |
| 开发全回归 | 710 passed，78.09秒，含51项金额模式用例 |
| 独立发布副本 | 709 passed, 1 skipped，76.22秒 |
| Windows runner全量 | 709 passed, 1 skipped，166.84秒 |
| Ruff、JS语法、自检 | 通过；统一版本0.2.18、SDK0.22.0 |
| 金额与费用 | 新模式使用固定签名本金加费用预留；API/资金计划/签名前/发送前按总风险；实际确认本金与费用只记一次 |
| 策略与风险 | 首次1U理论探测保持原契约；硬限额、真实余额、UNKNOWN冻结与原11档停止规则保留 |
| 冻结EXE | amountPolicyVersion=1、principalAmountSelfCheck=true、entryAuditPolicyVersion=1及相同核心哈希 |
| 冻结HTTP与资源 | 临时空账本、观察、随机端口，API/HTML/JS/CSS与匿名诊断检查通过 |
| Windows实际Edge下载 | 完成，3760字节，与预览一致；本地文件另验证UTF-8 BOM CRLF编码 |
| 恢复与退出 | 代理设置保存/重启恢复、SDK覆盖升级与混用拒绝、正常退出通过 |
| ZIP完整性 | 487个文件逐一哈希一致，无用户data/账本/凭据，无多余文件；外部checksum、manifest与构建日志一致 |
| 公开固定链接 | curl未提供GitHub认证，Windows/源码及各自checksum均HTTP200；全部文件、哈希、0.2.18及构建提交一致 |
| 独立源码包 | 95个文件逐一哈希一致；隔离进程在无research路径或服务下校验最小核心并观察运行 |
| 订单边界 | 构建自检实盘未开启、凭据为空、真实订单0笔 |

跳过的一项需相邻研究目录的真实纸上适配器，已在开发目录通过。共享策略核心七文件及SDK锁定依赖未改，sourceHash仍为`444776785f9df3f8894f095ee7e4a91d3ef15c9fadbe7d28c30db13c89b97a55`。包内SDK自身的`_internal/polymarket/models/data/*.py`是类型定义源码，不是用户交易数据。

源码通过V2/dist下全新独立克隆推送，只复制允许的源码、文档、测试和构建配置；父仓库、研究/旧实盘及用户原交易数据未提交或修改。本地发行证据在`dist/release-0.2.18/`，包括构建日志、artifact与公开下载的独立清单核验。开发浏览器及Mock服务均已关闭，无遗留本机服务。

此记录与README更新是发布后的文档提交，构建标签保持指向上面的准确提交，未移动标签。源包和Windows包内文档是构建时快照，最终发行验收以本记录及Release为准；软件实现记录中“尚未发布”描述其完成当时的状态。

## 更新与现场边界

退出旧程序，备份并保留原`data/`，将同名ZIP解压合并覆盖原`ArbitrageLiveV2/`程序文件，不删除旧目录、不嵌套解压。启动确认0.2.18，默认观察；原7897等代理配置保留，不修改系统代理。凭据仍只在当前进程内存保存。

原配置保持“含费总预算”。需要新口径时，在“设置与风控 → 订单金额口径”选择“本金固定，所有档位手续费另计”，先预检再明确保存。未完成轮次或未结交易期间不能换口径，不自动提高硬上限、修改已保存余量/重试选项或开启实盘。按当前实际费用另留风险总额，不意味着各档都能通过原保守限额。签名本金是上限，低价成交实际支出可能更少。

本次未读取用户密钥、连接用户账户、下单、链上授权或赎回。平台真实1U接受情况、FOK撮合/费用/回报、用户已有UNKNOWN实际对账及现场代理稳定性仍待用户现场核验。软件测试和打包不能代替真实资金验收，也不保证1U订单可成交。
