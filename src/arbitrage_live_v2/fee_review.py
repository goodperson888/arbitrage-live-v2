"""Narrow adjudication of a settled v1 BUY whose only overrun was its fee."""
from decimal import Decimal as D, ROUND_CEILING

from . import amounts, recovery
from .common import Rejected, dec, digest, safe_error
from .pricing import fee_per_share

HALT = '真实成交超过订单预算，已停止新增交易并保留实际账目'
CONFIRM = '已核实原账户成交与扣款，复核旧版手续费'


def _fills(rows):
    result = {}
    for row in rows:
        key = row['id']
        if row['status'] != 'CONFIRMED' or not key or key in result:
            raise Rejected('存在未确认或重复成交')
        result[key] = tuple(dec(row[k], minimum=0) for k in ('quantity', 'principal', 'fee', 'price', 'worstPrice'))
    return result


def _candidate(state, order):
    key = order['id']
    if (state['halted'] != HALT or order.get('amountPolicyVersion') != 1 or order.get('amountMode') != 'principal'
            or order['status'] != 'FILLED' or order.get('feeReviewed') or not order.get('remoteId')
            or order.get('integrityIssue') or order.get('pendingSettlementIds') or dec(order['reserve'])
            or dec(order['confirmedCost']) <= dec(order['budget']) + D('.000001')):
        return None
    # The legacy halt did not carry an order ID. Never guess among multiple breaches.
    if any(o.get('integrityIssue') or (not o.get('feeReviewed') and o['id'] != key
           and dec(o['confirmedCost']) > dec(o['budget']) + D('.000001')) for o in state['orders'].values()):
        return None
    execution, signed, cap = order['execution'], order['prepared'], dec(order['cap'])
    rules = execution['rules']
    identity = recovery.identity(signed['maker'], signed['signer'])
    if (not identity or identity != order['accountIdentity'] or signed['orderType'] != 'FOK'
            or rules['orderType'] != 'FOK' or rules['side'] != 'BUY'
            or any(signed[k] != execution[k] for k in ('makerAmount', 'takerAmount'))
            or any(dec(rules[k]) != dec(order['fee'][k]) for k in ('rate', 'exponent'))
            or order['tokenId'] != order['market']['tokenByOutcome'][order['side']]):
        return None
    new = amounts.plan(order['nominalAmount'], cap, rules)
    principal = dec(new['principal'])
    legacy_unit = fee_per_share(min(cap, D('.5')), dec(rules['rate']), dec(rules['exponent']))
    legacy_fee = (principal / cap * legacy_unit + D('.00001')).quantize(D('.01'), rounding=ROUND_CEILING)
    if (not legacy_unit or dec(new['cap']) != cap or principal != dec(signed['makerAmount']) / 1000000
            or dec(new['shares']) != dec(signed['takerAmount']) / 1000000
            or dec(order['budget']) != principal + legacy_fee or dec(order['feeReserve']) != legacy_fee):
        return None
    fills = _fills(f for f in state['fills'].values() if f['orderId'] == key)
    if not fills or any(not (0 < price <= worst <= cap) or abs(q * price - p) > D('.000001')
                        for q, p, _, price, worst in fills.values()):
        return None
    quantity, paid, fee = (sum(f[i] for f in fills.values()) for i in range(3))
    pos = state['positions'][key]
    if (not 0 < paid <= principal or fee > dec(new['feeReserve']) or quantity < dec(new['shares'])
            or quantity != dec(order['confirmedQuantity']) or paid + fee != dec(order['confirmedCost'])
            or pos['orderId'] != key or quantity != dec(pos['quantity']) or dec(pos['cost']) != paid + fee
            or dec(pos['fee']) != fee or pos['side'] != order['side']):
        return None
    settled = pos['status'] == 'RESOLVED' and pos['resolution']['source'] == 'CLOB tokens.winner' and (
        pos['resolution']['conditionId'] == order['market']['conditionId'])
    fingerprint = digest(dict(order={k: v for k, v in order.items() if k != 'reconciliation'}, position=pos,
                              fills=sorted((k, *map(str, v)) for k, v in fills.items())))
    return dict(settled=settled, principal=str(paid), fee=str(fee), newBudget=new['budget'],
                excess=str(paid + fee - dec(order['budget'])), fingerprint=fingerprint)


def candidate(state, order):
    try:
        return _candidate(state, order)
    except (Rejected, KeyError, TypeError, ArithmeticError, ValueError):
        return None


def _check(engine, state, key, fingerprint):
    order = state['orders'].get(key, {})
    info = candidate(state, order)
    if engine.live_enabled or not info or not info['settled'] or info['fingerprint'] != fingerprint:
        raise Rejected('请暂停实盘并等待官方结算，订单或停机证据变化时不能解除')
    if any(recovery.obligations(state)) or state['wallet'].get('externalOrders'):
        raise Rejected('仍有未决订单或持仓，请先完成核对')
    engine._require_account(state)
    proof = engine._identity()
    recovery.require_same_account(state, proof, reviewed_order=order)
    if state.get('accountIdentity') != proof.owner:
        raise Rejected('请恢复原账户并核对余额')
    return info


def request(engine, data):
    if data.get('confirmation') != CONFIRM or not isinstance(data.get('orderId'), str):
        raise Rejected('请先核实原账户成交和资金记录')
    key = data['orderId']
    with engine.lock:
        info = _check(engine, engine.store.read(), key, data.get('fingerprint'))
        engine.enqueue('review_fee', key, review=info)
    return dict(queued=True)


def run(engine, key, info):
    try:
        with engine.lock:
            state = engine.store.read()
            _check(engine, state, key, info['fingerprint'])
            epoch = state.get('walletEpoch', 0)
        engine._reconcile_note(key, 'running', 'reviewing', '正在只读复核原账户成交和余额')
        report = engine.transport.reconcile(state['orders'][key])
        remote = _fills(report['fills'])
        if (report.get('terminal') is not True or not remote
                or dec(report['originalQuantity']) != dec(state['orders'][key]['execution']['shares'])
                or remote != _fills(f for f in state['fills'].values() if f['orderId'] == key)):
            raise Rejected('远端订单或成交明细仍有差异，保持停机')
        engine.sync_wallet()
        with engine.lock, engine.store.transaction() as state:
            _check(engine, state, key, info['fingerprint'])
            now = engine.clock()
            if (state.get('walletEpoch', 0) != epoch or not 0 <= now-state['wallet']['atUs'] <= state['config']['maxWalletAgeUs']):
                raise Rejected('账户变化或资金快照过期，请重新核对')
            state['orders'][key]['feeReviewed'] = dict(info, atUs=now, operatorConfirmed=True)
            state['halted'] = None
            engine.manual_ticket = engine.manual_authorized = None
            engine.store.event('LEGACY_FEE_REVIEWED', orderId=key, at_us=now, **info)
        engine._reconcile_note(key, 'complete', 'fee_reviewed', '旧版费用已复核，保留原成交与损益，仍为观察模式')
    except Exception as exc:
        engine._reconcile_note(key, 'failed', 'review_failed', safe_error(exc))
