"""Allowlisted results of read-only reviews. No free text from the venue."""
from . import account_health

STEPS = dict(account_health.STAGES, precheck='本地复核条件', lookup='原订单与成交查询',
             order='查询平台原订单', order_check='核验原订单', trade_id='按成交编号查询',
             trade_market='按市场和代币查询成交', fills_check='逐笔核验成交',
             wallet='账户核对', finalize='核验资金快照与账本')
LABELS = {'fee_review_queued': '旧版手续费复核已排队', 'fee_review_running': '正在只读复核原订单、成交和余额',
          'fee_review_failed': '手续费复核失败', 'fee_reviewed': '旧版费用已复核，原成交与损益保留，仍为观察模式',
          'fee_review_interrupted': '上次手续费复核因重启中断，请核对原账户后重新复核'}
LEGACY_REJECTION = 'RequestRejectedError；详情未写入日志，请检查连接和配置'


def public(note):
    code = note.get('code')
    if code == 'review_failed' and note.get('message') == LEGACY_REJECTION:
        return dict(code=code, message='旧版复核请求被拒（RequestRejectedError），未记录查询步骤和状态码')
    if not isinstance(code, str) or code not in LABELS:
        return {}
    result = dict(code=code, message=LABELS[code])
    if code != 'fee_review_failed':
        return result
    stage, failure = note.get('stage'), note.get('failureCode')
    if isinstance(stage, str) and stage in STEPS:
        result['stage'] = stage
        result['message'] += ' · ' + STEPS[stage]
    if isinstance(failure, str) and failure in account_health.FAILURES:
        result['failureCode'] = failure
        result['message'] += ' · ' + account_health.FAILURES[failure]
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


def failure(exc):
    data = account_health.failure(exc)
    if type(exc).__name__ == 'RequestRejectedError':
        data['errorType'] = 'RequestRejectedError'
    return public(dict(code='fee_review_failed', stage=account_health.review_step.get(), **data))


def recent(store):
    return [dict(row, atUs=e['atUs']) for e in store.control_events(('ORDER_RECONCILE_STATUS',), limit=50)
            if (row := public(e['details']))][:8]
