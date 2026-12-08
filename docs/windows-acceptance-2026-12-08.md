# Windows 0.2.0 发行验收记录

日期：2026-12-08（北京时间）。用户在11档软件验收后明确授权“推送并打包”。本记录描述其后的独立仓库推送、手动Windows构建及公开下载验证；软件行为详见[11档资金与风控验收](capital-risk-acceptance-2026-12-08.md)。

## 交付版本

- 独立仓库：`goodperson888/arbitrage-live-v2`；默认分支：`codex/windows-packaging`。
- 构建提交与发行标签`v0.2.0`：`9e8c6f533ca90975e266c2400d2df1c71de4a11b`。
- [手动构建运行48020171999](https://github.com/goodperson888/arbitrage-live-v2/actions/runs/48020171999)：事件`workflow_dispatch`，结果`success`。
- 环境：Windows Server 2022、Python 3.12.10 x64、PyInstaller 6.22.3；固定SDK为`polymarket-client==0.21.0`。
- Artifact：`ArbitrageLiveV2-Windows-x64`，ID`16148827965`，保存30天。
- [公开发行页](https://github.com/goodperson888/arbitrage-live-v2/releases/tag/v0.2.0)，发布时间2026-12-08 16:35:32北京时间。
- [Windows ZIP直链](https://github.com/goodperson888/arbitrage-live-v2/releases/download/v0.2.0/arbitrage-live-v2-0.2.0-windows-x64.zip)：`arbitrage-live-v2-0.2.0-windows-x64.zip`，23,003,286字节。
- [SHA-256文件](https://github.com/goodperson888/arbitrage-live-v2/releases/download/v0.2.0/arbitrage-live-v2-0.2.0-windows-x64.zip.sha256)。ZIP的SHA-256：`73064babb261facddaa3f86ad8e55cc843b54bc67637deaca9035c7dc05dd41a`。
- 共享核心`inventory / API 1 / 1.0.0`，sourceHash仍为`444776785f9df3f8894f095ee7e4a91d3ef15c9fadbe7d28c30db13c89b97a55`，七个可信文件逐字节核对未修改。

## 验证结果

| 检查 | 结果 |
| --- | --- |
| 开发目录完整回归 | 124 passed，包含648组纸上适配器场景 |
| 独立源码副本 | 123 passed, 1 skipped，4.90秒 |
| Windows runner回归 | 123 passed, 1 skipped，27.93秒 |
| Ruff、JavaScript语法检查 | 通过 |
| 冻结EXE自检 | 版本0.2.0、共享核心、SDK及依赖可用 |
| 冻结EXE实际启动 | 临时空数据目录、随机本机端口、离线观察 |
| 本机HTTP与页面 | `/api/state`、首页、JavaScript、CSS全部通过 |
| 账户、订单与持仓 | 无凭据、实盘未开启、订单与持仓为空、真实订单0笔 |
| 正常退出 | `CTRL_BREAK_EVENT`后退出码0 |
| Actions下载复核 | ZIP SHA-256与构建日志一致；manifest的460个文件全部哈希一致 |
| 内容边界 | 含EXE、三个启动入口和11档验收文档；无运行账本、用户凭据或开发缓存 |
| 公开下载复核 | 无GitHub认证的HTTP请求下载ZIP与checksum，均HTTP 200，ZIP哈希再次相同 |
| 独立源码归档 | 最小核心在隔离进程中校验成功，40个文件manifest一致 |

独立副本与Windows跳过的一个用例需要相邻研究目录的真实纸上适配器，其余测试全部运行。该项在开发目录的124项完整测试中通过。构建没有依赖纸上服务。

此次发布使用独立临时克隆，只复制V2源码、文档、测试和构建配置；未提交父仓库、研究项目或原交易数据。下载产物也保存在本地V2的`dist/`下。本文及后续发行链接文档作为构建后的文档提交推送；发行标签与ZIP仍准确指向上列构建提交，无需因文档记录再次构建。

## 使用与边界

完整解压后运行`Start-Observe.cmd`，无需安装Python。默认代理`http://127.0.0.1:7890`可配置；端口冲突自动选可用端口。测试升级先退出旧版、备份旧数据，并使用独立测试目录。

流水线仍只有`workflow_dispatch`：push、PR、tag不会自动打包，工作流不自动创建Release。本次由用户授权后手动触发构建，再上传公开发行附件。

仅验证软件和Windows runner上的离线行为，未连接真实账户、未读用户密钥、未发送真实订单、未做授权或赎回。用户Windows桌面环境、代理、真实账户权限、市场最低订单、实际撮合与费用、partial/UNKNOWN对账和赎回仍需现场验收。构建通过不等于已验收真实资金交易。
