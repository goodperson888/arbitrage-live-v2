"""Frozen paper liquidity model, with host-supplied quotes supported by runtime."""
from decimal import Decimal as D, ROUND_FLOOR

SECOND = 1_000_000
FEE = D('0.07')


def buy_budget(levels, budget: D, cap: D):
    remaining, quantity, principal, fee = budget, D(0), D(0), D(0)
    worst = D(0)
    for raw_price, raw_size in sorted(levels, key=lambda r: D(str(r[0]))):
        p, size = D(str(raw_price)), D(str(raw_size))
        if not (0 < p <= cap and size > 0):
            continue
        unit_fee = FEE * p * (1 - p)
        take = (min(size, remaining / (p + unit_fee)) / D('.01')).to_integral_value(rounding=ROUND_FLOOR) * D('.01')
        if take <= 0:
            continue
        quantity += take
        principal += take * p
        fee += take * unit_fee
        remaining -= take * (p + unit_fee)
        worst = p
        if remaining <= D('.01'):
            break
    if remaining > D('.01') or quantity <= 0:
        return None
    return {key: str(value) for key, value in {
        'quantity': quantity, 'principal': principal, 'fee': fee, 'cost': principal + fee,
        'vwap': principal / quantity, 'effectivePrice': (principal + fee) / quantity,
        'worstPrice': worst}.items()}


def fresh(value: dict | None, now: int):
    tolerance = min(501_000, max(0, int((value or {}).get('clockUncertaintyUs', 0))))
    return bool(value and all((-tolerance if key == 'sourceUs' else 0) <= now - int(value.get(key, 0)) <= 2 * SECOND
                              for key in ('sourceUs', 'receivedUs')))


def price_cap(spec):
    """An exact exclusive .50 bound for strict rules; no binary epsilon."""
    return D('.499999999999999999') if spec['strictCap'] else D('.50')


def book_allowed(spec, book, now):
    if not fresh(book, now) or not book['asks']:
        return False
    prices = [D(str(x[0])) for x in book['asks'] if D(str(x[1])) > 0 and D(str(x[0])) > 0]
    if not prices:
        return False
    best = min(prices)
    return D(str(spec['askMin'])) <= best < D('.50') if spec['strictCap'] else D(str(spec['askMin'])) <= best <= D('.50')
