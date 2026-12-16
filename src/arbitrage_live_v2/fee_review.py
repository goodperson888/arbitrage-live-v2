"""Narrow adjudication of a settled v1 BUY whose only overrun was its fee."""
from decimal import Decimal as D, ROUND_CEILING
import re

from . import runtime_errors
from . import account_health, amounts, recovery, review_diagnostics
from .common import Rejected, dec, digest, safe_error
from .pricing import fee_per_share
from .review_diagnostics import ReviewConflict

HALT = '真实成交超过订单预算，已停止新增交易并保留实际账目'
CONFIRM = '已核实原账户成交与扣款，复核旧版手续费'


# Legacy price × size can have a decimal tail. This absolute bound is a
# millionth of one encoded 1e-6 U unit, applied once to the whole order.
LEGACY_PRINCIPAL_TAIL = D('1e-12')


def _fills(rows):
    result = {}
    for row in rows:
        key = row['id']
        if row['status'] != 'CONFIRMED' or not key or key in result:
            raise Rejected('存在未确认或重复成交')
        result[key] = tuple(dec(row[k], minimum=0) for k in ('quantity', 'principal', 'fee', 'price', 'worstPrice'))
    return result


class _Blocked(Exception):
    def __init__(self, code, message):
        self.issue = dict(code=code, message=message)


