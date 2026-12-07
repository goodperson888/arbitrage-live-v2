# Arbitrage Live V2

独立的 BTC 五分钟策略执行宿主。导入纸上端导出的一个 `.strategy.json`，直接调用共用 `portable_strategy.probe/decide/FeatureState`，默认观察，明确开启后才允许真实订单。不会启动纸上服务，也不会读取纸上账户、历史收益、持仓、订单或旧版凭据。

Windows免安装包通过仓库 **Actions → Build Windows (manual) → Run workflow** 手动生成，下载产物后完整解压并运行`Start-Observe.cmd`。无需安装Python。推送、PR或标签不会自动打包。具体步骤见[Windows手动打包](docs/windows-build.md)。

## 本地启动

需要 Python 3.11+。macOS 上自带的 Python 3.9 不适用。

```sh
cd arbitrage-live-v2
python3.12 -m venv .venv
.venv/bin/python -m pip install -e '.[dev,live]'
.venv/bin/python launch.py --data-dir ./data/v2
```

浏览器打开终端打印的地址，默认 `http://127.0.0.1:8782`；端口占用时自动选用空闲端口。以上命令完全离线运行，没有市场连接或交易请求。独立仓库自带`src/arb_research/portable_strategy/`构建快照，其来源与源码哈希记录在`core-snapshot.json`；也可用 `--core-dir` 显式指向权威源码目录。源码改变后必须重启并重新校验，不能在进程中静默更换核心。

连接公共行情、继续保持观察：

```sh
.venv/bin/python launch.py --data-dir ./data/v2 --network
# 默认使用 http://127.0.0.1:7890；更换时增加 --proxy http://地址:端口
# 如需直连，增加 --no-proxy
```

Windows 可使用 `.venv\Scripts\python.exe`。优先端口用 `--port` 设置。使用新的 V2 数据目录；不要把 `--data-dir` 指向旧版或研究账本目录。同目录重复启动会被写锁拒绝。

## 操作流程

1. 在“策略管理”上传纸上导出的文件，检查完整参数、版本、指纹、依赖和哈希，再激活。12 种共用模板及连续1–7局可校验；旧六组、其他运行时、8–20局拒绝导入。
2. 在“资金与风控”设置分配上限、单笔金额与风险上限。首档金额覆盖属于独立运行配置，原文件及其哈希保持不变。首次探测始终是原规则的1U，扩额只做一次。
3. 观察信号与审计事件。观察不生成虚假成交、收益或输赢；观察状态与实盘账户分开保存。
4. 实盘须另行按下面的配置启动，核对真实账户余额和执行条件，再在页面输入“开启真实交易”。本次开发验收未执行该资金流程。

## 实盘准备

可在“资金与风控 → 填写或更新本地凭据”填写，也可使用以下 V2 专用进程环境变量。页面只显示是否已配置，不回显现值；表单提交后立即清空。页面保存只写当前进程内存，重启需重新填写，不会自动连接平台。留空保留现值；“清除本次凭据”清除当前进程持有的全部值。变更须暂停实盘、没有未决订单/持仓且没有正在执行的账户任务。

| 变量 | 内容 |
| --- | --- |
| `ARB_V2_PRIVATE_KEY` | 本地签名私钥 |
| `ARB_V2_API_KEY` | 已存在的 L2 API key |
| `ARB_V2_API_SECRET` | L2 secret |
| `ARB_V2_API_PASSPHRASE` | L2 passphrase |
| `ARB_V2_WALLET` | 已存在的交易钱包地址；不能留空自动创建钱包 |
| `ARB_V2_PROXY` | 可选 HTTP(S) 代理，禁止把密码嵌入代理URL |

应用不从旧版环境变量读取凭据、不自动派生新API key、不部署钱包、不发授权交易。凭据不进入 SQLite、策略文件、日志、读接口或发布包。不要将实际密钥写入本项目。HTTP、WebSocket 和 SDK 共用显式代理，优先使用 `--proxy`、其次 `ARB_V2_PROXY`、默认 `http://127.0.0.1:7890`；`--no-proxy`直连。应用不改写系统代理或进程的 `HTTP_PROXY/HTTPS_PROXY`。SDK固定为 `polymarket-client==0.21.0`；升级需要重新审查接口和测试。

```sh
# 仅在自行配置并核验凭据、钱包授权和余额后运行：
.venv/bin/python launch.py --data-dir ./data/v2 --network --allow-live
```

该命令仍以观察模式启动，页面明确开启前不发订单。余额核对是带 L2 认证的只读操作。平台最小买入额、数量精度和费用可能使1U总预算无法成交；此时保留拒绝结果，不自动加价或补单。默认单笔10U、总敞口25U、分配上限100U；这些是本地风险上限，不表示账户有这些真实资金，也不覆盖完整11档所需资金。

