"""Pure, fee-inclusive capital plans. These numbers never authorize an order."""

from __future__ import annotations

from decimal import Decimal as D, ROUND_CEILING, ROUND_FLOOR

from .common import Rejected, dec
from . import amounts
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
    if not isinstance(changes, dict) or set(changes) - {*LIMITS, "baseAmount", "capitalMode", "amountMode", *CONFIG_FIELDS}:
        raise Rejected("配置包含未知字段")
    # Older clients send bare numeric limits. Never ignore an explicit hard cap.
    if set(changes).intersection(LIMITS):
        if changes.get('capitalMode') == 'auto':
            raise Rejected('自动分档不接受手填硬限额，请选择自定义硬限额')
        if current.get('capitalMode') == 'auto' and 'capitalMode' not in changes:
            changes = dict(changes, capitalMode='custom')
    result = normalize_options(current, changes)
    for key, value in changes.items():
        if key in CONFIG_FIELDS:
            continue
        elif key == "amountMode":
            amounts.mode(dict(amountMode=value))
            result[key] = value
        elif key == "capitalMode":
            if not isinstance(value, str) or value not in {"auto", "custom", "full"}:
                raise Rejected("资金方案必须为自动分档、自定义硬限额或完整计划")
            result[key] = value
        else:
            result[key] = (
                None
                if key == "baseAmount" and value in (None, "")
                else str(dec(value, minimum="0.01", maximum="1000000"))
            )
    result.setdefault("capitalMode", "custom")
    result.setdefault("amountMode", "total")
    result["amountPolicyVersion"] = amounts.VERSION
    amounts.mode(result)
    result.setdefault("maxDepthUsagePct", DEFAULT_USAGE_PCT)
    result["executionPolicyVersion"] = EXECUTION_VERSION
    policy(result)
    result["riskVersion"] = VERSION
    if any(dec(result[key]) > dec(result["allocation"]) for key in ("maxOrder", "maxExposure")):
        raise Rejected("单笔和总敞口上限不能超过分配资金上限")
    return result


def automatic(config):
    return config.get('capitalMode') == 'auto'


def refresh_funding(state, inst, now):
    """Use actual verified collateral only. A loss must not shrink a cumulative limit twice."""
    peak = dec(state.get('autoCapitalPeak', '0'), minimum=0, maximum=1000000)
    wallet = state['wallet']
    if (wallet.get('externalOrders') or not wallet.get('atUs')
            or not 0 <= now - wallet['atUs'] <= state['config']['maxWalletAgeUs']
            or wallet.get('balance') is None or wallet.get('allowance') is None):
        return False
    verified = min(dec(wallet['balance'], minimum=0), dec(wallet['allowance'], minimum=0), D(1000000))
    verified = verified.quantize(D('.01'), rounding=ROUND_FLOOR)
    # The wallet is already net of settled losses. Normalize the ceiling to the
    # same equity high as the drawdown check. A deposit after losses then counts
    # once, and can never substitute for a fresh wallet at either send boundary.
    drawdown = max(D(0), dec(state['peakEquity']) - dec(state['pnl']))
    basis = min(D(1000000), verified + drawdown)
    ceiling = max(peak, basis.quantize(D('.01'), rounding=ROUND_FLOOR))
    state['autoCapitalPeak'] = str(ceiling)
    # Settlement already credits payouts to book cash. Only the part exceeding
    # that cash is new funding, even when a win takes the wallet to a new high.
    if inst and automatic(inst['config']):
        account = inst['account']
        additional = verified - dec(account['cash'])
        if additional > 0:
            account['cash'] = str(verified)
            account['fundedAllocation'] = str(dec(account['fundedAllocation']) + additional)
            return True
    return ceiling > peak


def limits(config, peak):
    # The five saved manual values are dormant in auto mode, available if switching back.
    if automatic(config):
        return dict.fromkeys(LIMITS, str(peak))
    return {k: config[k] for k in LIMITS}


