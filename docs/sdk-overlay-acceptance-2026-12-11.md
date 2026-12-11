# 0.2.10 SDK覆盖升级与版本检测

日期：2026-12-11（北京时间）。只修改V2程序，使用临时目录、模拟元数据和离线自检；未连接用户账户或发送订单。

## 问题与修正

0.2.8起依赖从SDK0.21.0升级到0.22.0。直接覆盖旧目录会保留旧的`polymarket_client-0.21.0.dist-info`；新包本身包含0.22.0。Python版本发现顺序依赖目录和解析器，先发现旧版描述文件时，原来的`metadata.version`检查会误报“不含实盘依赖”。本轮通过强制旧版优先的离线测试重现这一失败；用户机器的具体安装目录尚未读取，不把这一复现当作已确认其现场根因。

Windows冻结程序现在先验证本版本manifest、exe、SDK源码文件和对应0.22.0描述文件的SHA256，再为本进程的具名SDK元数据查询选择本包描述文件。模块加载器和SDK交易代码不变。残留旧版描述文件不删除、不执行；其它包的元数据查询不受影响。真正混用exe/SDK、缺失文件或不一致的版本清单仍拒绝。源码模式仍要求实际启动环境安装锁定的SDK，不接受旧版或假装已安装。

认证入口和真实通道共用检测，检测失败发生在账户认证/签名/请求之前。错误明确区分未安装、实际版本不符与程序文件不一致；脱敏报告新增`sdk`字段，包含需要/实际版本、校验来源及被忽略的旧描述版本，不含环境变量、路径、凭据或账户。

## 离线验证

- 335项开发机Python测试通过；覆盖旧描述优先、其它依赖查询、旧描述文件保留、SDK源码/exe损坏、描述文件缺失或包名错误、旧manifest、错误runtime位置及源码环境旧版/未安装。Ruff通过。
- 离线自检版本0.2.10，SDK0.22.0，SDK元数据策略版本1；共享核心哈希保持`444776785f9df3f8894f095ee7e4a91d3ef15c9fadbe7d28c30db13c89b97a55`。
- SDK失败自检返回ASCII JSON错误码及中文原因，避免Windows控制台代码页影响机器判断；仍以非零退出。Windows构建先写文件清单再运行冻结exe自检，并新增真实冻结程序的覆盖验收：放入模拟0.21.0描述文件后仍应选择已核验0.22.0；修改SDK文件后必须明确拒绝。测试后恢复构建暂存文件，旧描述不进入发行包。

若用户安装目录真的缺失或混用文件，应退出旧进程，将完整包解压到新目录并复制原`data`目录后启动。无需重建实例、清空账本或修改钱包信息。账户配对及真实资金验收边界沿用[0.2.8记录](readiness-acceptance-2026-12-11.md)。

## Windows成品与发行证据

- 仅手动触发的[Windows运行48757576862](https://github.com/goodperson888/arbitrage-live-v2/actions/runs/48757576862)成功，构建提交为`cfd12ccf318675213cdb1c4262bf95d4185d2712`。Windows测试334项通过、1项跳过；跳过的是需要完整纸上仓库81个定义的对照，该项已在开发机335项全测中通过。Windows Ruff通过。
- 真实冻结EXE通过自检、本机HTTP、代理保存/重启恢复、观察模式、干净退出、诊断附件及UTF-8 BOM/CRLF本机报告；Edge实际下载1851字节，与预览一致。成品清单确认`sdkOverlayUpgrade=true`、`sdkMixedFilesRejected=true`、`sdkMetadataPolicyVersion=1`、`realOrders=0`。
- Windows ZIP为23,136,034字节，473个清单文件逐个SHA256核对通过，仅固定`ArbitrageLiveV2/`根目录。包含0.22.0描述文件，不包含模拟0.21.0描述、用户data、SQLite账本或凭据。SHA256：`0f114166526018c5cca1fb0eb356e712ab82bcde05fe9b0dd362c59b96ac54ec`。
- 独立源码包65个清单文件哈希通过，隔离加载共用核心通过；215,632字节，SHA256：`7ae5b3cd2ae185f9ec063bdd3b17adab5be9d8c04764a8e088a19af373a0139a`。上述构建未读取用户密钥、连接用户账户或发送订单。
- 北京时间2026-12-11 17:54发布[v0.2.10](https://github.com/goodperson888/arbitrage-live-v2/releases/tag/v0.2.10)，标签指向上述成功构建提交。latest已指向本版；匿名通过[固定Windows链接](https://github.com/goodperson888/arbitrage-live-v2/releases/latest/download/arbitrage-live-v2-windows-x64.zip)和同名SHA256链接重新完整下载，大小、整包哈希、manifest版本及提交均与已验证产物一致。
