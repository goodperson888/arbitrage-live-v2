"""Live execution policy; deliberately separate from the shared 1U signal probe."""

from __future__ import annotations

from decimal import Decimal as D, ROUND_FLOOR

from .common import Rejected, dec
from .pricing import fee_per_share, fresh

VERSION = 2
ORDER_TYPE = "FOK"
DEFAULT_USAGE_PCT = "80"
DEFAULTS = dict(depthReview="both", depthHeadroomEnabled=False, minOrderPolicy="venue", fokRetryEnabled=False,
                fokMaxRetries=2, fokRetryIntervalMs=1000, fokRetryWindowMs=5000)
RETRY_FIELDS = frozenset(field for field in DEFAULTS if field.startswith('fok'))
CONFIG_FIELDS = {*DEFAULTS, "maxDepthUsagePct", "localBookRecheck"}


def normalize_options(config, changes):
    result = dict(config)
    for key in CONFIG_FIELDS & changes.keys():
        value = changes[key]
        if key in {"depthHeadroomEnabled", "fokRetryEnabled", "localBookRecheck"}:
            if type(value) is not bool and value not in ("true", "false"):
                raise Rejected(f"{key}必须为明确的开启或关闭")
            result[key] = value is True or value == "true"
        elif key == 'depthReview':
            if not isinstance(value, str) or value not in ('both', 'final', 'entry'):
                raise Rejected('请选择有效的盘口深度复查方式')
            result[key] = value
        elif key == "minOrderPolicy":
            if not isinstance(value, str) or value not in {"strict", "venue"}:
                raise Rejected("最低份额校验必须为本地严格拦截或仅提示交平台判断")
            result[key] = value
        elif key == "maxDepthUsagePct":
            result[key] = str(dec(value, minimum=1, maximum=100))
        else:
            maximum = 5 if key == "fokMaxRetries" else 10000
            number = dec(value, minimum=0 if key == "fokMaxRetries" else 1000, maximum=maximum)
            if isinstance(value, bool) or number != int(number):
                raise Rejected(f"{key}必须为范围内整数")
            if key != "fokMaxRetries" and int(number) % 1000:
                raise Rejected("重试间隔和有效期必须为整秒，策略按1秒决策格运行")
            result[key] = int(number)
    for key, value in DEFAULTS.items():
        result.setdefault(key, value)
    if result['depthHeadroomEnabled'] and 'depthReview' not in changes and 'depthHeadroomEnabled' in changes:
        # An older UI can still turn on headroom without knowing about depthReview.
        result['depthReview'] = 'both'
    if result['depthHeadroomEnabled'] and result['depthReview'] != 'both':
        raise Rejected('启用额外盘口余量时须在签名前和发送前均复查深度')
    if result["fokRetryEnabled"] and result["fokMaxRetries"] < 1:
        raise Rejected("开启重试时，最大重试次数至少为1（不含首次）")
    if result["fokRetryEnabled"] and result["fokRetryWindowMs"] <= result["fokRetryIntervalMs"]:
        raise Rejected("重试有效期必须大于间隔，否则没有可执行的重试时间")
    return result


def policy(config, bundle=None):
    from . import amounts
    if config.get("executionPolicyVersion", VERSION) != VERSION:
        raise Rejected("未知实盘执行规则版本，禁止新增订单")
    usage = dec(config.get("maxDepthUsagePct", DEFAULT_USAGE_PCT), minimum=1, maximum=100)
    options = normalize_options({}, {key: config[key] for key in CONFIG_FIELDS if key in config})
    result = dict(version=VERSION, orderType=ORDER_TYPE, depthScope="all_asks_within_cap",
                maxDepthUsagePct=str(usage), feeIncluded=True,
                **{key: options[key] for key in DEFAULTS})
    if amounts.mode(config) == "principal":
        result.update(amountMode="principal", amountPolicyVersion=amounts.VERSION, feeIncluded=False)
    if (bundle or {}).get('runtime', {}).get('family') == 't121':
        result.update(fokRetryEnabled=False, firstSubmissionOnly=True)
    # Absence means off for older ledgers, including their historical order hashes.
    if 'localBookRecheck' in options:
        result['localBookRecheck'] = options['localBookRecheck']
    return result


def preset(config):
    p = policy(config)
    return {key: p.get(key, False) for key in CONFIG_FIELDS}


