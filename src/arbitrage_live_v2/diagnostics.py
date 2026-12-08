"""An allowlisted public-feed report. No account, ledger, environment or secrets."""

from __future__ import annotations

from datetime import datetime, timezone
import platform

from . import __version__
from .common import now_us
from .time_sync import REASONS

SAMPLE_INTS = ("beforeUs", "afterUs", "remoteUs", "precisionUs", "rttUs", "offsetUs",
               "offsetLowerUs", "offsetUpperUs", "uncertaintyUs", "httpStatus")


def integer_fields(value, fields):
    return {k: value[k] for k in fields if type(value.get(k)) is int}


def clock_view(value):
    result = integer_fields(value, ("atUs", "uncertaintyUs", "toleranceUs"))
    result["status"] = value.get("status") if value.get("status") in {"synced", "skewed", "unreliable", "unsynced", "expired"} else "unsynced"
    result["reason"] = value.get("reason") if value.get("reason") in REASONS else "unavailable"
    result["samples"] = []
    for raw in value.get("samples", [])[:2]:
        if raw.get("source") not in {"binance", "clob"}:
            continue
        item = dict(integer_fields(raw, SAMPLE_INTS), source=raw["source"],
                    status=raw.get("status") if raw.get("status") in REASONS else "invalid")
        cache = raw.get("cache", {})
        item["cache"] = integer_fields(cache, ("dateUs", "ageSeconds"))
        if cache.get("cacheStatus") in {"HIT", "MISS", "DYNAMIC", "BYPASS", "EXPIRED", "REVALIDATED", "STALE", "UPDATING"}:
            item["cache"]["cacheStatus"] = cache["cacheStatus"]
        item["cache"]["noStore"] = cache.get("noStore") is True
        result["samples"].append(item)
    return result


def report(engine):
    # Do not call engine.state(), any account transport, or export audit events.
    snap, now = engine.feed.snapshot(), now_us()
    clock = snap["feed"].get("timeSync", {})
    channels = {}
    for key in ("clock_sync", "binance", "polymarket_book", "polymarket_settlement"):
        raw = snap.get("health", {}).get(key, {})
        channels[key] = dict(integer_fields(raw, ("atUs",)), status=raw.get("status") if raw.get("status") in {
            "ready", "blocked", "connecting", "connected", "reconnecting"} else "pending")
    books = {}
    for side in ("UP", "DOWN"):
        raw = snap.get("books", {}).get(side, {})
        books[side] = integer_fields(raw, ("sourceUs", "receivedUs", "clockUncertaintyUs"))
        if "sourceUs" in books[side]:
            books[side]["sourceAgeUs"] = now - books[side]["sourceUs"]
        if "receivedUs" in books[side]:
            books[side]["receiveAgeUs"] = now - books[side]["receivedUs"]
    connection = dict(mode="unconfigured")
    if engine.network_settings:
        from .network import normalize

        settings = engine.network_settings.snapshot()
        connection = dict(active=normalize(settings["active"]), saved=normalize(settings["saved"]),
                          restartRequired=settings["restartRequired"] is True)
    descriptor = engine.core.descriptor or {}
    runtime = {k: descriptor[k] for k in ("family", "apiVersion", "version", "sourceHash") if k in descriptor}
    return dict(schemaVersion=1, application="arbitrage-live-v2", version=__version__, generatedUs=now,
                utc=datetime.fromtimestamp(now / 1e6, timezone.utc).isoformat(),
                localUtcOffsetMinutes=int(datetime.now().astimezone().utcoffset().total_seconds() // 60),
                system=dict(os=platform.system(), release=platform.release(), machine=platform.machine()),
                runtime=runtime, connection=connection, clock=clock_view(clock),
                clockHistory=[clock_view(v) for v in clock.get("history", [])[-12:]],
                channels=channels, bookTiming=books,
                liveEnabled=engine.live_enabled is True,
                scope="public-feed-only; excludes credentials, wallet, orders, positions, paths and audit payloads")
