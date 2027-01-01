"""Bounded decision evidence, separate from signal and execution rules."""

from decimal import Decimal, InvalidOperation

from .account_health import EVENTS as ACCOUNT_EVENTS
from .common import digest
from . import entry_motion, fok_receipt, recovery
from .pricing import fresh

VERSION = 1
INTERVAL_US = 60_000_000
LABELS = {
    'post_only': '平台暂时只允许挂单和撤单，等待限制结束后重新判断',
    'minimum': '本地最低份额校验未通过',
    'market_buy_minimum': '平台明确拒绝：费前买入本金低于最低金额',
    'stopped': '策略账户已停止，查看轮次与风控记录',
    'metadata': '预热市场参数冲突或重查失败，未发送',
    'price_range': '最新卖一为空或超出允许价格区间',
    'precision': '订单金额、份额或价格精度未通过',
    'depth': '限价内完整预算深度或盘口余量未通过',
    'probe': '等待首个1U理论可成交探测（未发送订单）',
    'probe_expired': '首次理论机会已过去，本场不补找',
    'ema': '首次机会EMA未通过',
    'used': '本场同方向已使用，等待下一场',
    'book': '等待新鲜且价格合适的盘口',
    'settlement_wait': '上一笔已结算，正在重新核对余额和授权，本场机会保留',
    'wallet_wait': '余额快照未就绪，等待重新核对，本场机会保留',
    'account_review': '校时已通过，等待余额、授权和外部挂单复核',
    'clock': '等待可靠校时',
    'candles': '分钟线不连续，等待自动补齐后复核指标',
    'fee': '等待新鲜真实费率',
    'market': '等待当前市场',
    'time': '等待策略入场时间',
    'position': '已有持仓或待执行意图',
    'release': '等待官方结果及资金释放',
    'observed': '观察到机会，真实下单未开启',
    'intent': '已生成订单意图，查看后续签名及平台回执',
    'risk': '账户、预算或风控条件未通过',
    'signal': '等待共享策略信号或其他条件，具体原因见本机记录',
    'unavailable': '入场详情暂不可用，以原执行检查为准',
}
GAP_LABELS = {
    'tick_delay': '执行判断间隔超过10秒',
    'market_skip': '新旧市场时间不连续',
    'feed_recovered': '校时或盘口连续不可用超过10秒后恢复',
    'legacy': '旧记录未保存具体中断来源，无法追溯确认',
}
ENTRY_KINDS = (
    'ORDER_BUDGET_EXCEEDED', 'LEGACY_FEE_REVIEWED',
    'MANUAL_PREVIEW',
    'ENTRY_CHECK', 'ATTEMPT', 'PROBE_SEEN', 'OBSERVED_INTENT', 'RESIZE_REJECTED',
    'NO_FILL', 'RISK_REJECTED', 'EXECUTION_RULE_REJECTED', 'SIGN_GATE_REJECTED',
    'PREPARE_REJECTED', 'SEND_GATE_REJECTED', 'ORDER_INTENT', 'ORDER_SUBMITTING',
    'ORDER_ACK', 'ORDER_UNKNOWN', 'FILL_CONFIRMED', 'OFFICIAL_SETTLEMENT',
    'FOK_RETRY_SCHEDULED', 'FOK_RETRY_WAITING', 'FOK_RETRY_INTENT', 'FOK_RETRY_STOPPED',
    'LIVE_CLOCK_SUSPENDED', 'LIVE_CLOCK_RESUMED', 'LIVE_ENABLED', 'LIVE_STOPPED', 'LIVE_PAUSED', 'PROCESS_STARTED', 'INSTANCE_STOPPED',
    'BANKROLL_STOP', 'TRIGGER_SEEN', 'WINDOW_ENDED', 'FOK_QUANTITY_MISMATCH',
    'CANCEL_REQUESTED', 'JOB_ERROR', 'CONFIG_CHANGED', 'INSTANCE_CONFIG_CHANGED',
    'ORDER_RECONCILE_STATUS', 'ORDER_LEGACY_REJECTION_REVIEWED', 'CREDENTIALS_RESTORED',
)
FEED_KINDS = ('DATA_GAP', 'CANDLE_RECOVERY', 'PUBLIC_FEED_RECOVERY_STARTED', 'PUBLIC_FEED_RECOVERY_RESULT',
              'PUBLIC_FEED_RECONNECT_REQUESTED', 'APPLICATION_CLOCK_ANCHORED', 'LIVE_CLOCK_SUSPENDED', 'LIVE_CLOCK_RESUMED')
