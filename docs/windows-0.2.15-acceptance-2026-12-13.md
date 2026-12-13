# Windows 0.2.15发行验收

2026-12-13（北京时间）。用户明确授权“推送并打包”，并在构建前提供余额核对事件刷屏的截图。本次同时交付[入场条件解释](entry-status-acceptance-2026-12-13.md)和[停机审计可见性](live-stop-audit-2026-12-13.md)。记录/展示完善不代表已查明用户旧版此次停机的根因，也未取消原有安全停止。

## 发布结果

- 独立仓库`goodperson888/arbitrage-live-v2`，分支`codex/windows-packaging`。
- 构建提交与标签`v0.2.15`：`1721cac8da670a2da40d47f33d2cf4a14ba286c6`。
- [手动构建49120602177](https://github.com/goodperson888/arbitrage-live-v2/actions/runs/49120602177)，`workflow_dispatch`，标签v0.2.15、head SHA一致，Windows job成功，耗时2分51秒。
- [正式发行v0.2.15](https://github.com/goodperson888/arbitrage-live-v2/releases/tag/v0.2.15)，2026-12-13 22:27:45北京时间发布，设为latest，Windows/源码及各自校验文件共4个附件齐全。
- [固定Windows下载](https://github.com/goodperson888/arbitrage-live-v2/releases/latest/download/arbitrage-live-v2-windows-x64.zip)及[固定SHA-256](https://github.com/goodperson888/arbitrage-live-v2/releases/latest/download/arbitrage-live-v2-windows-x64.zip.sha256)。包名`arbitrage-live-v2-windows-x64.zip`和内部`ArbitrageLiveV2/`保持不变。
- Windows ZIP：23,221,765字节，manifest共481个文件，SHA-256 `b26b04818444b041f9c0d97bc56274453a2322fb7ca3d2113686580bbff831b4`。
- [独立源码包](https://github.com/goodperson888/arbitrage-live-v2/releases/download/v0.2.15/arbitrage-live-v2-source.zip)：278,010字节，80个manifest文件，SHA-256 `50f0d9ac2f1d572c0a56bc13e92c41ceed6ebdaf89ab2ea9ac1babc0c5805cdf`。
- Actions artifact `ArbitrageLiveV2-Windows-x64`，ID16679280588，保留30天；正式Release不依赖临时artifact保留期。

## 验证

| 检查 | 结果 |
| --- | --- |
| 本地开发全回归 | 604 passed，16.79秒 |
| 独立发布副本 | 603 passed, 1 skipped，15.86秒 |
| Windows runner | 603 passed, 1 skipped，90.12秒 |
| Ruff、JS语法、自检 | 通过 |
| 只读入场解释 | 全12模式、共享数值、首次探测/EMA锁定/窗口、实际方向、过期与异常降级；不调用probe/decide或签名/POST |
| 停机证据 | 暂停、Mock超时、时间重新锚定、重启；600条余额核对之后仍可查停机；旧证据不足显示未知 |
| 审计API | 默认重要事件先过滤再限量、beforeSeq向前分页；原afterSeq接口、旧审计链及全部记录保留 |
| 报告隐私 | 固定白名单停机代码/说明/时间；恶意原始错误与账户、订单身份不导出 |
| 本机浏览器 | 1280/390px无横向溢出；重要/全部切换正常；公开诊断3605字节、含停机原因；Mock POST=0 |
| 冻结EXE | 宿主0.2.15、入场解释1、停机证据1、执行规则2、准备检查2、SDK0.22.0及相同核心哈希 |
| 冻结HTTP与资源 | 临时空账本、离线观察、随机端口，API/HTML/JS/CSS通过；新两项状态版本均检查 |
| Windows真实Edge下载 | 完成，3205字节，与预览一致、UTF-8 BOM CRLF、版本正确 |
| 恢复与退出 | 代理设置保存/重启恢复、SDK覆盖升级与混用拒绝、正常退出均通过 |
| 订单边界 | 实盘未开启、凭据为空、真实订单0笔 |
| ZIP完整性 | 481个文件逐一哈希一致，无用户data/凭据，无多余文件；外部checksum、manifest与构建日志一致 |
| 公开固定链接 | curl未提供GitHub认证，ZIP及checksum均HTTP200；下载哈希、0.2.15及构建提交一致 |
| 独立源码包 | 80个文件逐一哈希一致；隔离进程在无research路径或服务下校验最小核心 |

Windows及独立副本跳过的一项需相邻研究目录的真实纸上适配器，已在开发目录通过。共享核心七文件未改，sourceHash仍为`444776785f9df3f8894f095ee7e4a91d3ef15c9fadbe7d28c30db13c89b97a55`。工作流仍仅`workflow_dispatch`，push/tag不会自动打包。源码通过V2/dist下全新独立克隆推送，只复制允许的源码、文档、测试和构建配置；父仓库、研究/旧实盘及用户原交易数据未提交或修改。

此文与README更新是发布后的文档提交，构建标签保持指向上面的准确提交，未移动标签。源包和Windows包内文档是构建时快照，最终发行验收以本记录及Release为准。本地证据保存在`dist/release-0.2.15/`，截图在`output/playwright/live-control-20261213/`；自有Mock服务/浏览器已关闭，临时账本已清除。

## 更新与现场边界

退出旧程序，备份并保留原`data/`，解压合并覆盖原`ArbitrageLiveV2/`的程序文件，启动确认页面0.2.15，默认观察。在“运行概览”查看独立停机说明，在“审计事件 → 重要事件”查看并向前加载旧记录；再次生成诊断会包含白名单`liveControl`。保留真实未决/持仓、轮次、档位与原配置，恢复观察不表示旧订单可忽略。

本次未读取用户密钥、连接用户账户、下单、链上授权或赎回。用户Windows/7897代理、真实账户权限、平台最低订单、实际FOK撮合/费用/回报仍需现场核验；此次旧版自动停机的具体根因仍需其账本审计证据。通过测试和打包不能代替真实资金验收。
