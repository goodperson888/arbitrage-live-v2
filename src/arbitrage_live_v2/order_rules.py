"""FOK BUY execution constraints, independent of the core's theoretical probe.

Precision matches polymarket-client==0.22.0. Metadata minima come from the
CLOB book/market, not Gamma's differently documented orderMinSize. The reviewed
execution policy chooses strict local enforcement or warning/venue decision.
"""

from __future__ import annotations

from decimal import Decimal as D, ROUND_FLOOR

from .common import Rejected, dec, digest
from .pricing import fee_per_share
from . import liquidity_guard
from . import amounts

SHARE_DECIMALS = amounts.SHARE_DECIMALS


def constraints(fee, book, config=None):
    tick = dec(book.get("tickSize") or fee["tickSize"])
    minimum = book.get("minOrderSize")
    if minimum is None and fee.get("minOrderUnit") == "shares":
        minimum = fee.get("minOrderSize")
    if minimum is None:
        raise Rejected("等待CLOB实时最小订单份额；不能用默认值或Gamma金额限制代替")
    if tick not in SHARE_DECIMALS:
        raise Rejected("当前价格tick不受固定SDK支持，等待兼容精度")
    return dict(
        orderType=liquidity_guard.ORDER_TYPE,
        side="BUY",
        tickSize=str(tick),
        minShares=str(dec(minimum, minimum="0.000001")),
        rate=fee["rate"],
        exponent=fee["exponent"],
        minOrderPolicy=liquidity_guard.policy(config or {})["minOrderPolicy"],
        source="CLOB book/clob-market min size（份额），固定SDK 0.22.0",
    )


def check(budget, cap, quote, rules, *, encoded=None):
    budget, cap = dec(budget), dec(cap)
    if rules.get("minOrderPolicy", "strict") not in {"strict", "venue"}:
        raise Rejected("未知最低份额校验模式")
    if rules.get("orderType", liquidity_guard.ORDER_TYPE) != liquidity_guard.ORDER_TYPE:
        raise Rejected("新增订单必须使用FOK整单成交或零成交；旧订单仅允许继续对账")
    tick = dec(rules["tickSize"])
    if tick not in SHARE_DECIMALS or not tick <= cap <= 1 - tick or cap % tick:
        raise Rejected(f"FOK价格 {cap} 必须为tick {tick}的整数倍且在[tick,1−tick]内；不自动抬价")
    rate, exponent = dec(rules["rate"]), dec(rules["exponent"])
    unit = fee_per_share(cap, rate, exponent)
    requested = dec(quote["principal"]).quantize(D(".01"), rounding=ROUND_FLOOR)
    if quote.get('amountMode') != 'principal' and quote.get('amountPolicyVersion') == amounts.VERSION:
        requested = min(requested, amounts.principal_limit(budget, cap, rules))
        if requested != dec(quote.get('signingPrincipal')):
            raise Rejected('含费预算与签名本金不符，请重新预检')
    # Same fee guard as the pinned SDK; max_spend already includes the fee.
    amount = min(requested, budget / (1 + unit / cap)).quantize(D(".01"), rounding=ROUND_FLOOR)
    extra = {}
    if quote.get("amountMode") == "principal":
        extra = amounts.plan(quote["nominalAmount"], cap, rules)
        if (budget != dec(extra["budget"]) or requested != dec(extra["principal"])
                or quote.get("feeReserve") != extra["feeReserve"]):
            raise Rejected("本金与手续费预留不一致；禁止缩减本金或突破已审阅总上限")
        if amount != requested:
            raise Rejected("手续费预留不足以保留签名本金；不自动减额或增加总上限")
    shares = (amount / cap).quantize(D(10) ** -SHARE_DECIMALS[tick], rounding=ROUND_FLOOR)
    if encoded is not None:
        maker, taker = encoded
        actual_amount, actual_shares = dec(maker) / 1000000, dec(taker) / 1000000
        if actual_amount != amount or actual_shares != shares:
            raise Rejected("SDK实际签名金额/份额与本地FOK精度预检不一致；等待重新核验市场约束")
    if amount <= 0 or shares <= 0 or amount >= shares * (cap + D(".0001")):
        raise Rejected("FOK取整后金额/份额无法保持价格保护；需审阅首档预算或等待合适盘口")
    minimum = dec(rules["minShares"])
    warnings = []
    if shares < minimum:
        message = (
            f"FOK编码份额 {shares} 小于CLOB最小 {minimum} 份；总支出上限{budget}U，"
            f"费前本金仅{amount}U。需满足取整后本金/限价≥{minimum}份；请审阅首档，不自动加额"
        )
        if rules.get("minOrderPolicy", "strict") == "strict":
            failure = Rejected(message)
            failure.order_details = dict(budget=str(budget), principal=str(amount), shares=str(shares),
                                         rules=rules, feeIncluded=not bool(extra), minimumWarnings=[])
            failure.order_details.update(extra)
            raise failure
        warnings.append(
            f"盘口元数据标注最小{minimum}份；本次FOK编码{shares}份，含费预算{budget}U，"
            f"费前本金{amount}U；当前仅提示，由平台/SDK最终判断，可能拒单，不自动加额"
        )
    result = dict(
        version=1,
        rulesHash=digest(rules),
        principal=str(amount),
        shares=str(shares),
        makerAmount=str(int(amount * 1000000)),
        takerAmount=str(int(shares * 1000000)),
        budget=str(budget),
        feeIncluded=True,
        minimumWarnings=warnings,
        rules=rules,
    )
    result.update(extra)
    return result


def execution_cap(strategy_cap, rules):
    """Map an exclusive core cap to an exchange tick by rounding DOWN only."""
    cap, tick = dec(strategy_cap), dec(rules["tickSize"])
    result = (cap / tick).to_integral_value(rounding=ROUND_FLOOR) * tick
    if result < tick:
        raise Rejected("原策略限价低于最小tick，无合法FOK价格；不抬高原策略价格上限")
    return result


def preview(snap, now, budget, strategy_cap, max_book_age, config=None):
    from .pricing import fresh

    results = []
    for side in ("UP", "DOWN"):
        try:
            if dec(budget) <= 0:
                raise Rejected("实例已停止，无下一笔订单")
            fee, book = snap.get("fee"), snap["books"].get(side)
            if not fee or not 0 <= now - fee["atUs"] <= 30000000:
                raise Rejected("等待新鲜真实费率")
            if not fresh(book, now, max_book_age):
                raise Rejected("等待新鲜盘口")
            rules = constraints(fee, book, config)
            cap = execution_cap(strategy_cap, rules)
            quote = amounts.quote(book["asks"], budget, cap, rules, config or {})
            if not quote:
                raise Rejected("合法tick限价内完整预算深度不足")
            total = quote.get("budget", budget)
            details = check(total, cap, quote, rules)
            liquidity = liquidity_guard.evaluate(book["asks"], total, cap, fee, config or {},
                                                  quantity=quote.get("shares"))
            results.append(
                dict(
                    side=side,
                    allowed=liquidity["allowed"],
                    message=f"编码{details['shares']}份 / 元数据最小{rules['minShares']}份；" + liquidity["message"]
                            + ("；" + "；".join(details["minimumWarnings"]) if details["minimumWarnings"] else ""),
                    details=details,
                    liquidity=liquidity,
                )
            )
        except Rejected as exc:
            result = dict(side=side, allowed=False, message=str(exc))
            if getattr(exc, "order_details", None):
                result["details"] = exc.order_details
            results.append(result)
    return results