def rebase(inst, config):
    """Change only the allocation component; retain actual debits, payouts and round state."""
    if automatic(config) and automatic(inst['config']):
        return
    allocation = '0' if automatic(config) else config['allocation']
    for account in (inst['account'], inst['observer']):
        old = dec(account.get('fundedAllocation', inst['config']['allocation']))
        account['cash'] = str(dec(account['cash']) + dec(allocation) - old)
        account['fundedAllocation'] = str(allocation)


def build_plan(bundle, config, account=None, *, fee=None, cap=None):
    sizing, account = bundle["sizing"], account or {}
    base = dec(config.get("baseAmount") or sizing["baseAmount"])
    count, multiplier = sizing["maxLevels"], dec(sizing["multiplier"])
    step = int(account.get("step", 0))
    principal_mode = amounts.mode(config) == "principal"
    ready = not principal_mode or bool(fee and cap)
    if principal_mode and ready:
        try:
            amounts.plan(base, cap, fee)
        except (Rejected, KeyError, TypeError):
            ready = False
    rows, total, principal_total, fee_total = [], D(0), D(0), D(0)
    for k in range(count):
        amount = base * multiplier**k
        detail = amounts.plan(amount, cap, fee) if principal_mode and ready else {}
        nominal = amount
        principal = nominal.quantize(D(".01"), rounding=ROUND_FLOOR) if principal_mode else nominal
        amount = dec(detail.get("budget", principal))
        principal_total += principal
        fee_total += dec(detail.get("feeReserve", "0"))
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
                nominalAmount=str(nominal),
                principal=str(principal) if principal_mode else None,
                feeReserve=detail.get("feeReserve"),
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
    if not ready:
        conflicts.append(dict(field="fee", label="手续费预留", firstBlockedLevel=1,
                              message="缺少新鲜费率或合法tick，金额仅为本金下界；完整资金计划尚不可确认"))
    next_amount = base * multiplier**step if 0 <= step < count and not failed else D(0)
    next_budget = dec(rows[step]["budget"]) if 0 <= step < count and not failed else D(0)
    return dict(
        version=VERSION,
        mode=sizing["mode"],
        baseAmount=str(base),
        multiplier=str(multiplier),
        maxLevels=count,
        feeIncluded=not principal_mode,
        amountMode=amounts.mode(config),
        amountPolicyVersion=amounts.VERSION,
        amountsReady=ready,
        principalRound=str(principal_total),
        feeReserveRound=str(fee_total) if ready and principal_mode else None,
        levels=rows,
        maxOrder=rows[-1]["budget"],
        fullRound=str(total),
        currentStep=step,
        currentLevel=None if failed else step + 1,
        nextBudget=str(next_budget),
        nextAmount=str(next_amount),
        nextPrincipal=rows[step]["principal"] if 0 <= step < count and not failed else "0",
        nextFeeReserve=rows[step]["feeReserve"] if 0 <= step < count and not failed else "0",
        remainingWorst=str(remaining if not failed else D(0)),
        fullCompatible=not conflicts,
        conflicts=conflicts,
        firstBlockedLevel=first if ready else 1,
        coveredLevels=((first - 1) if first else count) if ready else 0,
        failureStopped=failed,
        meaning=("各档为签名本金上限，手续费另留，总风险上限包含两者；最终份额按本金/限价取整，"
                 "成交价格更低时实际本金可能更少，不花掉剩余金额追买。手续费预留按当前费率与限价保守向上取分，"
                 "实际仅扣确认成交及费用，费率变化会重新检查。" if principal_mode else "全部预算含费用。")
                + "完整计划仅表示限额兼容，不保证余额、流动性或网络可走完",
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
        amountMode=amounts.mode(config),
        capitalMode="full",
        **{
            key: str(max(dec(config[key]), amount).quantize(D(".01"), rounding=ROUND_CEILING))
            for key, amount in needs.items()
        },
    )
