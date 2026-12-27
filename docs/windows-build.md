# Windows 手动打包

仓库使用 GitHub Actions 的 **Build Windows (manual)** 流水线，只接受 `workflow_dispatch` 手动触发。推送代码、推送标签和提交 PR 均不会自动打包，也不会自动创建 Release。工作流文件必须先存在于仓库默认分支，Actions 页面才会显示手动入口。

0.3.3 起，edition 默认 customer，需要 customer_public。开发版选择 internal，只提交一次性收件证书 internal_cert（X.509 DER 的 Base64）。两类输入互斥。工作流对开发版执行原脚本的无参数构建、冻结自检和 SHA-256 校验；仅上传 CMS 加密文件与校验值，保留 3 天。开发版无客户激活要求，不在公开 Release 分发。解封后保持原 ZIP 名称和 ArbitrageLiveV2 目录。先关掉旧进程并备份 data/v2，完整覆盖程序，保留原数据。新安装默认自动分档，原用户升级保留已保存的限额。

管理者本地示例（在临时私有目录执行，勿提交收件私钥，勿使用钱包或签发密钥）：

```sh
umask 077
openssl req -x509 -newkey rsa:3072 -nodes -days 2 -subj /CN=Internal-Delivery -keyout recipient.key -outform DER -out recipient.der
openssl base64 -A -in recipient.der -out public.b64
gh workflow run build-windows.yml -R goodperson888/arbitrage-live-v2 -f edition=internal -F internal_cert=@public.b64
# 构建成功后用 gh run download 下载对应的 Internal 产物，在产物目录解封并与工作流记录的摘要比对：
openssl cms -decrypt -binary -inform DER -in arbitrage-live-v2-windows-x64.zip.p7m -inkey recipient.key -out arbitrage-live-v2-windows-x64.zip
shasum -a 256 -c arbitrage-live-v2-windows-x64.zip.sha256
```

