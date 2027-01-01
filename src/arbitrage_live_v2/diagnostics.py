"""Allowlisted public feeds and stop codes. No account identities or raw audit payloads."""

from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import json
import platform
import secrets
import threading
import time

from . import __version__, candle_recovery
from .sdk_compat import status as sdk_status
from .book_metrics import public_minute
from .book_freshness import POLICY_VERSION, REASONS as BOOK_REASONS
from .time_sync import REASONS
from . import account_health, incident, review_diagnostics, runtime_errors
from .feed_health import POLICY_VERSION as HEALTH_POLICY_VERSION, connectivity, public_channel
from .feed_recovery import public_view as recovery_view
from .live_control import snapshot as live_control_snapshot
from .entry_audit import public_report as entry_report

SAMPLE_INTS = ("beforeUs", "afterUs", "remoteUs", "precisionUs", "rttUs", "offsetUs",
               "offsetLowerUs", "offsetUpperUs", "uncertaintyUs", "httpStatus")
DIAGNOSTIC_FILENAME = "arbitrage-live-v2-diagnostics.json"


def encode_report(value, *, history=False):
    if not isinstance(value, dict) or value.get("application") != "arbitrage-live-v2" or value.get("schemaVersion") != 1:
        raise ValueError("诊断报告无效，未生成下载文件")
    if history:
        if value.get("reportType") != "entryHistory":
            raise ValueError("历史报告无效")
        body = (json.dumps(value, ensure_ascii=False, allow_nan=False, indent=2) + "\n").encode("utf-8")
        if len(body) > 24 * 1024 * 1024:
            raise ValueError("历史报告过大，请缩短查询时段")
        return body
    body = (json.dumps(value, ensure_ascii=False, indent=2, allow_nan=False) + "\n").encode("utf-8")
    if not 1 <= len(body) <= 262144:
        raise ValueError("诊断报告大小无效，未生成下载文件")
    return body


class DiagnosticDownloads:
    """Bounded, short-lived, read-only download tickets; no files or account access."""

    lifetime = 120
    capacity = 4

    def __init__(self, *, monotonic=time.monotonic):
        self._clock, self._items, self._lock = monotonic, {}, threading.Lock()

    def _expire(self, now):
        for token in [key for key, (expires, _) in self._items.items() if expires <= now]:
            self._items.pop(token)

    def prepare(self, value):
        body = encode_report(value)
        token, now = secrets.token_urlsafe(32), self._clock()
        with self._lock:
            self._expire(now)
            while len(self._items) >= self.capacity:
                self._items.pop(next(iter(self._items)))
            self._items[token] = (now + self.lifetime, body)
        return dict(url="/api/diagnostics/download/" + token, filename=DIAGNOSTIC_FILENAME,
                    byteLength=len(body), sha256=hashlib.sha256(body).hexdigest(), expiresInSeconds=self.lifetime)

    def get(self, token):
        if not isinstance(token, str) or len(token) != 43:
            return None
        with self._lock:
            self._expire(self._clock())
            value = self._items.get(token)
            return value[1] if value else None


def integer_fields(value, fields):
    return {k: value[k] for k in fields if type(value.get(k)) is int}


