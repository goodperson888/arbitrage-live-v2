"""Read-only readiness evidence shared by the console and execution gates.

A passed check is a point-in-time precondition, never a strategy signal or an
exchange fill guarantee. This module performs no network, signing or mutation.
"""

from __future__ import annotations

from . import fee_review, risk
from .core import entry_time
from .pricing import fresh

VERSION = 2
UNRESOLVED = {"INTENT", "PREPARED", "SUBMITTING", "ACKNOWLEDGED", "PARTIAL", "UNKNOWN", "CANCEL_REQUESTED"}


def wallet_ready(wallet, cfg, now):
    return (wallet['balance'] is not None and wallet['allowance'] is not None
            and wallet['atUs'] > 0 and 0 <= now - wallet['atUs'] <= cfg['maxWalletAgeUs'])


def checks(state, inst, snap, now, *, budget, context, order_id=None):
    result = []

    def add(key, label, ok, message, action, target="settings"):
        result.append(dict(id=key, label=label, passed=bool(ok), message=message,
                           action=action, target=target))

    add("core", "策略核心与版本", context["core"]["ready"],
        context["core"].get("error") or "共享核心版本与源码哈希通过", "检查策略包与应用版本", "strategy")
    add("process", "实盘执行入口", context["liveAllowed"] and context["transportReal"],
        "真实交易入口可由用户明确开启" if context["liveAllowed"] and context["transportReal"]
        else "本进程未启用真实交易入口或缺少真实执行通道", "用实盘启动入口重新打开应用")
    add("network", "本地连接配置", not context["restartRequired"],
        context.get('networkProblem') or ("本次连接配置已生效" if not context["restartRequired"] else
        "已暂停，等待在途请求结束后自动切换代理" if context.get('networkApplying') else
        "本地代理配置已保存，请关闭当前应用后重新启动，使新配置生效"),
        "请在连接设置中重新检测或手动选择网络" if context.get('networkProblem') else
        "等待自动重连和重新核对" if context.get('networkApplying') else "关闭应用后重新启动")
    add("ledger", "账本与运行异常", not state["halted"] and not context["error"],
        state["halted"] or context["error"] or "账本未被停用，执行循环无已知异常",
        "查看超预算订单和复核条件" if state["halted"] == fee_review.HALT else "暂停并检查诊断与审计记录", "orders")
    worker = context.get("worker")
    add("worker", "执行循环", worker is None or worker["ready"],
        worker["message"] if worker else "执行器由当前宿主驱动", "重新启动应用并核对未决订单", "orders")
    credentials = context["credentials"]
    account_ok = (not credentials or all(credentials.values())) and context["transportConnected"]
    add("account", "账户只读认证", account_ok and not context["setupRunning"],
        "正在生成／恢复API凭据，请等待完成后核对余额" if context["setupRunning"] else
        "本次进程的账户只读认证已通过" if account_ok else
        "本地凭据未齐全或账户尚未通过只读连接核验", "配置本地凭据，再点击只读核对余额")
    add("strategy", "当前策略实例", inst is not None,
        "已激活独立实盘实例" if inst else "未激活策略", "导入并激活策略，或继续已有实例", "strategy")
    cfg = inst["config"] if inst else state["config"]
    online = snap["feed"].get("status") != "offline"
    if snap.get('health', {}).get('polymarket_book', {}).get('status') == 'standby':
        add('standby', '盘口省流', False, '本场暂停推送，等待实时盘口恢复后再发送', '下一场自动恢复，或在下载流量中关闭省流')
        result[-1]['entryOnly'] = True
    recovering = snap["feed"].get("publicRecovery", {}).get("awaitingEvidence") is True
    recent = snap['feed'].get('publicRecovery', {}).get('recent') or [{}]
    add("public", "公共行情运行", online and not recovering,
        '仅重订阅盘口，等待双侧完整盘口和行情复核' if recovering and recent[-1].get('scope') == 'book' else
        "公共连接正在恢复，等待新的校时、当前市场、盘口、费率和现货证据" if recovering else
        "公共行情已启动，数据仍逐项核对" if online else "公共行情未启动，当前为离线模式",
        "等待公共连接自动恢复，持续失败时查看连接诊断" if recovering else
        "使用带公共行情的启动入口重新打开应用")
    market, sync = snap.get("market"), snap["feed"].get("timeSync", {})
    add("market", "当前五分钟市场", market and market["startUs"] <= now < market["endUs"],
        "当前场次有效" if market and market["startUs"] <= now < market["endUs"] else
        "没有当前BTC五分钟市场", "等待公共行情加载当前场次")
    same_basis = context["basisGeneration"] is None or sync.get("generation", 0) == context["basisGeneration"]
    clock_ok = (same_basis and sync.get("status") == "synced"
                and int(sync.get("uncertaintyUs", 1000001)) <= cfg["maxClockUs"]
                and 0 <= now - sync.get("atUs", 0) <= 45_000_000)
    add("clock", "应用自动校时", clock_ok,
        "补偿后时间误差及校时证据有效" if clock_ok else
        "应用时间基准已更新，等待同一基准的新快照" if not same_basis else
        "两路公开校时请求同时超时；先检查公共连接与代理节点" if snap["feed"].get("connectivity", {}).get("code") == "public_timeouts" else
        "校时未就绪、已过期或不确定度过大", "等待公开校时自动重试；失败时查看连接诊断")
    for side in ("UP", "DOWN"):
        valid = fresh(snap["books"].get(side), now, cfg["maxBookAgeUs"])
        add("book_" + side, side + "盘口", valid,
            side + "盘口有效证据新鲜" if valid else
            side + "缺少有效的新推送或完整盘口核验；静止盘口需核验后使用",
            "等待新推送或完整快照核验；事件年龄不代表网速")
    fee = snap.get("fee")
    add("fee", "真实费用参数", fee and 0 <= now - fee["atUs"] <= 30_000_000,
        "真实费用参数新鲜" if fee and 0 <= now - fee["atUs"] <= 30_000_000 else
        "缺少新鲜真实费率", "等待官方费用核验或检查连接诊断")
    wallet = state["wallet"]
    wallet_ok = wallet_ready(wallet, cfg, now)
    add("wallet", "平台余额与授权", wallet_ok,
        "平台余额与授权快照有效" if wallet_ok else "可用余额尚未核对或已过期",
        "首次请点击只读核对余额，已连接后自动复核。待赎回金额不作可用现金")
    add("external", "账户外部订单", not wallet.get("externalOrders"),
        "没有已知外部未结订单" if not wallet.get("externalOrders") else
        "账户存在未纳入V2的外部订单", "处理平台外部订单，再只读核对余额", "orders")
    unresolved = [o for o in state["orders"].values() if o["status"] in UNRESOLVED and o["id"] != order_id]
    add("orders", "未决订单与恢复", not unresolved,
        "没有待核对订单" if not unresolved else "存在未决订单，先对账",
        "核对未决订单；UNKNOWN确认前不释放冻结或重复下单", "orders")
    if any(p.get('manualTest') and p['status'] == 'OPEN' for p in state['positions'].values()):
        add('manual_position', '手动试单持仓', False, '手动试单已成交，等待官方结算后才可开启自动实盘',
            '在订单与持仓核对试单', 'orders')
    settlement = snap.get("health", {}).get("polymarket_settlement", {})
    settlement_failed = settlement.get("status") in {"reconnecting", "blocked"}
    add("settlement", "官方结算通道", not settlement_failed,
        "官方结算查询失败，暂停新增交易" if settlement_failed else
        "官方结算通道无已知异常" if settlement else "结算查询将在持仓到期时核验官方结果",
        "等待官方结算通道恢复，保留持仓与轮次", "orders")
    if not inst:
        return result
    bundle, account = state["bundles"][inst["contentHash"]], inst["account"]
    if "binance_spot" in bundle["requiredData"]["feeds"]:
        ok = fresh(snap["feed"].get("spot"), now)
        add("spot", "策略需要的Spot", ok, "Spot新鲜" if ok else "币安Spot不新鲜",
            "等待新鲜Spot或检查公共行情连接")
    data = context["data"]
    add("data", "策略数据预热", data["ready"], data["message"], "等待已收盘K线、指标及本场开盘数据")
    # While an existing order/position is being displayed, its own remaining
    # budget is already frozen/held. Send boundaries pass the candidate id.
    risk_order_id = order_id or (account.get("pending") or {}).get("orderId") or account.get("position")
    projection = risk.project(state, inst, now, budget, order_id=risk_order_id)
    add("risk", "下一单全损风控", projection["allowed"],
        "资金、余额与授权、未结敞口、日亏及回撤投影通过" if projection["allowed"] else
        "；".join(i["message"] for i in projection["issues"]), "审阅资金计划和硬限额，不自动提高金额")
    failed = account["failureStopped"]
    valid_step = 0 <= account["step"] < bundle["sizing"]["maxLevels"]
    add("level", "资金档位与失败停止", not failed and valid_step,
        "11档已失败停止；没有第12笔，恢复仅供观察对账" if failed else
        "资金档位非法" if not valid_step else "当前档位有效，原轮次与亏损持续保留",
        "检查实例与轮次记录；失败实例只能观察对账", "strategy")
    preview = context["preview"]
    order = state["orders"].get(order_id) if order_id else None
    if preview is not None:  # Automatic send review validates the actual order instead of a hypothetical preview.
        side = order["side"] if order else (account.get("pending") or {}).get("side")
        selected = [p for p in preview if p["side"] == side] if side else preview
        executable = any(p["allowed"] for p in selected)
        add("minimum", "整单份额、精度与盘口余量", executable,
            ("最小订单、精度或深度未通过；" if not executable else "") +
            ("；".join(p["side"] + "：" + p["message"] for p in selected) or "尚无可执行订单预检"),
            "核对预算、最低份额、费用与tick及限价内累计深度；可审阅盘口占用上限，不自动加额")
        result[-1]["entryOnly"] = True
        result[-1]["directions"] = preview
    if order_id and market:
        spec = bundle["strategy"]["definition"]
        within = entry_time(spec, market, now)
        if spec['mode'] == 't121' and not order.get('manualTest'):
            window = account.get('window')
            within = bool(within and window and window['side'] == order['side'] and
                          window['targetStartUs'] <= now < window['expiresUs'] and
                          account.get('lastAttempt') == market['marketId'])
        add("entry", "发送时入场窗口", within,
            "发送时仍在原策略入场窗口" if within else "发送前已超出原策略入场时间范围",
            "等待下一次策略机会，不追补已过期意图")
    return result


