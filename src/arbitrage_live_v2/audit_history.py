"""Read-only time slices of the audit chain. Only fixed labels and typed evidence leave here."""
from contextlib import closing
from datetime import datetime, timedelta, timezone
import heapq
import json
import sqlite3

from . import __version__, account_health, availability, entry_audit as audit, incident, live_control, fok_receipt, recovery
from .common import Rejected
from . import decision_trace, candle_recovery, clock_recovery, review_diagnostics, runtime_errors
from .manual_depth import REASONS as MANUAL_REASONS

SLOT = 300_000_000
BEIJING = timezone(timedelta(hours=8))
GROUPS = {
    'errors': {'RUNTIME_ERROR': '运行异常'},
    'account': account_health.EVENTS,
    'control': {
        'PROCESS_STARTED': '进程启动，默认观察', 'LIVE_ENABLED': '明确开启实盘', 'LIVE_PAUSED': '暂停请求',
        'LIVE_STOPPED': '实盘停止', 'LIVE_CLOCK_SUSPENDED': '校时异常，挂起新增交易',
        'LIVE_CLOCK_RESUMED': '校时复核通过，解除挂起', 'INSTANCE_STOPPED': '策略实例停止',
        'CONFIG_CHANGED': '配置变更', 'INSTANCE_CONFIG_CHANGED': '实例配置变更',
        'STRATEGY_ACTIVATED': '激活策略', 'INSTANCE_CREATED': '新建实例', 'INSTANCE_RESUMED': '继续已有实例', 'JOB_ERROR': '后台任务异常',
    },
    'feed': {
        'CANDLE_RECOVERY': '已收盘分钟线复核',
        'DATA_GAP': '数据连续性中断', 'PUBLIC_FEED_RECOVERY_STARTED': '公共行情开始重连',
        'PUBLIC_FEED_RECOVERY_RESULT': '公共行情重连结果', 'PUBLIC_FEED_RECONNECT_REQUESTED': '请求重连行情',
        'APPLICATION_CLOCK_ANCHORED': '重新确定应用时间基准',
    },
    'entry': {
        'ENTRY_CHECK': '入场判断', 'PROBE_SEEN': '首次 1U 理论探测', 'ATTEMPT': '策略生成入场意图',
        'OBSERVED_INTENT': '观察到机会，未发送', 'RESIZE_REJECTED': '当前档位扩额深度不足',
        'TRIGGER_SEEN': '策略触发', 'WINDOW_ENDED': '跟随窗口结束', 'BANKROLL_STOP': '资金不足停止',
    },
    'order': {
        'MANUAL_PREVIEW': '手动预检',
        'ORDER_BUDGET_EXCEEDED': '确认成本超过订单预算，暂停新增交易',
        'LEGACY_FEE_REVIEWED': '旧版费用已复核，保留原成交与损益，仍为观察模式',
        'RISK_REJECTED': '账户或风控拦截', 'EXECUTION_RULE_REJECTED': '本地订单约束拦截',
        'SIGN_GATE_REJECTED': '签名前复查拦截', 'SEND_GATE_REJECTED': '发送前复查拦截',
        'PREPARE_REJECTED': '签名准备失败', 'ORDER_INTENT': '本地订单意图',
        'ORDER_SUBMITTING': '进入发送阶段，尚无平台回执证明', 'ORDER_ACK': '订单回执',
        'ORDER_UNKNOWN': '订单结果未知，等待对账', 'FILL_CONFIRMED': '有确认成交',
        'ORDER_RECONCILED': '订单核对结果', 'ORDER_RECONCILE_STATUS': '订单核对进度',
        'OFFICIAL_SETTLEMENT': '官方结算', 'FOK_QUANTITY_MISMATCH': 'FOK 确认数量异常',
        'FOK_RETRY_SCHEDULED': '安排 FOK 重试', 'FOK_RETRY_WAITING': '等待 FOK 重试',
        'FOK_RETRY_INTENT': '生成 FOK 重试意图', 'FOK_RETRY_STOPPED': 'FOK 重试停止',
        'NO_FILL': '零成交', 'CANCEL_REQUESTED': '申请取消', 'ORDER_LEGACY_REJECTION_REVIEWED': '历史拒单复核',
    },
}
GROUP = {key: group for group, items in GROUPS.items() for key in items}
CONTROL = ('PROCESS_STARTED', 'LIVE_ENABLED', 'LIVE_STOPPED', 'LIVE_PAUSED',
           'LIVE_CLOCK_SUSPENDED', 'LIVE_CLOCK_RESUMED')
