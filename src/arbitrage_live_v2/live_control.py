"""Persisted stop evidence and strictly allowlisted public explanations."""

VERSION = 2
MESSAGES = {
    "user_pause": "用户暂停实盘，已有订单和持仓继续核对",
    "public_reconnect": "用户重连公共行情，程序回到观察模式",
    "network_saved": "代理配置已保存，重启生效；程序回到观察模式",
    "process_exit": "程序退出时停止新增交易，重启后保持观察",
    "strategy_switch": "策略实例已切换，须重新核对并明确开启实盘",
    "clock_reanchored": "应用时间基准变化，已停止实盘。请核对时间和未决订单后手动开启",
    "recovery_risk": "校时恢复复核未通过资金或风控检查，已停止实盘。请查看资金计划与硬限额",
    "core_unavailable": "共享策略核心校验失败，已停止新增交易",
    "strategy_stopped": "策略实例已停止，请核对实例停止原因与轮次",
    "execution_error": "订单执行任务异常，已停止新增交易并保留订单核对",
    "runtime_error": "运行循环异常，已回到观察；具体错误见本机审计事件",
    "unknown_order": "订单结果不确定，已停止新增交易；须先完成订单对账",
    "price_breach": "实际成交价格超过限价，已停止新增交易并保留实际账目",
    "budget_breach": "实际成交成本超过预算，已停止新增交易并保留实际账目",
    "fok_mismatch": "FOK最终确认份额与整单不符，已按实际成交记账并停止新增交易",
    "martin_cap": "第11档失败，实例停止；不会自动发送第12笔",
    "process_started": "本次进程启动后默认观察，需重新核对并明确开启实盘",
    "legacy_pause": "旧版记录了暂停；具体原因请展开本机审计事件",
    "unknown": "当前实盘关闭，但旧记录不足以确认停机原因；请查看更早审计事件",
}
CONTROL_KINDS = ("LIVE_STOPPED", "LIVE_ENABLED", "LIVE_PAUSED", "PROCESS_STARTED",
                 "APPLICATION_CLOCK_ANCHORED", "INSTANCE_STOPPED", "ORDER_UNKNOWN",
                 "FOK_QUANTITY_MISMATCH")


def pause_code(reason):
    if reason.startswith("用户重连公共行情"):
        return "public_reconnect"
    if reason.startswith("本地网络配置已保存"):
        return "network_saved"
    if reason.startswith("进程退出"):
        return "process_exit"
    return "user_pause" if reason == "用户暂停" else "runtime_error"


def record(store, code, *, at_us=None):
    # Call in the same transaction as the existing order/account transition.
    if code not in MESSAGES:
        raise ValueError("Unknown live stop code")
    store.event("LIVE_STOPPED", at_us=at_us, code=code, policyVersion=VERSION)


def snapshot(store, enabled, hold=None):
    events = store.control_events(CONTROL_KINDS, limit=100)
    last_enable = next((e for e in events if e["type"] == "LIVE_ENABLED"), None)
    started = next((e for e in events if e["type"] == "PROCESS_STARTED"), None)
    stop = None
    for event in events:
        kind, details = event["type"], event["details"]
        code = None
        if kind == "LIVE_STOPPED":
            code = details.get("code") if details.get("code") in MESSAGES else "unknown"
        elif kind == "LIVE_PAUSED" and "wasEnabled" not in details:
            code = "legacy_pause"
        elif kind == "APPLICATION_CLOCK_ANCHORED" and details.get("returnedToObserve") is True and "stopEvidenceVersion" not in details:
            code = "clock_reanchored"
        elif kind == "INSTANCE_STOPPED" and "stopEvidenceVersion" not in details:
            code = "strategy_stopped"
        elif kind == "ORDER_UNKNOWN":
            code = "unknown_order"
        elif kind == "FOK_QUANTITY_MISMATCH" and "stopEvidenceVersion" not in details:
            code = "fok_mismatch"
        if code:
            stop = dict(atUs=event["atUs"], code=code, message=MESSAGES[code],
                        evidence="recorded_transition" if kind == "LIVE_STOPPED" else "legacy_event")
            stop_seq = event["seq"]
            break
    current = None
    if not enabled:
        if started and (not stop or started["seq"] > stop_seq) and (not last_enable or started["seq"] > last_enable["seq"]):
            current = dict(atUs=started["atUs"], code="process_started", message=MESSAGES["process_started"],
                           evidence="process_start")
        elif stop and (not last_enable or stop_seq > last_enable["seq"]):
            current = stop
        else:
            current = dict(code="unknown", message=MESSAGES["unknown"], evidence="unavailable")
    return dict(version=VERSION, enabled=bool(enabled), current=current, lastStop=stop,
                clockHold=hold.view() if enabled and hold else None,
                lastEnabledUs=last_enable["atUs"] if last_enable else None,
                processStartedUs=started["atUs"] if started else None)
