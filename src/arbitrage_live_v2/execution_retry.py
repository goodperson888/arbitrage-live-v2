"""Bounded retries of one execution intent; never mutate strategy opportunity state.

Only a synchronous, explicit FOK zero-fill rejection can arm a retry. UNKNOWN,
local checks and reconciliation do not enter this path. Shared signals remain
authoritative; the opt-in execution variant does not rerun probe/decide.
"""

from __future__ import annotations

from copy import deepcopy

from .common import dec
from .liquidity_guard import policy


def proven_zero(order):
    return bool(order and order["status"] == "REJECTED" and order.get("rejectionCode") == "fok_not_filled"
                and not order.get("remoteId") and not order.get("tradeIds")
                and not dec(order["confirmedCost"]) and not dec(order["confirmedQuantity"]))


def schedule(order, inst, now, session):
    settings = policy(inst["config"])
    if not settings["fokRetryEnabled"] or order.get("rejectionCode") != "fok_not_filled":
        return None, None
    if not proven_zero(order):
        return None, "回执不能证明整单零成交，禁止重试"
    attempt = order.get("attempt", 1)
    # An unsent local intent is not a venue submission. Keep attempt unique for audit IDs.
    if attempt - int(bool(order.get('localRecheckUsed'))) > settings["fokMaxRetries"]:
        return None, "已达到最大重试次数（不含首次）"
    first = order.get("firstCreatedUs", order["createdUs"])
    deadline = first + settings["fokRetryWindowMs"] * 1000
    due = now + settings["fokRetryIntervalMs"] * 1000
    if due >= deadline:
        return None, "原始机会的重试有效期不足"
    return dict(orderId=order["id"], rootOrderId=order.get("rootOrderId", order["id"]),
                localRecheckUsed=bool(order.get('localRecheckUsed')),
                attempt=attempt + 1, dueUs=due, expiresUs=deadline, session=session,
                configHash=inst["configHash"], cycleId=inst["account"]["cycleId"],
                step=inst["account"]["step"], budget=order.get("nominalAmount", order["budget"])), None


def validate(retry, order, inst, snap, now, session, core, spec, trail, *, order_id=None, check_book=True):
    """Return a Chinese terminal reason; no bookkeeping/first-opportunity reset."""
    account = inst["account"]
    if spec['mode'] == 't121':
        return 'T121 每场仅尝试一次，禁止重试'
    if retry["session"] != session or retry["configHash"] != inst["configHash"]:
        return "会话或配置已改变，原机会不重试"
    if now >= retry["expiresUs"]:
        return "原始机会的重试有效期已过"
    pending = account["pending"]
    if (account["stopped"] or account["failureStopped"] or account["position"]
            or (pending and (order_id is None or pending.get("orderId") != order_id))
            or account["cycleId"] != retry["cycleId"] or account["step"] != retry["step"]
            or now < account["availableUs"]):
        return "轮次、档位或资金释放状态已改变，原机会不重试"
    market = snap.get("market")
    if not market or any(market.get(key) != order["market"].get(key) for key in
                         ("marketId", "conditionId", "tokenByOutcome", "startUs", "endUs")):
        return "市场已改变，原机会不重试"
    remaining = (market["endUs"] - now) / 1_000_000
    if not spec["minRemaining"] <= remaining <= spec["maxRemaining"] or now >= market["endUs"]:
        return "已超出原策略入场窗口，原机会不重试"
    runtime = core.runtime
    if check_book and not runtime.book_allowed(spec, snap["books"].get(order["side"]), now):
        return "盘口陈旧或卖一不在原入场范围，原机会不重试"
    if spec["mode"] in {"window", "engulfing"}:
        window = account["window"]
        if not window or window["side"] != order["side"] or now >= window["expiresUs"]:
            return "原策略触发窗口已失效，原机会不重试"
    else:
        side, reason, _ = runtime.direction(spec, market, snap["feed"], snap["data"], now, trail)
        if side != order["side"]:
            return "原策略方向不再满足：" + reason
        if not runtime.ema_allows(spec, side, snap["data"], now):
            return "当前EMA不再允许原方向，原机会不重试"
    return None


def intent(order, retry, now):
    """Same strategy intent/budget; a new local send attempt gets fresh signing."""
    result = dict(market=deepcopy(order["market"]), side=order["side"],
                  budget=order.get("nominalAmount", order["budget"]),
                  cap=order["strategyCap"], decisionUs=order.get("decisionUs", order["createdUs"]),
                  dueUs=now, features=deepcopy(order.get("features", {})),
                  decisionId=order.get("decisionId"), retryOf=order["id"],
                  rootOrderId=retry["rootOrderId"], attempt=retry["attempt"],
                  firstCreatedUs=order.get("firstCreatedUs", order["createdUs"]),
                  localRecheckUsed=retry.get('localRecheckUsed', False), retryContext=deepcopy(retry))
    if order.get("comparisonEvidence"):
        result["comparisonEvidence"] = deepcopy(order["comparisonEvidence"])
    return result
