"""Pure, fee-inclusive capital plans. These numbers never authorize an order."""

from __future__ import annotations

from decimal import Decimal as D, ROUND_CEILING

from .common import Rejected, dec
from .liquidity_guard import CONFIG_FIELDS, DEFAULT_USAGE_PCT, VERSION as EXECUTION_VERSION, normalize_options, policy

VERSION = 2
LIMITS = ("allocation", "maxOrder", "maxExposure", "maxDailyLoss", "maxDrawdown")
LABELS = dict(
    allocation="全局分配资金",
    maxOrder="单笔预算",
    maxExposure="总风险敞口",
    maxDailyLoss="UTC当日净亏损",
    maxDrawdown="已实现高点回撤",
)


def normalize_config(current, changes):
    if not isinstance(changes, dict) or set(changes) - {*LIMITS, "baseAmount", "capitalMode", *CONFIG_FIELDS}:
        raise Rejected("配置包含未知字段")
    result = normalize_options(current, changes)
    for key, value in changes.items():
        if key in CONFIG_FIELDS:
            continue
        elif key == "capitalMode":
            if value not in {"custom", "full"}:
                raise Rejected("资金方案必须为完整计划或自定义限额")
            result[key] = value
        else:
            result[key] = (
                None
                if key == "baseAmount" and value in (None, "")
                else str(dec(value, minimum="0.01", maximum="1000000"))
            )
    result.setdefault("capitalMode", "custom")
    result.setdefault("maxDepthUsagePct", DEFAULT_USAGE_PCT)
    result["executionPolicyVersion"] = EXECUTION_VERSION
    policy(result)
    result["riskVersion"] = VERSION
    if any(dec(result[key]) > dec(result["allocation"]) for key in ("maxOrder", "maxExposure")):
        raise Rejected("单笔和总敞口上限不能超过分配资金上限")
    return result


def build_plan(bundle, config, account=None):
    sizing, account = bundle["sizing"], account or {}
    base = dec(config.get("baseAmount") or sizing["baseAmount"])
    count, multiplier = sizing["maxLevels"], dec(sizing["multiplier"])
    step = int(account.get("step", 0))
    rows, total = [], D(0)
    for k in range(count):
        amount = base * multiplier**k
        total += amount
        requirements = dict(
            allocation=total, maxOrder=amount, maxExposure=amount, maxDailyLoss=total, maxDrawdown=total
        )
        blocked = [key for key, value in requirements.items() if value > dec(config[key])]
        rows.append(
            dict(
                level=k + 1,
                step=k,
                budget=str(amount),
                cumulative=str(total),
                blockingFields=blocked,
                blockingLabels=[LABELS[k] for k in blocked],
            )
        )
    remaining = sum((dec(row["budget"]) for row in rows if row["step"] >= step), D(0))
    failed = bool(account.get("failureStopped"))
    first = next((row["level"] for row in rows if row["blockingFields"]), None)
    conflicts = []
    for key in LIMITS:
        hit = next((r for r in rows if key in r["blockingFields"]), None)
        if hit:
            conflicts.append(
                dict(
                    field=key,
                    label=LABELS[key],
                    firstBlockedLevel=hit["level"],
                    message=f"{LABELS[key]}上限 {config[key]}U 将在第{hit['level']}档阻断",
                )
            )
    next_budget = base * multiplier**step if 0 <= step < count and not failed else D(0)
    return dict(
        version=VERSION,
        mode=sizing["mode"],
        baseAmount=str(base),
        multiplier=str(multiplier),
        maxLevels=count,
        feeIncluded=True,
        levels=rows,
        maxOrder=str(base * multiplier ** (count - 1)),
        fullRound=str(total),
        currentStep=step,
        currentLevel=None if failed else step + 1,
        nextBudget=str(next_budget),
        remainingWorst=str(remaining if not failed else D(0)),
        fullCompatible=not conflicts,
        conflicts=conflicts,
        firstBlockedLevel=first,
        coveredLevels=(first - 1) if first else count,
        failureStopped=failed,
        meaning="全部预算含费用；完整计划仅表示限额兼容，不保证余额、流动性或网络可走完",
    )


def suggestion(plan, config, projection, *, committed_current=False):
    """An explicit draft only. The caller must not save or activate this result."""
    full, largest = dec(plan["fullRound"]), dec(plan["maxOrder"])
    remaining = max(D(0), dec(plan["remainingWorst"]) - (dec(plan["nextBudget"]) if committed_current else 0))
    other_exposure = max(D(0), dec(projection["exposure"]) - dec(projection.get("ownExposure", "0")))
    needs = dict(
        allocation=max(
            full, remaining + dec(projection["exposure"]) + max(D(0), -dec(projection["totalPnl"]))
        ),
        maxOrder=largest,
        maxExposure=max(largest + other_exposure, dec(projection["exposure"])),
        maxDailyLoss=max(full, -dec(projection["dailyPnl"]) + dec(projection["exposure"]) + remaining),
        maxDrawdown=max(full, dec(projection["drawdown"]) + dec(projection["exposure"]) + remaining),
    )
    needs["allocation"] = max(
        needs["allocation"], needs["maxExposure"], dec(config["maxOrder"]), dec(config["maxExposure"])
    )
    return dict(
        baseAmount=config.get("baseAmount"),
        capitalMode="full",
        **{
            key: str(max(dec(config[key]), amount).quantize(D(".01"), rounding=ROUND_CEILING))
            for key, amount in needs.items()
        },
    )
