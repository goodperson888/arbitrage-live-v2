# FOK整单成交与盘口余量（0.2.13）

## 执行规则

新订单固定使用FOK BUY：策略允许的最高价格（向下映射到合法tick）以内，可以匹配多个卖盘价格档位；平台不能整单成交时零成交，不保留剩余挂单，不降级FAK，不自动补单或追价。整单是签名订单的成交要求，不承诺一定花完含费预算；价格改善、费用保护及精度取整可使实际支出低于预算。订单预算、价格上限及11档/fixed策略规则保留。

限价内累计深度以`size × (price + 每份费用)`计成含费可承接预算；每档份额向下取整至原报价使用的0.01份。仅统计`0 < price ≤ 合法限价`的当前方向卖盘。所有允许档位合计，最优一档不足不构成单独拒绝条件，限价以外再多挂单也不计入。

运行配置`maxDepthUsagePct`默认80，允许1–100。门槛为`累计含费深度 × 占用上限 ≥ 当前含费预算 × 100`。例如100U预算、80%占用上限，需要至少125U可承接预算；订单仍按原100U预算，不额外冻结125U，不把费用再加一次。100%表示不增加额外盘口余量，仍要求完整预算深度。

盘口余量在实际执行预检、登记订单、签名前及发送前使用同一模块`liquidity_guard.py`。共享核心1U理论探测和一次真实扩额均使用原报价回调，执行门槛不写入信号源码或供应商快照。实盘门槛拒绝仍遵循原策略已尝试记录，不在同一触发上反复重试；不会为了满足余量改变首档或倍投金额。

## 配置与恢复

页面“运行金额与上限”新增“盘口占用上限 / %”，可草稿预检后审阅保存。暂停且无未结交易时修改；保存不启用实盘。资金计划中的下一笔检查分别显示UP/DOWN的合法限价、累计档数、可承接含费预算、所需深度及通过/拒绝原因。

新增执行规则版本1及配置哈希，订单保留登记和实际发送时的余量证据。旧SQLite首次启动添加默认80%和新执行规则，记录旧/新配置哈希的迁移审计；原轮次、档位、损益、历史订单和原审计不改写。重启仍回观察；旧未决FAK订单仍按旧订单证据核对，绝不转换后重发。

FOK的零成交拒绝不算输，不推进档位。已发请求超时不能当零成交，仍UNKNOWN冻结并核对，不能盲目再发。一个整单可能包含多个价格和多个成交回报；部分链上确认期间继续保留未决风险，等所有相关成交确认。最终结束却确认份额不足时，保留已经确认的数量/费用/持仓并停止新增交易；不把异常部分成交伪装成完整成交。

## 接口与资料

- `GET /api/state.executionPolicy`和资金预检`executionPolicy`返回规则版本、FOK、all_asks_within_cap、占用上限和含费口径。
- `/api/config/preview`与`/api/config`接受`maxDepthUsagePct`；旧调用不传时使用当前保存值。运行规则只读，不接受把新订单降级FAK的配置。
- 订单增加`executionPolicy`、`liquidity`、`sendLiquidity`；原订单字段及历史缺字段均兼容读取。FOK异常记录`integrityIssue`及`FOK_QUANTITY_MISMATCH`审计。
- 自检及Windows清单带`executionPolicy`，冻结程序和Edge验证FOK说明及默认80%的实际渲染。
- 官方[订单创建](https://docs.polymarket.com/trading/orders/create)：FOK立即整单成交或全部取消；市场单通过价格上限保护。
- 官方[下单接口](https://docs.polymarket.com/api-reference/orders/post-order)：FOK无法完全成交时返回明确未成交错误；无法确定结果的请求仍不能据此推断零成交。
- 固定`polymarket-client==0.22.0`：核对`_internal/actions/orders/market.py`、`estimate.py`及`models/clob/order_response.py`。BUY使用amount/max_spend/max_price，允许order_type="FOK"；保留原SDK费用、tick、金额与份额编码校验，POST仅一次。

## 验证边界

仅使用临时SQLite、Mock transport、合成密钥、固定SDK的Mock HTTP和本机HTTP/浏览器。没有读取用户密钥、连接账户、发送真实订单、授权或赎回。盘口余量与FOK都不保证一定成交；跨档撮合、实际平台返回、用户7897代理性能仍需用户现场验收。

本地388项Python测试全部通过（11.77秒），Ruff与JavaScript语法检查通过。新增18项覆盖累计多档、上限外深度排除、80%精确边界、含费口径、占比配置/哈希、理论1U信号独立、两次深度复查、FOK签名及误降级拒绝、多价格异步确认、零成交不推进/不补单、异常最终部分停止及旧FAK恢复不改审计。本机HTTP已验证草稿与保存配置分别返回同一执行规则。自检版本0.2.13、SDK0.22.0、FOK/80%规则版本1；共享核心哈希保持444776785f9df3f8894f095ee7e4a91d3ef15c9fadbe7d28c30db13c89b97a55。

真实浏览器在1366×900及375×900检查：页面显示0.2.13、FOK及保存占比，80%→60%草稿预检后保存→80%恢复均保持观察；UP最优一档不足但两档合计通过，DOWN完整预算够但余量不足的中文原因正确显示，上限外大额挂单未计入；整页无横向溢出。截图保存在本地output/playwright/fok-depth-desktop.png与fok-depth-mobile.png，不随发行包带出。临时模拟服务与浏览器均已停止，outboundRequests=0。

## Windows发布核对

2026-12-12已手动构建并发布v0.2.13。构建提交为`af12a78f2302c8e238b2b06a52cd51644f031d6e`，手动流水线[48967289188](https://github.com/goodperson888/arbitrage-live-v2/actions/runs/48967289188)完成。Windows回归387项通过、1项因独立仓库不含research全量候选而跳过；本机完整388项通过。

冻结EXE自检、本机HTTP、Edge真实诊断下载及版本/FOK/80%显示、SDK覆盖升级与混装拒绝、重启数据保留和正常退出均通过，清单realOrders=0。Windows ZIP为23,174,586字节，476份文件逐项核对；SHA-256为`a9e079bf96de10548c7a10f5181e779c2056c9543743270dbc2d4faeb7e4e969`。独立源码包241,984字节，72份文件逐项核对；SHA-256为`e819243f0396508e461a82c6bfd7182428d32a8e446e7af4eb6df3e6514684b1`。

[最新版固定下载](https://github.com/goodperson888/arbitrage-live-v2/releases/latest/download/arbitrage-live-v2-windows-x64.zip)及其.sha256均以未登录请求实测HTTP 200，下载后再次核对大小、0.2.13版本、构建提交、FOK/80%清单及全部文件哈希。包名与目录仍为`arbitrage-live-v2-windows-x64.zip` → `ArbitrageLiveV2/`；包内不含用户data、凭据或交易账本。

退出旧程序、备份原data后完整解压覆盖，保留7897等本机代理设置。启动仍回观察，原档位/轮次/未决账本保留；审阅“设置与风控 → 运行金额与上限 → 盘口占用上限 / %”后再由用户明确开启实盘。流水线保持仅workflow_dispatch，推送或标签不会自动打包。真实资金撮合尚未验收。
