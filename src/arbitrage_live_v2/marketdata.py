from __future__ import annotations

import asyncio
import importlib
import json
import threading
import time
from copy import deepcopy
from decimal import Decimal

from . import candle_recovery, runtime_errors, stream_quality
from .candle_recovery import MINUTE
from .common import Rejected, dec
from .application_clock import ApplicationClock
from .book_freshness import (
    BOOK_RETRY_BASE_SECONDS, BOOK_RETRY_MAX_SECONDS, renewal_wait,
    REASONS as BOOK_REASONS, decision_book, snapshot_proof,
)
from .book_metrics import BookMinute, public_minute
from .network import BLOCKED, connection_error, route_url, websocket_tls
from .feed_health import connectivity, failure_info
from .feed_recovery import CHECK_SECONDS, NETWORK_FAILURES, PublicRecovery, VERSION as RECOVERY_VERSION, public_view
from .pricing import fresh, parse_fee
from .time_sync import evaluate, sample, transient_delay
from .traffic import Traffic
from .stream_health import StreamHealth, StreamRetry

ROUND = 5 * MINUTE
CLOB = "https://clob.polymarket.com"
GAMMA = "https://gamma-api.polymarket.com"
BINANCE = "https://api.binance.com"


def _levels(rows, *, bids=False):
    levels = {dec(row['price']): str(dec(row['size'], minimum=0)) for row in rows}
    return [(str(price), levels[price]) for price in sorted(levels, reverse=bids)]


def _update_level(previous, change, *, bids=False):
    """Apply one delta to an ordered immutable-by-convention baseline, without re-sorting."""
    price, size = dec(change['price']), dec(change['size'], minimum=0)
    lo, hi = 0, len(previous)
    while lo < hi:
        mid = (lo + hi) // 2
        other = Decimal(previous[mid][0])
        if (other > price if bids else other < price):
            lo = mid + 1
        else:
            hi = mid
    end = lo + int(lo < len(previous) and Decimal(previous[lo][0]) == price)
    levels = previous.copy()
    levels[lo:end] = [(str(price), str(size))] if size else []
    return levels


def _tick_conflict(tick, source, tick_size):
    if not tick:
        return False
    return source < tick[0] or (source == tick[0] and tick_size is not None and dec(tick_size) != tick[1])


class Features:
    """I/O adapter around the exact shared FeatureState; no duplicated indicators."""

    def __init__(self, core, saved=None):
        core.require()
        shared = importlib.import_module("arb_research.portable_strategy.features")
        self.state = shared.FeatureState()
        # Inventory keeps just 62 minutes for trend aggregation. T121 needs the
        # previous 105 closed minutes, including their original receipt times.
        self.volume_minutes = {}
        self.needs_volume_seed = bool(saved and 'volumeMinutes' not in saved)
        self._buffer_class = core.t121.CandleBuffer
        self._buffer = None
        if saved:
            self.volume_minutes = deepcopy(saved.get('volumeMinutes', {}))
            for key, state in saved["trends"].items():
                tf, period, factor = key.split(":")
                self.state.trends[(int(tf), int(period), float(factor))].s = state
            for field in ("rows", "ema", "five", "minutes"):
                setattr(self.state, field, deepcopy(saved[field]))
            self.state.last_end = {int(k): v for k, v in saved["ends"].items()}
            self.state.ema_state = {int(k): v for k, v in saved["ema_state"].items()}

    @property
    def minutes(self):
        return self.state.minutes

    def __deepcopy__(self, memo):
        # A staged repair may not mutate the last published buffer (it also
        # owns a lock). Rebuild it on the next snapshot after the atomic swap.
        clone = object.__new__(type(self))
        clone.state = deepcopy(self.state, memo)
        clone.volume_minutes = self.volume_minutes.copy()
        clone.needs_volume_seed = self.needs_volume_seed
        clone._buffer_class, clone._buffer = self._buffer_class, None
        return clone

    @staticmethod
    def validate_bar(tf, bar, received):
        if bar["endUs"] > received or received < bar["openUs"]:
            raise Rejected("未收盘或未来K线不能进入指标")
        if bar["endUs"] - bar["openUs"] != tf * MINUTE or bar["openUs"] % (tf * MINUTE):
            raise Rejected("K线周期或边界不匹配")
        for field in ("open", "high", "low", "close"):
            dec(bar[field], minimum="0.00000001")
        if not (
            bar["low"] <= min(bar["open"], bar["close"]) <= max(bar["open"], bar["close"]) <= bar["high"]
        ):
            raise Rejected("OHLC边界不一致")

    def _record_volume(self, bar, received):
        if 'volume' not in bar:
            return
        key = str(bar['openUs'])
        if key not in self.volume_minutes:
            self.volume_minutes[key] = dict(bar, receivedUs=received)
            self._buffer = None
            if len(self.volume_minutes) > 130:
                del self.volume_minutes[min(self.volume_minutes, key=int)]

    def push(self, tf, bar, received):
        self.validate_bar(tf, bar, received)
        if tf == 1:
            # REST can backfill volume for an older checkpoint without
            # reapplying those prices to ATR/EMA or changing first receipt.
            self._record_volume(bar, received)
        if bar["endUs"] <= self.state.last_end[tf]:
            return False
        self.state._push(tf, bar, received)
        return True

    def minute(self, bar, received):
        self.validate_bar(1, bar, received)
        if bar["endUs"] <= self.state.last_end[1]:
            return False
        if self.state.last_end[1] and bar['openUs'] != self.state.last_end[1]:
            raise Rejected('分钟线不连续，须先补齐缺口')
        self.state.accept_bar(bar, received)
        self._record_volume(bar, received)
        return True

    def snapshot(self):
        data = deepcopy(dict(rows=self.state.rows, ema=self.state.ema, five=self.state.five))
        if self.volume_minutes:
            if self._buffer is None:
                buffer = self._buffer_class()
                for bar in self.volume_minutes.values():
                    buffer.accept(bar, bar['receivedUs'])
                self._buffer = buffer
            data['t121'] = self._buffer
        return data

    def checkpoint(self):
        return deepcopy(
            dict(
                continuousVersion=1,
                **({} if self.needs_volume_seed else {'volumeMinutes': self.volume_minutes}),
                trends={
                    f"{tf}:{period}:{factor:g}": t.s for (tf, period, factor), t in self.state.trends.items()
                },
                rows=self.state.rows,
                ema=self.state.ema,
                five=self.state.five,
                minutes=self.state.minutes,
                ends=self.state.last_end,
                ema_state=self.state.ema_state,
            )
        )


def normalize_market(raw, start):
    slug = f"btc-updown-5m-{start // 1000000}"
    if raw.get("slug") != slug or not raw.get("active") or raw.get("closed"):
        raise Rejected("市场不是当前可用BTC五分钟场次")
    outcomes, tokens = raw.get("outcomes"), raw.get("clobTokenIds")
    outcomes = json.loads(outcomes) if isinstance(outcomes, str) else outcomes
    tokens = json.loads(tokens) if isinstance(tokens, str) else tokens
    if not isinstance(outcomes, list) or not isinstance(tokens, list) or len(outcomes) != len(tokens):
        raise Rejected("Token与Outcome映射缺失")
    by_outcome = {str(k).upper(): str(v) for k, v in zip(outcomes, tokens)}
    if set(by_outcome) != {"UP", "DOWN"} or len(set(by_outcome.values())) != 2:
        raise Rejected("市场必须有两个不同的UP/DOWN Token")
    condition = raw.get("conditionId")
    if not isinstance(condition, str) or not condition.startswith("0x") or len(condition) != 66:
        raise Rejected("缺少有效conditionId")
    # Never use Gamma startDate: it is often the market creation date.
    from datetime import datetime

    end = int(datetime.fromisoformat(raw["endDate"].replace("Z", "+00:00")).timestamp() * 1000000)
    if end != start + ROUND:
        raise Rejected("市场结束时间与slug五分钟边界不一致")
    return dict(
        marketId=str(raw["id"]),
        conditionId=condition,
        slug=slug,
        startUs=start,
        endUs=end,
        tokenByOutcome=by_outcome,
        question=raw.get("question", slug),
    )


