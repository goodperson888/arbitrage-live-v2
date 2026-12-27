# Mac 客户版 · Apple Silicon 本地测试包

## 交付与安装

只发送 dist/mac-customer/arbitrage-live-v2-customer-macos-arm64.dmg，旁边有同名 .sha256。面向 M 系列原生 arm64，声明最低 macOS 13，已在 macOS 15.5 上做离线验证。没有 Intel 版、Apple Developer ID 或公证。通过网络传给其他 Mac 时系统可能拦截；公开商用分发前应做正式签名、公证和另一台 Mac 安装验证。不要让客户关闭系统安全保护。

1. 打开 DMG，将 Arbitrage Live V2 拖入 Applications，推出 DMG 后从「应用程序」启动。无需安装 Python、运行纸上端或连接授权服务器。
2. 启动后自动连接公共行情并校时，系统浏览器会打开本机控制台。复制设备码给管理者，通过现有「授权管理」工具签发激活码。使用同一发行方的 .strategy.enc 即可，Mac 和 Windows 共享策略文件。不同设备和系统用户分别激活。
3. 无需切换模式。校时通过后即可在同一页面连接账户。先核对未决订单、余额、策略、档位与风控，再在网页手动开启实盘。只查看行情时不必连接账户。
4. 关闭网页不会退出；点击启动窗口「打开控制台」可重新进入。关闭窗口、点「停止并退出」或按 ⌘Q 才停止服务。每次启动都需要重新确认才能自动交易。睡眠及唤醒通知会撤销自动实盘和试单授权，手动重开前仍需校时及风控通过。睡眠期间可能错过交易，不补发过期机会。
5. 退出后升级覆盖 App，使用原 macOS 用户。密钥串项目用于保护设备授权，首次运行或更换构建后可能需要允许访问。数据存于 ~/Library/Application Support/ArbitrageLiveV2Customer/ 下，按签发方区分。不要只迁移数据库、删除 device.dat 或清理登录钥匙串。授权材料损坏时保留原目录，找回原用户和原钥匙串。单实例锁作用于同一 macOS 用户；不要跨系统账户同时运行同一交易钱包。

0.3.3 起，新账本默认按可用资金自动分档，可能使用全部可用资金，账户余额或授权增加时风险额度也可能增加。只想使用部分资金或固定日亏时，选「自定义硬限额」。升级不会改变已有方案。切换时请先暂停、等订单与持仓结清，在「设置与风控 → 资金与风控」选择方案，点「预检当前草稿」，确认后保存。首页显示从当前档开始能覆盖到哪档，以及下一受限档的资金缺口。

0.3.1 起，打开「设置与风控 → 网络与流量」。首次安装默认跟随系统；从旧版升级时若之前保存了直连或手动代理，需主动改为「跟随系统」再保存。若上一版五项检测未开始即出现 FileNotFoundError，请退出后覆盖安装新版，在「网络与流量」中测试连接，无需重置钥匙串或授权。

## 管理者本机打包

双击根目录「打包Mac客户版.command」，成功后 Finder 定位到 DMG。输出名称固定，重新构建会替换上次成功的同名产物。脚本本地执行，不推送、不上传，不需要 GitHub Actions。日志保存在 output/mac-build.*。终端使用 ./打包Mac客户版.command --no-open 可跳过 Finder。

打包机要求：Apple Silicon、Xcode Command Line Tools、项目 .venv 内原生 arm64 Python 3.12，安装 requirements-live.lock、requirements-build.lock；仅需 ~/.arbitrage-v2-issuer/customer-public.json 两把公钥，避免重新初始化发行身份。编译阶段核对 core-snapshot.json、编译原生扩展并冻结运行时。打包阶段检查本地签名、清单、SDK、策略指纹、HTTP 与 WebSocket TLS 上下文和信任根，使用临时设备在离线模式读取网页和 /api/state，检查退出与端口释放，再只读挂载镜像重复自检。不会在交付包内放入管理工具、客户账本和签发文件。

开发回归：.venv/bin/python -IB -m pytest -q tests/test_mac_customer.py tests/test_customer_license.py tests/test_sdk_compat.py tests/test_windows_package.py 。Mac 专项使用临时钥匙串，不操作客户账户。实际合盖唤醒、跨机器首次安装、生产签名升级和真实资金撮合需另行验收。