WALLET_KINDS = ('WALLET_RECONCILED', 'WALLET_SAMPLE_SUPERSEDED', *ACCOUNT_EVENTS)
VIEWS = {'entry': ENTRY_KINDS, 'feed': FEED_KINDS, 'wallet': WALLET_KINDS}


def code(reason):
    reason = str(reason)
    for fragments, key in (
        (('上一笔已结算，正在重新核对',), 'settlement_wait'),
        (('余额快照未就绪',), 'wallet_wait'),
        (('已有待执行意图',), 'position'),
        (('平台暂时只允许挂单和撤单',), 'post_only'),
        (('分钟线不连续', '等待连续105根'), 'candles'),
        (('平台明确拒绝：费前买入本金低于最低金额',), 'market_buy_minimum'),
        (('11档失败', '账户已停止', '账户停止'), 'stopped'),
        (('小于CLOB最小',), 'minimum'),
        (('深度不足', '盘口占用', '盘口余量', '足够当前档完整预算'), 'depth'),
        (('预热市场参数', '预热参数冲突'), 'metadata'),
        (('最新卖一为空',), 'price_range'),
        (('tick', '精度', '取整', '签名金额'), 'precision'),
        (('首个可成交机会已过去',), 'probe_expired'),
        (('EMA拒绝',), 'ema'),
        (('首个1U',), 'probe'),
        (('本场该方向已提交', '本场已提交'), 'used'),
        (('盘口陈旧', '等待新鲜盘口', '盘口缺失或超过', '卖盘为空或卖一不低于'), 'book'),
        (('等待校时后的余额',), 'account_review'),
        (('校时', '时间基准'), 'clock'),
        (('费率',), 'fee'),
        (('等待市场',), 'market'),
        (('等待剩余', '已到末60秒'), 'time'),
        (('已有持仓',), 'position'),
        (('资金释放',), 'release'),
        (('观察到入场机会',), 'observed'),
        (('已生成订单意图',), 'intent'),
        (('余额', '限额', '冻结', 'UNKNOWN', '授权'), 'risk'),
    ):
        if any(fragment in reason for fragment in fragments):
            return key
    return 'signal'


def due(inst, snap, now, mode, session, incident_key=None):
    previous = inst.get('entryAudit', {})
    signature = digest([code(inst['reason']), mode, session, inst.get('configHash'), incident_key,
                        (snap.get('market') or {}).get('marketId')])
    changed = signature != previous.get('signature')
    cursor = dict(signature=signature, sinceUs=now if changed else previous.get('sinceUs', now),
                  samples=1 if changed else previous.get('samples', 0)+1,
                  lastRecordUs=previous.get('lastRecordUs', 0))
    write = changed or not 0 <= now-cursor['lastRecordUs'] < INTERVAL_US
    if write:
        cursor['lastRecordUs'] = now
    inst['entryAudit'] = cursor
    return write, dict(sinceUs=cursor['sinceUs'], samples=cursor['samples'], periodic=not changed)


def number(value):
    if isinstance(value, bool) or len(str(value)) > 48:
        return None
    try:
        value = Decimal(str(value))
        return str(value) if value.is_finite() and value.copy_abs() <= Decimal('1e15') else None
    except (ValueError, InvalidOperation):
        return None


def mapping(value):
    return value if isinstance(value, dict) else {}


def public_number(raw):
    # Reject exponents/strings that could be arbitrary identifiers or huge numeric payloads.
    if type(raw) not in (str, int, float) or len(str(raw)) > 24:
        return None
    value = number(raw)
    return value if value and 'E' not in value else None


def execution_facts(data):
    order = mapping(data.get('order'))
    evidence = mapping(data.get('comparisonEvidence') or order.get('comparisonEvidence'))
    rules = mapping(mapping(order.get('execution')).get('rules'))
    result = {}
    if motion := entry_motion.public(data.get('entryMotion') or evidence.get('entryMotion')):
        result['entryMotion'] = motion
    order_type = (data.get('orderType') or evidence.get('orderType') or rules.get('orderType')
                  or mapping(data.get('prepared')).get('orderType'))
    if order_type in ('FOK', 'FAK'):
        result['orderType'] = order_type
    for key in ('decisionUs', 'submittedUs', 'acknowledgedUs'):
        if type(evidence.get(key)) is int and 0 < evidence[key] < 2**53:
            result[key] = evidence[key]
    return result


