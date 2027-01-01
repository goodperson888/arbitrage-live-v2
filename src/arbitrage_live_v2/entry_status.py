"""Read-only explanation; shared selectors and existing execution checks are authoritative.

No probe/decide, order, network, or ledger mutation is permitted from this view.
Counts describe checklist items, never progress toward a guaranteed trade.
"""

from __future__ import annotations

import math

from .core import entry_time

VERSION = 1


def item(key, label, status, message):
    return dict(id=key, label=label, status=status, message=message)


def group(key, label, checks):
    return dict(id=key, label=label, checks=checks,
                counts={s: sum(c["status"] == s for c in checks) for s in ("passed", "unmet", "waiting")})


def build(core, state, inst, snap, now, ready, *, live_enabled, session, protected=False):
    baseline = [item(c["id"], c["label"], "passed" if c["passed"] else "unmet", c["message"])
                for c in ready["checks"] if not c.get("entryOnly")]
    result = dict(version=VERSION, atUs=now, mode="live" if live_enabled else "observe", side=None,
                  groups=[group("baseline", "账户、行情与风控", baseline)], facts=[], candidates=[],
                  lastDecision=None, available=False)
    if not inst:
        result["message"] = "尚未激活策略，等待导入并激活"
        return result
    if protected:
        result['message'] = '策略规则已加密，请核对当前状态与订单记录'
        return result
    last = inst.get("lastDecision")
    if last:
        result["lastDecision"] = dict(last, currentSession=last.get("session") == session,
                                     fresh=last.get("session") == session and last.get("mode") == result["mode"]
                                     and last.get("marketId") == (snap.get("market") or {}).get("marketId")
                                     and 0 <= now - last["atUs"] <= 5_000_000)
    try:
        core.require()
        spec = state['bundles'][inst['contentHash']]['strategy']['definition']
        _strategy(result, core.runtime_for(spec), state, inst, snap, now, ready)
    except Exception as exc:
        # Explanation failure must never alter gates or account state.
        result["groups"].append(group("strategy", "策略入场信号", [
            item("explanation", "策略判断详情", "waiting", f"详情暂不可用（{type(exc).__name__}），以实际执行判断为准")]))
        result["message"] = "详情暂不可用，请核对实盘准备检查和最近实际判断"
        return result
    result["available"] = True
    result["counts"] = {s: sum(g["counts"][s] for g in result["groups"])
                        for s in ("passed", "unmet", "waiting")}
    result["message"] = (f"{result['counts']['unmet']}项未满足，{result['counts']['waiting']}项等待或待判断；"
                         "各条件随行情变化，不表示成功概率或保证下一单成交")
    return result