2026-12-15 已发布 [v0.2.25](https://github.com/goodperson888/arbitrage-live-v2/releases/tag/v0.2.25)。[手动构建 49560859169](https://github.com/goodperson888/arbitrage-live-v2/actions/runs/49560859169) 使用提交 `37d3e59ce892df7b0bff43081e040a29548ff115`。新增[账户核对自动重连和分步排查](history.md)。本地测试 829 项通过，Windows 828 项通过、1 项跳过（独立仓库不包含纸上适配器）。EXE 离线自检、覆盖升级、配置恢复与退出通过。Edge 诊断下载 4,347 字节，与预览一致。未发送真实订单。

Windows 包共 23,400,846 字节，SHA-256 为 `a7cd4e02289124116bf1c9b45bc2936ad6e121e049422a806689821bab515131`。构建清单中 492 个文件逐一核验通过，GitHub Release 四个附件的 SHA-256 和大小均与本地产物匹配。固定下载链接返回 HTTP 200，校验文件及 ZIP 开头与原包一致，本机完整回下载超时。

2026-12-15 已发布 [v0.2.24](https://github.com/goodperson888/arbitrage-live-v2/releases/tag/v0.2.24)。[手动构建 49515295159](https://github.com/goodperson888/arbitrage-live-v2/actions/runs/49515295159) 使用提交 `e1767247733aefca8ef4d9568ca04280e231a3d2`。Windows 测试 815 项通过、1 项跳过。新增[实盘方向受阻排查和每小时统计](history.md)。EXE 离线自检、覆盖升级、配置恢复与退出通过。Edge 诊断下载 3,971 字节，与预览一致。未发送真实订单。

Windows 包共 23,389,779 字节，SHA-256 为 `7ab97c4101264816a6adc2e252fee8b2311cf4674722e09654ae14194f88a0bc`。清单内 492 个文件已逐一校验。从 GitHub Release 重新下载的 Windows 包和手动构建产物校验值一致。

2026-12-15 已发布 [v0.2.23](https://github.com/goodperson888/arbitrage-live-v2/releases/tag/v0.2.23)。[手动构建 49504529795](https://github.com/goodperson888/arbitrage-live-v2/actions/runs/49504529795) 使用提交 `cb904753235e9a8555f201607f1d20d7c82931e4`。Windows 799 项通过、1 项跳过。新增[按北京时间排查与导出](history.md)。包内历史页面脚本、主脚本、样式和 HTML 与提交内容逐字节一致。EXE 启动、覆盖升级、离线退出、Edge 诊断下载通过，未发送真实订单。

Windows 包共 23,371,200 字节，SHA-256 为 `82a095aff0503a7fef98d838b0cc9fa84a0da9b59ef641d65c52517b8a3055f6`。包内 492 个文件已按清单核验。GitHub 发布页四个附件的 SHA-256 与本地构建产物一致。

2026-12-14 已发布 [v0.2.22](https://github.com/goodperson888/arbitrage-live-v2/releases/tag/v0.2.22)。[手动构建 49315827419](https://github.com/goodperson888/arbitrage-live-v2/actions/runs/49315827419) 使用提交 `055fcefc05a108e7475632bdeff596986ec1e64c`。本地 789 项通过，Windows 788 项通过、1 项跳过。校时恢复测试覆盖小幅调整、重大跳变、重复采样、未决订单、手动暂停、风控和过期机会。未连接真实账户，未发真实订单。

Edge 诊断下载 3,971 字节，与页面预览一致。固定链接返回的文件头和大小匹配，完整下载在本机超时。通过 GitHub 发布接口取回四个附件并核验清单和校验值。Windows 包共 23,352,847 字节，SHA-256 为 `b34b855df04acb22e35b53be05a82633669c590bd3587a5eb0f8ec821d40253e`。

2026-12-14 已发布 [v0.2.21](https://github.com/goodperson888/arbitrage-live-v2/releases/tag/v0.2.21)。[手动构建 49268811860](https://github.com/goodperson888/arbitrage-live-v2/actions/runs/49268811860) 使用提交 `19db79d8d476d94a62abf54336c1557a1fe3ff7e`。本地 770 项通过，Windows 769 项通过、1 项跳过。已用模拟行情复现两侧推送落后快照 10.826 秒和 10.974 秒的场景。新版本在两种情况下都采纳了较新的完整快照。未连接真实账户，未发真实订单。

盘口与公共恢复策略版本均为 2。Edge 诊断下载 3,922 字节，与页面预览一致。已从固定下载地址匿名取回四个附件并核验文件清单及校验值。Windows 包共 23,345,414 字节，SHA-256 为 `8bc5d59ed62720572f3e2f20a73a51d0266048d032a2619ccf685cff082ad083`。

2026-12-14 已发布 [v0.2.20](https://github.com/goodperson888/arbitrage-live-v2/releases/tag/v0.2.20)。[手动构建 49258083407](https://github.com/goodperson888/arbitrage-live-v2/actions/runs/49258083407) 使用提交 `a73bac7034f032b2864b8f5860167c4d68e83c1f`。本地 752 项通过，Windows 751 项通过、1 项跳过。EXE 账户恢复策略版本 2、Edge 下载与覆盖升级自检通过。公开固定链接已重新下载并逐文件核验，Windows 包共 23,338,370 字节，SHA-256 为 `195e115ba9dd75609dd97c95d3425fdc3275e7e3b82be4a1c3628ad0f493d615`。

新版修复两种存款钱包的订单 signer 与登录账户不同导致的误判。使用 SDK 0.22.0 生成模拟订单字段，覆盖旧账本、原账户只读恢复、复核、错账户拒绝、持仓及外部挂单。账户指纹格式仍为版本 1。未使用真实账户或发送订单。升级后保留 data，在观察模式下用原登录账户和原交易钱包选择“仅恢复已有API”。请先核实平台无本单成交和扣款，再复核历史金额拒单。

2026-12-14此前正式版 **v0.2.19** 已手动构建并发布，修复有未结交易时恢复原账户的死结，新增逐单核对结果与严格的历史金额拒单人工复核。Windows全量734项通过、1项跳过，EXE自检与实际Edge诊断下载通过；包名及固定下载入口保持不变。见[本次发行验收与校验值](windows-0.2.19-acceptance-2026-12-14.md)。

2026-12-14此前正式版 **v0.2.18** 已手动构建并发布，包含本金固定与手续费另计、入场审计改进。Windows全量709项通过、1项跳过，EXE自检与实际Edge诊断下载通过，固定ZIP及公开latest下载已核对。见[本次发行验收与校验值](windows-0.2.18-acceptance-2026-12-14.md)。

2026-12-07 已完成首次 Windows 发行验收，构建版本、运行编号与校验值见 [Windows 发行验收记录](windows-acceptance-2026-12-07.md)。

2026-12-08 已发布包含11档资金风控适配的 **v0.2.0**，见[新版发行验收记录](windows-acceptance-2026-12-08.md)及[公开下载页](https://github.com/goodperson888/arbitrage-live-v2/releases/tag/v0.2.0)。公开Release附件可在其他电脑直接下载，无需从Actions取得产物。

同日已发布 **v0.2.1**，新增页面本地代理设置与公开连接诊断，Windows EXE保存、退出与重启恢复验收通过。见[0.2.1下载页](https://github.com/goodperson888/arbitrage-live-v2/releases/tag/v0.2.1)及[对应验收记录](network-acceptance-2026-12-08.md)。

此前正式版 **v0.2.2** 已发布，增加校时证据与脱敏诊断下载，固定ZIP名称及latest链接；见[本次发行验收](clock-release-acceptance-2026-12-08.md)。

此前正式版 **v0.2.3** 已发布，增加静止盘口完整快照核验，保留原2秒保护、固定包名与下载入口。见[对应发行验收](book-release-acceptance-2026-12-08.md)。

此前正式版 **v0.2.4** 已发布，修复诊断下载，新增原生HTTP附件、非零字节检查和可复制文本备用入口，细分盘口版本提示。Windows构建新增真实Edge下载验收，实际文件非空且内容与页面预览一致；详情与校验值见[下载修复验收](diagnostic-download-acceptance-2026-12-08.md)。

此前正式版 **v0.2.5** 已发布，修正校时偏差计算，并增加直接保存本机文本报告及记事本打开入口。固定压缩包名称和下载入口保留，构建与发行结果见[本次验收](clock-offset-local-report-acceptance-2026-12-08.md)。

2026-12-09当前正式版 **v0.2.6** 已发布，增加应用内部自动时间补偿，正常无需反复手动同步Windows；保留500ms补偿后误差、盘口新鲜度和交易门控。Windows EXE自检与Edge实际诊断下载通过，固定ZIP及匿名latest下载已核对。见[本次验收与校验值](automatic-clock-acceptance-2026-12-09.md)。

## 在 GitHub 手动构建客户版（0.3.0 起）

1. 打开仓库的 **Actions**，选择 **Build Windows (manual)**。
2. 点击 **Run workflow**，选择需要构建的分支，在 customer_public 仅粘贴管理员复制的 AV2Public1 构建公钥 JSON，禁止填写任何私钥。再点击绿色 **Run workflow**。
3. 等待该次运行成功。流水线会安装锁定依赖、运行离线测试和 Ruff，再构建 Windows x64 应用，并对生成的 EXE 做离线自检。
4. 在该次运行页面底部 **Artifacts** 下载 **ArbitrageLiveV2-Customer-Windows-x64**。产物保存30天，过期后可再次手动构建。

Actions 下载文件是外层归档，解压后得到：

- `arbitrage-live-v2-customer-windows-x64.zip`：Windows 应用发行包。
- `arbitrage-live-v2-customer-windows-x64.zip.sha256`：发行包 SHA-256。

在 PowerShell 中可核对发行包：

```powershell
Get-FileHash .\arbitrage-live-v2-customer-windows-x64.zip -Algorithm SHA256
Get-Content .\arbitrage-live-v2-customer-windows-x64.zip.sha256
```

## 在 Windows 运行

将发行包再次完整解压到自己的可写目录，运行 **Start-Observe.cmd**。无需预装 Python。保留 EXE 周围的完整目录结构；页面、SDK依赖和策略核心都随包提供。

`Start-Offline.cmd`完全离线观察。`Start-Live.cmd`开放本地实盘申请入口，但仍以观察启动，必须在页面明确确认并通过风控后才允许下单。直接运行EXE同样默认离线观察。

观察入口连接公共行情，新安装默认跟随系统静态代理，保留已有手动设置；可按启动说明通过 `--proxy` 更换，或用 `--no-proxy` 直连。浏览器地址以控制台打印的本机地址为准。端口占用时会自动选择空闲端口。

关闭时在该应用控制台按 **Ctrl+C**，等待退出。运行数据保存在所选 V2 数据目录；请继续使用独立目录。凭据在本地页面填写，当前进程中保存，重启后需重新填写。


客户包使用独立的 %LOCALAPPDATA%\ArbitrageLiveV2Customer 目录。详见[设备授权与升级](customer-edition.md)。

## 历史内部包与覆盖升级（不用于客户分发）

- Windows包名固定为 `arbitrage-live-v2-windows-x64.zip`，内部目录固定为 `ArbitrageLiveV2/`。源码包固定为 `arbitrage-live-v2-source.zip`。
- [最新版Windows包（固定下载链接）](https://github.com/goodperson888/arbitrage-live-v2/releases/latest/download/arbitrage-live-v2-windows-x64.zip)。每次正式发布会更新这个入口；旧版本仍保留各自的Release标签、manifest版本与校验值。
- [最新版SHA-256（固定链接）](https://github.com/goodperson888/arbitrage-live-v2/releases/latest/download/arbitrage-live-v2-windows-x64.zip.sha256)。升级前重新下载校验文件，旧版校验值不适用于新版。

覆盖步骤：先关闭V2控制台并等待退出，备份原应用目录中的 `data/`，把ZIP内的 `ArbitrageLiveV2` **合并覆盖到原来的同名目录**。不要先删除原目录，也不要解压成嵌套的 `ArbitrageLiveV2/ArbitrageLiveV2`。包里不含 `data/`，启动器继续使用自身目录下的 `data/v2`，已保存代理、配置、实例、档位与账本保留。使用自定义 `--data-dir` 时继续使用原路径。旧包的外层文件名曾带版本号，第一次迁移只需认准实际应用目录。

启动后仍为观察模式，密钥仅在当前进程内保存，重启后按需重新填写；覆盖升级不表示保留当前进程凭据或自动开启实盘。若误解压到新目录，请先关闭新进程并回到原数据目录启动，不要同时打开两份应用操作同一账户。

## 构建边界

流水线使用 Windows Server 2022、Python 3.12 x64 和 PyInstaller，打包源码目录中的最小共享策略核心快照。GitHub 构建不依赖纸上服务，也不需要交易账户 Secret、私钥或 API 凭据。

构建与自检不连接真实账户、不发送订单。打包成功只代表 Windows 发行包通过软件检查；真实账户联通、费用账单和撮合仍需另行验收。应用默认观察模式，实盘入口仍受进程配置、页面明确确认与风控检查约束。

## 本地 Windows 手动构建内部版（不公开上传）

在仓库根目录安装 Python 3.12 x64 后执行：

```powershell
py -3.12 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements-live.lock -r requirements-build.lock
.\.venv\Scripts\python.exe -m pip install --no-deps -e .
.\.venv\Scripts\python.exe -m pytest -q
.\.venv\Scripts\python.exe -m ruff check --config pyproject.toml src tests scripts launch.py
.\.venv\Scripts\python.exe scripts/build_windows.py
```

输出同样位于 `dist/`。Windows 可执行文件需要在 Windows 构建；macOS 开发机上的源码归档不等同于 Windows EXE。