# Stable public reasons only. No raw account/SDK text in exports.
RISK_LABELS = {
    '可用余额尚未核对或已过期': '余额快照已失效，等待重新核对',
    '自动分档等待重新核对': '自动分档等待余额、授权及外部挂单复核',
    '已核对可用资金或授权额度不足': '平台余额或授权额度不足',
    '超过实例可分配资金': '实例剩余资金不足',
    '全局分配资金投影': '全局分配资金不足',
    '单笔预算投影': '超过单笔上限',
    '总风险敞口投影': '超过敞口上限',
    'UTC当日净亏损投影': '全损后超过 UTC 日亏上限',
    '已实现高点回撤投影': '全损后超过回撤上限',
    '账户存在未纳入V2': '存在外部挂单',
    '校时未就绪、已过期': '校时未通过',
}


def rejection_facts(kind, data):
    if kind == 'ORDER_ACK' and data.get('status') == 'REJECTED':
        value = data.get('rejectionCode')
        return dict(rejectStage='ORDER_ACK', rejectionCode=value if value in (
            'market_buy_minimum', 'fok_not_filled', fok_receipt.POST_CODE, 'not_enough_balance') else 'other')
    if kind not in ('SIGN_GATE_REJECTED', 'SEND_GATE_REJECTED', 'PREPARE_REJECTED',
                    'EXECUTION_RULE_REJECTED', 'RISK_REJECTED', 'RESIZE_REJECTED'):
        return {}
    text = str(data.get('reasons') or data.get('reason') or '')
    labels = (('信号过期或已换场', '信号过期或已换场'), ('授权已撤销', '授权撤销或策略切换'),
              ('时间基准已重新校准', '校时基准已变'), ('盘口订阅已更换', '盘口订阅已更换'),
              ('公共连接已重建', '公共连接已重建'), ('执行规则或盘口占比', '执行配置已变'),
              ('签名前后费用', '费用、价格步长或最小份额已变'))
    detail = next((label for key, label in labels if key in text), None)
    if not detail:
        detail = '；'.join(label for key, label in RISK_LABELS.items() if key in text)
    return dict(rejectStage=kind, **({'localReason': detail} if detail else {}))


def public_review(data):
    """One allowlist for the time-range report and anonymous diagnostic export."""
    row = execution_facts(data)
    local = mapping(data.get('localDepth'))
    if local:
        row['localDepth'] = {k: v for k in ('bestAsk', 'cap', 'quantity', 'availableShares', 'requiredShares',
                                            'availableBudget', 'requiredBudget', 'eligibleLevels', 'receiptAgeUs', 'rawAgeUs')
                             if (v := public_number(local.get(k))) is not None}
    review = mapping(data.get('metadataReview'))
    if review.get('result') in ('verified', 'blocked', 'conflict', 'failed', 'unverified'):
        evidence = dict(result=review['result'])
        for field in ('differences', 'remaining'):
            pairs = mapping(review.get(field))
            if pairs:
                evidence[field] = {k: {n: v for n in ('cached', 'expected')
                                       if (v := public_number(mapping(pairs[k]).get(n))) is not None}
                                   for k in ('tickSize', 'rate', 'exponent') if k in pairs}
        row['metadataReview'] = evidence
    if data.get('executionTiming'):
        durations = mapping(mapping(data.get('executionTiming')).get('durations'))
        for k in ('recognitionToQueueUs', 'queueUs', 'signReviewUs', 'prepareUs', 'finalReviewUs',
                  'recognitionToSendUs', 'httpResponseUs', 'signLoadUs', 'finalLoadUs',
                  'metadataRefreshUs', 'recognitionToBlockUs'):
            if type(durations.get(k)) is int and 0 <= durations[k] < 86_400_000_000:
                row[k] = durations[k]
    return row


def candidates(value):
    return [v for v in value[:2] if isinstance(v, dict)] if isinstance(value, list) else []


