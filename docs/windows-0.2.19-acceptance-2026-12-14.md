# Windows 0.2.19发行验收

2026-12-14（北京时间）。本次交付[原账户恢复与历史金额拒单复核](account-recovery-acceptance-2026-12-14.md)，沿用用户授权的独立仓库手动发布流程。

## 发布结果

- 独立仓库`goodperson888/arbitrage-live-v2`，分支`codex/windows-packaging`。
- 构建提交与标签`v0.2.19`：`78ed6404efb57605684ed7ea4c9aa37896973ed5`。
- [手动构建49252416156](https://github.com/goodperson888/arbitrage-live-v2/actions/runs/49252416156)，事件`workflow_dispatch`，标签与head SHA一致，Windows job成功，耗时5分4秒。工作流仍只允许手动触发。
- [正式发行v0.2.19](https://github.com/goodperson888/arbitrage-live-v2/releases/tag/v0.2.19)，2026-12-14 17:23:35北京时间发布，设为latest。Windows、源码及各自校验文件共4个附件齐全。
- [固定Windows下载](https://github.com/goodperson888/arbitrage-live-v2/releases/latest/download/arbitrage-live-v2-windows-x64.zip)及[固定SHA-256](https://github.com/goodperson888/arbitrage-live-v2/releases/latest/download/arbitrage-live-v2-windows-x64.zip.sha256)。包名`arbitrage-live-v2-windows-x64.zip`和内部`ArbitrageLiveV2/`保持不变。
- Windows ZIP：23,334,512字节，manifest共489个文件，SHA-256 `dcdd329b481ed4d43fce8bee91ab4019082454b5cab9c3ce25ce439b419f219f`。
- [独立源码包](https://github.com/goodperson888/arbitrage-live-v2/releases/download/v0.2.19/arbitrage-live-v2-source.zip)：347,203字节，98个manifest文件，SHA-256 `998d1bd3791b4d91551f6e0414b1c72f5dea83b22eb4847bc8f0b933faa6f937`。
- Actions artifact `ArbitrageLiveV2-Windows-x64`，ID16734821160，保留30天；正式Release不依赖临时artifact保留期。

## 验证

| 检查 | 结果 |
| --- | --- |
| 开发全回归 | 735 passed，75.09秒，含新增25项恢复/HTTP用例 |
| 独立发布副本相关回归 | 35 passed，6.86秒，含独立源码打包 |
| Windows runner全量 | 734 passed, 1 skipped，211.85秒 |
| Ruff、JS语法、自检 | 通过；统一版本0.2.19、SDK0.22.0 |
| 原账户恢复 | UNKNOWN、OPEN持仓及外部订单保留；原签名/钱包可恢复，不同身份或证据缺失仍拒绝 |
| API恢复 | 有未结交易时仅recover，只读GET恢复已有API；不创建新API、不自动解冻或开启实盘 |
| 逐单核对 | 缺凭据/无远端ID直接给原因；失败/等待后台冷却60秒，手动重查可立即再查 |
| 历史金额拒单 | 需要明确人工确认及严格签名本金/账户/零成交证据约束；只读扫描有冲突/失败/超限则保留冻结 |
| 交易保护 | 不反馈输赢、不推进档位、不重发；其他订单冻结、历史亏损、轮次及策略哈希不受影响 |
| 浏览器 | 1280×900及390×844，无横向溢出，控制台Errors/Warnings为0；Mock复核后reserve0、step0、live=false |
| 冻结EXE | accountRecoveryPolicyVersion=1、amountPolicyVersion=1、entryAuditPolicyVersion=1及相同核心哈希 |
| 冻结HTTP与资源 | 临时空账本、观察、随机端口，API/HTML/JS/CSS与匿名诊断检查通过 |
| Windows实际Edge下载 | 完成，3760字节，与预览一致；本地文件另验证UTF-8 BOM CRLF编码 |
| 恢复与退出 | 代理设置保存/重启恢复、SDK覆盖升级与混用拒绝、正常退出通过 |
| ZIP完整性 | 489个Windows文件、98个源码文件逐一哈希一致，无用户data/账本/凭据，无多余文件 |
| 公开固定链接 | curl未提供GitHub认证，Windows/源码及各自checksum均已HTTP200；网络超时重试后，全部公开文件逐一哈希、0.2.19与构建提交一致 |
| 订单边界 | 构建自检实盘未开启、凭据为空、真实订单0笔 |

跳过的一项需相邻研究目录的真实纸上适配器，已在开发目录通过。共享策略核心七文件及SDK锁定依赖未改，sourceHash仍为`444776785f9df3f8894f095ee7e4a91d3ef15c9fadbe7d28c30db13c89b97a55`。包内SDK自身的`_internal/polymarket/models/data/*.py`是类型定义源码，不是用户交易数据。

源码通过V2/dist下独立发布克隆推送，只复制允许的源码、文档、测试和构建配置；父仓库、研究/旧实盘及用户原交易数据未提交或修改。本地发行证据在`dist/release-0.2.19/`。开发浏览器及Mock服务均已关闭，无遗留本机服务。

此记录与README更新是发布后的文档提交，构建标签保持指向上面的准确提交，未移动标签。源包和Windows包内文档是构建时快照，最终发行验收以本记录及Release为准。

## 更新与现场边界

退出旧程序，备份并保留原`data/`，将同名ZIP解压合并覆盖原`ArbitrageLiveV2/`程序文件，不删除旧目录、不嵌套解压。启动确认0.2.19，默认观察；原7897等代理配置保留，不修改系统代理。凭据仍只在当前进程内存保存。

在“设置与风控”填写原签名私钥和原官网交易钱包，点击“仅恢复已有API”，再只读核对余额/订单。普通可核对订单按已有自动流程处理。截图中的旧金额拒单若满足严格资格，订单页会显示“复核历史金额拒单”；先自行核验平台无本单成交/扣款，再明确确认。无此入口或有冲突时按逐单原因继续核验实际远端ID，不能删除data或新建实例绕过冻结。

复核只解除该笔历史拒单自身冻结，不改当前金额口径、不推进倍投、不补下单、不自动开启实盘。保留0.2.18本金加费用模式及原配置；旧配置不自动切换。

本次未读取用户密钥、连接用户账户、下单、链上授权或赎回；未操作用户实际旧订单，也不能仅凭截图保证它符合复核条件。真实平台原账户连接、现场旧单证据、FOK撮合/费用/回报仍待用户现场核验。软件测试和打包不能代替真实资金验收。
