"""Allowlisted transfer format. Never copy a ledger object or an exchange response wholesale."""

import hashlib
import math
import re

from . import decision_trace, entry_motion
from .common import Rejected
from .store import OPEN_ORDERS

LOCAL = ("SIGN_GATE_REJECTED", "PREPARE_REJECTED", "SEND_GATE_REJECTED")
CONTROL = ("LIVE_PAUSED", "INSTANCE_STOPPED", "STRATEGY_ACTIVATED", "LIVE_ENABLED", "PROCESS_STARTED")
KINDS = (*CONTROL, *LOCAL, "ATTEMPT", "ENTRY_CHECK", "RISK_REJECTED")
CODES = (
    "fok_not_filled",
    "market_buy_minimum",
    "post_only_mode",
    "market_not_ready",
    "invalid_nonce",
    "invalid_expiration",
    "post_only_would_cross",
    "fak_not_filled",
)
TIMINGS = (
    "recognitionToQueueUs queueUs signReviewUs signLoadUs finalLoadUs metadataRefreshUs "
    "recognitionToBlockUs prepareUs finalReviewUs recognitionToSendUs httpResponseUs recognitionToResponseUs"
)
DEPTH = (
    "cap bestAsk bestAskShares availableShares requiredShares quantity beforeShares availableBudget "
    "requiredBudget eligibleLevels effectiveUsagePct sendAgeUs responseAgeUs rawAgeUs receiptAgeUs"
)
REASONS = (
    "盘口超过2秒",
    "盘口陈旧",
    "盘口缺失",
    "限价内完整预算深度不足",
    "盘口余量不足",
    "深度不足",
    "信号过期或已换场",
    "实盘授权已撤销或策略已切换",
    "校时挂起",
    "风控拒绝",
    "等待新鲜盘口",
    "已核对可用资金或授权额度不足",
    "缺少新鲜真实费率",
    "校时未就绪、已过期或不确定度过大",
)


def obj(value):
    return value if isinstance(value, dict) else {}


def numbers(raw, fields):
    out = {}
    for key in fields.split():
        value = raw.get(key)
        if type(value) is int and abs(value) < 2**53:
            out[key] = value
        elif not key.endswith("Us") and (
            (type(value) is float and math.isfinite(value) and abs(value) < 2**53)
            or (
                isinstance(value, str)
                and re.fullmatch(r"-?(?:[0-9]{1,14}(?:\.[0-9]{1,32})?|\.[0-9]{1,32})", value)
            )
        ):
            out[key] = value
    return out


def enums(raw, **fields):
    return {k: raw[k] for k, choices in fields.items() if raw.get(k) in choices}


def hashes(raw, fields):
    return {
        k: v for k in fields.split() if isinstance(v := raw.get(k), str) and re.fullmatch("[a-f0-9]{64}", v)
    }


def bundle(raw):
    provenance = raw["provenance"]
    sid, source, mode = raw["strategy"]["id"], provenance["source"], raw["sizing"]["mode"]
    if mode not in ("fixed", "martin11") or not all(
        re.fullmatch("[a-zA-Z0-9][a-zA-Z0-9_-]{0,63}", x) for x in (sid, source)
    ):
        raise Rejected("历史策略身份无效，不能导出")
    namespace = "inventory-paper-v1" if source == "inventory" else "paper-batch-v1:" + source
    account = f"{namespace}:{sid}:{mode}"
    origin = dict(source=source, accountId="unknown", **hashes(provenance, "registryFingerprint"))
    # The bundle permits arbitrary accountId text. Only export a known paper ledger identifier.
    if provenance.get("accountId") == account:
        origin["accountId"] = account
    return dict(
        strategy=dict(id=sid, name=sid),
        sizing=dict(mode=mode),
        provenance=origin,
        runtime=hashes(raw["runtime"], "sourceHash"),
        **hashes(raw, "definitionHash contentHash"),
    )


def market(raw):
    out = numbers(raw, "startUs endUs")
    for key, pattern in [("slug", r"btc-updown-5m-[0-9]{9,11}"), ("marketId", r"[0-9]{1,16}")]:
        if isinstance(raw.get(key), str) and re.fullmatch(pattern, raw[key]):
            out[key] = raw[key]
    return out


def book_snapshot(raw, side):
    book = obj(obj(raw.get("books")).get(side))
    if not book:
        return {}
    safe = numbers(
        book,
        "sourceUs receivedUs rawSourceUs rawReceivedUs clockUncertaintyUs capturedAskLevels totalAskLevels",
    )
    safe.update(enums(book, freshnessSource=("market_stream", "clob_rest_snapshot")))
    asks = book.get("asks")
    if isinstance(asks, list) and asks and isinstance(asks[0], list) and len(asks[0]) >= 2:
        row = numbers(dict(zip(("p", "q"), asks[0])), "p q")
        if len(row) == 2:
            safe["asks"] = [[row["p"], row["q"]]]
    return dict(
        books={side: safe}, timeSync=numbers(obj(raw.get("timeSync")), "localAheadMs"), **numbers(raw, "atUs")
    )


