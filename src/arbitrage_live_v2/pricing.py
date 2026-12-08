from __future__ import annotations

from decimal import Decimal as D, ROUND_FLOOR

from .common import Rejected, dec


def fee_per_share(price: D, rate: D, exponent: D) -> D:
    # Current official platform formula; no builder fee is attached by this host.
    return rate * (price * (1 - price)) ** exponent


def quote_budget(levels, budget, cap, *, rate, exponent, step="0.01"):
    """The core's quote callback; real market metadata replaces paper's frozen fee."""
    budget, cap, step = dec(budget, minimum="0.01"), dec(cap), dec(step, minimum="0.000001")
    rate, exponent = dec(rate, minimum=0, maximum=1), dec(exponent, minimum=0, maximum=10)
    left, quantity, principal, fee, worst = budget, D(0), D(0), D(0), D(0)
    for raw_price, raw_size in sorted(levels, key=lambda x: dec(x[0])):
        price, size = dec(raw_price), dec(raw_size)
        if not (0 < price <= cap and size > 0):
            continue
        unit = fee_per_share(price, rate, exponent)
        take = (min(size, left / (price + unit)) / step).to_integral_value(rounding=ROUND_FLOOR) * step
        if take <= 0:
            continue
        quantity += take
        principal += take * price
        fee += take * unit
        left -= take * (price + unit)
        worst = price
        if left <= D("0.01"):
            break
    if left > D("0.01") or not quantity:
        return None
    return {
        k: str(v)
        for k, v in dict(
            quantity=quantity,
            principal=principal,
            fee=fee,
            cost=principal + fee,
            vwap=principal / quantity,
            effectivePrice=(principal + fee) / quantity,
            worstPrice=worst,
        ).items()
    }


def fresh(value, now, max_age=2000000):
    if not value:
        return False
    tolerance = min(500000, max(0, int(value.get("clockUncertaintyUs", 0))))
    return all(
        (-tolerance if key == "sourceUs" else 0) <= now - int(value.get(key, 0)) <= max_age
        for key in ("sourceUs", "receivedUs")
    )


def parse_fee(raw, *, received_us):
    if not isinstance(raw, dict) or "fd" not in raw or not isinstance(raw["fd"], dict):
        # An absent fee object is never interpreted as an explicit zero fee.
        raise Rejected("市场未返回明确费用参数 fd.r/fd.e")
    return dict(
        rate=str(dec(raw["fd"].get("r"), minimum=0, maximum=1)),
        exponent=str(dec(raw["fd"].get("e"), minimum=0, maximum=10)),
        tickSize=str(dec(raw.get("mts"), minimum="0.0001", maximum="0.1")),
        minOrderSize=None if raw.get("mos") is None else str(dec(raw["mos"], minimum="0.000001")),
        atUs=received_us,
        source="CLOB /clob-markets",
    )