STATUS = {'REJECTED': '已拒绝', 'UNKNOWN': '结果未知', 'ACKNOWLEDGED': '已接收，成交待核对',
          'FILLED': '全部成交', 'PARTIAL_FILLED': '部分成交结束', 'PARTIAL': '部分成交待核对',
          'CANCELED': '未成交结束', 'CANCEL_REQUESTED': '取消待核对'}
# Old snapshots share a generic `signal` code. Preserve only exact known public phrases.
SIGNALS = (
    '已有持仓，等待官方结算', '已有待执行意图，等待订单核对',
    '本场K线未命中', '本场信号已检查，等待新窗口', '等待连续105根已收盘分钟线及发布延迟',
    '卖盘为空或卖一不低于0.50', '等待低于0.50且足够当前档完整预算的盘口', '本场已提交，不补单',
    '等待本场开始或已到末60秒', '盘口缺失或超过2秒', '账户已停止、没有窗口或已有持仓/待执行单',
    '等待新鲜已收盘指标', '等待真实趋势翻转', '等待已确认趋势', '等待大周期方向与1分钟翻转一致',
    'Spot陈旧或缺少本场精确开盘价', 'ATR或价格预热中', '等待本场60秒Spot历史', '等待ATR距离阈值',
    '市场已结束', '距离时间分数不足1', '趋势与距离方向不一致', '等待同向真实翻转交集',
    '等待新的同向阈值或吞没信号', '等待首个1U完整深度机会', '盘口陈旧或卖一不在入场范围',
    '校时复核通过，等待新机会', '已停止实盘，请查看启停记录',
)
CHECKS = {'signal': '方向信号', 'time': '入场时间', 'idle': '持仓或待执行意图', 'cooldown': '结算等待期',
          'dedupe': '同方向机会', 'probe': '首次探测', 'ema': 'EMA 过滤', 'first_expired': '首次机会有效性'}


