# Windows 0.2.14发行验收

日期：2026-12-13（北京时间）。用户在执行选项开发完成后明确授权“推送并打包”。本记录描述独立仓库推送、手动Windows构建、公开发行及固定链接验证；软件行为见[执行选项验收](execution-options-2026-12-13.md)和[FOK档位与恢复审计](fok-step-recovery-audit-2026-12-13.md)。

## 交付与下载

- 独立仓库：`goodperson888/arbitrage-live-v2`，分支`codex/windows-packaging`。
- 构建提交与标签`v0.2.14`：`e5b90ea3538543621722dd50a45c6dcb0abefc20`。
- [手动构建49108761012](https://github.com/goodperson888/arbitrage-live-v2/actions/runs/49108761012)：`workflow_dispatch`，标签`v0.2.14`，结果`success`，Windows job耗时2分32秒。
- [发行页](https://github.com/goodperson888/arbitrage-live-v2/releases/tag/v0.2.14)：2026-12-13 20:25:44北京时间发布，正式版本并设为latest。
- [固定Windows下载链接](https://github.com/goodperson888/arbitrage-live-v2/releases/latest/download/arbitrage-live-v2-windows-x64.zip)。压缩包名称仍为`arbitrage-live-v2-windows-x64.zip`，内部目录仍为`ArbitrageLiveV2/`。
- [固定SHA-256下载链接](https://github.com/goodperson888/arbitrage-live-v2/releases/latest/download/arbitrage-live-v2-windows-x64.zip.sha256)。
- Windows ZIP：23,199,535字节，SHA-256为`27191f2544ab44906e7786c94e61d2cd0fe1276cf251c571eaae7b776da6e69d`。
- [独立源码包](https://github.com/goodperson888/arbitrage-live-v2/releases/download/v0.2.14/arbitrage-live-v2-source.zip)：260,799字节，75个manifest文件，SHA-256为`0e51c738891491d4078d07dabf5458c2d54322da39175c612737b299058086f7`。
- Actions artifact：`ArbitrageLiveV2-Windows-x64`，ID`16674221703`，保存30天。公开Release附件不依赖该临时保留期。

## 验证结果

| 检查 | 结果 |
| --- | --- |
| 本地开发目录 | 569 passed，15.55秒 |
| 独立发布副本 | 568 passed, 1 skipped，14.96秒 |
| Windows runner | 568 passed, 1 skipped，73.88秒 |
| Python全部目录Ruff、JavaScript语法 | 通过 |
| 构建环境 | Windows Server 2022、Python 3.12.10 x64、PyInstaller 6.22.3 |
| 冻结EXE自检 | 宿主0.2.14、执行规则v2、准备检查v2、SDK0.22.0及核心哈希一致 |
| 新配置默认 | 最低份额仅提示；额外余量关闭；重试关闭；1U含费；FOK |
| 冻结EXE实际启动 | 临时空账本、随机本机端口、离线观察、未连接账户 |
| 页面与本机HTTP | `/api/state`、首页、JS、CSS及新执行配置通过 |
| 报告导出 | HTTP附件及本地文本非空、哈希一致、UTF-8 BOM CRLF |
| Edge真实浏览器下载 | 完成，2,808字节，与预览一致、版本正确 |
| 恢复与退出 | 代理设置保存重启恢复；正常退出；SDK覆盖升级及混用拒绝通过 |
| 交易边界 | 实盘未开启、凭据为空、订单和持仓为空、真实订单0笔 |
| ZIP内容 | manifest的478个文件全部逐一校验，无用户运行数据或凭据 |
| 公开固定链接 | 无GitHub认证请求，ZIP和checksum均HTTP 200，哈希与构建产物相同 |
| 独立源码包 | 隔离进程在无research服务/路径依赖下校验最小核心，75个文件哈希一致 |

独立副本和Windows跳过的一个用例需要相邻研究目录的真实纸上适配器；开发目录中该用例已通过。共享核心七文件未改，sourceHash仍为`444776785f9df3f8894f095ee7e4a91d3ef15c9fadbe7d28c30db13c89b97a55`。

发布前更新了Windows自检脚本，使其检查执行规则v2及开启/入场分层v2。Windows工作流仍只有`workflow_dispatch`；push、PR、tag不会自动打包。发行附件由本次授权后手动上传。此次使用V2目录下新建的独立克隆，只复制源码、文档、测试和构建配置；未提交父仓库、研究项目或原交易数据。下载产物和详细校验记录保存在本地`dist/release-0.2.14/`。本文与链接更新是构建后的文档提交，发行标签仍准确指向上述构建提交。

## 升级与现场边界

先退出旧程序，备份`data/`，再解压合并覆盖原`ArbitrageLiveV2/`中的程序文件。保留原`data/`、配置和账本，启动后确认页面版本0.2.14，默认观察。包名与固定下载地址不再包含版本号。

已有配置保留原80%和本地严格最低份额校验，升级不会静默替用户改变。要尝试1U并取消额外盘口余量，须在“设置与风控”把最低份额改为“仅提示，交平台判断”、关闭额外余量，预检并保存。FOK重试默认关闭；按需显式开启后默认最多2次、间隔1秒、原机会5秒内，不延长原策略窗口。UNKNOWN及部分成交不重试。保存不会自动开启实盘。

本次只验收软件、Mock及Windows runner上的离线行为，未使用真实用户密钥、连接真实账户、下单、授权或赎回。用户Windows桌面、7897代理、真实账户权限、1U平台最低订单、实际撮合/费用/回报仍需现场核验；允许本地尝试1U不保证平台接受，构建成功不表示真实资金交易已经验收。
