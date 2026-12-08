# 0.2.3 静止盘口核验验收

日期：2026-12-08，北京时间。只修改实盘V2。共用核心七文件保持原样，sourceHash仍为 `444776785f9df3f8894f095ee7e4a91d3ef15c9fadbe7d28c30db13c89b97a55`。固定SDK仍为polymarket-client 0.21.0，订单签名、费用及策略语义没有调整。

## 交付内容

实现独立book_freshness模块、官方完整快照后台核验、原始与有效证据双时间、白名单脱敏诊断和中文页面。没有提高2秒门槛，也不把心跳或本地now用作平台报价时间。具体来源断言、HTTP Date秒精度和缓存边界见[盘口核验规则](book-freshness.md)。

## 开发离线与本机验收

- 194项Python回归通过，含新增35项；Ruff、JS语法、离线自检通过。
- 新增测试覆盖静止5秒盘口完整核验后通过原共用probe/decide、fixed/martin11各产生一次Mock意图、证据原时间保留与2秒过期、签名等待期间过期则零发送、精度取整边界、错误市场/token、结构/hash/版本、缓存/Age、Date、慢请求/墙钟跳变/未校时、深度及订单元数据绑定、失败不延长证据、BUY/PONG不刷新卖盘、tick使证据失效。
- HTTP等待期间WebSocket仍接收；停机/换市场/新SELL（含同毫秒）/tick更新均拒绝迟到响应。订阅退出取消并等待后台任务，清除盘口及旧证据。
- Playwright使用临时Store、合成行情、DisabledTransport，375/844/1440宽度均无横向溢出。静止5秒且刚核验、核验证据过期、Date不符失败三种页面状态均实际显示；过期状态出现在发送门控。
- 实际点击诊断按钮下载JSON，验证0.2.3、政策版本1、原/有效时间及RTT、白名单字段、liveEnabled=false。页面截图在开发目录output/playwright/book-{verified,expired,failed}-375.png，不包含原账户数据。

本机HTTP测试及浏览器均只使用临时数据，不启动外部行情、不创建账户客户端、不读密钥、不发订单、授权或赎回。独立发布副本193项通过、1项跳过（需要相邻纸上适配器的对照项已在开发目录通过），Ruff、JS语法、离线自检通过。浏览器无error级错误，临时浏览器和HTTP服务已关闭。Windows构建结果在正式构建成功后补录，不能把开发测试视作现场交易验收。

## 仍需现场验证

需用户用新版观察模式确认其网络节点能持续获取符合缓存/Date/RTT要求的完整快照。平台内部数据滞后、用户代理响应、真实账户余额授权、真实费用/签名/partial/UNKNOWN及撮合均未用真实资金验收；快照核验不是流动性或成交保证。失败时保留保护、下载脱敏诊断文件，不能放宽时间阈值强行开单。

## Windows发行验收

- 构建提交与标签v0.2.3：`3456c45d41a4d69d24dc034ae48c71b087f4fe56`。
- [手动Actions运行48050978584](https://github.com/goodperson888/arbitrage-live-v2/actions/runs/48050978584)：workflow_dispatch、success；Artifact ID `16161239936`。
- Windows：193 passed、1 skipped，24.85秒；Ruff通过。EXE两次离线启动/退出、页面、本机HTTP、代理保存/重启、诊断导出与政策版本1核验通过，realOrders=0。
- Windows ZIP：23,052,696字节，manifest的466个文件逐一SHA-256通过，commit、版本、核心哈希与核验证据政策均匹配。
- Windows SHA-256：`7715426ac10fe003142ca65b29db4d299a676f78782a1fb8f12c22a4b4a7e55d`。
- 源码ZIP：156,742字节，50个manifest文件全部验证；SHA-256为`3b0d198ec2225f8650a9b62f0806e2a714c880875bfb472e73162535ce1cdfac`。独立源码在无research路径、禁用site-packages的进程中载入共用核心及盘口证据模块成功。额外手工隔离检查曾因macOS的/tmp与/private/tmp路径别名断言失败，规范化路径后通过，未改动产物。
- [v0.2.3正式发行](https://github.com/goodperson888/arbitrage-live-v2/releases/tag/v0.2.3)，北京时间2026-12-08 19:37:11发布。
- 固定latest ZIP及checksum在无GitHub认证的HTTP请求中均返回200，重定向经过v0.2.3；下载后的23,052,696字节文件哈希与Actions及Release校验附件一致。
- 包名及内部ArbitrageLiveV2目录保持不变，包内不包含data/logs/.env。原配置及账本未迁移或改写；只对临时数据做覆盖/恢复回归。

本节及仓库导航说明在发布后补充为单独文档提交；发行附件保持原构建的验收快照，未改标签或重打包。
