"""Closed-candle transport validation. Indicators belong to the shared core."""
import math

from .common import Rejected, dec

MINUTE = 60_000_000
GRACE_US = 2_000_000
LABELS = {'repairing': '已收盘分钟线缺失，正在补齐', 'failed': '分钟线未补齐，等待自动重试',
          'repaired': '已按时间顺序补齐分钟线', 'reseeded': '长时间离线，已重新加载连续历史'}


def with_volume(bar, value):
    """Base asset BTC volume only. Missing volume must not invalidate price-only strategies."""
    if type(value) in (str, int, float):
        try:
            volume = float(value)
        except (ValueError, OverflowError):
            return bar
        if math.isfinite(volume) and 0 < volume <= 21_000_000:
            bar['volume'] = volume
    return bar


def parse(rows, tf, boundary, received, validate, *, start=None):
    """Use the boundary at request start, never advance it during the HTTP round trip."""
    width = tf * MINUTE
    closed, opens = [], {}
    for row in rows:
        stamp = int(row[0]) * 1000
        end = stamp + width
        if stamp % width or (len(row) > 6 and (int(row[6]) + 1) * 1000 != end):
            raise Rejected('历史K线边界不匹配')
        if tf == 1 and stamp <= received:
            opens[str(stamp)] = dict(price=float(dec(row[1], minimum='0.00000001')), receivedUs=received)
        if end > boundary:
            if start is not None:
                raise Rejected('补齐响应包含范围外K线')
            continue
        bar = dict(openUs=stamp, endUs=end, open=float(row[1]), high=float(row[2]),
                   low=float(row[3]), close=float(row[4]))
        if tf == 1 and len(row) > 5:
            with_volume(bar, row[5])
        validate(tf, bar, received)
        if closed and stamp != closed[-1]['endUs']:
            raise Rejected('历史K线重复、乱序或缺失')
        closed.append(bar)
    if (not closed or closed[-1]['endUs'] != boundary
            or start is not None and closed[0]['openUs'] != start):
        raise Rejected('缺少指定范围内的已收盘K线')
    return closed, opens


def public(raw):
    if not isinstance(raw, dict):
        return {}
    result = {k: raw[k] for k in ('lastEndUs', 'firstMissingEndUs', 'targetUs', 'missing', 'filled',
                                   'durationMs', 'atUs', 'attempts')
              if type(raw.get(k)) is int and 0 <= raw[k] < 2**63}
    status = raw.get('status')
    if isinstance(status, str) and status in LABELS:
        result.update(status=status, message=LABELS[status])
    return result


def public_view(raw):
    if not isinstance(raw, dict):
        return {}
    return dict(lastEndUs=public(raw).get('lastEndUs', 0), blocked=raw.get('blocked') is True,
                recent=public(raw.get('recent')))