def evaluate(levels, budget, cap, fee, config, *, quantity=None):
    """Fee-inclusive capacity across every eligible ask; prices above cap never count.

    This is additional execution headroom, not a smaller order or a change to the
    shared probe/decide. Decimal calculations retain precision at the boundary.
    """
    settings = policy(config)
    budget, cap = dec(budget, minimum="0.01"), dec(cap)
    rate, exponent = dec(fee["rate"]), dec(fee["exponent"])
    capacity, count, visible = D(0), 0, D(0)
    for raw_price, raw_size in levels:
        price, size = dec(raw_price), dec(raw_size)
        if not (0 < price <= cap and size > 0):
            continue
        if quantity is None:
            visible += size
        size = size if quantity is not None else size.quantize(D(".01"), rounding=ROUND_FLOOR)
        if not size:
            continue
        capacity += size if quantity is not None else size * (price + fee_per_share(price, rate, exponent))
        count += 1
    maximum = dec(settings["maxDepthUsagePct"]) if settings["depthHeadroomEnabled"] else D(100)
    if quantity is not None:
        quantity = dec(quantity, minimum=".000001")
        required = quantity * 100 / maximum
        allowed = capacity * maximum >= quantity * 100
        return dict(settings, allowed=allowed, budget=str(budget), cap=str(cap),
                    quantity=str(quantity), availableShares=str(capacity), requiredShares=str(required),
                    effectiveUsagePct=str(maximum), eligibleLevels=count,
                    usagePct=str(quantity * 100 / capacity) if capacity else None,
                    message=f"限价{cap}内{count}档共{capacity:.6f}份；最终签名{quantity}份，"
                            f"需至少{required:.6f}份（占用上限{maximum}%）；"
                            + ("完整深度通过，FOK整单成交或零成交" if allowed else "盘口余量不足，不签名、不发送"))
    required = budget * 100 / maximum
    allowed = capacity * maximum >= budget * 100
    result = dict(settings, effectiveUsagePct=str(maximum), allowed=allowed, budget=str(budget), cap=str(cap),
                  availableBudget=str(capacity), availableShares=str(visible), requiredBudget=str(required), eligibleLevels=count,
                  usagePct=str(budget * 100 / capacity) if capacity else None)
    result["message"] = (
        f"限价{cap}内{count}档累计可承接{capacity:.4f}U（含费）；"
        f"本单{budget}U，{'占用上限' + str(maximum) + '%' if settings['depthHeadroomEnabled'] else '额外盘口余量关闭'}，需至少{required:.4f}U；"
        + ("余量通过，FOK整单成交或零成交" if allowed else "盘口余量不足，不签名、不发送")
    )
    return result


def require(levels, budget, cap, fee, config, *, quantity=None):
    result = evaluate(levels, budget, cap, fee, config, quantity=quantity)
    if not result["allowed"]:
        raise Rejected(result["message"])
    return result


class BookMoved(Rejected):
    """The local price or liquidity check failed before dispatch."""


def review_depth(book, order, fee, config, *, final, ask_min):
    """Initial full depth is mandatory. A lighter repeat check never changes the signed order."""
    from . import amounts

    levels, cap = book['asks'], order['cap']
    mode = 'both' if order.get('manualTest') else policy(config)['depthReview']
    strict = mode == 'both' or (mode == 'final' and final)
    if not strict:
        best = min((dec(p) for p, size in levels if dec(size) > 0), default=None)
        if best is None or not dec(ask_min) <= best <= dec(cap):
            raise BookMoved('最新卖一为空或超出策略允许价格区间；不发送')
        if not final:
            # The caller discards the signing snapshot. Do not total depth just to throw it away.
            return {}
    # The comparison snapshot keeps only 20 levels. Quote the full send book for
    # evidence even in entry-only mode; never reuse an old price or veto thin size.
    quote = amounts.quote(levels, order.get('nominalAmount', order['budget']), cap,
                          order['execution']['rules'], config)
    if not quote:
        if strict:
            raise BookMoved('限价内完整预算深度不足')
        quote = dict(fullBudgetAvailable=False)
    depth = evaluate(levels, order['budget'], cap, fee, config, quantity=order['quote'].get('shares'))
    if strict and not depth['allowed']:
        raise BookMoved(depth['message'])
    if not strict:
        depth.update(advisoryOnly=True, message='仅记录当前深度，交平台 FOK 判断整单成交或零成交')
    quote['liquidity'] = depth
    return quote