def failures(items, *, for_enable=False):
    return [c["message"] for c in items if not c["passed"] and not (for_enable and c.get("entryOnly"))]


def summary(items, state, inst, snap, now, *, live_enabled):
    blocked = [c for c in items if not c["passed"] and not c.get("entryOnly")]
    entry_blocked = [c for c in items if not c["passed"] and c.get("entryOnly")]
    waits = ["等待入场条件：" + c["message"] for c in entry_blocked]
    if inst:
        account = inst["account"]
        if account.get("position"):
            waits.append("已有真实持仓，等待官方结算；不推进下一档")
        if account.get("pending"):
            waits.append("已有订单意图或未决订单，先核对实际结果")
        if now < account.get("availableUs", 0):
            waits.append("等待原策略规定的资金释放时间")
        market = snap.get("market")
        spec = state["bundles"][inst["contentHash"]]["strategy"]["definition"]
        if market and not entry_time(spec, market, now):
            waits.append('T121 末60秒不入场，等待下一场' if spec['mode'] == 't121' else
                         f"等待本场剩余{spec['maxRemaining']}–{spec['minRemaining']}秒入场窗口")
    code = "blocked" if blocked else "live_waiting" if live_enabled else "observe_ready"
    return dict(version=VERSION, status=code, checks=items, blockingCount=len(blocked),
                blockers=blocked, entryBlockers=entry_blocked, entryBlockingCount=len(entry_blocked),
                canEnable=not blocked and not live_enabled,
                conditionsPassed=not blocked and not entry_blocked, liveEnabled=live_enabled, atUs=now,
                title=("实盘已开启，当前禁止新增交易" if live_enabled else "暂不具备新增实盘条件") if blocked else
                ("实盘已开启，等待入场条件" if live_enabled else "基础检查通过，等待入场条件") if entry_blocked else
                "实盘已开启，等待有效策略机会" if live_enabled else "当前档检查通过，仍为观察模式",
                detail=(f"当前{len(blocked)}项未通过，先处理：{blocked[0]['label']}。{blocked[0]['action']}。"
                        "具体原因见实盘准备检查。") if blocked else
                (("实盘已开启；" if live_enabled else "基础条件通过，可明确开启实盘；") +
                 (entry_blocked[0]['message'] if entry_blocked[0]['id'] == 'post_only' else
                  "当前份额、精度或深度尚不满足，实际下单仍会拦截。")
                 if entry_blocked else "仅核对当前档新增订单，完整资金安排另见资金计划；通过检查不代表出现入场信号或保证成交。"),
                waits=waits, signalReason=inst.get("reason", "等待策略判断") if inst else "请先激活策略",
                meaning="检查使用当前快照，签名前和发送前重新核验；绿色状态不是收益、资金到账或成交保证。")
