"""Bounded, additive comparison evidence. No execution or money decisions live here."""
from __future__ import annotations

from copy import deepcopy
import math

from .common import SECRET_KEYS, digest

MAX_BOOK_LEVELS = 20
ACCOUNT_FIELDS = (
    "id", "sizing", "cash", "step", "stopped", "failureStopped", "availableUs",
    "position", "window", "seenTrigger", "lastAttempt", "attempted", "gapPending", "segmentResetPending",
)
MARKET_FIELDS = ("marketId", "slug", "conditionId", "startUs", "endUs", "tokenByOutcome")


def decision_id(instance_id, pending, mode):
    """One opportunity identity; observing and sending are separate decisions."""
    return digest(dict(schema="v2-decision-v1", instanceId=instance_id, mode=mode,
                       marketId=pending["market"]["marketId"], side=pending["side"],
                       decisionUs=pending["decisionUs"]))


def bounded(value, *, depth=0, budget=None):
    """Only data, no credentials, arbitrary objects, unbounded collections or NaNs."""
    budget = [2048] if budget is None else budget
    budget[0] -= 1
    if budget[0] < 0 or depth > 7:
        return {"auditTruncated": True}
    if value is None or isinstance(value, (bool, int)):
        return value
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if isinstance(value, str):
        return value[:256]
    if isinstance(value, dict):
        items = [(str(k), v) for k, v in value.items() if not SECRET_KEYS.search(str(k))]
        result = {k[:80]: bounded(v, depth=depth + 1, budget=budget) for k, v in items[:48]}
        if len(items) > 48:
            result["auditTruncated"] = True
        return result
    if isinstance(value, (list, tuple)):
        result = [bounded(v, depth=depth + 1, budget=budget) for v in value[:32]]
        if len(value) > 32:
            result.append({"auditTruncated": True, "totalItems": len(value)})
        return result
    return None


def market_identity(market):
    result = {key: bounded(market.get(key)) for key in MARKET_FIELDS}
    if not result["slug"] and str(result["marketId"]).startswith("btc-updown-5m-"):
        result["slug"] = result["marketId"]
    return result


def snapshot_evidence(snapshot, now, *, features=None, quote=None):
    """Keep the top twenty levels; never describe truncated depth as complete."""
    try:
        books = {}
        for side in ("UP", "DOWN"):
            book = snapshot.get("books", {}).get(side) or {}
            levels = book.get("asks", ())
            books[side] = dict(
                asks=bounded(levels[:MAX_BOOK_LEVELS]), totalAskLevels=len(levels),
                capturedAskLevels=min(len(levels), MAX_BOOK_LEVELS),
                coverage="complete_asks" if len(levels) <= MAX_BOOK_LEVELS else "top20_only",
                **{key: bounded(book.get(key)) for key in
                   ("sourceUs", "receivedUs", "clockUncertaintyUs", "rawSourceUs", "rawReceivedUs",
                    "freshnessSource", "receiptKind", "verification")},
            )
        feed = snapshot.get("feed") or {}
        return dict(
            atUs=now, books=books, fullBudgetQuote=bounded(quote),
            signalFeatures=bounded(features),
            featureExcerpt=bounded({key: snapshot.get("data", {}).get(key) for key in ("rows", "five", "ema")}),
            featureCoverage="bounded_excerpt_not_full_core_input",
            timeSync=bounded(feed.get("timeSync")), spot=bounded(feed.get("spot")),
            fee=bounded({key: (snapshot.get("fee") or {}).get(key) for key in
                         ("rate", "exponent", "tickSize", "minOrderSize", "atUs", "source")}),
        )
    except Exception as exc:
        return dict(atUs=now, coverage="unavailable", errorType=type(exc).__name__)


def decision_evidence(instance, bundle, pending, snapshot, account_before, mode):
    """Failure to describe evidence must not change a trading state transition."""
    try:
        before = bounded({key: account_before.get(key) for key in ACCOUNT_FIELDS})
        provenance = bundle.get("provenance") or {}
        return dict(
            schemaVersion=1, decisionId=pending.get("decisionId") or decision_id(instance["id"], pending, mode),
            definitionHash=bundle.get("definitionHash"), sourceHash=bundle.get("runtime", {}).get("sourceHash"),
            configHash=instance.get("configHash"), contentHash=instance.get("contentHash"),
            provenance={key: bounded(provenance.get(key)) for key in ("source", "accountId", "registryFingerprint")},
            strategyId=bundle.get("strategy", {}).get("id"), sizing=account_before.get("sizing"),
            instanceId=instance["id"], mode=mode, market=market_identity(pending["market"]),
            side=pending["side"], budget=pending["budget"], cap=pending["cap"],
            amountMode=instance.get("config", {}).get("amountMode", "total"), amountPolicyVersion=instance.get("config", {}).get("amountPolicyVersion", 1),
            budgetMeaning="strategy_rung; principal mode adds fee reserve only at live execution",
            step=account_before.get("step"), initialCapital=instance.get('account', {}).get(
                'fundedAllocation', instance.get('config', {}).get('allocation')),
            decisionUs=pending["decisionUs"], dueUs=pending.get("dueUs"),
            submittedUs=None, acknowledgedUs=None, confirmedUs=None, exchangeExecutionUs=None,
            accountBefore=before, accountStateHash=digest({k: v for k, v in before.items() if k != "id"}),
            accountHashCoverage="selected_runtime_state_before_decide",
            decisionSnapshot=snapshot_evidence(snapshot, pending["decisionUs"], features=pending.get("features")),
            submissionSnapshot=None, shadowImplemented=False, coverage="bounded_snapshot",
            limitations=["独立纸上账户不是同源影子模拟；相同规则不代表相同资金状态或行情机会。",
                         "盘口仅保留前20档；完整预算报价摘要不证明20档以外的盘口可重建。",
                         "submittedUs为本机发送前持久化边界，不证明平台收到；confirmedUs为本机首次确认观察时间。",
                         "未知交易所执行时间保持null；特征摘录有界，不能宣称完整输入一致。"],
        )
    except Exception as exc:
        return dict(schemaVersion=1, decisionId=pending.get("decisionId"), coverage="unavailable",
                    errorType=type(exc).__name__, shadowImplemented=False, exchangeExecutionUs=None)


def link(order):
    """Legacy orders have no invented decision identity."""
    if order.get('manualTest'):
        return {'manualTest': True}
    return {"decisionId": order["decisionId"]} if order.get("decisionId") else {}


def evidence_copy(order):
    return deepcopy(order.get("comparisonEvidence"))
