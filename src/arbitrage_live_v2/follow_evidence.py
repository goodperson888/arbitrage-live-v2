"""Bounded diagnostics. No order, strategy, storage or network operations."""

ROUND = 300_000_000
UNLIMITED = 2**63 - 1
WAIT = {'position': 'positionUs', 'settlement_wait': 'settlementUs', 'wallet_wait': 'walletUs'}


def _time(value):
    return type(value) is int and 0 < value < 2**53


def window(raw, start, side=None):
    if not isinstance(raw, dict) or not _time(start):
        return {}
    if raw.get('side') not in ('UP', 'DOWN') or (side and raw['side'] != side):
        return {}
    return _bounds(raw.get('targetStartUs'), raw.get('expiresUs'), start)


def _bounds(target, end, start):
    if not _time(target) or target > start or (start - target) % ROUND:
        return {}
    result = dict(windowStartUs=target, roundIndex=1 + (start - target) // ROUND, horizon=0)
    if end != UNLIMITED:
        if not _time(end) or end <= start or (end - target) % ROUND:
            return {}
        result.update(windowEndUs=end, horizon=(end - target) // ROUND)
    return result


class Samples:
    """One active market. Charge only contiguous intervals to the preceding check."""

    def __init__(self):
        self.key = None

    def record(self, trace, account, code, generation):
        start, at = trace.get('marketStartUs'), trace['atUs']
        if not _time(start) or not _time(at) or not start <= at < start + ROUND:
            self.key = None
            return
        key = (trace['instanceId'], trace['mode'], start, generation)
        if key != self.key or at < self.last:
            self.key = key
            self.last, self.last_wait = at, None
            self.counts = dict(positionUs=0, settlementUs=0, walletUs=0, sampledUs=0, segments=1)
        delta = at - self.last
        if delta > 1_500_000:
            self.counts['segments'] += 1
        elif delta:
            self.counts['sampledUs'] += delta
            if self.last_wait:
                self.counts[self.last_wait] += delta
        self.last, self.last_wait = at, WAIT.get(code)
        info = window(account.get('window'), start, trace.get('side'))
        if not info and not self.last_wait and not any(self.counts[k] for k in WAIT.values()):
            return
        if _time(account.get('availableUs')):
            info['availableUs'] = account['availableUs']
        trace['follow'] = dict(version=1, **info, waits=self.counts.copy())


def public(raw, start, at):
    """Rebuild all derived fields; never relay arbitrary ledger text."""
    if not isinstance(raw, dict) or raw.get('version') != 1 or not _time(start) or not _time(at):
        return {}
    info = _bounds(raw.get('windowStartUs'), raw.get('windowEndUs', UNLIMITED), start)
    if _time(raw.get('availableUs')):
        info['availableUs'] = raw['availableUs']
    waits = raw.get('waits')
    keys = (*WAIT.values(), 'sampledUs', 'segments')
    if isinstance(waits, dict) and all(type(waits.get(k)) is int and waits[k] >= 0 for k in keys):
        if (sum(waits[k] for k in WAIT.values()) <= waits['sampledUs'] <= at - start < ROUND
                and 1 <= waits['segments'] <= 201):
            info['waits'] = {k: waits[k] for k in keys}
    return dict(version=1, **info) if info else {}


def settlement(position, market):
    if position.get('status') != 'RESOLVED':
        return {}
    end, resolved = market.get('endUs'), position.get('resolvedUs')
    resolution = position.get('resolution')
    received = resolution.get('receivedUs') if isinstance(resolution, dict) else None
    if not (_time(end) and _time(resolved) and end <= resolved):
        return {}
    times = dict(resolvedUs=resolved)
    if _time(received) and received <= resolved:
        times['labelReceivedUs'] = received
        threshold = max(received, end + 60_000_000)
        if threshold <= resolved:
            times['availableUs'] = threshold
    return times


def _previous(data, updates, traces):
    """Index only the same instance's live market. Prefer actual fills over failed attempts."""
    positions = {p['orderId']: p for p in data['positions'].values()}
    index, local = {}, {}
    for t in traces:
        if t['mode'] == 'live':
            index[t['instanceId'], t['marketStartUs']] = ('no_order_observed', t['atUs'], {})
    for event in data['events']:
        d, at = event['details'], event['atUs']
        if event['type'] == 'RISK_REJECTED':
            index[d['instanceId'], at // ROUND * ROUND] = ('local_blocked', at, {})
        elif d.get('orderId'):
            local[d['orderId']] = at
    rank = ('no_order_observed', 'local_blocked', 'rejected', 'fok_zero', 'unknown', 'pending', 'partial', 'filled')
    for oid, order in data['orders'].items():
        start = order['market'].get('startUs')
        if not _time(start):
            continue
        key = order['instanceId'], start
        status, ev = order.get('status'), order.get('comparisonEvidence', {})
        known = updates.get(oid)
        if status in ('FILLED', 'PARTIAL_FILLED'):
            outcome = 'filled' if status == 'FILLED' else 'partial'
            known = known or ev.get('confirmedUs')
        elif status == 'REJECTED' and (order.get('rejectStage') or oid in local):
            outcome, known = 'local_blocked', local.get(oid)
        elif status == 'REJECTED':
            outcome = 'fok_zero' if order.get('rejectionCode') == 'fok_not_filled' else 'rejected'
            known = known or ev.get('acknowledgedUs')
        elif status in ('UNKNOWN', 'CANCELED', None):
            outcome = 'unknown'
        else:
            outcome = 'pending'
        if key not in index or rank.index(outcome) >= rank.index(index[key][0]):
            index[key] = outcome, known, positions.get(oid, {})
    return index


def annotate(data, updates):
    """Join only at export, using anonymized keys and exact sample times, never a nearest tick."""
    traces = [e['details']['decisionTrace'] for e in data['events'] if e['type'] == 'ENTRY_CHECK']
    traces.extend(o['decisionTrace'] for o in data['observations'])
    previous = _previous(data, updates, traces)
    samples = {}

    def enrich(target, iid, mode, start, at):
        if not _time(start) or not _time(at) or not start <= at < start + ROUND:
            return
        info = target.get('follow', {})
        prior = start - ROUND
        if mode == 'live' and prior >= data['startUs'] and (iid, prior) in previous:
            outcome, known, position = previous[iid, prior]
            if not _time(known) or not prior <= known <= at:
                outcome = 'pending' if _time(known) and known > at else 'unknown'
            info.update(previousMarketStartUs=prior, previousOutcome=outcome)
            if outcome in ('filled', 'partial') and position.get('resolvedUs', at + 1) <= at:
                info['previousResolvedUs'] = position['resolvedUs']
                if 'availableUs' in position:
                    info['previousAvailableUs'] = position['availableUs']
        if info:
            target['follow'] = dict(info, version=1)

    for trace in traces:
        iid, mode, at = trace['instanceId'], trace['mode'], trace['atUs']
        enrich(trace, iid, mode, trace['marketStartUs'], at)
        if 'follow' in trace:
            samples[iid, mode, at] = trace['follow']

    def trade(item, iid, mode):
        at = item.get('comparisonEvidence', {}).get('decisionUs') or item.get('decisionUs')
        start = item['market'].get('startUs')
        context = item['comparisonContext']
        if sample := samples.get((iid, mode, at)):
            context['follow'] = {**sample, **context.get('follow', {})}
        enrich(context, iid, mode, start, at)

    for item in data['orders'].values():
        trade(item, item['instanceId'], 'live')
    for event in data['events']:
        if event['type'] == 'ATTEMPT':
            d = event['details']
            trade(d['account']['pending'], d['instanceId'], d.get('mode'))
