# Windows 0.2.16发行验收

2026-12-14（北京时间）。用户明确授权“推送并打包”。本次交付[公共连接自动恢复](automatic-feed-recovery-2026-12-14.md)及已接入的[执行质量旁路记录](execution-quality.md)。离线验收不证明用户之前的故障一定来自旧连接池，也不能保证真实代理持续可用。

## 发布结果

- 独立仓库`goodperson888/arbitrage-live-v2`，分支`codex/windows-packaging`。
- 构建提交与标签`v0.2.16`：`46622c24de3b5ef4db9b0828f34b991beb5d5dba`。
- [手动构建49138667440](https://github.com/goodperson888/arbitrage-live-v2/actions/runs/49138667440)，事件`workflow_dispatch`，标签及head SHA一致，Windows job成功，耗时4分57秒。工作流仍只允许手动触发。
- [正式发行v0.2.16](https://github.com/goodperson888/arbitrage-live-v2/releases/tag/v0.2.16)，2026-12-14 01:17:40北京时间发布，设为latest。Windows、源码及各自校验文件共4个附件齐全。
- [固定Windows下载](https://github.com/goodperson888/arbitrage-live-v2/releases/latest/download/arbitrage-live-v2-windows-x64.zip)及[固定SHA-256](https://github.com/goodperson888/arbitrage-live-v2/releases/latest/download/arbitrage-live-v2-windows-x64.zip.sha256)。包名`arbitrage-live-v2-windows-x64.zip`和内部`ArbitrageLiveV2/`保持不变。
- Windows ZIP：23,278,012字节，manifest共484个文件，SHA-256 `759aa126a4d0ebb42004f4bbfa966b865a37b028a19ede346f6782b155e0e793`。
- [独立源码包](https://github.com/goodperson888/arbitrage-live-v2/releases/download/v0.2.16/arbitrage-live-v2-source.zip)：308,083字节，90个manifest文件，SHA-256 `b19844eb41667d6bce776039a365f65196ccefde5d1155862f74349a0c850585`。
- Actions artifact `ArbitrageLiveV2-Windows-x64`，ID16687240283，保留30天；正式Release不依赖临时artifact保留期。

## 验证

| 检查 | 结果 |
| --- | --- |
| 开发全回归 | 632 passed，63.68秒；本次测试目录兼容修改后诊断10项再通过 |
| 独立发布副本 | 初次630 passed、1 skipped、1目录测试失败；修复写死目录后诊断及源码发行11项通过 |
| Windows runner最终全量 | 631 passed, 1 skipped，209.96秒 |
| Ruff、JS语法、自检 | 通过；统一版本0.2.16、SDK0.22.0 |
| 自动恢复 | 网络类别、3次/60秒双门槛、成功清连续性、独立通道、120秒冷却和单调时间均有Mock测试 |
| 客户端生命周期 | 确实创建两代Mock客户端；旧主任务收净再关闭；新代清空取消期间写回的旧证据 |
| 交易保护 | 恢复证据未齐禁止新增发送；签名期间代号改变拒发；UNKNOWN/用户停机不被重新开启；重建自身不改档位、轮次、订单 |
| 浏览器恢复展示 | 1280/390px无横向溢出，展开记录跨刷新保留；原生HTTP诊断下载4052字节，普通UTF-8 JSON可解析，含恢复记录 |
| 冻结EXE | 0.2.16、恢复策略1、执行规则2、准备检查2、SDK0.22.0及相同核心哈希 |
| 冻结HTTP与资源 | 临时空账本、观察、随机端口，API/HTML/JS/CSS与恢复策略检查通过 |
| Windows真实Edge下载 | 完成，3558字节，与预览一致，含恢复字段，页面版本正确；Windows本地文件保存另验证UTF-8 BOM CRLF |
| 恢复与退出 | 代理设置保存/重启恢复、SDK覆盖升级与混用拒绝、正常退出通过 |
| ZIP完整性 | 484个文件逐一哈希一致，无用户data/账本/凭据，无多余文件；外部checksum、manifest与构建日志一致 |
| 公开固定链接 | curl未提供GitHub认证，ZIP及checksum均HTTP200；下载哈希、0.2.16和构建提交一致 |
| 独立源码包 | 90个文件逐一哈希一致；隔离进程在无research路径或服务下校验最小核心并观察运行 |
| 订单边界 | 构建自检实盘未开启、凭据为空、真实订单0笔 |

Windows跳过的一项需相邻研究目录的真实纸上适配器，已在开发目录通过。独立副本中修复的测试改为以当前工程根目录定位，并按`telemetry-snapshot.json`核对诊断模块哈希；相邻权威模块存在时仍逐字比较，未绕过指纹检查。共享策略核心七文件未改，sourceHash仍为`444776785f9df3f8894f095ee7e4a91d3ef15c9fadbe7d28c30db13c89b97a55`。

源码通过V2/dist下全新独立克隆推送，只复制允许的源码、文档、测试和构建配置；父仓库、研究/旧实盘及用户原交易数据未提交或修改。本地发行证据在`dist/release-0.2.16/`，恢复页面证据在`output/playwright/feed-recovery-20261214/`。自有Mock服务/浏览器已关闭，临时账本已清除。

此记录与README更新是发布后的文档提交，构建标签保持指向上面的准确提交，未移动标签。源包和Windows包内文档是构建时快照，最终发行验收以本记录及Release为准。

## 更新与现场边界

退出旧程序，备份并保留原`data/`，将同名ZIP解压合并覆盖原`ArbitrageLiveV2/`的程序文件，不删除旧目录、不嵌套解压。启动确认0.2.16，默认观察。原7897等代理配置保留，不修改系统代理。恢复机制只重建公共连接；手动重连仍回观察，自动恢复保持原授权，全部交易检查恢复后才允许继续。真实数据缺口仍遵循策略包的`gapReset`。

本次未读取用户密钥、连接用户账户、下单、链上授权或赎回。用户Windows/7897代理的长期稳定性、真实账户权限、最低订单、FOK撮合/费用/回报仍需现场核验；此次旧版故障的具体根因仍未锁定。通过测试和打包不能代替真实资金验收。