def official_resolution(raw, market, received):
    if raw.get("condition_id") != market["conditionId"] or raw.get("closed") is not True:
        return None
    tokens = raw.get("tokens", [])
    winners = [t for t in tokens if t.get("winner") is True]
    if len(winners) != 1:
        return None
    winner = str(winners[0].get("outcome", "")).upper()
    if winner not in {"UP", "DOWN"} or str(winners[0].get("token_id")) != market["tokenByOutcome"][winner]:
        raise Rejected("官方结算Token不匹配")
    if received < market["endUs"]:
        raise Rejected("官方结果出现在结束时间之前")
    return dict(
        winner=winner, receivedUs=received, source="CLOB tokens.winner", conditionId=market["conditionId"]
    )


class _WaitingForClock(Rejected):
    """The candle seed can retry as soon as the application clock is trusted."""


class Feed:
    def __init__(self, core, store, *, proxy=None, time_basis=None):
        self.core, self.store, self.proxy = core, store, proxy
        self.traffic = Traffic(getattr(store, 'directory', None))
        self.lock = threading.RLock()
        self.time_basis = time_basis or ApplicationClock()
        self.market, self.books, self.spot, self.opens, self.fee = None, {}, None, {}, None
        self.diagnostic_bids = {}
        self.ask_receipts = {}
        self.labels, self.health = {}, {}
        self.book_revisions, self.book_checks = {}, {}
        self.book_cursors = {}
        self.scheduling = None
        self.live_monitoring = False
        self.clock_http = None
        self._clock_failures = self._clock_due_ns = self._fee_after_us = 0
        self._clock_wake = asyncio.Event()
        self._retry_wake = asyncio.Event()  # One-shot pulse for already sleeping public tasks.
        self.clock = dict(status="unsynced", atUs=0, uncertaintyUs=1000000)
        saved = {} if core.error else store.read().get('features') or {}
        # A legacy checkpoint may already contain an ATR restarted across a hole.
        self.features = Features(core, saved if saved.get('continuousVersion') == 1 else None) if not core.error else None
        self._candle_lock = asyncio.Lock()
        self.candle_repair = {}
        self._repair_started = None
        self.running = False
        self.stop_event = None
        self.loop = self.reconnect_event = None
        self._pending_profile = None
        self.reconnect_requests = 0
        self.last_reconnect_us = 0
        self.recovery = PublicRecovery()
        self.stream_health = StreamHealth()
        self.quality = stream_quality.StreamQuality()
        self.stream_retry = StreamRetry()
        self.book_generation = 0
        self._stream_generation = None
        self._awaiting_stream = set()
        self._verify_now = {side: asyncio.Event() for side in ('UP', 'DOWN')}
        self.tick_events = {}
        self.tick_revision = 0
        self.minutes = {side: BookMinute() for side in ('UP', 'DOWN')}
        self.minute_view = {}
        self._standby = None
        self._last_standby_market = None

    def allow_book_standby(self, market, reason):
        # Refreshed on each decision tick. A stopped engine, changed clock or
        # replacement market cannot leave a subsequent market in standby.
        with self.lock:
            if (not reason or not market or not self.market or market != self.market):
                self._standby = None
            else:
                self._standby = (self.market, reason, time.monotonic() + 3)

    def _standby_reason(self, market):
        with self.lock:
            lease = self._standby
            if lease and lease[0] is market and self.market is market and time.monotonic() < lease[2]:
                return lease[1]
        return None

    async def _standby_until_needed(self, ws, market, reason):
        # Keep independent full-book verification, fee updates, clock and settlement
        # running. The normal market loop starts a new subscription at rollover.
        with self.lock:
            if self._standby_reason(market) != reason:
                return False
            self._last_standby_market = market['marketId']
            self._health('polymarket_book', 'standby', phase=reason)
        try:
            await ws.close()
            self.traffic.book_standby(reason)
            while not self.stop_event.is_set() and self._standby_reason(market):
                left = market['endUs'] - self.now_us()
                if left <= 0:
                    break
                await asyncio.sleep(min(.25, left / 1_000_000))
            return True
        finally:
            self.traffic.book_standby(None)

    def stream_stats(self):
        with self.lock:
            stats = self.stream_health.snapshot()
            frozen = self.quality.freeze()
        return dict(stats, windows=stream_quality.summarize(*frozen))

    def _clear_books(self):
        self.book_generation += 1
        self._standby = None
        self.books, self.book_revisions, self.book_checks = {}, {}, {}
        self.diagnostic_bids, self.tick_events = {}, {}
        self.book_cursors.clear()
        self.ask_receipts.clear()
        self.recovery.lag.clear()

    def _reset_public_evidence(self):
        """Called under lock; retain features, time basis and all durable state."""
        self.market, self.books, self.spot, self.opens, self.fee = None, {}, None, {}, None
        self._clear_books()
        self.clock.update(status="unsynced", reason="unavailable", atUs=self.now_us(), resetPending=True,
                          detail="公共连接重建中，等待新的校时、市场与完整行情证据")

    def request_reconnect(self, *, profile=None):
        """Recreate public clients only; called after the host revokes live sends."""
        with self.lock:
            if not self.running or not self.loop or not self.loop.is_running() or not self.reconnect_event:
                raise Rejected("公共行情线程未运行，请用公共行情入口重新启动应用")
            if profile is not None:
                self._pending_profile = dict(profile)
            self._reset_public_evidence()
            self.recovery.begin("manual", "manual", self.now_us())
            self.reconnect_requests += 1
            self.last_reconnect_us = self.now_us()
            self.loop.call_soon_threadsafe(self.reconnect_event.set)
            return dict(queued=True, requests=self.reconnect_requests, liveEnabled=False)

    def _health(self, name, status, *, success=False, failure=None, attempt=False, **fields):
        with self.lock:
            value = dict(self.health.get(name, {}), status=status, atUs=self.now_us(), **fields)
            if attempt:
                value.pop('nextRetryUs', None)
                value.update(attempts=value.get("attempts", 0) + 1, lastAttemptUs=value["atUs"])
            if success:
                value.update(lastSuccessUs=value["atUs"], consecutiveFailures=0)
                for key in ("failureCode", "httpStatus", "error", "nextRetryUs"):
                    value.pop(key, None)
            if failure is not None:
                value.update(failure, lastFailureUs=value["atUs"],
                             consecutiveFailures=value.get("consecutiveFailures", 0) + 1)
            self.health[name] = value
            self.recovery.observe(name, success=success, failure=failure)

    def _phase(self, name, phase):
        with self.lock:
            self.health.setdefault(name, {})["phase"] = phase

    def now_us(self):
        return self.time_basis.now_us()

    def decision_snapshot(self, clock):
        # Pair the cutoff and the book under the same lock. An update arriving
        # during diagnostic sampling must not look like a future receipt.
        with self.lock:
            now = clock()
            return now, self.snapshot(now)

    def snapshot(self, now=None):
        now = self.now_us() if now is None else now
        with self.lock:
            clock = self.time_basis.view(self.clock, at_us=now)
            if self._pending_profile is not None:
                # A late response from the closing session cannot qualify a send.
                clock.update(status='unsynced', reason='unavailable', resetPending=True,
                             detail='正在切换代理，等待新连接校时')
            end = self.features.state.last_end[1] if isinstance(self.features, Features) else 0
            overdue = bool(end and now >= end + MINUTE + candle_recovery.GRACE_US)
            gap = overdue or self._repair_started is not None
            health = deepcopy(self.health)
            if clock["status"] not in {"synced", "unsynced"}:
                health["clock_sync"] = dict(health.get("clock_sync", {}), status="blocked", atUs=clock["atUs"], error=clock.get("detail", "等待可靠的应用自动校时"))
            result = deepcopy(
                dict(
                    market=self.market,
                    books={side: decision_book(dict(book, clockUncertaintyUs=clock["uncertaintyUs"])) for side, book in self.books.items() if not self._awaiting_stream},
                    feed=dict(
                        timeSync=clock,
                        spot=dict(self.spot, clockUncertaintyUs=clock["uncertaintyUs"]) if self.spot else None,
                        opens=self.opens,
                        status="network" if self.running else "offline",
                        bookGeneration=self.book_generation,
                        bookVerification=self.book_checks,
                        askReceipts=self.ask_receipts,
                        bookMinute=self.minute_view,
                        connectivity=connectivity(health, clock, online=self.running),
                        publicReconnect=dict(requests=self.reconnect_requests, requestedUs=self.last_reconnect_us),
                        publicRecovery=public_view(self.recovery.snapshot()),
                        candles=dict(lastEndUs=end, blocked=gap, recent=candle_recovery.public(self.candle_repair)),
                    ),
                    fee=self.fee,
                    labels=self.labels,
                    health=health,
                )
            )
            result['data'] = self.features.snapshot() if self.features and not gap else dict(rows={}, ema={}, five={})
            return result

    def _diagnostic_books(self):
        result = {}
        if self._awaiting_stream:
            return result
        for side, ask in self.books.items():
            bid = self.diagnostic_bids.get(side) or {}
            if bid.get('tokenId') != ask.get('tokenId'):
                bid = {}
            result[side] = dict(ask, bids=bid.get('bids', []),
                                bidSourceUs=bid.get('sourceUs'), bidReceivedUs=bid.get('receivedUs'))
        return result

    def diagnostic_snapshot(self, now=None):
        now = self.now_us() if now is None else now
        with self.lock:
            return deepcopy(dict(market=self.market, books=self._diagnostic_books(),
                feed=dict(timeSync=self.time_basis.view(self.clock, at_us=now)), labels=self.labels))

    def _accept_sequence(self, side, change, snapshot):
        # NEX mirrors each update on both outcome tokens. Bid-only changes
        # advance the cursor too, but must never renew ask freshness.
        previous = self.book_cursors.get(side)
        epoch, seq = change.get('epoch'), change.get('seq')
        if not snapshot and (side not in self.books or side in self._awaiting_stream):
            return False
        if epoch is None and seq is None:
            if snapshot:
                self.book_cursors.pop(side, None)
                return True
            if previous is None:
                return True
        elif isinstance(epoch, str) and epoch and type(seq) is int and seq >= 0:
            if previous and previous[0] == epoch:
                if seq < previous[1] or (not snapshot and seq == previous[1]):
                    return False
            if snapshot or previous is None or (epoch == previous[0] and seq == previous[1] + 1):
                self.book_cursors[side] = (epoch, seq)
                return True
        # The stream owner reconnects and resubscribes on failure. Invalidate
        # while holding the feed lock so no decision can see a gapped book.
        self._clear_books()
        raise Rejected('盘口推送序号不连续，已清空盘口并等待重新订阅')

    def book_event(self, raw, received=None, *, receipt_kind="market_stream"):
        received = self.now_us() if received is None else received
        items = raw if isinstance(raw, list) else [raw]
        with self.lock:
            if not self.market:
                return
            for event in items:
                kind = event.get("event_type")
                if kind == "tick_size_change":
                    source = int(event.get('timestamp', 0)) * 1000
                    for side, token in self.market['tokenByOutcome'].items():
                        book = self.books.get(side)
                        if token != str(event.get('asset_id')) or source < max(
                                (book or {}).get('sourceUs', 0), self.tick_events.get(side, (0,))[0]):
                            continue
                        tick = dec(event['new_tick_size'], minimum='0.0001', maximum='0.1')
                        if self.tick_events.get(side, (0, None))[1] != tick:
                            self.tick_revision += 1
                        self.tick_events[side] = (source, tick)
                        if book:
                            book['tickSize'] = str(tick)
                            book.pop("verification", None)
                        self.book_revisions[side] = self.book_revisions.get(side, 0) + 1
                    continue
                if kind not in {"book", "price_change"}:
                    continue
                source = int(event.get("timestamp", 0)) * 1000
                changes = event.get("price_changes", []) if kind == "price_change" else [event]
                measured = set()
                for change in changes:
                    token = str(change.get("asset_id"))
                    outcome = next((s for s, t in self.market["tokenByOutcome"].items() if t == token), None)
                    if not outcome:
                        continue
                    if (receipt_kind == 'market_stream' and source > 0
                            and (kind == 'book' or change.get('side') == 'SELL')):
                        self.ask_receipts[outcome] = dict(sourceUs=source, receivedUs=received)
                    if (kind == 'price_change' and change.get('side') == 'SELL' and outcome not in measured
                            and source > 0 and receipt_kind == 'market_stream'):
                        measured.add(outcome)
                        if self.clock.get('status') == 'synced' and received >= source:
                            self.minutes[outcome].delta(received - source)
                            self.quality.delta(received - source)
                            self.recovery.observe_delta(outcome, source, received - source)
                        else:
                            self.recovery.lag.pop(outcome, None)
                    # Observe lag even while waiting for a baseline, but never
                    # install an incremental book without that baseline.
                    if receipt_kind == 'market_stream' and not self._accept_sequence(outcome, change, kind == 'book'):
                        continue
                    # This independent view never refreshes asks or their verification.
                    old_bid = self.diagnostic_bids.get(outcome)
                    if (kind == 'book' or change.get('side') == 'BUY') and (not old_bid or source >= old_bid['sourceUs']):
                        if kind == 'book':
                            bids = _levels(event.get('bids', []), bids=True)
                        elif old_bid:
                            bids = _update_level(old_bid['bids'], change, bids=True)
                        else:
                            bids = None  # A delta cannot reconstruct an unknown base.
                        if bids is not None:
                            self.diagnostic_bids[outcome] = dict(bids=bids,
                                tokenId=token, sourceUs=source, receivedUs=received)
                    old = self.books.get(outcome)
                    if old and source < old["sourceUs"]:
                        # A validated REST response on this subscription may win the race.
                        if (kind == 'book' and receipt_kind == 'market_stream' and source > 0
                                and isinstance(event.get('asks'), list) and old.get('verification')):
                            self._awaiting_stream.discard(outcome)
                        continue
                    tick = self.tick_events.get(outcome)
                    if kind == 'book' and _tick_conflict(tick, source, event.get('tick_size')):
                        continue
                    if kind == "book":
                        asks = _levels(event["asks"])
                    elif old and change.get("side") == "SELL":
                        asks = _update_level(old["asks"], change)
                    else:
                        # A bid-only update cannot refresh the age of stale asks.
                        continue
                    self.books[outcome] = dict(
                        asks=asks,
                        sourceUs=source,
                        receivedUs=received,
                        localReceivedUs=self.time_basis.wall(),
                        clockGeneration=self.time_basis.generation,
                        clockUncertaintyUs=self.clock["uncertaintyUs"],
                        tokenId=token,
                        minOrderSize=event.get("min_order_size", (old or {}).get("minOrderSize")),
                        tickSize=(event.get('tick_size') if kind == 'book' else None)
                                 or (old or {}).get('tickSize') or (str(tick[1]) if tick else None),
                        receiptKind=receipt_kind,
                    )
                    if kind == 'book' and receipt_kind == 'market_stream' and source > 0:
                        self._awaiting_stream.discard(outcome)
                    self.book_revisions[outcome] = self.book_revisions.get(outcome, 0) + 1

    def checkpoint(self):
        if self.features:
            with self.lock:
                saved = self.features.checkpoint()
            self.store.save_features(saved)

    async def get(self, url, params=None):
        response = await self.http.get(url, params=params)
        response.raise_for_status()
        return response.json()

    async def _wait_retry(self, delay, *, wake=None, market=None):
        # Only failed connections can shorten their backoff. An event captured
        # here cannot wake a later failure, cancel a request, or authorize a send.
        deadline = time.monotonic() + delay
        while not self.stop_event.is_set() and (market is None or self.market is market):
            left = deadline - time.monotonic()
            if market is not None:
                left = min(left, (market['endUs'] - self.now_us()) / 1e6)
            if left <= 0 or (wake and wake.is_set()):
                break
            try:
                timeout = min(left, .5) if market is not None or wake else left
                await asyncio.wait_for(self.stop_event.wait(), timeout=timeout)
            except asyncio.TimeoutError:
                pass

    async def _retry(self, name, job):
        delay = 1
        while not self.stop_event.is_set():
            try:
                self._health(name, "connecting", attempt=True)
                await job()
                delay = 1
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                runtime_errors.capture(self.store, 'market', exc)
                failure = failure_info(exc)
                self._health(name, "reconnecting", failure=failure,
                             error=connection_error(exc, self.proxy), nextRetryUs=self.now_us() + delay * 1_000_000)
                with self.lock:
                    if name == "polymarket_book":
                        self._clear_books()
                eligible = name != 'clock_sync' and (
                    failure['failureCode'] in NETWORK_FAILURES or isinstance(exc, _WaitingForClock))
                await self._wait_retry(delay, wake=self._retry_wake if eligible else None)
                delay = min(30, delay * 2)

    def expedite_recovery(self, first_at=0):
        # Called from the decision thread, never wait on networking here.
        with self.lock:
            if first_at:
                self._fee_after_us = first_at
            if self.loop and self.running and not self._clock_failures:
                self.loop.call_soon_threadsafe(self._clock_wake.set)

    async def _clock(self):
        self._clock_wake.clear()
        started = time.monotonic_ns()
        lag = max(0, (started - self._clock_due_ns) // 1000) if self._clock_due_ns else 0
        client = self.clock_http or self.http
        self._phase("clock_sync", "clock_request")
        async def measure():
            return await asyncio.gather(
                sample(client, 'binance', BINANCE + '/api/v3/time', wall=self.time_basis.wall,
                       monotonic_ns=self.time_basis.monotonic_ns),
                sample(client, 'clob', CLOB + '/time', wall=self.time_basis.wall,
                       monotonic_ns=self.time_basis.monotonic_ns),
            )

        samples = await measure()
        recheck = None
        if self.clock.get('status') == 'synced' and any(v['status'] != 'ok' for v in samples):
            with self.lock:
                current = self.time_basis.view(self.clock)
                recheck = transient_delay(current, samples, self.now_us())
        if recheck:
            # Keep the original sample id, age and drift checks throughout this
            # bounded extra request. The second result is final, even on failure.
            samples = await measure()
        request_us = (time.monotonic_ns() - started) // 1000
        if self.scheduling:
            self.scheduling.add('clock', lag, request_us)
        measurement = evaluate(samples, at_us=self.time_basis.wall())
        with self.lock:
            previous = self.time_basis.generation
            clock = self.time_basis.calibrate(measurement)
            if recheck:
                clock['rapidRecheck'] = recheck
            if clock["generation"] != previous:
                self.market, self.books, self.spot, self.opens, self.fee = None, {}, None, {}, None
                self._clear_books()
                self.features = Features(self.core) if not self.core.error else None
                self._repair_started = None
                self.candle_repair = {}
            synced = clock['status'] == 'synced'
            back_online = self._clock_failures or (previous and self.clock.get('status') != 'synced')
            recovering = back_online or (previous and previous != clock['generation'])
            if synced and back_online:
                self._retry_wake.set()
                self._retry_wake = asyncio.Event()
            self._clock_failures = 0 if synced else self._clock_failures + 1
            delay = (1.5 if recovering else 15) if synced else min(15, 2 ** min(4, self._clock_failures - 1))
            if synced and recovering:
                self._fee_after_us = clock['atUs']
                for side, wake in self._verify_now.items():
                    check = self.book_checks.get(side, {})
                    if check.get('reasonCode') == 'clock':
                        check.pop('nextRetryUs', None)
                    wake.set()
            clock.update(scheduleLagUs=lag, requestUs=request_us, nextSampleSeconds=delay)
            clock["history"] = (self.clock.get("history", []) + [deepcopy(clock)])[-12:]
            self.clock = clock
            if clock["status"] == "synced":
                self._health("clock_sync", "ready", success=True)
            else:
                codes = {s.get("failureCode") for s in samples}
                self._health("clock_sync", "blocked", failure=dict(failureCode=next(iter(codes)) if len(codes) == 1 and None not in codes else "validation"),
                             error=clock["detail"], nextRetryUs=self.now_us() + delay * 1_000_000)
        self._clock_due_ns = time.monotonic_ns() + int(delay * 1e9)
        if delay == 15 and synced and self.running:
            try:
                await asyncio.wait_for(self._clock_wake.wait(), timeout=delay)
            except asyncio.TimeoutError:
                pass
        else:
            await asyncio.sleep(delay)

    def _repair_event(self, status, start, target, filled=0):
        now = self.now_us()
        with self.lock:
            if self._repair_started is None:
                self._repair_started = time.monotonic()
                self.candle_repair = dict(attempts=0)
            item = dict(status=status, firstMissingEndUs=start + MINUTE, targetUs=target,
                        missing=(target-start)//MINUTE, filled=filled, atUs=now,
                        attempts=self.candle_repair['attempts'] + int(status == 'repairing'),
                        durationMs=round((time.monotonic()-self._repair_started)*1000))
            self.candle_repair = item
            if status in ('repaired', 'reseeded'):
                self._repair_started = None
        if item['attempts'] == 1 or status in ('repaired', 'reseeded'):
            with self.store.write_batch():
                self.store.event('CANDLE_RECOVERY', at_us=now, **item)

    async def _wait_rest_close(self, boundary):
        # REST lacks the WS final flag. Even a healthy clock can lead UTC.
        now = self.now_us()
        if boundary > now:
            raise Rejected('等待分钟线收盘')
        clock = self.time_basis.view(self.clock, at_us=now)
        if clock.get('status') == 'synced':
            wait = boundary + clock['uncertaintyUs'] - now
            if wait >= 0:
                await asyncio.sleep(wait / 1e6 + .001)
        elif self.time_basis.generation:
            raise _WaitingForClock('等待可靠校时后核对已收盘K线')

    async def _candle_watch(self):
        """Independent of WS traffic, reconnect sleeps and the decision loop."""
        backoff = 1
        while not self.stop_event.is_set():
            now = self.now_us()
            generation = self.time_basis.generation
            end = self.features.state.last_end[1] if isinstance(self.features, Features) else 0
            due = end + MINUTE + candle_recovery.GRACE_US
            if (self._repair_started is not None and end and end >= self.candle_repair.get('targetUs', end+1)
                    and not self._candle_lock.locked()):
                self._repair_event('repaired', self.candle_repair['firstMissingEndUs']-MINUTE, end)
            if not generation or not end or now < due or self.time_basis.view(self.clock, at_us=now)['status'] != 'synced':
                await asyncio.sleep(min(1, (due-now)/1e6) if end and due > now else .5)
                continue
            target = (now - candle_recovery.GRACE_US) // MINUTE * MINUTE
            if target - end > 498 * MINUTE:  # Existing bootstrap owns long-gap reseeding.
                await asyncio.sleep(1)
                continue
            try:
                await self._catch_up(generation, target)
                backoff = 1
            except Exception as exc:
                runtime_errors.capture(self.store, 'market', exc)
                await asyncio.sleep(backoff)
                backoff = min(8, backoff*2)

    async def _bootstrap(self):
        async with self._candle_lock:
            await self._seed_closed()

    async def _seed_closed(self):
        original = self.features
        if not original:
            return
        generation = self.time_basis.generation
        # All frames share one cutoff even when the four requests cross a minute.
        boundary = self.now_us() // MINUTE * MINUTE
        start = original.state.last_end[1]
        if start > boundary:
            raise Rejected('等待当前时间追上已保存的K线')
        repair = bool(start and start < boundary)
        reset = repair and boundary - start >= 499 * MINUTE
        if repair:
            self._repair_event('repairing', start, boundary)
        try:
            await self._wait_rest_close(boundary)
            if generation != self.time_basis.generation or self.features is not original:
                return
            staged = Features(self.core) if reset else deepcopy(original)
            for tf, interval in ((1, '1m'), (5, '5m'), (15, '15m'), (60, '1h')):
                width = tf * MINUTE
                end = staged.state.last_end[tf]
                cutoff = boundary // width * width
                if tf != 1 and end == cutoff:
                    continue
                gap = (cutoff - end) // width
                minimum = 2
                if tf == 1:
                    minimum = 131 if staged.needs_volume_seed else 20
                limit = min(500, max(minimum, gap + 2)) if end else 500
                params = dict(symbol='BTCUSDT', interval=interval, limit=limit)
                rows = await self.get(BINANCE + '/api/v3/klines', params)
                if generation != self.time_basis.generation or self.features is not original:
                    return
                received = self.now_us()
                bars, prices = candle_recovery.parse(rows, tf, cutoff, received, Features.validate_bar)
                if (end and bars[0]['openUs'] > end) or (not end and len(bars) < 60):
                    raise Rejected('历史K线不足以构建连续指标')
                for bar in bars:
                    staged.push(tf, bar, received)
                    if tf == 1:
                        staged.minutes[str(bar['openUs'])] = bar
                if tf == 1:
                    staged.needs_volume_seed = False
                    opens = prices
                    loaded = len(bars)
            with self.lock:
                if generation != self.time_basis.generation or self.features is not original:
                    return
                staged.state.minutes = {k:v for k,v in staged.minutes.items() if int(k) >= boundary - 62*MINUTE}
                self.features = staged
                self.opens = dict(sorted(opens.items(), key=lambda x: int(x[0]))[-20:])
        except Exception:
            if repair and self.features is original:
                self._repair_event('failed', start, boundary)
            raise
        if repair:
            self._repair_event('reseeded' if reset else 'repaired', start, boundary,
                               loaded if reset else (boundary-start)//MINUTE)
        self.checkpoint()

    async def _catch_up(self, generation, target):
        async with self._candle_lock:
            await self._repair_closed(generation, target)

    async def _repair_closed(self, generation, target):
        original = self.features
        if generation != self.time_basis.generation or not isinstance(original, Features):
            return
        start = original.state.last_end[1]
        if not start or start >= target:
            if self._repair_started is not None and start >= self.candle_repair.get('targetUs', target):
                self._repair_event('repaired', self.candle_repair['firstMissingEndUs']-MINUTE, start)
            return
        count = (target - start) // MINUTE
        self._repair_event('repairing', start, target)
        try:
            if count > 498 or target % MINUTE:
                raise Rejected('需重新加载已收盘K线')
            await self._wait_rest_close(target)
            if generation != self.time_basis.generation or self.features is not original:
                return
            rows = await self.get(BINANCE + '/api/v3/klines', dict(symbol='BTCUSDT', interval='1m',
                                  startTime=start//1000, endTime=target//1000-1, limit=count))
            if generation != self.time_basis.generation or self.features is not original:
                return
            received = self.now_us()
            bars, prices = candle_recovery.parse(rows, 1, target, received, Features.validate_bar, start=start)
            staged = deepcopy(original)
            for bar in bars:
                staged.minute(bar, received)
            with self.lock:
                self.features = staged
                self.opens.update(prices)
                self.opens = dict(sorted(self.opens.items(), key=lambda x: int(x[0]))[-20:])
        except Exception:
            if self.features is original:
                self._repair_event('failed', start, target)
            raise
        self._repair_event('repaired', start, target, count)
        self.checkpoint()

    async def _binance(self):
        from websockets.asyncio.client import connect

        # The first trusted UTC anchor invalidates all pre-calibration evidence.
        while self.running and not self.time_basis.generation and not self.stop_event.is_set():
            await asyncio.sleep(.2)
        if self.stop_event.is_set():
            return
        generation = self.time_basis.generation
        self._phase("binance", "seed_candles")
        await self._bootstrap()
        if generation != self.time_basis.generation:
            return
        url = "wss://stream.binance.com:9443/stream?streams=btcusdt@trade/btcusdt@kline_1m"
        self._phase("binance", "stream_connect")
        async with connect(url, proxy=self.proxy, open_timeout=8, ping_interval=20, close_timeout=3,
                           create_connection=self.traffic.connection('binance'), **websocket_tls(self.proxy)) as ws:
            self._health("binance", "connected", phase="stream_receive")
            connected_boundary = self.now_us() // MINUTE * MINUTE
            await self._catch_up(generation, connected_boundary)
            next_check = connected_boundary + MINUTE + candle_recovery.GRACE_US
            while not self.stop_event.is_set() and generation == self.time_basis.generation:
                payload = json.loads(await asyncio.wait_for(ws.recv(), timeout=10))["data"]
                self.traffic.add('binance', 0)
                if generation != self.time_basis.generation:
                    return
                now = self.now_us()
                if payload['e'] == 'kline' and payload['k']['x'] is True:
                    opened = int(payload['k']['t']) * 1000
                    if opened % MINUTE or opened > now:
                        raise Rejected('分钟线起点不匹配')
                    await self._catch_up(generation, opened)
                elif now >= next_check and not self._candle_lock.locked():
                    target = (now - candle_recovery.GRACE_US) // MINUTE * MINUTE
                    await self._catch_up(generation, target)
                    next_check = target + MINUTE + candle_recovery.GRACE_US
                if payload["e"] == "kline" and payload["k"]["x"] is True:
                    # A calibrated midpoint can lag real UTC within its error bound.
                    # Wait for the real application clock; never invent a receipt time
                    # or admit a candle before this clock reaches its close boundary.
                    wait = (int(payload["k"]["T"])+1)*1000-self.now_us()
                    if wait > 0:
                        evidence = self.time_basis.view(self.clock)
                        if evidence["status"] != "synced" or wait > evidence["uncertaintyUs"]:
                            raise Rejected("已收盘K线时间超出应用时钟误差范围，等待重新核验")
                        await asyncio.sleep(wait/1_000_000+.001)
                received = self.now_us()
                self._health("binance", "connected", success=True, lastMessageUs=received)
                with self.lock:
                    if generation != self.time_basis.generation:
                        return
                    if payload["e"] == "trade":
                        source = int(payload["T"]) * 1000
                        if self.spot is None or source >= self.spot["sourceUs"]:
                            self.spot = dict(
                                price=float(dec(payload["p"], minimum="0.01")),
                                sourceUs=source,
                                receivedUs=received,
                                localReceivedUs=self.time_basis.wall(),
                                clockGeneration=self.time_basis.generation,
                                clockUncertaintyUs=self.clock["uncertaintyUs"],
                            )
                    elif payload["e"] == "kline":
                        k = payload["k"]
                        opened = int(k["t"]) * 1000
                        self.opens[str(opened)] = dict(price=float(k["o"]), receivedUs=received)
                        self.opens = dict(sorted(self.opens.items(), key=lambda x: int(x[0]))[-20:])
                        if k["x"] is True and self.features:
                            self.features.minute(
                                candle_recovery.with_volume(dict(
                                    openUs=opened,
                                    endUs=(int(k["T"]) + 1) * 1000,
                                    open=float(k["o"]),
                                    high=float(k["h"]),
                                    low=float(k["l"]),
                                    close=float(k["c"]),
                                ), k.get('v')),
                                received,
                            )
                if payload["e"] == "kline" and payload["k"]["x"] is True:
                    self.checkpoint()

    async def _polymarket(self):
        from websockets.asyncio.client import connect

        # Do not spend Gamma/CLOB requests while the application has no trusted
        # UTC anchor. The clock task owns recovery; this task wakes as soon as
        # the first valid generation is available.
        while self.running and not self.time_basis.generation and not self.stop_event.is_set():
            await asyncio.sleep(.2)
        if self.stop_event.is_set():
            return
        generation = self.time_basis.generation
        start = self.now_us() // ROUND * ROUND
        self._phase("polymarket_book", "market_lookup")
        raw = await self.get(GAMMA + "/markets/slug/" + f"btc-updown-5m-{start // 1000000}")
        market = normalize_market(raw, start)
        self._phase("polymarket_book", "fee_metadata")
        fee_raw = await self.get(CLOB + "/clob-markets/" + market["conditionId"])
        fee = parse_fee(fee_raw, received_us=self.now_us())
        with self.lock:
            if generation != self.time_basis.generation or self.now_us() >= market["endUs"]:
                return
            self.market, self.books, self.fee = market, {}, fee
            self._clear_books()
            self._health("polymarket_fee", "ready", success=True, phase="fee_metadata")
            self._awaiting_stream = {'UP', 'DOWN'}
            self.stream_retry = StreamRetry()
            self._verify_now = {side: asyncio.Event() for side in ('UP', 'DOWN')}
        # One HTTP verifier and one fee updater per market, independent of WS retries.
        workers = [asyncio.create_task(self._verify_books(market)),
                   asyncio.create_task(self._refresh_fees(market, self.now_us()))]
        try:
            while self.market is market and not self.stop_event.is_set() and self.now_us() < market['endUs']:
                try:
                    if await self._market_stream(market, generation, connect) == 'resubscribe':
                        continue
                    return
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    if self.market is not market or self.stop_event.is_set():
                        return
                    now = self.now_us()
                    wait = min(self.stream_retry.failure(), (market['endUs'] - now) / 1e6)
                    if wait <= 0:
                        return
                    failure = failure_info(exc)
                    with self.lock:
                        connected = self.health['polymarket_book'].get('phase') == 'stream_receive'
                        self.stream_health.failed(now, exc, failure['failureCode'], connected, wait)
                        if connected:
                            self.quality.disconnects += 1
                        else:
                            self.quality.failures += 1
                        self._health('polymarket_book', 'reconnecting', failure=failure,
                                     error=connection_error(exc, self.proxy), nextRetryUs=now + round(wait * 1e6))
                    runtime_errors.capture(self.store, 'market', exc)
                    await self._wait_stream_retry(market, wait)
                    with self.lock:
                        self.quality.retries += 1
                    self._health('polymarket_book', 'connecting', attempt=True)
        finally:
            with self.lock:
                self._awaiting_stream = {'UP', 'DOWN'}
                self._clear_books()
                self.stream_health.finish()
                channel = self.health.get('polymarket_book', {})
                if channel.get('status') == 'standby':
                    channel.pop('lastMessageUs', None)
                    channel.pop('lastPongUs', None)
                    self._health('polymarket_book', 'connecting', phase='market_lookup')
            for worker in workers:
                worker.cancel()
            await asyncio.gather(*workers, return_exceptions=True)

    async def _wait_stream_retry(self, market, wait):
        code = self.health.get('polymarket_book', {}).get('failureCode')
        await self._wait_retry(wait, market=market, wake=self._retry_wake if code in NETWORK_FAILURES else None)

    async def _market_stream(self, market, generation, connect):
        url = "wss://ws-subscriptions-clob.polymarket.com/ws/market"
        self._phase("polymarket_book", "stream_connect")
        async with connect(url, proxy=self.proxy, open_timeout=8, ping_interval=None, close_timeout=3,
                           compression='deflate', create_connection=self.traffic.connection('polymarket'), **websocket_tls(self.proxy)) as ws:
            if self.market is not market or self.now_us() >= market['endUs']:
                return
            self.traffic.book_connected(ws)
            await ws.send(
                json.dumps(
                    dict(
                        type="market",
                        assets_ids=list(market["tokenByOutcome"].values()),
                        # We consume book, price_change and tick_size_change only.
                        custom_feature_enabled=False,
                    )
                )
            )
            self._health("polymarket_book", "connected", phase="stream_receive")
            with self.lock:
                self._clear_books()
                subscription = self._stream_generation = self.book_generation
                self._awaiting_stream = {'UP', 'DOWN'}
            for wake in self._verify_now.values():
                wake.set()
            last_ping = last_message = self.now_us()
            baseline_deadline = time.monotonic() + 8
            yield_at = time.monotonic() + .005
            try:
                while self.now_us() < market["endUs"] and not self.stop_event.is_set() and self.market is market:
                    if subscription != self.book_generation:
                        return 'resubscribe'
                    # At most one break per market, even after an early wake or
                    # failed REST check. Never initiate a close near rollover.
                    if self._standby and self._last_standby_market != market['marketId']:
                        reason = self._standby_reason(market)
                        if reason and market['endUs'] - self.now_us() > 8_000_000:
                            if await self._standby_until_needed(ws, market, reason):
                                return
                    try:
                        # recv may finish synchronously while buffered. Bound each burst
                        # without dropping deltas or starving REST, clocks and other feeds.
                        if time.monotonic() >= yield_at:
                            await asyncio.sleep(0)
                            yield_at = time.monotonic() + .005
                        async with asyncio.timeout(1):
                            data = await ws.recv()
                        started = time.monotonic_ns()
                        if subscription != self.book_generation:
                            return 'resubscribe'
                        self.traffic.add('polymarket', 0)
                        last_message = self.now_us()
                        self._health("polymarket_book", "connected", success=True, lastMessageUs=last_message,
                                     **(dict(lastPongUs=last_message) if data == "PONG" else {}))
                        if data not in ("PONG", "PING") and generation == self.time_basis.generation:
                            self.book_event(json.loads(data), last_message)
                            with self.lock:
                                self.quality.processed((time.monotonic_ns() - started) // 1000)
                    except asyncio.TimeoutError:
                        if subscription != self.book_generation:
                            return 'resubscribe'
                    if self._awaiting_stream and time.monotonic() >= baseline_deadline:
                        raise TimeoutError('等待双侧完整盘口超时')
                    if self.now_us() - last_message > 12000000:
                        raise TimeoutError("盘口流心跳超时，需要重新建立完整盘口")
                    if self.now_us() - last_ping >= 5000000:
                        await ws.send("PING")
                        last_ping = self.now_us()
            finally:
                # Invalidate before socket close can yield. In-flight HTTP proofs
                # also carry the subscription generation and cannot cross it.
                with self.lock:
                    self._stream_generation = None
                    self._awaiting_stream = {'UP', 'DOWN'}
                    self._clear_books()

    async def _refresh_book(self, market, side, *, periodic=False):
        token = market["tokenByOutcome"][side]
        with self.lock:
            if self.market is not market:
                return
            old = self.books.get(side)
            confirmed = self.book_checks.get(side, {}).get("lastConfirmedUs", 0)
            now = self.now_us()
            check = self.book_checks.get(side, {})
            if periodic and renewal_wait(old, check, now) > 0:
                return
            if not periodic and old and 0 <= now - old['sourceUs'] < 750000 and 0 <= now - old['receivedUs'] < 750000 and now - confirmed < 15000000:
                return
            revision = self.book_revisions.get(side, 0)
            tick_event = self.tick_events.get(side)
            generation = self.time_basis.generation, self.recovery.generation, self.book_generation

        def active():
            return (self.market is market and not self.stop_event.is_set()
                    and generation == (self.time_basis.generation, self.recovery.generation, self.book_generation))

        before, mono = self.now_us(), time.monotonic_ns()
        try:
            response = await asyncio.wait_for(self.http.get(CLOB + "/book", params=dict(token_id=token),
                headers={"Cache-Control": "no-cache, no-store", "Pragma": "no-cache"}), timeout=1.2)
            after, elapsed = self.now_us(), (time.monotonic_ns() - mono) // 1000
            response.raise_for_status()
            raw = response.json()
            with self.lock:
                if not active():
                    return
                self.recovery.observe("book_snapshot_" + side.lower(), success=True)
                proof = snapshot_proof(raw, response.headers, market=market, token=token,
                                       before_us=before, after_us=after, elapsed_us=elapsed, clock=self.time_basis.view(self.clock, at_us=after))
                current = self.books.get(side)
                source = proof['rawSourceUs']
                stream = (current or {}).get('sourceUs', 0)
                tick = self.tick_events.get(side)
                concurrent = self.book_revisions.get(side, 0) != revision
                reason = None
                # Arrival order is not version order. A delayed delta during GET
                # must not veto a strictly newer, independently verified book.
                if tick != tick_event or _tick_conflict(tick, source, proof['tickSize']):
                    reason = 'tick_changed'
                elif source < stream:
                    reason = 'newer_stream'
                # When a delta mutates the base at the very same millisecond,
                # don't use an already old raw version as a quiet-book renewal.
                elif concurrent and (source == stream or (old and stream == old['sourceUs']
                                                          and after - source > 2_000_000)):
                    reason = 'concurrent_version'
                if reason:
                    self.stream_health.check(False)
                    self.minutes[side].check(reason)
                    self.book_checks[side] = dict(status="superseded", atUs=after,
                        lastConfirmedUs=self.book_checks.get(side, {}).get("lastConfirmedUs", 0), rttUs=elapsed,
                        reasonCode=reason, reason=BOOK_REASONS[reason], snapshotSourceUs=source,
                        streamSourceUs=stream, versionLagUs=max(0, stream-source))
                    return
                self.book_event(dict(raw, event_type="book"), after, receipt_kind="clob_rest_snapshot")
                if self.books.get(side) is current:
                    raise Rejected('未安装完整快照')
                self.books[side]["verification"] = proof
                self.stream_health.check(True)
                self.minutes[side].check()
                self.book_checks[side] = dict(status="confirmed", atUs=after, lastConfirmedUs=after,
                                              rttUs=elapsed, snapshotSourceUs=source, streamSourceUs=stream,
                                              retryCount=0)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            runtime_errors.capture(self.store, 'snapshot', exc)
            with self.lock:
                if active():
                    self.recovery.observe("book_snapshot_" + side.lower(), failure=failure_info(exc))
                    confirmed = self.book_checks.get(side, {}).get("lastConfirmedUs", 0)
                    code = getattr(exc, "reason_code", "shape" if isinstance(exc, (Rejected, ValueError, KeyError, TypeError)) else "request")
                    message = BOOK_REASONS.get(code, BOOK_REASONS["shape"]) if isinstance(exc, (Rejected, ValueError, KeyError, TypeError)) else connection_error(exc, self.proxy)
                    timing = exc.timing if hasattr(exc, "timing") else {}
                    self.stream_health.check(False)
                    self.minutes[side].check(code)
                    previous = self.book_checks.get(side, {})
                    retry_count = int(previous.get("retryCount", 0)) + 1
                    delay = min(BOOK_RETRY_MAX_SECONDS, BOOK_RETRY_BASE_SECONDS * (2 ** min(retry_count - 1, 3)))
                    failure = failure_info(exc)
                    # No multi-second backoff for ordinary network jitter while
                    # armed. Respect explicit HTTP failures (including 429).
                    if self.live_monitoring and not failure.get('httpStatus'):
                        delay = .5
                    failed_at = self.now_us()
                    self.book_checks[side] = dict(status="blocked", atUs=failed_at, lastConfirmedUs=confirmed,
                                                 reasonCode=code, error=message, retryCount=retry_count,
                                                 nextRetryUs=failed_at + round(delay * 1_000_000),
                                                 retryDelaySeconds=delay,
                                                 rttUs=max(0, (time.monotonic_ns()-mono)//1000),
                                                 **failure, **timing)

    async def _verify_side(self, market, side):
        wake = self._verify_now[side]
        while self.now_us() < market['endUs'] and not self.stop_event.is_set() and self.market is market:
            wake.clear()
            with self.lock:
                delay = renewal_wait(self.books.get(side), self.book_checks.get(side, {}), self.now_us())
                if self.clock.get('status') != 'synced':
                    delay = .5  # A snapshot cannot qualify until calibration succeeds.
            if not delay:
                await self._refresh_book(market, side, periodic=True)
                # Bound attempts even for a rejected or superseded snapshot.
                delay = .2
            try:
                await asyncio.wait_for(wake.wait(), timeout=min(delay, .5))
            except asyncio.TimeoutError:
                pass

    async def _verify_books(self, market):
        # One in-flight request per side. A slow DOWN cannot stall UP renewal.
        async with asyncio.TaskGroup() as group:
            for side in ('UP', 'DOWN'):
                group.create_task(self._verify_side(market, side))

    async def _refresh_fees(self, market, last):
        while self.now_us() < market["endUs"] and not self.stop_event.is_set() and self.market is market:
            await asyncio.sleep(1)
            if self.now_us() - last < 15000000 and last >= self._fee_after_us:
                continue
            try:
                raw = await self.get(CLOB + "/clob-markets/" + market["conditionId"])
                with self.lock:
                    if self.market is not market:
                        return
                    self.fee = parse_fee(raw, received_us=self.now_us())
                    self._health("polymarket_fee", "ready", success=True, phase="fee_metadata")
                last = self.now_us()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                runtime_errors.capture(self.store, 'fee', exc)
                self._health("polymarket_fee", "blocked", failure=failure_info(exc),
                             phase="fee_metadata", error=connection_error(exc, self.proxy))
                await asyncio.sleep(2)

    async def _settlements(self):
        self._phase("polymarket_settlement", "settlement_query")
        held = await asyncio.to_thread(self.store.open_markets)
        checked = False
        for market in held.values():
            if self.now_us() < market["endUs"]:
                continue
            raw = await self.get(CLOB + "/markets/" + market["conditionId"])
            checked = True
            label = official_resolution(raw, market, self.now_us())
            if label:
                with self.lock:
                    self.labels[market["marketId"]] = label
                    self.labels = dict(list(self.labels.items())[-100:])
        self._health("polymarket_settlement", "ready" if checked else "idle", success=checked, phase="waiting")
        await asyncio.sleep(5)

    def _book_sources(self, now, clock):
        active = (self.market and self.market['startUs'] <= now < self.market['endUs']
                  and not self._awaiting_stream and clock['status'] == 'synced')
        sources = {}
        for side in ('UP', 'DOWN'):
            book = self.books.get(side)
            if active and book:
                chosen = decision_book(dict(book, clockUncertaintyUs=clock['uncertaintyUs']))
                if fresh(chosen, now):
                    sources[side] = chosen['freshnessSource']
        return sources

    def _valid_books(self, now, clock):
        sources = self._book_sources(now, clock)
        return {side: side in sources for side in ('UP', 'DOWN')}

    def _sample_books(self):
        now = self.now_us()
        clock = self.time_basis.view(self.clock, at_us=now)
        sources = self._book_sources(now, clock)
        valid = {side: side in sources for side in ('UP', 'DOWN')}
        self.recovery.sample_validity(valid)
        rest = 'clob_rest_snapshot' in sources.values()
        standby = self.health.get('polymarket_book', {}).get('status') == 'standby'
        self.quality.sample(all(valid.values()), rest, standby)
        self.stream_health.sample(all(valid.values()))
        self.stream_retry.sample(all(valid.values()), time.monotonic())
        for side, minute in self.minutes.items():
            minute.sample(valid[side])
            self.minute_view[side] = public_minute(minute.snapshot())
        if clock['status'] != 'synced' or not self.market or not self.market['startUs'] <= now < self.market['endUs']:
            self.recovery.lag.clear()
        return [side for side, ready in valid.items() if not ready]

    def _recovery_evidence_ready(self):
        """Public transport recovery only; all trading gates still apply."""
        now = self.now_us()
        clock = self.time_basis.view(self.clock, at_us=now)
        return bool(clock["status"] == "synced" and self.market
                    and self.market["startUs"] <= now < self.market["endUs"]
                    and self.fee and 0 <= now - self.fee["atUs"] <= 30_000_000
                    and self.spot and fresh(self.spot, now)
                    and all(self._valid_books(now, clock).values()))

    def _flush_recovery_events(self):
        with self.lock:
            events = self.recovery.take_events()
        # Never acquire Store's lock while holding Feed's lock: the engine takes
        # those locks in the opposite order. These events contain no ledger data.
        if events:
            with self.store.write_batch():
                for event in events:
                    kind = "PUBLIC_FEED_RECOVERY_STARTED" if event["result"] == "rebuilding" else "PUBLIC_FEED_RECOVERY_RESULT"
                    self.store.event(kind, at_us=event.get("finishedUs", event["requestedUs"]),
                                     recoveryVersion=RECOVERY_VERSION, **event)

    def _begin_recovery(self, reason):
        # A backlog on the live book needs a new subscription, not a clock reset.
        # If the previous attempt never verified, retain full-client escalation.
        local = (reason == 'stream_lag' and self._stream_generation == self.book_generation
                 and not self.recovery.active and self.market is not None)
        if reason == 'stream_lag':
            self.quality.rotations += 1
        self.recovery.begin('automatic', reason, self.now_us(), scope='book' if local else 'public')
        if local:
            self._awaiting_stream = {'UP', 'DOWN'}
            self._clear_books()
            self.recovery.active['result'] = 'verifying'
            self._health('polymarket_book', 'reconnecting', phase='stream_connect')
        else:
            self._reset_public_evidence()
            self.reconnect_event.set()

    async def _monitor_recovery(self):
        while not self.stop_event.is_set():
            with self.lock:
                if (self.recovery.active and self.recovery.active["result"] == "verifying"
                        and self._recovery_evidence_ready()):
                    self.recovery.recovered(self.now_us())
                unavailable = self._sample_books()
                local_ready = (self._stream_generation == self.book_generation and not self._awaiting_stream
                               and self.health.get('polymarket_book', {}).get('status') == 'connected'
                               and self.market and self.market['endUs'] - self.now_us() > 8_000_000)
                reason = self.recovery.due(unavailable, local_only_ready=local_ready)
                if reason:
                    self._begin_recovery(reason)
            self._flush_recovery_events()
            if self.reconnect_event.is_set():
                return
            try:
                await asyncio.wait_for(self.reconnect_event.wait(), timeout=CHECK_SECONDS)
            except asyncio.TimeoutError:
                pass

    async def run(self):
        import httpx

        self.running = True
        self.stop_event = asyncio.Event()
        self._candle_lock = asyncio.Lock()
        self.reconnect_event = asyncio.Event()
        self.loop = asyncio.get_running_loop()
        try:
            while not self.stop_event.is_set():
                self.reconnect_event.clear()
                with self.lock:
                    # Join/close the old tasks before the next iteration. Clear
                    # once more so late old-generation data cannot be reused.
                    self._reset_public_evidence()
                    if self._pending_profile is not None:
                        self.proxy = route_url(self._pending_profile)
                        self._pending_profile = None
                    self.recovery.session_started()
                    for value in self.health.values():
                        value.update(status="pending", consecutiveFailures=0)
                        for key in ("failureCode", "httpStatus", "error", "nextRetryUs"):
                            value.pop(key, None)
                if self.proxy == BLOCKED:
                    # No sockets until a supported route is explicitly available.
                    while not self.stop_event.is_set() and not self.reconnect_event.is_set():
                        try:
                            await asyncio.wait_for(self.reconnect_event.wait(), timeout=.5)
                        except asyncio.TimeoutError:
                            pass
                    continue
                async with httpx.AsyncClient(
                    proxy=self.proxy, timeout=8, follow_redirects=False, trust_env=False,
                    event_hooks={'response': [self.traffic.public_response]}
                ) as self.http, httpx.AsyncClient(
                    proxy=self.proxy, timeout=1.2, follow_redirects=False, trust_env=False,
                    limits=httpx.Limits(max_connections=4, max_keepalive_connections=4, keepalive_expiry=40),
                    event_hooks={'response': [self.traffic.public_response]}
                ) as self.clock_http:
                    self._clock_due_ns = self._clock_failures = self._fee_after_us = 0
                    tasks = [
                        asyncio.create_task(self._retry(name, job))
                        for name, job in (
                            ("clock_sync", self._clock),
                            ("binance", self._binance),
                            ("polymarket_book", self._polymarket),
                            ("polymarket_settlement", self._settlements),
                        )
                    ]
                    tasks.append(asyncio.create_task(self._candle_watch()))
                    stop_wait = asyncio.create_task(self.stop_event.wait())
                    restart_wait = asyncio.create_task(self._monitor_recovery())
                    try:
                        await asyncio.wait((stop_wait, restart_wait), return_when=asyncio.FIRST_COMPLETED)
                        if restart_wait.done():
                            restart_wait.result()
                    finally:
                        for task in (*tasks, stop_wait, restart_wait):
                            task.cancel()
                        await asyncio.gather(*tasks, stop_wait, restart_wait, return_exceptions=True)
        finally:
            self.running = False
            self.loop = None
            with self.lock:
                self.recovery.stopped(self.now_us())
            self._flush_recovery_events()
