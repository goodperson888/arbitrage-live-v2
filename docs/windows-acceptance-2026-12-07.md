# Windows 发行验收记录

日期：2026-12-07（北京时间）。本记录是 Windows 独立发行验收；`acceptance.md` 保留前一版本的开发验收结果。

## 交付版本

- 仓库：`goodperson888/arbitrage-live-v2`；默认分支：`codex/windows-packaging`。
- 构建提交：`c64ffba8093dbf8201b0d0c908b3fb94e8c82a14`。
- GitHub Actions：`47822792738`，事件为 `workflow_dispatch`，结果为 `success`。
- 构建环境：Windows Server 2022、Python 3.12 x64、PyInstaller 6.22.3。
- Artifact：`ArbitrageLiveV2-Windows-x64`，ID `16060988280`，保存 30 天。
- 发行包：`arbitrage-live-v2-0.1.0-windows-x64.zip`。
- 发行包 SHA-256：`ad270edc9d2aef742e81bc806fff99b1455f67362c1f64a26f399c6ecd523f2a`。
- 共享核心：`inventory / API 1 / 1.0.0`；`sourceHash=444776785f9df3f8894f095ee7e4a91d3ef15c9fadbe7d28c30db13c89b97a55`。

## 验证结果

| 检查 | 结果 |
| --- | --- |
| 本机完整回归 | 92 passed |
| 独立源码副本 | 91 passed, 1 skipped |
| Windows runner 回归 | 91 passed, 1 skipped，19.56 秒 |
| Ruff | All checks passed |
| 冻结 EXE `--self-check` | 通过；核心、SDK、页面及加密依赖可用 |
| 冻结 EXE 实际启动 | 临时空数据目录、随机本机端口、离线观察 |
| 本机 HTTP 与页面 | `/api/state`、首页、JavaScript、CSS 全部通过 |
| 账户及订单状态 | 无凭据、实盘未开启、订单与持仓为空 |
| Windows 正常退出 | `CTRL_BREAK_EVENT` 后以退出码 0 结束 |
| 发布归档 | 构建时校验逐文件 manifest，并生成外部 SHA-256 |
| 下载后复核 | 22,966,483 字节；外部 SHA-256 及 manifest 全部 458 个文件哈希一致 |

独立副本与 Windows 跳过的一个用例需要相邻研究目录中的纸上实际适配器；其余用例照常运行。本机保留研究目录，完整通过包含 648 组纸上适配器对照的该项测试。

Windows 兼容修复包括本机控制台独占端口与占用错误码处理、发布清单统一使用 `/`，以及为超大输入用例设置短测试名称以适配 Windows 环境变量长度限制。

## 使用与边界

完整解压发行包后运行 `Start-Observe.cmd`，无需安装 Python。`Start-Offline.cmd` 为完全离线入口；`Start-Live.cmd` 允许在页面明确确认并通过风控后开启实盘。

流水线只有 `workflow_dispatch`：push、PR、tag 均不触发打包，不自动创建 Release。后续在 Actions 中手动选择 **Build Windows (manual)** → **Run workflow** 即可再次构建。

以上验证使用临时数据和合成测试输入。未连接真实账户，未验证真实账户权限、真实成交、费用账单或赎回；Windows 打包成功不等同于实盘账户已联通。