def _strategy(result, runtime, state, inst, snap, now, ready):
    spec = state["bundles"][inst["contentHash"]]["strategy"]["definition"]
    account = inst["account"] if result["mode"] == "live" else inst["observer"]
    market, data, feed = snap.get("market"), snap.get("data", {}), snap["feed"]
    checks, side, features = [], None, {}
    last = result.get("lastDecision") or {}
    checks.append(item("evaluation", "执行循环最近判断", "passed" if last.get("fresh") else "waiting",
                       "本次运行、当前模式及场次的最近判断仍新鲜" if last.get("fresh") else
                       "等待本次运行在当前模式、当前场次的实际判断；旧判断不当作当前通过"))
    remaining = (market["endUs"] - now) / 1_000_000 if market else None
    t121 = spec['mode'] == 't121'
    within = bool(market and entry_time(spec, market, now))
    requirement = '需大于60秒，末60秒不入场' if t121 else f"需剩余{spec['minRemaining']}–{spec['maxRemaining']}秒"
    checks.append(item("time", "策略入场时间", "passed" if within else "waiting",
                       f"当前剩余{remaining:.1f}秒；{requirement}"
                       if market else "等待当前市场"))
    window_mode = t121 or spec["mode"] in {"window", "engulfing"}
    if market and window_mode:
        window = account.get("window")
        if t121:
            candidate, reason, features = runtime.direction(spec, market, feed, data, now, state['trail'])
            if window and window['targetStartUs'] <= now < window['expiresUs']:
                side = window['side']
                message, status = f'沿用已锁定的 {side} 窗口，新信号不改变方向', 'passed'
                if spec['horizon']:
                    result['windowExpiresUs'] = window['expiresUs']
            elif account.get('seenTrigger') == market['marketId']:
                message, status = '本场已检查且没有可用窗口，等待下一场', 'unmet'
            else:
                message = f'候选方向 {candidate}，等待执行循环确认窗口' if candidate else reason
                status = 'unmet' if features.get('ready') and not candidate else 'waiting'
        elif window and now < window["expiresUs"]:
            side = window["side"]
            message, status = f"共享核心已记录{side}窗口；到期时间见下方数据", "passed"
            result["windowExpiresUs"] = window["expiresUs"]
        else:
            candidate = runtime.trigger(spec, market, data, now)
            message = ("共享触发扫描有候选，等待执行循环记录有效窗口" if candidate
                       else "等待新的吞没信号" if spec["mode"] == "engulfing"
                       else f"等待共享核心确认精确连续{spec['threshold']}局触发")
            status = "waiting"
        checks.append(item("signal", "T121 量价信号 / 跟随窗口" if t121 else
                           "吞没信号 / 跟随窗口" if spec["mode"] == "engulfing" else "连续局数 / 跟随窗口",
                           status, message))
    elif market:
        side, reason, features = runtime.direction(spec, market, feed, data, now, state["trail"])
        data_ready = next((c["status"] == "passed" for c in result["groups"][0]["checks"] if c["id"] == "data"), False)
        checks.append(item("signal", "共享策略方向信号", "passed" if side else "unmet" if data_ready else "waiting",
                           f"共享核心当前方向为{side}" if side else reason))
    else:
        checks.append(item("signal", "共享策略方向信号", "waiting", "等待市场及策略数据"))
    idle = not account.get("position") and not account.get("pending")
    checks.append(item("idle", "当前模式无持仓或待执行意图",
                       "unmet" if account["stopped"] else "passed" if idle else "waiting",
                       "实例已停止，保留轮次与档位" if account["stopped"] else
                       "没有持仓或待执行意图" if idle else "已有持仓或意图，先核对及等待结算"))
    checks.append(item("cooldown", "结算后的策略等待期", "passed" if now >= account["availableUs"] else "waiting",
                       "策略等待期已结束；平台余额另行核对" if now >= account["availableUs"] else
                       f"等待期剩余{(account['availableUs'] - now) / 1_000_000:.1f}秒，不提前释放资金"))
    used = bool(side and market and f"{market['marketId']}|{side}" in account["attempted"])
    if t121:
        used = bool(market and account.get('lastAttempt') == market['marketId'])
    local = bool(used and within and inst.get('unsentRecheck') and result['mode'] == 'live')
    retry = (inst.get("executionRetry") or local) if result["mode"] == "live" else None
    checks.append(item("dedupe", "本场最多发送一次" if t121 else "本场同方向机会", "waiting" if retry else "unmet" if used else "passed" if side else "waiting",
                       "上次因盘口变化未发送，本场保留一次重新判断机会" if local else
                       "已产生本场意图，零成交也不补单、不升档" if used and t121 else
                       "已安排有限重试，仍受原机会截止、次数和发送校验约束" if retry else
                       f"当前{result['mode']}记录已使用本场{side}机会；不重新寻找首次信号" if used else
                       f"当前模式尚未使用本场{side}机会" if side else "方向尚未产生，去重条件待判断"))
    if not window_mode:
        first = state["probes"].get(f"{spec['id']}|{side}") if side else None
        checks.append(item("probe", "首个1U理论可成交探测", "passed" if first else "waiting",
                           "已保存首次理论探测；不是实际订单成交证明" if first else
                           "尚未记录该方向首个1U理论机会；不把真实最低份额限制混入探测"))
        if spec.get("emaMinutes"):
            checks.append(item("ema", "首次机会EMA过滤（锁定结果）",
                               "waiting" if not first else "passed" if first["allowed"] else "unmet",
                               "等待首次理论机会后锁定EMA结果" if not first else
                               "首次机会EMA通过；后来行情不覆盖首次结果" if first["allowed"] else
                               "首次机会被EMA拒绝，本场该方向不重新补找"))
        # Do not advertise a persisted, expired first opportunity as executable.
        if (first and idle and not used and not retry and first["atUs"] < state["lastTickUs"]
                and (state.get("market") or {}).get("marketId") == (market or {}).get("marketId")):
            checks.append(item("first_expired", "首次机会仍可使用", "unmet", "首次机会已过去，等待下一场原策略机会"))
    result["groups"].append(group("strategy", "策略入场信号", checks))
    result["side"] = (account.get("pending") or {}).get("side") or side
    _facts(result, spec, features)
    # Reuse the exact side-specific preview used by the execution gates.
    minimum = next((c for c in ready["checks"] if c["id"] == "minimum"), {})
    candidates = minimum.get("directions", [])
    result["candidates"] = candidates
    selected = next((p for p in candidates if p["side"] == result["side"]), None)
    result["groups"].append(group("order", "实际方向的订单条件", [
        item("selected_order", "份额、精度、本金与费用及限价内完整深度",
             "waiting" if not selected else "passed" if selected["allowed"] else "unmet",
             f"{selected['side']}：{selected['message']}" if selected else
             "等待实际方向；下方UP/DOWN是备选预检，不要求两侧同时通过")]))


def _facts(result, spec, features):
    def add(label, value):
        if value is not None and (not isinstance(value, float) or math.isfinite(value)):
            result["facts"].append(dict(label=label, value=value))

    row = features.get("indicator") or {}
    result["indicatorEndUs"] = row.get("barEndUs")
    add("模式", spec["mode"])
    if spec['mode'] == 't121':
        result['indicatorEndUs'] = features.get('barEndUs') if features.get('ready') else None
        add('触发条件', spec['name'])
        add('跟随方向', spec['action'] + '向')
        add('跟随窗口', f"{spec['horizon']} 场" if spec['horizon'] else '不限场数')
        add('连续量价分钟线 / 所需 105 根', features.get('count'))
        add('上根五分钟成交量（BTC）', features.get('volume'))
        add('报价方式', '直接核对当前档完整预算，价格严格低于 0.50')
        return
    add("已收盘指标周期（分钟）", row.get("timeframe"))
    add("ATR", row.get("atr"))
    add("确认趋势", row.get("direction"))
    add("本根真实翻转", row.get("flip"))
    add("当前Spot", (features.get("spot") or {}).get("price"))
    add("本场精确开盘价", (features.get("anchor") or {}).get("price"))
    add("共享核心距离分数", features.get("score"))
    if spec["mode"] in {"A5", "A6", "A7"}:
        add("距离阈值（取绝对值）", 1.5 if spec["mode"] == "A6" else 1)
    if spec["mode"] == "C":
        add("一分钟真实翻转", (features.get("fast") or {}).get("flip"))
