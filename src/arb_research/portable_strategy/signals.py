"""Portable causal inventory signals; no execution, I/O or account state."""
import math

from .candles import pattern_trigger, extended_trigger
from .liquidity import fresh, SECOND

MINUTE = 60 * SECOND

ROUND = 300 * SECOND


def row_at(rows, now, lag_ms=1000):
    usable = [r for r in rows if max(r['receivedUs'], r['barEndUs'] + lag_ms * 1000) <= now
              < r['barEndUs'] + r['timeframe'] * MINUTE]
    return max(usable, key=lambda r: r['barEndUs']) if usable else None


def trend_row(spec, data, now, *, timeframe=None):
    tf = timeframe or spec['timeframe']
    key = f'{tf}:{spec["period"]}:{spec["factor"]:g}'
    return row_at(data.get('rows', {}).get(key, []), now, spec['lagMs'])


def trigger(spec, market, data, now):
    bars = {int(k): dict(open_us=v['openUs'], end_us=v['endUs'],
                        open=v['open'], high=v['high'], low=v['low'], close=v['close'])
            for k, v in data.get('five', {}).items() if v['receivedUs'] <= now}
    if spec['mode'] == 'engulfing':
        result = pattern_trigger(market, 'EG', bars)
        count = 2
    else:
        n = spec['threshold']
        result = extended_trigger(market, 'F1' if n == 1 else f'R{n}', 'binance_closed', bars, {})
        count = n + 1
        if result and not spec['reverse']:
            result['side'] = result['referenceSide']
    if result:
        received = [data['five'][str(market['startUs'] - i * ROUND)]['receivedUs']
                    for i in range(1, count + 1)]
        result['readyUs'] = max(result['readyUs'], *received)
        return result if result['readyUs'] <= now < market['endUs'] else None
    return None


def direction(spec, market, feed, data, now, trail):
    mode = spec['mode']
    row = trend_row(spec, data, now)
    if row is None:
        return None, '等待新鲜已收盘指标', {}
    feature = dict(indicator=row)
    if mode in ('S1', 'F'):
        return row['flip'], '等待真实趋势翻转', feature
    if mode == 'P':
        return row['direction'], '等待已确认趋势', feature
    if mode == 'C':
        fast = trend_row(spec, data, now, timeframe=1)
        side = fast['flip'] if fast and fast['flip'] == row['direction'] else None
        return side, '等待大周期方向与1分钟翻转一致', dict(feature, fast=fast)
    spot = feed.get('spot')
    anchor = feed.get('opens', {}).get(str(market['startUs']))
    if not fresh(spot, now) or not anchor or anchor['receivedUs'] > now:
        return None, 'Spot陈旧或缺少本场精确开盘价', feature
    atr = row['atr']
    if not atr or atr <= 0 or spot['price'] <= 0 or anchor['price'] <= 0:
        return None, 'ATR或价格预热中', feature
    price, opening = spot['price'], anchor['price']
    feature.update(spot=spot, anchor=anchor)
    if mode in ('A5', 'A6', 'A7'):
        if mode == 'A7':
            previous = [p for p in trail if market['startUs'] <= p['receivedUs'] <= now - 60 * SECOND
                        and now - 60 * SECOND - p['receivedUs'] <= 2 * SECOND]
            if not previous:
                return None, '等待本场60秒Spot历史', feature
            opening = previous[-1]['price']
        score = math.log(price / opening) / (atr / price)
        threshold = 1.5 if mode == 'A6' else 1.
        feature['score'] = score
        return ('UP' if score >= threshold else 'DOWN' if score <= -threshold else None), '等待ATR距离阈值', feature
    remaining = (market['endUs'] - now) / SECOND
    if remaining <= 0:
        return None, '市场已结束', feature
    score = abs(price - opening) / (atr * math.sqrt(remaining / 60))
    side = 'UP' if price > opening else 'DOWN' if price < opening else None
    if score < 1 or side is None:
        return None, '距离时间分数不足1', feature
    if mode in ('S3', 'S13') and row['direction'] != side:
        return None, '趋势与距离方向不一致', feature
    if mode == 'S13' and row['flip'] != side:
        return None, '等待同向真实翻转交集', feature
    return side, '条件满足', dict(feature, score=score)


def ema_allows(spec, side, data, now):
    if not spec['emaMinutes']:
        return True
    row = row_at(data.get('ema', {}).get(str(spec['emaMinutes']), []), now)
    return bool(row and row['direction'] == side)
