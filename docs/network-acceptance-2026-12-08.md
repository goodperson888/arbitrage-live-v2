# 0.2.1 本地代理验收

日期：2026-12-08，北京时间。只修改实盘V2宿主，策略核心七个可信文件保持原样，sourceHash仍为`444776785f9df3f8894f095ee7e4a91d3ef15c9fadbe7d28c30db13c89b97a55`。

## 软件与页面

- 页面可选HTTP(S)代理或显式直连，默认`http://127.0.0.1:7890`。概览提供直达入口，设置页同时展示本次实际连接、已保存配置、来源及重启提示。
- 测试使用表单草稿，不保存设置、不构造账户客户端，不使用任何账户凭据。固定访问三个公开HTTP接口和两个WebSocket握手，不把握手通过当成订阅、费用、余额或成交就绪。
- 保存配置后回观察，保留档位、轮次、UNKNOWN、冻结及持仓；连接变更在完整关闭并重启应用后生效。待重启期间UI和执行门控都阻止新增实盘。旧连接继续用于已有订单对账，未强行关闭发送中的请求。
- 网络偏好写本V2数据目录的版本1元数据及审计哈希，不改资金配置、策略包、系统或浏览器代理。CLI/专用环境变量的显式覆盖优先，页面说明移除覆盖后再使用保存值。
- 概览逐通道显示连接/重试状态和中文错误；初次未校时不再把默认1000ms显示为实测结果，已取得校时后过期仍按原时效保护处理。
- 测试结果、草稿、保存与生效分开显示；自动刷新不覆盖未保存的代理草稿。选择直连会禁用代理地址输入。

## 验证

完整Python回归：146 passed，其中本次新增22项；Ruff和JavaScript语法检查通过。既有11档资金/风险、partial/zero/UNKNOWN及纸上适配对照全部保留。

- 无效URL、SOCKS、嵌入账号密码、路径/查询参数、非法端口、控制字符、异常JSON类型均拒绝，错误不回显误粘贴的凭据。
- 旧账无网络配置时默认兼容；关闭SQLite后重新打开恢复保存的直连，CLI与专用环境变量优先级正确，系统代理环境不变。
- 保存不修改原实例和UNKNOWN冻结；待重启期间即使直接调用Engine.enable仍拒绝。非法保存不暂停进程，合法保存才回观察。
- 诊断任务有并发与超时上限，结果按通道保留，失败不回退到任何账户请求；直连与代理均显式传递，HTTP禁用系统代理自动读取。
- 本机真实HTTP代理夹具仅记录并拒绝三个CONNECT请求，不转发互联网；证明HTTP诊断确实使用所填本机代理。
- 本机HTTP接口覆盖CSRF、草稿测试不保存、保存持久化及不连接账户。
- Playwright使用临时账本、合成行情和DisabledTransport：草稿8899测试后保存值仍7890；保存后刷新保留8899，实盘按钮禁用且保持观察；直连禁用输入并可保存。
- 375/844/1440宽度、四页面共12项无页面横向溢出，包含横屏和减少动态效果设置。浏览器无error级控制台错误；截图保存在开发目录`output/playwright/proxy-settings-390.png`及`proxy-settings-1440.png`。
- 构建自检新增两次离线启动：第一次通过本机API保存直连并正常退出，第二次使用同一临时目录恢复直连；检查核心、页面、无凭据、无订单与正常退出。在本机源码入口已通过，Windows冻结EXE结果在发行记录单列。

未读取用户密钥、连接用户账户、发送真实订单、授权或赎回；用户机器的代理端口、节点及平台实际连通性仍需现场点击测试并观察feed。使用方法见[代理配置与排障](network-settings.md)。

## Windows发行

发行沿用仅`workflow_dispatch`的手动工作流，推送和标签不自动打包。已完成：

- 构建提交与标签`v0.2.1`：`64e601e49e7c9a8ae774dfae8285b2ed836619fc`。
- [手动构建48029364574](https://github.com/goodperson888/arbitrage-live-v2/actions/runs/48029364574)，事件`workflow_dispatch`，结果`success`；Artifact ID `16153512159`。
- Windows runner：145 passed, 1 skipped，30.71秒；Ruff通过。跳过项依赖相邻纸上项目，已在开发目录的146项测试中通过。
- Windows冻结EXE自检通过，含两次离线启动、本机HTTP保存直连、退出和重启恢复；`networkSettings=true`、`restartPersistence=true`、`gracefulExit=true`、真实订单0笔。
- [公开下载页](https://github.com/goodperson888/arbitrage-live-v2/releases/tag/v0.2.1)，发布时间2026-12-08 17:30:03北京时间。
- [Windows ZIP直链](https://github.com/goodperson888/arbitrage-live-v2/releases/download/v0.2.1/arbitrage-live-v2-0.2.1-windows-x64.zip)，23,024,193字节，manifest的463个文件全部逐一校验。
- ZIP SHA-256：`ca75c28eebefe368ab2548cea48f2ca11f598cc50d76570ebb1d015da8ad1e9d`，另附同名`.zip.sha256`文件。构建日志、Actions下载及无GitHub认证的公开下载三次哈希相同；公开ZIP与checksum均HTTP 200。

发行后的本文和下载链接作为文档提交推送；构建提交、标签与ZIP保持上述固定版本，未因文档记录再次打包。ZIP内为构建时的开发验收快照，完整发行记录见仓库中的本文。原交易数据未进入独立克隆或发布附件。