def diagnostics(raw, out):
    out.update(enums(raw, rejectionCode=CODES, rejectStage=LOCAL))
    types = {
        item.get("orderType")
        for item in (
            raw,
            obj(obj(raw.get("execution")).get("rules")),
            obj(raw.get("prepared")),
            obj(raw.get("comparisonEvidence")),
            obj(raw.get("sendLiquidity")),
        )
        if item.get("orderType") in ("FOK", "FAK", "GTC", "GTD", "IOC")
    }
    if len(types) == 1:
        out["orderType"] = types.pop()
    if times := numbers(obj(obj(raw.get("executionTiming")).get("durations")), TIMINGS):
        out["executionTiming"] = dict(durations=times)
    if review := enums(
        obj(raw.get("metadataReview")),
        result=("failed", "blocked", "unverified", "rechecking", "conflict", "verified"),
    ):
        out["metadataReview"] = review
    for key in ("localDepth", "sendLiquidity", "rejectionDepth"):
        depth = obj(raw.get(key))
        if depth:
            safe = numbers(depth, DEPTH)
            safe.update(
                enums(
                    depth,
                    depthReview=("entry", "final", "both"),
                    status=("updated", "unavailable", "no_update"),
                )
            )
            for k in ("send", "response"):
                if sub := numbers(obj(depth.get(k)), DEPTH):
                    safe[k] = sub
            out[key] = safe


class Projection:
    def __init__(self, seed):
        self.seed = seed

    def alias(self, kind, key):
        if not isinstance(key, str) or not key:
            raise Rejected("历史记录缺少必要的关联标识，无法安全对照")
        return hashlib.blake2b((kind + ":" + key).encode(), key=self.seed, digest_size=16).hexdigest()

    def links(self, raw):
        return {
            key: self.alias(key, raw[key]) for key in ("instanceId", "decisionId", "orderId") if raw.get(key)
        }

    def trace(self, raw, at, iid):
        trace = decision_trace.public(raw)
        if not trace or trace["atUs"] != at or not iid or raw.get("instanceId") != iid:
            return None
        start = at // 300000000 * 300000000
        if (
            trace.get("marketStartUs") != start
            or trace.get("marketEndUs") != start + 300000000
            or not trace.get("stage")
            or not trace.get("mode")
            or not start <= trace.get("probeAtUs", at) <= at
        ):
            return None  # Stale data during rollover is not evidence for the next market.
        trace.update(
            instanceId=self.alias("instanceId", iid), **hashes(raw, "definitionHash sourceHash configHash")
        )
        if isinstance(sid := raw.get("strategyId"), str) and re.fullmatch("[A-Za-z0-9_-]{1,64}", sid):
            trace["strategyId"] = sid
        return trace

    def trade(self, raw):
        out = dict(
            self.links(raw),
            market=market(obj(raw.get("market"))),
            **numbers(raw, "budget cap decisionUs dueUs decisionVwap createdUs"),
        )
        out.update(
            enums(
                raw,
                side=("UP", "DOWN"),
                status=(*OPEN_ORDERS, "FILLED", "PARTIAL_FILLED", "CANCELED", "REJECTED"),
            )
        )
        evidence = obj(raw.get("comparisonEvidence"))
        if evidence:
            detail = dict(self.links(evidence), **hashes(evidence, "definitionHash sourceHash configHash"))
            detail.update(
                numbers(
                    evidence,
                    "budget step initialCapital decisionUs submittedUs acknowledgedUs confirmedUs "
                    "exchangeExecutionUs transportCallStartedUs transportReturnedUs dueUs cap",
                )
            )
            detail.update(
                enums(
                    evidence, amountMode=("principal", "total"), mode=("live", "observe"), side=("UP", "DOWN")
                )
            )
            if motion := entry_motion.public(evidence.get("entryMotion")):
                detail["entryMotion"] = motion
            for key in ("decisionSnapshot", "submissionSnapshot"):
                if snap := book_snapshot(obj(evidence.get(key)), out.get("side")):
                    detail[key] = snap
            out["comparisonEvidence"] = detail
        diagnostics(raw, out)
        return out

    def event(self, kind, at, raw):
        details = self.links(raw)
        details.update(enums(raw, mode=("live", "observe"), side=("UP", "DOWN")))
        if kind == "ENTRY_CHECK":
            trace = self.trace(obj(raw.get("decisionTrace")), at, raw.get("instanceId"))
            if not trace:
                return None
            details["decisionTrace"] = trace
        elif kind == "ATTEMPT":
            account = obj(raw.get("account"))
            pending = obj(account.get("pending"))
            details["account"] = dict(pending=self.trade(pending), **numbers(account, "step initialCapital"))
        elif kind in (*LOCAL, "RISK_REJECTED"):
            diagnostics(raw, details)
            if m := market(obj(raw.get("market"))):
                details["market"] = m
            reasons = raw.get("reasons") or []
            values = [raw.get("reason"), *(reasons[:16] if isinstance(reasons, list) else [])]
            details["reasons"] = [
                r for r in REASONS if any(isinstance(v, str) and r in v[:1024] for v in values)
            ]
        return details