def _candidate(state, order):
    key = order['id']
    if (state['halted'] != HALT or order.get('feeReviewed')
            or dec(order['confirmedCost']) <= dec(order['budget']) + D('.000001')):
        return None
    if order.get('amountPolicyVersion') != 1 or order.get('amountMode') != 'principal':
        raise _Blocked('policy', '本单不属于旧版另计手续费的本金订单，不能按旧版手续费解除停机。')
    if order['status'] != 'FILLED' or order.get('pendingSettlementIds') or dec(order['reserve']):
        raise _Blocked('pending', '本单尚未全部确认或仍有冻结，请先核对未决订单。')
    if not order.get('remoteId'):
        raise _Blocked('remote', '缺少平台订单编号，无法核对原成交。')
    # The legacy halt did not carry an order ID. Never guess among multiple breaches.
    if any(o.get('integrityIssue') or (not o.get('feeReviewed') and o['id'] != key
           and dec(o['confirmedCost']) > dec(o['budget']) + D('.000001')) for o in state['orders'].values()):
        raise _Blocked('conflict', '有其他超预算记录或成交异常，无法确定唯一停机原因。')
    execution, signed, cap = order['execution'], order['prepared'], dec(order['cap'])
    rules = execution['rules']
    identity = recovery.identity(signed['maker'], signed['signer'])
    if not identity or identity != order['accountIdentity']:
        raise _Blocked('identity', '原签名与订单账户指纹不一致或缺失。')
    if (signed['orderType'] != 'FOK' or rules['orderType'] != 'FOK' or rules['side'] != 'BUY'
            or order['tokenId'] != order['market']['tokenByOutcome'][order['side']]):
        raise _Blocked('market', '无法确认原单为对应市场和方向的 FOK 买单。')
    if any(signed[k] != execution[k] for k in ('makerAmount', 'takerAmount')):
        raise _Blocked('signature', '原签名的金额或份额与下单记录不一致。')
    if any(dec(rules[k]) != dec(order['fee'][k]) for k in ('rate', 'exponent')):
        raise _Blocked('rate', '下单与成交记账使用的费率或指数不一致。')
    new = amounts.plan(order['nominalAmount'], cap, rules)
    principal = dec(new['principal'])
    legacy_unit = fee_per_share(min(cap, D('.5')), dec(rules['rate']), dec(rules['exponent']))
    legacy_fee = (principal / cap * legacy_unit + D('.00001')).quantize(D('.01'), rounding=ROUND_CEILING)
    if (not legacy_unit or dec(new['cap']) != cap or principal != dec(signed['makerAmount']) / 1000000
            or dec(new['shares']) != dec(signed['takerAmount']) / 1000000
            or dec(order['budget']) != principal + legacy_fee or dec(order['feeReserve']) != legacy_fee):
        raise _Blocked('plan', '按原限价和费率重算的本金、份额或手续费预留与订单不一致。')
    fills = _fills(f for f in state['fills'].values() if f['orderId'] == key)
    if not fills:
        raise _Blocked('fills', '本地缺少这笔订单的确认成交明细。')
    if any(not (0 < price <= worst <= cap) or abs(q * price - p) > D('.000001')
           for q, p, _, price, worst in fills.values()):
        raise _Blocked('price', '成交价格超过限价，或成交金额与数量、价格不一致。')
    quantity, paid, fee = (sum(f[i] for f in fills.values()) for i in range(3))
    pos = state['positions'][key]
    # Only the historical eligibility check gets a tolerance. Keep original
    # values for cost, audit, holdings and exact remote fill comparison.
    if paid <= 0 or paid - principal > LEGACY_PRINCIPAL_TAIL:
        raise _Blocked('principal', f'成交明细本金 {paid} U 不在签名本金 {principal} U 范围内，不能认定仅手续费超额。')
    if fee <= legacy_fee:
        raise _Blocked('fee', '记账手续费未超过原预留，无法按手续费超额复核。')
    if fee > dec(new['feeReserve']):
        raise _Blocked('fee', f'记账手续费 {fee} U 超过重新计算的预留 {new["feeReserve"]} U。')
    if (quantity < dec(new['shares']) or quantity != dec(order['confirmedQuantity'])
            or paid + fee != dec(order['confirmedCost'])):
        raise _Blocked('totals', '成交明细合计与订单确认份额、成本或整单要求不一致。')
    if (pos['orderId'] != key or quantity != dec(pos['quantity']) or dec(pos['cost']) != paid + fee
            or dec(pos['fee']) != fee or pos['side'] != order['side']):
        raise _Blocked('position', '持仓与成交明细的方向、数量、费用或成本不一致。')
    settled = pos['status'] == 'RESOLVED' and pos['resolution']['source'] == 'CLOB tokens.winner' and (
        pos['resolution']['conditionId'] == order['market']['conditionId'])
    if not settled and pos['status'] != 'OPEN':
        raise _Blocked('resolution', '持仓已结束，但无法核验原市场的官方结算来源。')
    fingerprint = digest(dict(order={k: v for k, v in order.items() if k != 'reconciliation'}, position=pos,
                              fills=sorted((k, *map(str, v)) for k, v in fills.items()),
                              references=sorted((k, f.get('transactionHash')) for k, f in state['fills'].items()
                                                if f['orderId'] == key)))
    return dict(settled=settled, principal=str(paid), fee=str(fee), newBudget=new['budget'],
                principalTail=str(max(D(0), paid - principal)),
                excess=str(paid + fee - dec(order['budget'])), fingerprint=fingerprint)


def assessment(state, order):
    """Return either a review ticket, a safe explanation, or neither for unrelated orders."""
    if state.get('halted') != HALT or order.get('feeReviewed'):
        return None, None
    try:
        return _candidate(state, order), None
    except _Blocked as exc:
        return None, exc.issue
    except (KeyError, TypeError, ArithmeticError, ValueError, AttributeError):
        # Never surface raw exception data, wallet fields or identifiers.
        return None, dict(code='evidence', message='原订单、成交或持仓证据缺失或格式异常。')


def candidate(state, order):
    return assessment(state, order)[0]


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
        job = engine.jobs.get('review_fee:' + key)
        if job and not job.done():
            raise Rejected('本单正在复核，请等待结果')
        # The worker acquires the same lock before starting. Only display queued
        # after submission succeeds, and before it can record the result.
        engine.enqueue('review_fee', key, review=info)
        engine._reconcile_note(key, 'queued', 'fee_review_queued', review_diagnostics.LABELS['fee_review_queued'])
    return dict(queued=True)


