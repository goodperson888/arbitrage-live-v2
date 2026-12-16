"""Read-only inspection of a 1 U manual BUY. Never issues a confirmation ticket."""
import re

from . import amounts, entry_audit, liquidity_guard, order_rules
from .common import Rejected, dec
from .pricing import fresh

NOMINAL = '1'
REASONS = {
    'passed': '盘口检查通过', 'above_cap': '最低卖价高于限价', 'empty': '当前没有卖单',
    'depth': '限价内累计深度不足', 'headroom': '可成交量不满足已设盘口余量',
    'book': '盘口缺失或已过期', 'fee': '等待新鲜费率', 'custom_tick': '自定义限价不符合价格步长',
    'minimum': '低于本地最低份额要求', 'precision': '订单精度或市场约束未通过',
    'blocked': '试单条件未通过', 'ready': '预检通过，尚未发送',
}


def custom_price(data):
    if 'customCap' not in data:
        return None
    value = data['customCap']
    if not isinstance(value, str) or not re.fullmatch(r'0?\.[0-9]{1,4}', value) or not 0 < dec(value) < 1:
        raise Rejected('自定义限价须在 0 与 1 之间，最多四位小数，如 0.53')
    return str(dec(value))


def side_depth(snap, now, side, config, strategy, custom):
    book = snap['books'].get(side)
    row = dict(side=side, capMode='custom' if custom else 'strategy', strategyCap=str(strategy),
               amountMode=amounts.mode(config), nominal=NOMINAL, cap=custom or str(strategy))
    if not fresh(book, now, config['maxBookAgeUs']):
        return dict(row, code='book')
    asks = book['asks']
    best = min((dec(p) for p, q in asks if dec(p) > 0 and dec(q) > 0), default=None)
    if best is not None:
        row['bestAsk'] = str(best)
    fee = snap.get('fee')
    if not fee or not 0 <= now - fee['atUs'] <= 30_000_000:
        return dict(row, code='fee')
    try:
        rules = order_rules.constraints(fee, book, config)
        tick = dec(rules['tickSize'])
        row.update(tickSize=str(tick), minShares=rules['minShares'])
        if custom and (not tick <= dec(custom) <= 1 - tick or dec(custom) % tick):
            return dict(row, code='custom_tick')
        cap = order_rules.execution_cap(custom or strategy, rules)
        row['cap'] = str(cap)
        plan = amounts.plan(NOMINAL, cap, rules) if row['amountMode'] == 'principal' else {}
        budget = plan.get('budget', NOMINAL)
        depth = liquidity_guard.evaluate(asks, budget, cap, rules, config, quantity=plan.get('shares'))
        row.update({k: depth[k] for k in ('availableShares', 'eligibleLevels', 'availableBudget',
                    'requiredShares', 'requiredBudget', 'effectiveUsagePct', 'budget') if k in depth})
        if plan:
            row['shares'] = plan['shares']
        if best is None:
            return dict(row, code='empty')
        if best > cap:
            return dict(row, code='above_cap')
        quote = amounts.quote(asks, NOMINAL, cap, rules, config)
        if not quote:
            return dict(row, code='depth')
        execution = order_rules.check(budget, cap, quote, rules)
        row.update(shares=execution['shares'], minimumWarning=bool(execution['minimumWarnings']))
        return dict(row, code='passed' if depth['allowed'] else 'headroom')
    except Rejected as exc:
        return dict(row, code='minimum' if entry_audit.code(exc) == 'minimum' else 'precision')


def message(row):
    code = row['code']
    text = REASONS[code]
    if code == 'custom_tick':
        return f"{text}，步长 {row['tickSize']}，请重新填写"
    if code in ('above_cap', 'depth', 'empty', 'headroom'):
        parts = [text, f"卖一 {row.get('bestAsk', '无')}，限价 {row['cap']} 内 {row['eligibleLevels']} 档共 {row['availableShares']} 份"]
        if 'requiredShares' in row:
            parts.append(f"需至少 {row['requiredShares']} 份")
        else:
            parts.append(f"含费可承接 {row['availableBudget']} U，需 {row['requiredBudget']} U")
        return '，'.join(parts)
    return text