def local_depth(snap, now, order, config):
    """Only same-market public numbers; diagnostics may never block release of a local intent."""
    try:
        side = order['side']
        if snap['market']['tokenByOutcome'][side] != order['tokenId']:
            return {}
        book = snap['books'][side]
        depth = evaluate(book['asks'], order['budget'], order['cap'], snap['fee'], config,
                         quantity=order['quote'].get('shares'))
        return dict(_observation(book, now), quantity=order['execution']['shares'],
                    **{k: depth[k] for k in ('cap', 'availableShares', 'requiredShares', 'requiredBudget',
                                              'availableBudget', 'eligibleLevels') if k in depth})
    except (KeyError, TypeError, ValueError, ArithmeticError):
        return {}


def _observation(book, now):
    result = dict(source=book.get('freshnessSource', 'unknown'),
                  rawAgeUs=now-book.get('rawSourceUs', book['sourceUs']),
                  receiptAgeUs=now-book['receivedUs'])
    if book.get('asks'):
        result['bestAsk'] = str(min(dec(row[0]) for row in book['asks']))
    return result


def rejection_depth(feed, before, sent_us, order, clock):
    """Best-effort local observations only, after the POST has returned."""
    try:
        side = order['side']
        prior = before['books'][side]
        result = dict(sendAgeUs=sent_us - prior['sourceUs'], status='unavailable',
                      send=_observation(prior, sent_us), beforeShares=order['sendLiquidity']['availableShares'],
                      quantity=order['execution']['shares'], cap=str(order['cap']))
        after = feed.snapshot()
        now = clock()
        market = after.get('market') or {}
        if (market.get('marketId') != order['market']['marketId']
                or market.get('tokenByOutcome', {}).get(side) != order['tokenId']):
            return dict(result, reason='market_changed')
        if before['feed'].get('bookGeneration') != after['feed'].get('bookGeneration'):
            return dict(result, reason='subscription_changed')
        book = after['books'].get(side)
        if not book:
            return dict(result, reason='missing')
        result.update(response=_observation(book, now), responseAgeUs=now-book['sourceUs'])
        if not fresh(book, now):
            return dict(result, reason='stale')
        if book['receivedUs'] <= prior['receivedUs'] or book['sourceUs'] < prior['sourceUs']:
            reason = 'older' if book['sourceUs'] < prior['sourceUs'] else 'unchanged'
            return dict(result, status='no_update', reason=reason)
        cap = dec(order['cap'])
        shares = sum((dec(size, minimum=0) for price, size in book['asks'] if 0 < dec(price) <= cap), D(0))
        return dict(result, status='updated', availableShares=str(shares))
    except Exception:
        # A diagnostic failure must never turn a known refusal into UNKNOWN.
        return dict(status='unavailable')


def migrate(store, state):
    """Add policy/config hashes once; keep all old order and audit evidence intact."""
    from .core import run_config_hash

    if state.get("executionPolicyVersion") == VERSION:
        return
    if state.get("executionPolicyVersion") not in (None, 1):
        raise Rejected("未知已保存执行规则版本，不能自动重置")
    configs = [state["config"], *(i["config"] for i in state["instances"].values())]
    for config in configs:
        config.setdefault("maxDepthUsagePct", DEFAULT_USAGE_PCT)
        # Preserve saved 80% and one-shot behavior. New options require review/save.
        config.setdefault("depthHeadroomEnabled", True)
        config.setdefault("minOrderPolicy", "strict")
        for key, value in DEFAULTS.items():
            config.setdefault(key, value)
        config["executionPolicyVersion"] = VERSION
        policy(config)
    for inst in state["instances"].values():
        previous = inst["configHash"]
        inst["configHash"] = run_config_hash(state["bundles"][inst["contentHash"]], inst["config"])
        store.event("EXECUTION_CONFIG_MIGRATED", instanceId=inst["id"], previousConfigHash=previous,
                    configHash=inst["configHash"], policy=policy(inst["config"]),
                    cycleId=inst["account"]["cycleId"], preservedOrders=True)
    state["executionPolicyVersion"] = VERSION
    store.event("EXECUTION_POLICY_MIGRATED", policy=policy(state["config"]), mode="observe")