def _cross_check(engine, state, order, local):
    account_health.mark_step('settlement')
    key = order['id']
    pos = state['positions'][key]
    winner = pos['resolution']['winner']
    won = winner == order['side']
    payout = dec(pos['quantity']) if won else D(0)
    if (winner not in ('UP', 'DOWN') or pos['won'] is not won or dec(pos['payout']) != payout
            or dec(pos['pnl']) != payout - dec(pos['cost'])
            or pos['market']['conditionId'] != order['market']['conditionId']
            or pos['market']['marketId'] != order['market']['marketId']):
        raise ReviewConflict('resolution')
    if not local or any(not isinstance(i, str) or not i.strip() or
                        state['fills'].get(order['remoteId'] + ':' + i) != f for i, f in local.items()):
        raise ReviewConflict('link')
    rows = engine.transport.fee_trade_evidence(order, set(local))
    account_health.mark_step('fills_check')
    if not rows or _fills(rows) != _fills(local.values()):
        raise ReviewConflict('fill')
    if any(local[row['id']].get('transactionHash') and
           local[row['id']]['transactionHash'] != row.get('transactionHash') for row in rows):
        raise ReviewConflict('transaction')


def run(engine, key, info):
    token = account_health.review_step.set('precheck')
    evidence = {}
    try:
        with engine.lock:
            state = engine.store.read()
            _check(engine, state, key, info['fingerprint'])
            epoch = state.get('walletEpoch', 0)
        engine._reconcile_note(key, 'running', 'fee_review_running', review_diagnostics.LABELS['fee_review_running'])
        account_health.mark_step('lookup')
        order = state['orders'][key]
        local = {f['id']: f for f in state['fills'].values() if f['orderId'] == key}
        if hasattr(type(engine.transport), 'lookup_fee_order'):
            if not re.fullmatch(r'0x[0-9a-fA-F]{64}', order['remoteId']):
                raise ReviewConflict('order_hash')
            source, report = engine.transport.lookup_fee_order(order)
        else:
            source, report = 'original', engine.transport.reconcile(order)
        if source in review_diagnostics.LOOKUP:
            evidence['orderLookup'] = source
            progress = review_diagnostics.public(dict(code='fee_review_running', **evidence))
            engine._reconcile_note(key, 'running', **progress)
            _cross_check(engine, state, order, local)
        else:
            account_health.mark_step('fills_check')
            remote = _fills(report['fills'])
            if (report.get('terminal') is not True or not remote
                    or dec(report['originalQuantity']) != dec(order['execution']['shares'])
                    or remote != _fills(local.values())):
                raise Rejected('远端订单或成交明细仍有差异，保持停机')
        account_health.mark_step('wallet')
        sample = engine.sync_wallet()
        account_health.mark_step('finalize')
        with engine.lock, engine.store.transaction() as state:
            _check(engine, state, key, info['fingerprint'])
            now = engine.clock()
            if (state.get('walletEpoch', 0) != epoch or not sample['atUs']
                    or not 0 <= now-sample['atUs'] <= state['config']['maxWalletAgeUs']
                    or any(sample[k] != state['wallet'][k] for k in ('atUs', 'balance', 'allowance'))):
                raise ReviewConflict('snapshot')
            state['orders'][key]['feeReviewed'] = dict(info, atUs=now, operatorConfirmed=True, **evidence)
            state['halted'] = None
            engine.manual_ticket = engine.manual_authorized = None
            engine.store.event('LEGACY_FEE_REVIEWED', orderId=key, at_us=now, **info, **evidence)
            result = review_diagnostics.public(dict(code='fee_reviewed', **evidence))
            engine._record_reconciliation(state['orders'][key], 'complete', **result)
    except Exception as exc:
        runtime_errors.capture(engine.store, 'review_fee', exc, stage=account_health.review_step.get())
        result = review_diagnostics.failure(exc, **evidence)
        if isinstance(exc, Rejected) and not isinstance(exc, ReviewConflict):
            result['message'] += ' · ' + safe_error(exc)
        engine._reconcile_note(key, 'failed', **result)
    finally:
        account_health.review_step.reset(token)