def candidate(value):
    value = mapping(value)
    details = mapping(value.get('details'))
    rules = mapping(details.get('rules'))
    result = dict(side=value.get('side') if value.get('side') in ('UP', 'DOWN') else None,
                  allowed=value.get('allowed') is True,
                  code='passed' if value.get('allowed') else code(value.get('message', '')))
    for key, raw in dict(budget=details.get('budget'), principal=details.get('principal'),
                         nominalAmount=details.get('nominalAmount'), feeReserve=details.get('feeReserve'),
                         shares=details.get('shares'), minShares=rules.get('minShares'),
                         tickSize=rules.get('tickSize')).items():
        parsed = number(raw)
        if parsed is not None:
            result[key] = parsed
    result['minimumWarning'] = bool(details.get('minimumWarnings'))
    return result


def evidence(inst, view, budget, mode):
    actual = code(inst['reason'])
    account = inst['account' if mode == 'live' else 'observer']
    return dict(version=VERSION, code=actual, label=LABELS[actual], reason=inst['reason'],
                mode=mode, side=view.get('side'), budget=str(budget),
                amountMode=inst['config'].get('amountMode', 'total'), amountPolicyVersion=inst['config'].get('amountPolicyVersion', 1),
                budgetMeaning='strategy_rung', feeIncluded=inst['config'].get('amountMode', 'total') == 'total',
                minOrderPolicy=inst['config']['minOrderPolicy'],
                level=None if account.get('failureStopped') else account['step']+1,
                counts=view.get('counts'),
                strategyChecks={item['id']: item['status'] for group in view.get('groups', [])
                                if group.get('id') == 'strategy' for item in group['checks']},
                metrics={fact['label']: fact['value'] for fact in view.get('facts', [])
                         if fact['label'] in ('ATR', '共享核心距离分数', '距离阈值（取绝对值）',
                                              '连续量价分钟线 / 所需 105 根', '上根五分钟成交量（BTC）')},
                preflight=[candidate(v) for v in view.get('candidates', [])],
                preflightScope='candidate_snapshot_not_proof_of_signal_or_submission')


def data_health(snap, now):
    result = dict(clockStatus=snap.get('feed', {}).get('timeSync', {}).get('status', 'unsynced'), books={})
    for side in ('UP', 'DOWN'):
        book = snap.get('books', {}).get(side)
        item = dict(present=bool(book), fresh=fresh(book, now), thresholdUs=2_000_000)
        for field in ('sourceUs', 'receivedUs'):
            raw = (book or {}).get(field)
            if type(raw) is int:
                item[field.replace('Us', 'AgeUs')] = now-raw
        result['books'][side] = item
    return result


def public_health(raw):
    raw = mapping(raw)
    status = raw.get('clockStatus')
    result = dict(clockStatus=status if status in ('synced', 'skewed', 'unreliable', 'unsynced', 'expired') else 'unavailable', books={})
    for side in ('UP', 'DOWN'):
        book = mapping(mapping(raw.get('books')).get(side))
        result['books'][side] = dict(present=book.get('present') is True, fresh=book.get('fresh') is True,
                                    **{k: book[k] for k in ('thresholdUs', 'sourceAgeUs', 'receivedAgeUs')
                                       if type(book.get(k)) is int})
    return result