运行会按当前市场获取 `fd.r/fd.e` 费用参数；缺失不当作0。报价使用当前费率与深度，真实回执按成交价格、数量和交易所费率记账。官方SDK签名与发送分离，`post_order`只调用一次，不使用可能自动授权的`place_*`快捷方式。SDK初始化禁用“校验失败后派生凭据”的回退，另用只读API核对已有key；失败立即拒绝连接。

## 未决订单、结算与恢复

- 先提交本地原子事务，再调用真实 POST。超时或缺失有效回执进入 UNKNOWN，冻结未确认预算并暂停新增交易；不存在“超时当未成交再试一次”。
- `matched` 不是链上确认。只将 `CONFIRMED` 的唯一成交记入账本；部分确认保留实际数量和成本，未确认部分继续冻结。撤单也须核对已发生成交，不能凭撤单响应释放全部资金。
- 缺少远端ID的 UNKNOWN 会查询订单与成交，但不靠“没查到”释放资金。操作员在平台核验具体ID后可关联；应用先验证Token、condition、钱包与签名数量，再记录关联。无法核实则保留 UNKNOWN。
- 结算只接受匹配condition及Token的 CLOB `closed=true/tokens.winner=true`；币安行情或接近1的价格不能代替官方结果。按不早于市场结束60秒处理策略反馈。
- 赢单清空窗口并回首档；输单仅推进一次；11档失败停止实例。断档重置遵循包内`gapReset`，遗留订单和持仓继续核对。没有成交不记作一次失败。
- 赢单兑付是应收权益，应用不自动发链上赎回交易；需要在平台完成赎回。平台余额重新核对前不能将兑付假设为可用现金。本地实例分配账与真实可用余额分别限制下单。
- 重启永远回观察模式。已进入发送或接受阶段的未决订单恢复为 UNKNOWN；确认过的部分成交不重记；原实例在切换后仍归属原订单和持仓。所有反馈按原实例处理。

页面暂停立即撤销新增发送授权，尚未发送的意图取消；已经进入网络请求的订单继续对账。不会把暂停当作已经撤掉远端订单。安全停止状态、11档失败、审计损坏或核心不兼容不得通过重启伪装成新资金。

## 独立发布

共享核心的权威源码仍由纸上项目维护。需要升级时，在有上游源码的开发机运行`.venv/bin/python scripts/sync_core.py --source ../arbitrage-research/src/arb_research/portable_strategy`，核对快照与契约后提交。不要手改快照；`.gitattributes`固定核心Python文件为LF，以免Windows换行转换改变哈希。核心哈希更新后，旧策略包须由纸上端重新导出。

```sh
.venv/bin/python scripts/package.py
```

生成 `dist/arbitrage-live-v2-0.1.0.zip` 及同名 `.zip.sha256` 校验文件。包内只有 V2源码、静态页面、文档、依赖锁定文件和共用策略核心的最小命名空间快照；`manifest.json`记录每个文件 SHA-256 及核心 `sourceHash`。不包含研究服务、研究依赖、原账本、缓存、虚拟环境、测试资金或凭据。打包时用 `-I -S` 隔离进程核对复制前后的核心哈希。

发布包解压后，不需要研究目录：

```sh
cd arbitrage-live-v2
python3.12 -m venv .venv
.venv/bin/python -m pip install -r requirements-live.lock
.venv/bin/python launch.py --data-dir ./data/v2
```

发布包也可安装为 wheel；核心位于`src/arb_research/portable_strategy`，会随源码包安装。不要只复制宿主轮子而遗漏配套核心。

## 验证

```sh
.venv/bin/python -m pytest -q
.venv/bin/ruff check --config pyproject.toml src tests scripts
```

测试只使用临时目录、合成快照、Mock transport和本机HTTP端口。包含原81候选×两种资金模型×四类快照的648组纸上适配层对照，及特定EMA拒绝、观察模式、真实SDK接口桩、部分成交、重复回执、超时未知、暂停、重启、策略切换、官方结算、11档停止、风控和HTTP校验。对照测试只编译纸上适配方法，不导入研究应用的依赖树。

独立仓库不携带纸上服务和注册表，缺少相邻上游目录时只跳过上述纸上适配器对照用例；其余离线回归及EXE自检照常执行。运行`launch.py --self-check`可离线核验核心、页面资源和运行依赖，不读取账户凭据。

详细边界与验收记录见 [架构与状态](docs/architecture.md) 和 [验收记录](docs/acceptance.md)。实际平台网络连通性、账户权限、链上兑付和真实成交尚未做资金测试，不能从离线测试推导收益或成交保证。

纸上与实盘的日志关联、可选审计字段及`afterSeq`只读增量接口见[对照证据说明](docs/comparison-evidence.md)。本轮保存长期决策与发送证据，尚未实现同源影子模拟；旧事件和原审计链不改写。