def clock_view(value):
    result = integer_fields(value, ("atUs", "uncertaintyUs", "toleranceUs", "offsetLowerUs", "offsetUpperUs",
                                    "estimatedOffsetUs", "measurementUncertaintyUs", "policyVersion", "generation",
                                    "localAtUs", "localErrorBoundUs", "compensationUs", "sampleId",
                                    "anchorDeltaUs", "previousBoundUs", "scheduleLagUs", "requestUs"))
    if value.get('rapidRecheck') in ('binance', 'clob'):
        result['rapidRecheck'] = value['rapidRecheck']
    if value.get('anchorReason') in {'initial', 'rollback', 'correction'}:
        result['anchorReason'] = value['anchorReason']
    result["status"] = value.get("status") if value.get("status") in {"synced", "skewed", "unreliable", "unsynced", "expired"} else "unsynced"
    result["reason"] = value.get("reason") if value.get("reason") in REASONS else "unavailable"
    result["applied"] = value.get("applied") is True
    result["clockBasis"] = value.get("clockBasis") if value.get("clockBasis") in {"calibrated-utc", "local-unverified"} else "local-unverified"
    result["samples"] = []
    for raw in value.get("samples", [])[:2]:
        if raw.get("source") not in {"binance", "clob"}:
            continue
        item = dict(integer_fields(raw, SAMPLE_INTS), source=raw["source"],
                    status=raw.get("status") if raw.get("status") in REASONS else "invalid")
        if raw.get("failureCode") in {"http", "timeout", "proxy", "connect", "format", "unknown"}:
            item["failureCode"] = raw["failureCode"]
        cache = raw.get("cache", {})
        item["cache"] = integer_fields(cache, ("dateUs", "ageSeconds"))
        if cache.get("cacheStatus") in {"HIT", "MISS", "DYNAMIC", "BYPASS", "EXPIRED", "REVALIDATED", "STALE", "UPDATING"}:
            item["cache"]["cacheStatus"] = cache["cacheStatus"]
        item["cache"]["noStore"] = cache.get("noStore") is True
        result["samples"].append(item)
    return result


def clock_events(store):
    kinds = ('LIVE_CLOCK_SUSPENDED', 'LIVE_CLOCK_RESUMED', 'APPLICATION_CLOCK_ANCHORED')
    result = []
    for event in store.control_events(kinds, limit=12):
        info = event['details']
        row = integer_fields(info, ('generation', 'previousGeneration', 'anchorDeltaUs', 'uncertaintyUs',
                                    'previousBoundUs', 'samples', 'sinceUs', 'durationUs', 'adjustments'))
        if info.get('anchorReason') in {'initial', 'rollback', 'correction'}:
            row['anchorReason'] = info['anchorReason']
        if isinstance(info.get('clockEvidence'), dict):
            row['clock'] = incident.public_clock(info['clockEvidence'])
        result.append(dict(row, atUs=event['atUs'], type=event['type']))
    return result


