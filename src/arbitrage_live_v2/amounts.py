"""Reviewed live amount policy. Core 1U signal probes always keep their contract.

Every order's ``budget`` remains its maximum TOTAL cash risk. ``nominalAmount``
is the strategy rung; in principal mode it is never reduced to pay a fee.
No IO, SDK calls, secrets or shared strategy mutations live in this module.
"""

from decimal import Decimal as D, ROUND_CEILING, ROUND_FLOOR

from .common import Rejected, dec
from .pricing import fee_per_share, quote_budget

VERSION = 2
CENT = D('.01')
# Up to 200 upward half-unit roundings at the five-decimal settlement precision.
ROUNDING_BUFFER = D('.001')
MODES = {"total", "principal"}
SHARE_DECIMALS = {D(".1"): 3, D(".01"): 4, D(".005"): 5, D(".0025"): 6, D(".001"): 5, D(".0001"): 6}


def mode(config):
    value = config.get("amountMode", "total")
    if config.get("amountPolicyVersion", VERSION) != VERSION or not isinstance(value, str) or value not in MODES:
        raise Rejected("未知订单金额口径或版本，禁止新增订单")
    return value


def fee_ratio(cap, fee):
    """Maximize fee per dollar of BUY principal, not fee per signed share.

    r*p**(e-1)*(1-p)**e is decreasing for e<=1. For e>1 its peak
    is (e-1)/(2e-1). The reconciliation parser accepts prices down to 1e-6.
    A weighted average over multiple execution prices cannot exceed this bound.
    """
    rate = dec(fee['rate'], minimum=0, maximum=1)
    exponent = dec(fee['exponent'], minimum=0, maximum=10)
    if not rate or exponent == 1:
        return rate
    minimum = D('.000001')
    price = minimum if exponent < 1 else min(dec(cap), max(minimum, (exponent - 1) / (2 * exponent - 1)))
    return fee_per_share(price, rate, exponent) / price


def principal_limit(total, cap, fee):
    ratio = fee_ratio(cap, fee)
    available = dec(total) - (ROUNDING_BUFFER if ratio else 0)
    return (available / (1 + ratio)).quantize(CENT, rounding=ROUND_FLOOR)


def plan(nominal, cap, fee):
    """Keep the signed principal intact and reserve fees across eligible prices."""
    nominal, cap = dec(nominal, minimum=".01"), dec(cap)
    tick = dec(fee["tickSize"])
    if tick not in SHARE_DECIMALS:
        raise Rejected("当前价格tick不受固定SDK支持")
    cap = (cap / tick).to_integral_value(rounding=ROUND_FLOOR) * tick
    if not tick <= cap <= 1 - tick:
        raise Rejected("原策略限价没有合法FOK tick；不自动抬价")
    principal = nominal.quantize(D(".01"), rounding=ROUND_FLOOR)
    shares = (principal / cap).quantize(D(10) ** -SHARE_DECIMALS[tick], rounding=ROUND_FLOOR)
    ratio = fee_ratio(cap, fee)
    reserve = ((principal * ratio + ROUNDING_BUFFER).quantize(CENT, rounding=ROUND_CEILING)
               if ratio else D(0))
    return dict(amountPolicyVersion=VERSION, amountMode="principal", nominalAmount=str(nominal),
                principal=str(principal), shares=str(shares), feeReserve=str(reserve),
                budget=str(principal + reserve), cap=str(cap), feeIncluded=False)


def quote(levels, nominal, cap, fee, config):
    if mode(config) == "total":
        result = quote_budget(levels, nominal, cap, rate=fee["rate"], exponent=fee["exponent"])
        if result:
            # Keep the original depth test; cap only the order submitted to the SDK.
            limit = principal_limit(nominal, cap, fee)
            if limit <= 0:
                raise Rejected('含费预算不足以覆盖手续费和最小本金精度')
            result['signingPrincipal'] = str(min(dec(result['principal']), limit).quantize(CENT, rounding=ROUND_FLOOR))
            result['amountPolicyVersion'] = VERSION
        return result
    result = plan(nominal, cap, fee)
    left = dec(result["shares"])
    principal = fee_cost = worst = D(0)
    for raw_price, raw_size in sorted(levels, key=lambda x: dec(x[0])):
        price, size = dec(raw_price), dec(raw_size)
        if not (0 < price <= dec(result["cap"]) and size > 0):
            continue
        take = min(size, left)
        principal += take * price
        fee_cost += take * fee_per_share(price, dec(fee["rate"]), dec(fee["exponent"]))
        worst = price
        left -= take
        if not left:
            break
    if left or not dec(result["shares"]):
        return None
    quantity = dec(result["shares"])
    result.update(quantity=str(quantity), expectedPrincipal=str(principal), fee=str(fee_cost),
                  cost=str(principal + fee_cost), vwap=str(principal / quantity),
                  effectivePrice=str((principal + fee_cost) / quantity), worstPrice=str(worst))
    return result


def migrate(store, state):
    """Missing fields mean legacy TOTAL. Never rewrite saved orders/frozen risk."""
    from .core import run_config_hash

    changed = False
    for config in [state["config"], *(i["config"] for i in state["instances"].values())]:
        version = config.get('amountPolicyVersion', 1)
        if type(version) is not int or version not in (1, VERSION):
            raise Rejected('未知金额策略版本')
        if version == 1 or 'amountMode' not in config:
            config.setdefault("amountMode", "total")
            config["amountPolicyVersion"] = VERSION
            changed = True
        mode(config)
    if changed:
        for inst in state["instances"].values():
            previous = inst["configHash"]
            inst["configHash"] = run_config_hash(state["bundles"][inst["contentHash"]], inst["config"])
            store.event("AMOUNT_CONFIG_MIGRATED", instanceId=inst["id"], previousConfigHash=previous,
                        configHash=inst["configHash"], amountMode=mode(inst["config"]),
                        amountPolicyVersion=VERSION, preservedOrders=True)