def _time(us):
    return datetime.fromtimestamp(us // 1_000_000, BEIJING).strftime('%Y-%m-%d %H:%M:%S')


_number = audit.public_number


def _entry(row, data):
    if trace := decision_trace.public(data.get('decisionTrace')):
        row['decisionTrace'] = trace
    key = data.get('code')
    key = key if isinstance(key, str) and key in audit.LABELS else 'unavailable'
    row.update(code=key, message=audit.LABELS[key])
    if data.get('reason') in SIGNALS:
        row['message'] = data['reason']
    stage = data.get('recoveryStage')
    if isinstance(stage, str) and stage in clock_recovery.STAGES:
        row.update(recoveryStage=stage, message='恢复复核 · ' + clock_recovery.STAGES[stage])
    level = data.get('level')
    if type(level) is int and 1 <= level <= 11:
        row['level'] = level
    if (budget := _number(data.get('budget'))) is not None:
        row['budget'] = budget
    if data.get('amountMode') in ('total', 'principal'):
        row['amountMode'] = data['amountMode']
    checks = audit.mapping(data.get('strategyChecks'))
    for status in ('unmet', 'waiting'):
        labels = [label for name, label in CHECKS.items() if checks.get(name) == status]
        if labels:
            row[status] = labels
    for name in ('ATR', '共享核心距离分数', '距离阈值（取绝对值）'):
        value = _number(audit.mapping(data.get('metrics')).get(name))
        if value is not None:
            row.setdefault('metrics', {})[name] = value
    for item in audit.candidates(data.get('preflight')):
        if item.get('side') not in ('UP', 'DOWN'):
            continue
        candidate = dict(side=item['side'], allowed=item.get('allowed') is True,
                         minimumWarning=item.get('minimumWarning') is True)
        if item.get('code') in ('minimum', 'precision', 'depth', 'passed', 'fee', 'book'):
            candidate['code'] = item['code']
        for name in ('principal', 'shares', 'minShares', 'feeReserve', 'tickSize', 'budget'):
            if (value := _number(item.get(name))) is not None:
                candidate[name] = value
        row.setdefault('preflight', []).append(candidate)


REVIEW = {
    'remote_id_required': '缺少远端订单 ID，空查询不能证明零成交',
    'legacy_review_required': '等待操作员复核历史拒单',
    'legacy_review_complete': '历史拒单复核已完成',
    'legacy_review_failed': '历史拒单复核失败，保持冻结',
    'conflicting_activity': '同市场存在订单或成交冲突，保持冻结',
    'review_failed': '复核失败，旧版未区分手续费与拒单复核',
    'scan_incomplete': '只读扫描未完成，保持冻结',
    'query_failed': '平台查询失败，保持冻结',
    'credentials_missing': '等待恢复原账户凭据',
    'review_queued': '历史拒单已提交复核',
    'complete': '订单核对完成', 'pending': '订单尚未最终确认', 'queued': '订单已提交核对',
}


def _order_evidence(row, data):
    if row['type'] in ('ORDER_BUDGET_EXCEEDED', 'LEGACY_FEE_REVIEWED'):
        for field in ('fee', 'excess', 'confirmedCost', 'newBudget', 'principal', 'budget'):
            if (value := _number(data.get(field))) is not None:
                row[field] = value
    if row['type'] == 'ORDER_SUBMITTING':
        depth = audit.mapping(data.get('liquidity'))
        # Only the pre-send snapshot, never an assertion about the matching engine.
        fields = {k: v for k in ('cap','availableShares','quantity','requiredShares','availableBudget','budget')
                  if (v := _number(depth.get(k))) is not None}
        if fields:
            row['sendDepth'] = fields
    row.update(audit.public_review(data))
    if row['type'] in ('ORDER_ACK', 'ORDER_UNKNOWN'):
        depth = audit.mapping(data.get('rejectionDepth'))
        if depth.get('status') in ('updated', 'no_update', 'unavailable'):
            details = dict(status=depth['status'])
            if depth.get('reason') in ('market_changed', 'subscription_changed', 'missing', 'stale', 'older', 'unchanged'):
                details['reason'] = depth['reason']
            for name in ('send', 'response'):
                obs = audit.mapping(depth.get(name))
                if obs:
                    safe = {k: obs[k] for k in ('rawAgeUs', 'receiptAgeUs')
                            if type(obs.get(k)) is int and -500_000 <= obs[k] <= 86_400_000_000}
                    if obs.get('source') in ('market_stream', 'clob_rest_snapshot'):
                        safe['source'] = obs['source']
                    if (price := _number(obs.get('bestAsk'))) is not None:
                        safe['bestAsk'] = price
                    details[name] = safe
            for name in ('sendAgeUs', 'responseAgeUs'):
                if type(depth.get(name)) is int and -500_000 <= depth[name] <= 86_400_000_000:
                    details[name] = depth[name]
            for name in ('beforeShares', 'availableShares', 'cap', 'quantity'):
                if (value := _number(depth.get(name))) is not None:
                    details[name] = value
            row['rejectionDepth'] = details
        info = fok_receipt.public(data.get('receipt'))
        if info:
            row['receipt'] = info
            if row['type'] == 'ORDER_UNKNOWN':
                row.update(code=info['reason'], message='结果未知，冻结中 · ' + info['message'])
        elif row['type'] == 'ORDER_UNKNOWN' and data.get('reason') == fok_receipt.OLD_AMBIGUOUS:
            row.update(code='ambiguous_fok_v1', message='旧版 FOK 回执信息不足，未保存原始响应')
    if row['type'] == 'ORDER_LEGACY_REJECTION_REVIEWED' and data.get('rejectionCode') == 'manual_v1_reviewed':
        row.update(code='manual_v1_reviewed', message='旧版试单经人工确认和账户复核，已释放本单冻结')
    if row['type'] == 'ORDER_UNKNOWN' and data.get('reason') == recovery.PREFIX + fok_receipt.MESSAGE:
        row.update(code='legacy_fok', message='旧版 HTTP 回执提示 FOK 无法整单成交，结果未知，需复核')
    if row['type'] == 'ORDER_LEGACY_REJECTION_REVIEWED' and data.get('rejectionCode') == 'legacy_fok_reviewed':
        row.update(code='legacy_fok_reviewed', message='历史 FOK 拒单已复核，释放冻结，不推进档位')
    if row['type'] == 'ORDER_LEGACY_REJECTION_REVIEWED' and data.get('rejectionCode') == 'legacy_503_reviewed':
        row.update(code='legacy_503_reviewed', message='旧版 503 经人工确认和原账户复核，释放冻结，原错误码不可恢复')
    if row['type'] == 'ORDER_RECONCILE_STATUS':
        code = data.get('code')
        if result := review_diagnostics.public(data):
            row.update(result)
        elif isinstance(code, str) and code in REVIEW:
            row.update(code=code, message=REVIEW[code])


def _manual_preview(row, data):
    outcome = data.get('outcome')
    if not isinstance(outcome, str) or outcome not in (*MANUAL_REASONS, *audit.LABELS):
        outcome = 'blocked'
    code = data.get('code')
    detail = {}
    if isinstance(code, str) and code in MANUAL_REASONS:
        detail.update(code=code, message=MANUAL_REASONS[code])
    for key in ('cap', 'strategyCap', 'bestAsk', 'tickSize', 'minShares', 'eligibleLevels', 'availableShares',
                'requiredShares', 'shares', 'requiredBudget', 'availableBudget', 'budget', 'effectiveUsagePct'):
        if (value := _number(data.get(key))) is not None:
            detail[key] = value
    if data.get('capMode') in ('strategy', 'custom'):
        detail['capMode'] = data['capMode']
    if data.get('amountMode') in ('principal', 'total'):
        row.update(amountMode=data['amountMode'], budget='1')
    if data.get('minimumWarning') is True:
        detail['minimumWarning'] = True
    reason = MANUAL_REASONS.get(outcome) or audit.LABELS[outcome]
    row.update(code=outcome, previewDepth=detail,
               message=reason if outcome == 'ready' else '预检未通过，未发送 · ' + reason)


def _event(at, kind, data, db, seq=None):
    row = dict(time=_time(at), type=kind, message=GROUPS[GROUP[kind]][kind])
    if kind.startswith('ORDER_') or kind in ('SIGN_GATE_REJECTED', 'SEND_GATE_REJECTED', 'PREPARE_REJECTED'):
        _order_evidence(row, data)
    elif kind in ('ATTEMPT', 'RESIZE_REJECTED', 'EXECUTION_RULE_REJECTED', 'RISK_REJECTED'):
        row.update(audit.execution_facts(data))
    row.update(audit.rejection_facts(kind, data))
    if data.get('mode') in ('live', 'observe'):
        row['mode'] = data['mode']
    if data.get('side') in ('UP', 'DOWN'):
        row['side'] = data['side']
    if kind in ('ATTEMPT', 'RESIZE_REJECTED', 'BANKROLL_STOP') and (value := _number(data.get('budget'))):
        row['budget'] = value
    if kind == 'MANUAL_PREVIEW':
        _manual_preview(row, data)
    elif kind == 'ENTRY_CHECK':
        _entry(row, data)
        if blocks := incident.public_blocks(data):
            row['dataBlocks'] = blocks
        if isinstance(data.get('networkEvidence'), dict):
            row['network'] = incident.public(data['networkEvidence'], at)
        elif 'side' in row and 'dataBlocks' not in data:
            if cached := incident.cached(db, at, data):
                row['network'] = cached
    elif kind in account_health.EVENTS:
        read = row['accountRead'] = account_health.public(data)
        if kind == 'ACCOUNT_READ_FAILED' and 'message' in read:
            row['message'] += ' · ' + read['message']
    elif kind == 'JOB_ERROR' and data.get('action') == 'wallet':
        row['message'] = '账户核对异常，未记录分步原因'
    elif kind == 'LIVE_CLOCK_SUSPENDED':
        if type(data.get('adjustments')) is int and data['adjustments'] > 0:
            row['message'] = '校时基准再次调整，延续挂起'
            if type(data.get('durationUs')) is int:
                row['durationUs'] = data['durationUs']
        row['clock'] = incident.public_clock(data.get('clockEvidence') or data)
        row['message'] += ' · ' + row['clock'].get('message', '旧记录未保存具体校时原因')
    elif kind == 'LIVE_CLOCK_RESUMED':
        if type(data.get('durationUs')) is int and data['durationUs'] >= 0:
            row['durationUs'] = data['durationUs']
        elif type(data.get('sinceUs')) is int and 0 < data['sinceUs'] <= at:
            row['durationUs'] = at - data['sinceUs']
    elif kind == 'CANDLE_RECOVERY':
        detail = row['candles'] = candle_recovery.public(data)
        if 'message' in detail:
            row['message'] = detail['message']
    elif kind in ('PUBLIC_FEED_RECOVERY_STARTED', 'PUBLIC_FEED_RECOVERY_RESULT'):
        rec = row['recovery'] = incident.recovery(data)
        if rec.get('scope') == 'book':
            row['message'] = '仅盘口重订阅'
        row['message'] = ' · '.join(filter(None, (row['message'], rec.get('reason'),
                                    incident.RESULTS.get(rec.get('result')))))
        if 'durationMs' in rec:
            row['durationUs'] = rec['durationMs'] * 1000
    elif kind == 'LIVE_STOPPED':
        key = data.get('code')
        if isinstance(key, str) and key in live_control.MESSAGES:
            row.update(code=key, message=live_control.MESSAGES[key])
            if key == 'clock_reanchored':
                # Older engines wrote the anchor immediately after LIVE_STOPPED
                # in the same transaction. Never borrow a nearby unrelated sample.
                anchor = None
                if seq is not None:
                    match = db.execute("SELECT body FROM events WHERE seq=? AND at_us=? "
                                       "AND kind='APPLICATION_CLOCK_ANCHORED'", (seq + 1, at)).fetchone()
                    if match:
                        anchor = audit.mapping(json.loads(match[0]))
                row.update(live_control.clock_stop(data, anchor))
    elif kind == 'DATA_GAP':
        cause = data.get('cause')
        row['message'] = audit.GAP_LABELS.get(cause, audit.GAP_LABELS['legacy']) if isinstance(cause, str) else audit.GAP_LABELS['legacy']
        if type(data.get('durationUs')) is int:
            row['durationUs'] = data['durationUs']
        if isinstance(data.get('firstUnavailable'), dict):
            row['firstUnavailable'] = audit.public_health(data['firstUnavailable'])
    elif kind in ('ORDER_ACK', 'ORDER_RECONCILED', 'ORDER_RECONCILE_STATUS'):
        status = data.get('status')
        if isinstance(status, str) and status in STATUS:
            row.update(status=status, message=row['message'] + ' · ' + STATUS[status])
        if status == 'REJECTED':
            if data.get('rejectionCode') == 'market_buy_minimum':
                row['message'] = audit.LABELS['market_buy_minimum']
            elif data.get('rejectionCode') == fok_receipt.POST_CODE:
                row.update(code=fok_receipt.POST_CODE, message=fok_receipt.POST_LABEL, httpStatus=503)
                delay = audit.mapping(data.get('rejectionEvidence')).get('waitSeconds')
                if type(delay) is int:
                    row.update(waitSeconds=delay, message=f'{row["message"]}；等待 {delay} 秒，不补发旧单')
            elif data.get('rejectionCode') == 'fok_not_filled':
                row.update(code='fok_not_filled', message='FOK 限价内无法整单成交，平台拒绝，零成交')
                if audit.mapping(data.get('rejectionEvidence')).get('source') == 'venue_http_400_fok':
                    row['httpStatus'] = 400
    elif kind.endswith('_REJECTED'):
        reason = audit.code(data.get('reason') or data.get('reasons'))
        if row.get('localReason'):
            row['message'] += ' · ' + row['localReason']
        elif reason in ('depth', 'minimum', 'precision', 'fee', 'risk', 'book', 'clock', 'market_buy_minimum',
                      'metadata', 'price_range'):
            row['code'] = reason
            row['message'] += ' · ' + audit.LABELS[reason]
    if kind in ('SIGN_GATE_REJECTED', 'SEND_GATE_REJECTED') and data.get('localRecheck') is True:
        row.update(localRecheck=True, message=row['message'] + '；未发送，本场保留一次重新判断机会')
    if data.get('manualTest') is True:
        row['manualTest'] = True
        row['message'] = '手动试单 · ' + row['message']
    return row


def _summary(events):
    if not events:
        return '无匹配记录'
    for e in reversed(events):
        if e['type'] in ('FILL_CONFIRMED', 'ORDER_UNKNOWN', 'ORDER_ACK', 'ORDER_RECONCILED', 'NO_FILL',
                         'ORDER_SUBMITTING', 'FOK_QUANTITY_MISMATCH', 'OBSERVED_INTENT') or e['type'].endswith('_REJECTED'):
            return e['message']
    for event in events:
        if event.get('dataBlocks'):
            return f"{event['time'][11:]} {event['side']} · " + '、'.join(event['dataBlocks'])
    for e in reversed(events):
        if e['type'] in (*CONTROL, 'DATA_GAP', 'INSTANCE_STOPPED', 'ATTEMPT', 'ENTRY_CHECK', 'ORDER_INTENT'):
            return e['message']
    return events[-1]['message']


def _window(data):
    start, end, view = data.get('startUs'), data.get('endUs'), data.get('view', 'all')
    if type(start) is not int or type(end) is not int or not 0 < start < end <= 4_102_444_800_000_000:
        raise Rejected('请选择有效的北京时间，结束时间须晚于开始时间')
    if end - start > 288 * SLOT:
        raise Rejected('单次最多查询 24 小时，请分段查询')
    if view not in ('all', *GROUPS):
        raise Rejected('未知排查类别')
    return start, end, view


def _prior(db, start):
    # Use one indexed lookup per control type, even after long periods of observation.
    candidates = []
    for kind in CONTROL:
        row = db.execute('SELECT at_us,seq,kind,body FROM events INDEXED BY event_kind_time WHERE kind=? AND at_us<? '
                         'ORDER BY at_us DESC,seq DESC LIMIT 1', (kind, start)).fetchone()
        if row:
            candidates.append(row)
    if candidates:
        at, seq, kind, body = max(candidates)
        return _event(at, kind, audit.mapping(json.loads(body)), db, seq)


def _signal(groups, slot, event, data):
    # Identity stays in memory only. Do not attribute another instance's order to this signal.
    comparison = audit.mapping(data.get('comparisonEvidence'))
    side = event.get('side') or comparison.get('side')
    if side not in incident.SIDES:
        return
    owner = data.get('instanceId') or comparison.get('instanceId')
    owner = owner if isinstance(owner, str) else None
    key = (slot['start'], owner, side)
    if event.get('dataBlocks'):
        item = groups.setdefault(key, dict(slot=slot['start'], side=side, time=event['time'],
                                           eventIndex=len(slot['events']), reasons=event['dataBlocks'],
                                           records=0, laterAttempt=False, laterSubmission=False))
        item['records'] += 1
    elif owner and key in groups:
        if event['type'] == 'ATTEMPT' and event.get('mode') == 'live':
            groups[key]['laterAttempt'] = True
        elif event['type'] == 'ORDER_SUBMITTING':
            groups[key]['laterSubmission'] = True


def report(store, data):
    start, end, view = _window(data)
    kinds = tuple(GROUP if view == 'all' else GROUPS[view])
    if view == 'feed':
        kinds += ('LIVE_CLOCK_SUSPENDED', 'LIVE_CLOCK_RESUMED')
    slots = {at: dict(start=_time(at), end=_time(at + SLOT), count=0, checks=0, events=[])
             for at in range(start - start % SLOT, end, SLOT)}
    sql = ('SELECT at_us,kind,body,seq FROM events INDEXED BY event_time WHERE at_us>=? AND at_us<? '
           f'AND kind IN ({",".join("?" for _ in kinds)}) ORDER BY at_us,seq')
    total = 0
    groups = {}
    previous_review = None
    # Separate WAL reader: no engine lock, no account reads, one consistent snapshot.
    with closing(sqlite3.connect(store.path.as_uri() + '?mode=ro', uri=True)) as db:
        db.execute('BEGIN')
        previous = _prior(db, start)
        hours = availability.hourly(db, start, end)
        stream = db.execute(sql, (start, end, *kinds))
        if view in ('all', 'errors'):
            errors = ((row['firstUs'], 'RUNTIME_ERROR', row, None) for row in runtime_errors.rows(db, start, end))
            stream = heapq.merge(stream, errors, key=lambda row: row[0])
        for at, kind, body, seq in stream:
            total += 1
            if total > 50000:
                raise Rejected('匹配超过 5 万条记录，请缩短查询时段或按类别筛选')
            slot = slots[at - at % SLOT]
            slot['count'] += 1
            if kind == 'RUNTIME_ERROR' and isinstance(body, dict):
                body.update(type=kind, time=_time(at))
                if body['lastUs'] != at:
                    body['through'] = _time(body['lastUs'])
                slot['events'].append(body)
                previous_review = None
                continue
            details = audit.mapping(json.loads(body))
            event = _event(at, kind, details, db, seq)
            # Group repeat checks only for the same local order, outcome and five-minute slot.
            # Keep order IDs entirely outside the report, including intermediate event objects.
            review_key = None
            if kind == 'ORDER_RECONCILE_STATUS' and details.get('orderId') and 'code' in event:
                review_key = (slot['start'], details['orderId'], event['code'], details.get('status'),
                              event.get('stage'), event.get('failureCode'), event.get('httpStatus'))
                if previous_review == review_key:
                    last = slot['events'][-1]
                    last.update(through=event['time'], records=last.get('records', 1)+1)
                    continue
            previous_review = review_key
            if view == 'all' and kind in ('ENTRY_CHECK', 'ATTEMPT', 'ORDER_SUBMITTING'):
                _signal(groups, slot, event, details)
            if kind == 'ENTRY_CHECK':
                slot['checks'] += 1
                last = slot['events'][-1] if slot['events'] else None
                if last and last['type'] == kind and all(last.get(k) == event.get(k) for k in last.keys() | event.keys()
                                                         if k not in ('time', 'through', 'records')):
                    last.update(through=event['time'], records=last.get('records', 1) + 1)
                    continue
            slot['events'].append(event)
    for slot in slots.values():
        slot['highlight'] = _summary(slot['events'])
        slot['modes'] = sorted({e['mode'] for e in slot['events'] if 'mode' in e})
    return dict(application='arbitrage-live-v2', version=__version__, schemaVersion=1, reportType='entryHistory',
                timezone='Asia/Shanghai', start=_time(start), endExclusive=_time(end), view=view,
                startUs=start, endUs=end, previousControl=previous, count=total, slots=list(slots.values()),
                hourly=hours, blockedSignals=list(groups.values()) if view == 'all' else None,
                sampleScope='双侧盘口和校时按已采样秒统计。执行条件通过率按实盘开启秒统计，含挂起。未采样秒未知。',
                signalScope='按五分钟、实例与方向汇总首次受阻原因。仅核对查询内同场后续意图与发送，不能据此认定本可成交。',
                scope='含筛选命中的审计记录和此前最后一次启停。运行异常按分钟内同类首次时间归组，次数见 records。预检不代表已发单。')