def report(engine):
    # No account requests or financial ledger reads. Stop events export fixed codes only.
    snap, now = engine.feed.snapshot(), engine.clock()
    clock = snap["feed"].get("timeSync", {})
    channels = {}
    for key in ("clock_sync", "binance", "polymarket_book", "polymarket_settlement", "polymarket_fee"):
        raw = snap.get("health", {}).get(key, {})
        channels[key] = public_channel(raw)
    books = {}
    for side in ("UP", "DOWN"):
        raw = snap.get("books", {}).get(side, {})
        books[side] = integer_fields(raw, ("sourceUs", "receivedUs", "clockUncertaintyUs", "rawSourceUs", "rawReceivedUs", "localReceivedUs", "clockGeneration"))
        books[side]["freshnessSource"] = "clob_rest_snapshot" if raw.get("freshnessSource") == "clob_rest_snapshot" else "market_stream"
        proof = raw.get("verification")
        if isinstance(proof, dict):
            books[side]["verification"] = dict(integer_fields(proof, ("policyVersion", "sourceUs", "requestedUs", "receivedUs", "rttUs", "rawSourceUs")), kind="clob_rest_snapshot")
        if "sourceUs" in books[side]:
            books[side]["sourceAgeUs"] = now - books[side]["sourceUs"]
        if "receivedUs" in books[side]:
            books[side]["receiveAgeUs"] = now - books[side]["receivedUs"]
        books[side]['lastMinute'] = public_minute(snap['feed'].get('bookMinute', {}).get(side))
        check = snap["feed"].get("bookVerification", {}).get(side, {})
        books[side]["lastCheck"] = dict(integer_fields(check, ("atUs", "lastConfirmedUs", "rttUs", "snapshotSourceUs", "streamSourceUs", "versionLagUs", "sourceOffsetUs")),
            status=check.get("status") if check.get("status") in {"confirmed", "blocked", "superseded"} else "pending")
        if check.get("reasonCode") in BOOK_REASONS:
            books[side]["lastCheck"].update(reasonCode=check["reasonCode"], reason=BOOK_REASONS[check["reasonCode"]])
    connection = dict(mode="unconfigured")
    connection_test = None
    if engine.network_settings:
        from .network import normalize

        settings = engine.network_settings.snapshot()
        connection = dict(active=normalize(settings["active"]), saved=normalize(settings["saved"]),
                          restartRequired=settings["restartRequired"] is True)
        if settings['automatic']:
            connection.update(automatic=True, blocked=bool(settings['problem']))
        diagnostic = settings.get("diagnostic")
        if diagnostic:
            connection_test = dict(integer_fields(diagnostic, ("startedUs", "finishedUs")),
                                   status=diagnostic.get("status") if diagnostic.get("status") in {"running", "passed", "failed"} else "pending",
                                   testedProfile=normalize(diagnostic["profile"]),
                                   sameAsActive=normalize(diagnostic["profile"]) == connection["active"], results=[])
            if diagnostic.get('failureStage') in ('initialization', 'diagnostic'):
                connection_test['failureStage'] = diagnostic['failureStage']
            for item in diagnostic.get("results", [])[:5]:
                if item.get("id") not in {"clob", "binance", "gamma", "clob_ws", "binance_ws"}:
                    continue
                public = public_channel(item)
                connection_test["results"].append(dict(
                    id=item["id"], status="ok" if item.get("status") == "ok" else "failed",
                    **integer_fields(item, ("latencyMs",)),
                    **{k: public[k] for k in ("failureCode", "failure", "httpStatus") if k in public}))
    descriptor = engine.core.descriptor or {}
    runtime = {k: descriptor[k] for k in ("family", "apiVersion", "version", "sourceHash") if k in descriptor}
    market = snap.get("market") or {}
    market_timing = integer_fields(market, ("startUs", "endUs"))
    market_timing["current"] = bool(market and market.get("startUs", now + 1) <= now < market.get("endUs", 0))
    if type(market.get("endUs")) is int:
        market_timing["expiredUs"] = max(0, now - market["endUs"])
    return dict(schemaVersion=1, application="arbitrage-live-v2", version=__version__, sdk=sdk_status(), generatedUs=now,
                utc=datetime.fromtimestamp(now / 1e6, timezone.utc).isoformat(),
                localUtcOffsetMinutes=int(datetime.now().astimezone().utcoffset().total_seconds() // 60),
                system=dict(os=platform.system(), release=platform.release(), machine=platform.machine()),
                runtime=runtime, runtimes=engine.core.descriptors, connection=connection, clock=clock_view(clock),
                clockTransitions=clock_events(engine.store),
                clockHistory=[clock_view(v) for v in clock.get("history", [])[-12:]],
                streamHealth=engine.stream_stats(),
                publicFeedPolicyVersion=HEALTH_POLICY_VERSION,
                publicConnectionTest=connection_test,
                publicReconnect=integer_fields(snap["feed"].get("publicReconnect", {}), ("requests", "requestedUs")),
                publicRecovery=recovery_view(snap["feed"].get("publicRecovery", {})),
                candles=candle_recovery.public_view(snap['feed'].get('candles')),
                connectivity=connectivity(channels, clock, online=snap["feed"].get("status") != "offline"),
                marketTiming=market_timing,
                execution=engine.execution_status(market=snap.get("market")),
                accountHealth=engine.account_health.snapshot(),
                traffic=engine.feed.traffic.snapshot() if getattr(engine.feed, 'traffic', None) else None,
                recentReviews=review_diagnostics.recent(engine.store),
                recentErrors=runtime_errors.latest(engine.store),
                accountTransitions=[dict(account_health.public(e['details']), atUs=e['atUs'], type=e['type'])
                                    for e in engine.store.control_events(tuple(account_health.EVENTS), limit=8)],
                channels=channels, bookTiming=books, bookFreshnessPolicyVersion=POLICY_VERSION,
                liveEnabled=engine.live_enabled is True,
                liveControl=live_control_snapshot(engine.store, engine.live_enabled, getattr(engine, "clock_hold", None)),
                entryDecision=entry_report(engine.store),
                scope="public-feed-anonymous-entry-checks-execution-timing-account-read-health-and-stop-codes; excludes credentials, wallet, order-identities, positions, paths and raw audit payloads")
