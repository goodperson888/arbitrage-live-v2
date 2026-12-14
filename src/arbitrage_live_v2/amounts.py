"""Reviewed live amount policy. Core 1U signal probes always keep their contract.

Every order's ``budget`` remains its maximum TOTAL cash risk. ``nominalAmount``
is the strategy rung; in principal mode it is never reduced to pay a fee.
No IO, SDK calls, secrets or shared strategy mutations live in this module.
"""

from decimal import Decimal as D, ROUND_CEILING, ROUND_FLOOR

from .common import Rejected, dec
from .pricing import fee_per_share, quote_budget

VERSION = 1
MODES = {"total", "principal"}
SHARE_DECIMALS = {D(".1"): 3, D(".01"): 4, D(".005"): 5, D(".0025"): 6, D(".001"): 5, D(".0001"): 6}


def mode(config):
    value = config.get("amountMode", "total")
    if config.get("amountPolicyVersion", VERSION) != VERSION or not isinstance(value, str) or value not in MODES:
        raise Rejected("未知订单金额口径或版本，禁止新增订单")
    return value


def plan(nominal, cap, fee):
    """Pinned SDK BUY amount, plus a conservative, cent-rounded fee reserve.

    Use unrounded amount/cap for the SDK max_spend guard. Across eligible prices
    the fee per share peaks at min(cap, .5), including caps above .5. A 1e-5
    rounding allowance (only for nonzero fees) is included before rounding up.
    The unused reserve is never charged; accounting uses confirmed fills only.
    """
    nominal, cap = dec(nominal, minimum=".01"), dec(cap)
    tick = dec(fee["tickSize"])
    if tick not in SHARE_DECIMALS:
        raise Rejected("当前价格tick不受固定SDK支持")
    cap = (cap / tick).to_integral_value(rounding=ROUND_FLOOR) * tick
    if not tick <= cap <= 1 - tick:
        raise Rejected("原策略限价没有合法FOK tick；不自动抬价")
    principal = nominal.quantize(D(".01"), rounding=ROUND_FLOOR)
    shares = (principal / cap).quantize(D(10) ** -SHARE_DECIMALS[tick], rounding=ROUND_FLOOR)
    unit = fee_per_share(min(cap, D(".5")), dec(fee["rate"], minimum=0, maximum=1),
                         dec(fee["exponent"], minimum=0, maximum=10))
    reserve = ((principal / cap * unit + D(".00001")).quantize(D(".01"), rounding=ROUND_CEILING)
               if unit else D(0))
    return dict(amountPolicyVersion=VERSION, amountMode="principal", nominalAmount=str(nominal),
                principal=str(principal), shares=str(shares), feeReserve=str(reserve),
                budget=str(principal + reserve), cap=str(cap), feeIncluded=False)


def quote(levels, nominal, cap, fee, config):
    if mode(config) == "total":
        return quote_budget(levels, nominal, cap, rate=fee["rate"], exponent=fee["exponent"])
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
        mode(config)
        if "amountMode" not in config or "amountPolicyVersion" not in config:
            config.setdefault("amountMode", "total")
            config.setdefault("amountPolicyVersion", VERSION)
            changed = True
    if changed:
        for inst in state["instances"].values():
            previous = inst["configHash"]
            inst["configHash"] = run_config_hash(state["bundles"][inst["contentHash"]], inst["config"])
            store.event("AMOUNT_CONFIG_MIGRATED", instanceId=inst["id"], previousConfigHash=previous,
                        configHash=inst["configHash"], amountMode=mode(inst["config"]),
                        amountPolicyVersion=VERSION, preservedOrders=True)
