"""Evidence for a quiet order book; never treat a heartbeat as a new quote."""

from __future__ import annotations

from copy import deepcopy
import re

from .common import Rejected, dec, digest
from .time_sync import cache_evidence

POLICY_VERSION = 2
# Timers schedule a refresh only. They never renew the evidence themselves.
BOOK_RETRY_BASE_SECONDS = .6
BOOK_RETRY_MAX_SECONDS = 4


def renewal_wait(book, check, now):
    """Seconds until the next REST attempt; keep ~1s of the 2s budget for I/O."""
    retry = check.get('nextRetryUs') or 0
    if retry > now:
        return (retry - now) / 1e6
    if not book or (check.get('status') == 'blocked' and book.get('verification')):
        return 0
    # Only the feed can install a proof. Its integrity is checked again by
    # decision_book for each decision, regardless of this scheduling hint.
    proof = book.get('verification')
    evidence = proof or book
    age = max(now - evidence['sourceUs'], now - evidence['receivedUs'])
    if age < 0:
        return 0
    # A full REST proof has whole-second Date precision. Requests in the
    # same second cannot advance it. Also recheck market metadata on busy WS.
    deadline = 1_000_000 if proof else 850_000
    metadata = check.get('lastConfirmedUs', 0) + 15_000_000
    if check.get('status') == 'superseded':
        metadata = max(metadata, check['atUs'] + 750_000)
    return max(0, min(deadline - age, metadata - now)) / 1e6


REASONS = {
    "clock": "等待公开校时后核验完整盘口",
    "timing": "盘口核验耗时过长或本机时间发生跳变",
    "cache": "完整盘口响应疑似缓存，不能刷新有效性",
    "date": "完整盘口缺少与本次请求一致的服务端Date时间",
    "identity": "完整盘口所属市场或代币不匹配",
    "shape": "完整盘口结构或价格层无效",
    "version": "完整盘口版本时间无效、来自未来或落后于已接收事件",
    "version_format": "完整快照版本时间格式无效，等待有效快照；没有使用该响应",
    "version_future": "完整快照版本时间领先本机，超过已核验时钟误差；没有使用该响应",
    "newer_stream": "已有盘口版本较新，本次完整快照未采纳；没有延长原证据有效期",
    "concurrent_version": "请求期间出现同毫秒盘口变动，保留推送并等待下一次完整核验",
    "tick_changed": "价格步长发生变化，等待与新步长一致的完整快照",
    "hash": "完整盘口缺少有效版本哈希",
    "request": "完整盘口请求失败，等待重试",
}


class SnapshotRejected(Rejected):
    def __init__(self, code, **timing):
        self.reason_code = code
        self.timing = {k: v for k, v in timing.items() if k in {"snapshotSourceUs", "sourceOffsetUs"} and type(v) is int}
        super().__init__(REASONS[code])


def asks_hash(levels):
    normalized = [(format(dec(p).normalize(), "f"), format(dec(s).normalize(), "f")) for p, s in levels]
    return digest(sorted(normalized, key=lambda row: dec(row[0])))


def snapshot_proof(raw, headers, *, market, token, before_us, after_us, elapsed_us, clock):
    """Accept only a complete, identified, uncached response with fresh source evidence.

    /book.timestamp describes the book snapshot/version. A quiet book can retain
    that timestamp. HTTP Date is separately retained as the source's assertion
    time for this full response, at its actual one-second precision (rounded down).
    Neither timestamp is manufactured from a heartbeat or a local timer.
    """
    if clock.get("status") != "synced":
        raise SnapshotRejected("clock")
    uncertainty = min(500_000, max(0, int(clock.get("uncertaintyUs", 0))))
    if not 0 <= elapsed_us <= 1_000_000 or abs(after_us - before_us - elapsed_us) > 50_000:
        raise SnapshotRejected("timing")
    cache = cache_evidence(headers)
    date = cache.get("dateUs")
    age = headers.get("age")
    if age is not None and (not age.isascii() or not age.isdigit()):
        raise SnapshotRejected("cache")
    status = headers.get("cf-cache-status")
    if status is not None and status.upper() not in {"MISS", "DYNAMIC", "BYPASS", "EXPIRED", "REVALIDATED"}:
        raise SnapshotRejected("cache")
    if cache.get("ageSeconds", 0) > 0 or cache.get("cacheStatus") in {"HIT", "STALE", "UPDATING"}:
        raise SnapshotRejected("cache")
    if date is None or date > after_us + uncertainty or date + 1_000_000 < before_us - uncertainty:
        raise SnapshotRejected("date")
    if not isinstance(raw, dict) or str(raw.get("asset_id")) != token or raw.get("market") != market["conditionId"]:
        raise SnapshotRejected("identity")
    if not isinstance(raw.get("asks"), list) or not isinstance(raw.get("bids"), list):
        raise SnapshotRejected("shape")
    timestamp = raw.get("timestamp")
    if not isinstance(timestamp, str) or not timestamp.isascii() or not timestamp.isdigit():
        raise SnapshotRejected("version_format")
    source = int(timestamp) * 1000
    if source <= 0:
        raise SnapshotRejected("version_format")
    if source > after_us + uncertainty:
        raise SnapshotRejected("version_future", snapshotSourceUs=source, sourceOffsetUs=source-after_us)
    book_hash = raw.get("hash")
    if not isinstance(book_hash, str) or not re.fullmatch(r"(?:0x)?[0-9a-fA-F]{16,128}", book_hash):
        raise SnapshotRejected("hash")
    for key in ("asks", "bids"):
        if len(raw[key]) > 10000:
            raise SnapshotRejected("shape")
        prices = set()
        for level in raw[key]:
            price = dec(level["price"], minimum="0.00000001", maximum="1")
            if price in prices:
                raise SnapshotRejected("shape")
            prices.add(price)
            dec(level["size"], minimum=0)
    dec(raw.get("min_order_size"), minimum="0.000001")
    dec(raw.get("tick_size"), minimum="0.0001", maximum="0.1")
    return dict(policyVersion=POLICY_VERSION, kind="clob_rest_snapshot", sourceUs=date,
                requestedUs=before_us, receivedUs=after_us, rttUs=elapsed_us,
                rawSourceUs=source, bookHash=book_hash, tokenId=token,
                asksHash=asks_hash([(v["price"], v["size"]) for v in raw["asks"]]),
                tickSize=str(dec(raw["tick_size"])), minOrderSize=str(dec(raw["min_order_size"])), cache=cache)


def decision_book(raw):
    """A distinct source snapshot for the unchanged shared two-timestamp contract."""
    book = deepcopy(raw)
    book["rawSourceUs"], book["rawReceivedUs"] = raw["sourceUs"], raw["receivedUs"]
    proof = raw.get("verification")
    try:
        matches = (isinstance(proof, dict) and proof.get("rawSourceUs") == raw["sourceUs"]
                   and proof.get("tokenId") == raw.get("tokenId") and proof.get("asksHash") == asks_hash(raw["asks"])
                   and dec(proof.get("tickSize")) == dec(raw.get("tickSize"))
                   and dec(proof.get("minOrderSize")) == dec(raw.get("minOrderSize")))
    except (Rejected, KeyError, ValueError, TypeError):
        matches = False
    if matches:
        # Feed attaches proof only to the exact full snapshot it validated. A WS
        # ask update replaces that object and removes the proof, even at equal ms.
        book["sourceUs"], book["receivedUs"] = proof["sourceUs"], proof["receivedUs"]
        book["freshnessSource"] = "clob_rest_snapshot"
    else:
        book.pop("verification", None)
        book["freshnessSource"] = "market_stream"
    return book
