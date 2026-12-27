"""One projection shared by previews, API state and both send boundaries."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from decimal import Decimal as D

from .capital import LABELS, VERSION, automatic, build_plan, limits, suggestion
from .common import dec

UNRESOLVED = {"INTENT", "PREPARED", "SUBMITTING", "ACKNOWLEDGED", "PARTIAL", "UNKNOWN", "CANCEL_REQUESTED"}


def reserved(state, instance_id=None):
    return sum(
        (
            max(D(0), dec(o["reserve"]))
            for o in state["orders"].values()
            if o["status"] in UNRESOLVED and (instance_id is None or o["instanceId"] == instance_id)
        ),
        D(0),
    )


def position_cost(state, *, instance_id=None, order_id=None):
    return sum(
        (
            dec(p["cost"])
            for p in state["positions"].values()
            if p["status"] == "OPEN"
            and (instance_id is None or p["instanceId"] == instance_id)
            and (order_id is None or p["orderId"] == order_id)
        ),
        D(0),
    )


def effective_config(state, inst):
    cfg = dict(inst["config"])
    peak = state.get('autoCapitalPeak', '0')
    instance_limits, global_limits = limits(cfg, peak), limits(state['config'], peak)
    for key in LABELS:
        cfg[key] = str(min(dec(instance_limits[key]), dec(global_limits[key])))
    return cfg


def project(state, inst, now, budget, *, order_id=None):
    cfg, account = effective_config(state, inst), inst["account"]
    budget = dec(budget, minimum=0)
    freeze, held = reserved(state), position_cost(state)
    own = state["orders"].get(order_id, {}) if order_id else {}
    own_freeze = dec(own.get("reserve", "0")) if own.get("status") in UNRESOLVED else D(0)
    own_held = position_cost(state, order_id=order_id) if order_id else D(0)
    # A partial fill replaces its reserve with position cost. Replace the whole
    # candidate's already-accounted risk, rather than charging its budget twice.
    incremental = max(D(0), budget - own_freeze - own_held)
    exposure = freeze + held
    projected = exposure + incremental
    utc = datetime.fromtimestamp(now / 1000000, timezone.utc)
    day = utc.date().isoformat()
    daily = dec(state["daily"].get(day, "0"))
    pnl, peak = dec(state["pnl"]), dec(state["peakEquity"])
    drawdown = max(D(0), peak - pnl)
    daily_loss, projected_dd = max(D(0), -daily + projected), drawdown + projected
    instance_available = dec(account["cash"]) - reserved(state, inst["id"]) + own_freeze
    # Realized gains and unredeemed payouts never silently raise the allocation.
    pool = dec(cfg["allocation"]) + min(D(0), pnl)
    wallet = state["wallet"]
    balance = None if wallet["balance"] is None else dec(wallet["balance"])
    allowance = None if wallet["allowance"] is None else dec(wallet["allowance"])
    platform_available = (
        None
        if balance is None or allowance is None
        else max(D(0), min(balance, allowance) - freeze + own_freeze)
    )
    issues = []
    checks = [
        ("maxOrder", budget),
        ("maxExposure", projected),
        ("maxDailyLoss", daily_loss),
        ("maxDrawdown", projected_dd),
        ("allocation", projected - min(D(0), pnl)),
    ]
    for field, value in checks:
        if value > dec(cfg[field]):
            issues.append(
                dict(
                    field=field,
                    projected=str(value),
                    limit=cfg[field],
                    message=f"{LABELS[field]}投影 {value}U 超过上限 {cfg[field]}U（含未结风险及本单全损）",
                )
            )
    if max(D(0), budget - own_held) > instance_available:
        issues.append(dict(field="instanceCash", message="超过实例可分配资金；保留当前档位和未完成轮次"))
    if platform_available is not None and max(D(0), budget - own_held) > platform_available:
        issues.append(dict(field="wallet", message="已核对可用资金或授权额度不足；待赎回权益不作可用现金"))
    wallet_fresh = (
        balance is not None and allowance is not None and wallet["atUs"] > 0
        and 0 <= now - wallet["atUs"] <= cfg["maxWalletAgeUs"] and not wallet.get('externalOrders')
    )
    if automatic(cfg) and not wallet_fresh:
        issues = [dict(field='wallet', message='自动分档等待重新核对余额、授权及外部挂单')]
    return dict(
        walletFresh=wallet_fresh,
        version=VERSION,
        candidateBudget=str(budget),
        incrementalRisk=str(incremental),
        ownExposure=str(own_freeze + own_held),
        reserve=str(freeze),
        positionRisk=str(held),
        exposure=str(exposure),
        projectedExposure=str(projected),
        dailyPnl=str(daily),
        totalPnl=str(pnl),
        drawdown=str(drawdown),
        projectedDailyLoss=str(daily_loss),
        projectedDrawdown=str(projected_dd),
        allocation=cfg["allocation"],
        globalRemaining=str(max(D(0), pool - exposure)),
        instanceBookCash=account["cash"],
        instanceAvailable=str(max(D(0), instance_available)),
        platformBalance=None if balance is None else str(balance),
        allowance=None if allowance is None else str(allowance),
        platformAvailable=None if platform_available is None else str(platform_available),
        receivable=state.get("payoutReceivable", "0"),
        receivableMeaning="赢单结算应收，到账/赎回未经链上核验；不加入可用余额",
        dayUtc=day,
        dayStartBeijing=utc.replace(hour=0, minute=0, second=0, microsecond=0)
        .astimezone(timezone(timedelta(hours=8)))
        .isoformat(),
        dayEndBeijing=(utc.replace(hour=0, minute=0, second=0, microsecond=0) + timedelta(days=1))
        .astimezone(timezone(timedelta(hours=8)))
        .isoformat(),
        issues=issues,
        allowed=not issues,
        definition="当日净已实现损益与历史已实现高点，分别扣除所有未结成本/冻结及本单全损；等于上限可，超过即拒绝",
    )


def report(state, inst, bundle, now, *, fee=None, cap=None):
    inst = dict(inst, config=effective_config(state, inst))
    plan = build_plan(bundle, inst["config"], inst["account"], fee=fee, cap=cap)
    account = inst["account"]
    pending_id = (account.get("pending") or {}).get("orderId") or account.get("position")
    committed = state["orders"].get(pending_id) or {}
    projection = project(state, inst, now, committed.get("budget", plan["nextBudget"]), order_id=pending_id)
    base_projection = project(state, inst, now, "0", order_id=pending_id)
    waiting = bool(account.get("pending") or account.get("position"))
    coverage, cumulative, blocked = None, D(0), []
    auto = automatic(inst['config'])
    platform_level = stop = None
    covered_budget = D(0)
    if not waiting and not plan['failureStopped'] and plan['amountsReady'] and projection['walletFresh']:
        platform_level = plan['currentStep']
        remaining = dec(projection['platformAvailable'])
        for row in plan['levels'][plan['currentStep']:]:
            remaining -= dec(row['budget'])
            if remaining < 0:
                break
            platform_level = row['level']
    if not waiting and not plan["failureStopped"] and plan["amountsReady"] and (not auto or projection['walletFresh']):
        coverage = plan["currentStep"]
        for row in plan["levels"][plan["currentStep"] :]:
            cumulative += dec(row["budget"])
            check = project(state, inst, now, cumulative)
            # The cumulative amount models sequential losses, not a simultaneous
            # large order. Only the current row uses single-order/exposure caps.
            reasons = [i for i in check["issues"] if i["field"] not in {"maxOrder", "maxExposure"}]
            for key, value in (
                ("maxOrder", dec(row["budget"])),
                ("maxExposure", dec(base_projection["exposure"]) + dec(row["budget"])),
            ):
                if value > dec(inst["config"][key]):
                    reasons.append(dict(field=key, message=f"{LABELS[key]}上限不足第{row['level']}档"))
            if reasons:
                blocked = reasons
                wallet_gap = (max(D(0), cumulative - dec(projection['platformAvailable']))
                              if projection['walletFresh'] else None)
                stop = dict(level=row['level'], budget=row['budget'], required=str(cumulative),
                            shortfall=str(wallet_gap) if wallet_gap is not None else None,
                            reason=next((r['message'] for r in reasons if r['field']=='wallet'),
                                        reasons[0]['message']) if wallet_gap else reasons[0]['message'])
                break
            coverage = row["level"]
            covered_budget = cumulative
    suggested = suggestion(plan, inst["config"], base_projection, committed_current=waiting)
    suggestion_available = plan["amountsReady"] and all(dec(suggested[key]) <= 1000000 for key in LABELS)
    return dict(
        suggestionAvailable=suggestion_available,
        suggestionUnavailableReason=None
        if suggestion_available
        else ("等待新鲜费用与合法tick后才能预填含手续费的完整计划" if not plan["amountsReady"] else
              "完整计划所需额度超过本机配置允许范围100万U；请审阅首档或选择自定义提前停止"),
        plan=plan,
        projection=projection,
        capitalMode=inst['config'].get('capitalMode', 'custom'),
        effectiveLimits={k: inst['config'][k] for k in LABELS},
        platformThroughLevel=platform_level,
        coverageWorst=str(covered_budget) if coverage is not None else None,
        coverageThroughLevel=coverage,
        coverageStop=stop,
        coverageBlocked=blocked,
        coverageWaiting=waiting,
        coverageMeaning="假设后续全损且仍在当前UTC日；账户余额为当前快照，不保证未来可成交",
        suggestedConfig=suggested,
        cycle=dict(
            id=account.get("cycleId"),
            invested=account.get("cycleInvested", "0"),
            fees=account.get("cycleFees", "0"),
            pnl=account["cyclePnl"],
            trades=account["cycleTrades"],
            completedPnl=account["completedPnl"],
            totalPnl=account["pnl"],
            negativeWinCycles=account["negativeWinCycles"],
            receiptsIncluded=False,
        ),
    )