def public_report(store):
    """Fixed codes and numeric preflight only. Never export raw reasons or identities."""
    from . import incident
    decisions = []
    for event in store.control_events(('ENTRY_CHECK',), limit=12):
        raw = mapping(event['details'])
        key = raw.get('code') if isinstance(raw.get('code'), str) and raw['code'] in LABELS else 'unavailable'
        preflight = candidates(raw.get('preflight'))
        item = dict(atUs=event['atUs'], code=key, message=LABELS[key],
                    mode='live' if raw.get('mode') == 'live' else 'observe',
                    minOrderPolicy=raw.get('minOrderPolicy') if raw.get('minOrderPolicy') in ('venue', 'strict') else 'unknown',
                    preflight=[candidate(v) for v in preflight],
                    feeIncluded=raw.get('amountMode', 'total') != 'principal',
                    amountMode='principal' if raw.get('amountMode') == 'principal' else 'total',
                    budgetMeaning='strategy_rung', amountPolicyVersion=2 if raw.get('amountPolicyVersion') == 2 else 1)
        # Already-sanitized persisted candidates have no nested SDK details.
        for source, target in zip(preflight, item['preflight']):
            target['code'] = source.get('code') if isinstance(source.get('code'), str) and source['code'] in {*LABELS, 'passed'} else 'unavailable'
            target['minimumWarning'] = source.get('minimumWarning') is True
            for name in ('budget', 'principal', 'shares', 'minShares', 'tickSize', 'nominalAmount', 'feeReserve'):
                parsed = number(source.get(name))
                if parsed is not None:
                    target[name] = parsed
        parsed = number(raw.get('budget'))
        if parsed is not None:
            item['budget'] = parsed
        if raw.get('side') in incident.SIDES:
            item['side'] = raw['side']
        if isinstance(raw.get('networkEvidence'), dict):
            item['network'] = incident.public(raw['networkEvidence'], event['atUs'])
        if blocks := incident.public_blocks(raw):
            item['dataBlocks'] = blocks
        decisions.append(item)
    gaps = []
    for event in store.control_events(('DATA_GAP',), limit=6):
        raw = mapping(event['details'])
        key = raw.get('cause') if isinstance(raw.get('cause'), str) and raw['cause'] in GAP_LABELS else 'legacy'
        item = dict(atUs=event['atUs'], cause=key, message=GAP_LABELS[key])
        for name in ('durationUs', 'lastTickUs', 'previousEndUs', 'nextStartUs'):
            if type(raw.get(name)) is int:
                item[name] = raw[name]
        for name in ('firstUnavailable', 'lastUnavailable', 'recovered'):
            if isinstance(raw.get(name), dict):
                item[name] = public_health(raw[name])
        gaps.append(item)
    rejections = []
    for event in store.control_events(('EXECUTION_RULE_REJECTED', 'RISK_REJECTED', 'PREPARE_REJECTED',
                                       'SIGN_GATE_REJECTED', 'SEND_GATE_REJECTED', 'ORDER_ACK', 'ORDER_UNKNOWN'), limit=12):
        raw = mapping(event['details'])
        reasons = raw.get('reasons')
        reason = '；'.join(v for v in reasons if isinstance(v, str)) if isinstance(reasons, list) else ''
        key = code(raw.get('reason') or reason)
        item = dict(atUs=event['atUs'], stage=event['type'], code=key, message=LABELS[key])
        item.update(public_review(raw))
        item.update(rejection_facts(event['type'], raw))
        if event['type'] == 'ORDER_UNKNOWN':
            item.update(code='unknown', message='订单结果未知，冻结中，必须先对账')
            if raw.get('reason') == recovery.PREFIX + fok_receipt.MESSAGE:
                item.update(code='legacy_fok', message='旧回执提示 FOK 无法整单成交，仍需复核')
        if event['type'] == 'ORDER_ACK':
            status = raw.get('status')
            item['status'] = status if status in ('REJECTED', 'UNKNOWN', 'ACKNOWLEDGED') else 'UNKNOWN'
            rejection = raw.get('rejectionCode')
            item.setdefault('rejectionCode', 'other')
            proof = mapping(raw.get('rejectionEvidence'))
            if rejection == fok_receipt.POST_CODE and item['status'] == 'REJECTED':
                item.update(code=rejection, message=fok_receipt.POST_LABEL, httpStatus=503)
                if type(proof.get('waitSeconds')) is int:
                    item['waitSeconds'] = proof['waitSeconds']
            if rejection == 'fok_not_filled' and item['status'] == 'REJECTED':
                item.update(code=rejection, message='FOK 限价内无法整单成交，平台拒绝，零成交')
                if proof.get('source') == 'venue_http_400_fok':
                    item['httpStatus'] = 400
            if rejection == 'market_buy_minimum':
                item.update(code='market_buy_minimum', message='平台明确拒绝：费前买入本金低于最低金额')
                for name in ('principal', 'minimumPrincipal'):
                    parsed = number(proof.get(name))
                    if parsed is not None:
                        item[name] = parsed
        if receipt := fok_receipt.public(raw.get('receipt')):
            item['receipt'] = receipt
        elif raw.get('reason') == fok_receipt.OLD_AMBIGUOUS:
            item.update(code='ambiguous_fok_v1', message='旧版 FOK 回执信息不足，未保存原始响应')
        rejections.append(item)
    return dict(version=VERSION, decisions=decisions, gaps=gaps, executionResults=rejections,
                scope='anonymous-checks-and-numeric-order-preflight; no account or order identities')
