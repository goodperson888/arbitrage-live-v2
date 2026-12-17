"""Permit a short, revocable break in the market stream only after entry is impossible."""

from .pricing import fresh
from .store import OPEN_ORDERS

SECOND = 1_000_000


def standby_reason(state, snapshot, now, *, live):
    # A missing field in an older ledger must never interrupt the decision loop.
    try:
        return _reason(state, snapshot, now, live=live)
    except (AttributeError, KeyError, TypeError, ValueError):
        return None


def _reason(state, snapshot, now, *, live):
    market = snapshot.get('market')
    inst = state['instances'].get(state.get('active'))
    if (not live or not inst or not market or state.get('bookSavings', True) is not True
            or state.get('halted') or inst.get('executionRetry')
            or snapshot['feed'].get('publicRecovery', {}).get('awaitingEvidence')
            or snapshot['feed'].get('timeSync', {}).get('status') != 'synced'):
        return None
    remaining = market['endUs'] - now
    if remaining <= 0 or now < market['startUs']:
        return None
    spec = state['bundles'][inst['contentHash']]['strategy']['definition']
    account = inst['account']
    if spec.get('gapReset') is not False or account.get('pending'):
        return None
    if any(order['status'] in OPEN_ORDERS for order in state['orders'].values()):
        return None
    # Do not let a planned break conceal a real outage or interrupt a retry.
    if not all(fresh(snapshot['books'].get(side), now) for side in ('UP', 'DOWN')):
        return None
    key = account.get('position')
    if key:
        pos, order = state['positions'].get(key), state['orders'].get(key)
        if (pos and order and pos['status'] == 'OPEN' and order['status'] == 'FILLED'
                and not order.get('manualTest') and not order.get('integrityIssue')
                and pos['instanceId'] == order['instanceId'] == inst['id'] and pos['orderId'] == key
                and all(pos['market'][k] == order['market'][k] == market[k]
                        for k in ('marketId', 'conditionId', 'endUs'))):
            return 'filled'
        return None
    # The entry window includes its final second. Leave two extra seconds for
    # clock correction. Never use signal distance or a predicted entry time.
    if remaining + 2 * SECOND < spec['minRemaining'] * SECOND:
        return 'window_closed'
    return None
