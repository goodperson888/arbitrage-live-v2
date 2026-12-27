"""Persisted stop evidence and strictly allowlisted public explanations."""

from .clock_recovery import MAX_STEP_US

VERSION = 2
MESSAGES = {
    'license_expired': '授权到期，已停止新增交易；旧单核对和持仓结算继续。续期后请手动开启',
    "user_pause": "用户暂停实盘，已有订单和持仓继续核对",
    "public_reconnect": "用户重连公共行情，程序回到观察模式",
    "network_saved": "代理配置已保存；程序回到观察模式",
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


def clock_stop(details, anchor=None):
    """Only explain the matching transition, never a later calibration."""
    cause = details.get('clockStopReason')
    delta = None
    if cause == 'offset_limit':
        reason = '本机时间偏差超出 5 分钟自动补偿范围，请先同步系统时间'
    elif cause == 'missing_generation':
        reason = '先前已校准的时间基准丢失'
    elif anchor and anchor.get('returnedToObserve') is True:
        previous, current = anchor.get('previousGeneration'), anchor.get('generation')
        step = anchor.get('anchorDeltaUs')
        if type(step) is int and abs(step) < 2**53:
            delta = step
        if anchor.get('anchorReason') == 'rollback':
            cause, reason = 'rollback', '单调时钟发生回退'
        elif type(previous) is int and type(current) is int and current != previous + 1:
            cause, reason = 'discontinuous', '时间基准版本不连续'
        elif anchor.get('anchorReason') == 'correction' and delta is not None and abs(delta) >= MAX_STEP_US:
            cause, reason = 'large_step', '时间调整幅度达到 1 秒停机线'
        else:
            cause, reason = 'unverified', '无法确认是连续的小幅校时'
    else:
        return {}
    result = dict(clockStopReason=cause)
    if delta is not None:
        result['anchorDeltaUs'] = delta
        reason += f'（调整 {delta / 1_000_000:+.6f} 秒）'
    return dict(result, message=f'{reason}，已停止实盘。请核对时间和未决订单后手动开启')


def record(store, code, *, at_us=None, clock_reason=None):
    # Call in the same transaction as the existing order/account transition.
    if code not in MESSAGES:
        raise ValueError("Unknown live stop code")
    extra = {'clockStopReason': clock_reason} if clock_reason else {}
    store.event("LIVE_STOPPED", at_us=at_us, code=code, policyVersion=VERSION, **extra)


def _last_resume(store, last_enable, started):
    # Separate indexed lookup: repeated suspensions must not push stop evidence
    # out of the bounded control history. Never expose raw event details.
    rows = store.control_events(('LIVE_CLOCK_RESUMED',), limit=1)
    if not rows:
        return None
    event = rows[0]
    result = dict(atUs=event['atUs'], currentSession=bool(started and last_enable and
                  started['seq'] < last_enable['seq'] < event['seq']))
    for key in ('sinceUs', 'durationUs', 'samples'):
        value = event['details'].get(key)
        if type(value) is int and 0 <= value < 2**53:
            result[key] = value
    return result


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
            if code == 'clock_reanchored':
                anchor = details if kind == 'APPLICATION_CLOCK_ANCHORED' else next((
                    e['details'] for e in events if e['type'] == 'APPLICATION_CLOCK_ANCHORED'
                    and e['seq'] == stop_seq + 1 and e['atUs'] == event['atUs']), None)
                stop.update(clock_stop(details, anchor))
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
                lastResume=_last_resume(store, last_enable, started),
                clockHold=hold.view() if enabled and hold else None,
                lastEnabledUs=last_enable["atUs"] if last_enable else None,
                processStartedUs=started["atUs"] if started else None)
