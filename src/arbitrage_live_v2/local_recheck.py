"""One fresh local decision after a provably unsent intent. Never rewind a 1U probe."""

from copy import deepcopy

from . import amounts, execution_retry, liquidity_guard, order_rules
from .common import Rejected, dec
from .core import entry_time


def eligible(order):
    return bool(order and (order.get('executionPolicy') or {}).get('localBookRecheck') is True
                and order.get('localBookVeto') and order.get('attempt') == 1
                and not order.get('manualTest') and order.get('status') == 'REJECTED'
                and order.get('rejectStage') in ('SIGN_GATE_REJECTED', 'SEND_GATE_REJECTED')
                and not any(order.get(k) for k in ('remoteId', 'tradeIds', 'prepared', 'accountIdentity',
                                                  'sendLiquidity', 'submittedUs', 'rejectionCode', 'integrityIssue'))
                and not (order.get('comparisonEvidence') or {}).get('submittedUs')
                and not dec(order['confirmedCost']) and not dec(order['confirmedQuantity']))


def valid(state, inst, old, snap, now, session, core, *, order_id=None):
    a, market = inst['account'], snap.get('market')
    spec = state['bundles'][inst['contentHash']]['strategy']['definition']
    if (not eligible(old) or old['session'] != session or old['instanceId'] != inst['id']
            or old['configHash'] != inst['configHash'] or old['cycleId'] != a['cycleId']
            or old.get('entryStep') != a['step'] or not inst['config'].get('localBookRecheck')
            or a['stopped'] or a['failureStopped'] or a['position'] or a.get('gapPending')
            or (a['pending'] and (not order_id or a['pending'].get('orderId') != order_id))
            or not market or not entry_time(spec, market, now) or old['createdUs'] >= now
            or old['clockGeneration'] != snap['feed'].get('timeSync', {}).get('generation', 0)
            or old['bookGeneration'] != snap['feed'].get('bookGeneration', 0)
            or old['publicGeneration'] != snap['feed'].get('publicRecovery', {}).get('generation', 0)
            or any(market.get(k) != old['market'].get(k) for k in
                   ('marketId', 'conditionId', 'tokenByOutcome', 'startUs', 'endUs'))):
        return False
    if spec['mode'] in ('t121', 'window', 'engulfing'):
        w = a.get('window')
        if (not w or w != old['features'].get('window') or w['side'] != old['side'] or now >= w['expiresUs']):
            return False
        if spec['mode'] == 't121':
            return a.get('lastAttempt') == market['marketId']
    else:
        probe = state['probes'].get(f"{spec['id']}|{old['side']}")
        if not probe or not probe['allowed'] or probe['atUs'] != old['decisionUs']:
            return False
    if f"{market['marketId']}|{old['side']}" not in a['attempted']:
        return False
    # Reuse the execution extension's live signal checks. A thin book can recover;
    # a lost direction/EMA, expired window or changed account cannot.
    context = dict(session=old['session'], configHash=old['configHash'], cycleId=old['cycleId'],
                   step=old['entryStep'], expiresUs=market['endUs'])
    return execution_retry.validate(context, old, inst, snap, now, session, core, spec,
                                    state['trail'], order_id=order_id, check_book=False) is None


def candidate(state, inst, snap, now, session, core):
    key = inst.get('unsentRecheck')
    if not key:
        return None
    old = state['orders'].get(key)
    if not valid(state, inst, old, snap, now, session, core):
        inst.pop('unsentRecheck', None)
        return None
    return old


def inventory_pending(old, config, spec, snap, now, core):
    """Use a fresh executable quote for the original rung, never a new signal/resize."""
    book = snap['books'].get(old['side'])
    if not core.runtime.book_allowed(spec, book, now):
        return None
    try:
        rules = order_rules.constraints(snap['fee'], book, config)
        cap = order_rules.execution_cap(old['strategyCap'], rules)
        quote = amounts.quote(book['asks'], dec(old['nominalAmount']), cap, rules, config)
        if not quote:
            return None
        budget = quote.get('budget', old['nominalAmount'])
        liquidity_guard.require(book['asks'], budget, cap, snap['fee'], config, quantity=quote.get('shares'))
    except Rejected:
        return None
    return dict(market=deepcopy(snap['market']), side=old['side'], budget=old['nominalAmount'],
                cap=old['strategyCap'], decisionUs=now, dueUs=now, decisionVwap=quote['vwap'],
                features=deepcopy(old['features']))
