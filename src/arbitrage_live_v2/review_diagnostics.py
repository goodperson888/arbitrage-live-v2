"""Allowlisted results of read-only reviews. No free text from the venue."""
from . import account_health
from .common import Rejected

STEPS = dict(account_health.STAGES, precheck='本地复核条件', lookup='原订单与成交查询',
             order='查询平台原订单', order_check='核验原订单', trade_id='按成交编号查询',
             trade_market='按市场和代币查询成交', fills_check='逐笔核验成交',
             settlement='核验原结算和成交凭证', wallet='账户核对', finalize='核验资金快照与账本')
LOOKUP = {'http_404': '原订单接口返回 HTTP 404', 'empty_order': '原订单查询返回空值，SDK 将其映射为 404'}
LABELS = {'fee_review_queued': '旧版手续费复核已排队', 'fee_review_running': '正在只读复核原订单、成交和余额',
          'fee_review_failed': '手续费复核失败', 'fee_reviewed': '旧版费用已复核，原成交与损益保留，仍为观察模式',
          'fee_review_interrupted': '上次手续费复核因重启中断，请核对原账户后重新复核'}
LEGACY_REJECTION = 'RequestRejectedError；详情未写入日志，请检查连接和配置'
CHECKS = {
    'receipt': '回执成交编号缺失、超限或与账本冲突',
    'scan_limit': '成交分页超出安全上限，无法完成交叉核验',
    'order_id': '平台订单编号与原订单不一致',
    'order_hash': '原订单哈希格式异常',
    'wallet': '成交中的钱包地址与原签名订单不一致',
    'market': '成交的市场、代币、方向或交易角色与原单不一致',
    'unexpected': '平台返回了本单账本以外的成交编号',
    'duplicate': '平台返回重复成交编号',
    'unconfirmed': '平台成交尚未最终确认',
    'incomplete': '平台未返回本单全部已确认成交',
    'mismatch': '按成交编号和市场查到的明细不一致',
    'resolution': '官方结算、兑付或损益与本单不一致',
    'link': '账本成交编号与原订单关联不完整',
    'fill': '平台成交编号、金额、价格、份额或手续费与账本不一致',
    'transaction': '交易哈希与原成交记录不一致',
    'open_orders': '账户仍有挂单',
    'snapshot': '账户变化或资金快照过期，请重新核对',
    'balance': '余额或授权额度缺失或数值异常',
}


class ReviewConflict(Rejected):
    def __init__(self, check):
        self.check = check
        super().__init__(CHECKS[check])


def public(note):
    code = note.get('code')
    if code == 'review_failed' and note.get('message') == LEGACY_REJECTION:
        return dict(code=code, message='旧版复核请求被拒（RequestRejectedError），未记录查询步骤和状态码')
    if not isinstance(code, str) or code not in LABELS:
        return {}
    result = dict(code=code, message=LABELS[code])
    source = note.get('orderLookup')
    if isinstance(source, str) and source in LOOKUP:
        result['orderLookup'] = source
        prefix = LOOKUP[source]
        if code == 'fee_reviewed':
            prefix += '，已按成交编号和市场交叉核验通过'
        elif code == 'fee_review_running':
            prefix += '，正在交叉核验成交记录'
        result['message'] = prefix + ' · ' + result['message']
    if code != 'fee_review_failed':
        return result
    stage, failure = note.get('stage'), note.get('failureCode')
    if isinstance(stage, str) and stage in STEPS:
        result['stage'] = stage
        result['message'] += ' · ' + STEPS[stage]
    if isinstance(failure, str) and failure in account_health.FAILURES:
        result['failureCode'] = failure
        result['message'] += ' · ' + account_health.FAILURES[failure]
    check = note.get('reviewCheck')
    if isinstance(check, str) and check in CHECKS:
        result['reviewCheck'] = check
        result['message'] += ' · ' + CHECKS[check]
    status = note.get('httpStatus')
    if type(status) is int and 100 <= status <= 599:
        result['httpStatus'] = status
        # SDK 0.22 also synthesizes 404 for a null get_order result.
        result['message'] += f'（状态码 {status}）'
        if status == 404 and stage == 'order':
            result['message'] += '，未查到原单，空结果也可能显示 404，不能据此判定未成交'
        elif status in (401, 403):
            result['message'] += '，请检查原账户认证和访问权限'
        elif status == 429:
            result['message'] += '，请稍后再复核'
    if note.get('errorType') == 'RequestRejectedError':
        result['errorType'] = 'RequestRejectedError'
    return result


def failure(exc, **evidence):
    data = account_health.failure(exc)
    if isinstance(exc, ReviewConflict):
        data['reviewCheck'] = exc.check
    if type(exc).__name__ == 'RequestRejectedError':
        data['errorType'] = 'RequestRejectedError'
    return public(dict(code='fee_review_failed', stage=account_health.review_step.get(), **data, **evidence))


def recent(store):
    return [dict(row, atUs=e['atUs']) for e in store.control_events(('ORDER_RECONCILE_STATUS',), limit=50)
            if (row := public(e['details']))][:8]
