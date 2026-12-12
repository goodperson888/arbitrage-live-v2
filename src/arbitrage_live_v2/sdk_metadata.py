"""Reviewed 0.22.0 metadata cache adapter. Public GET only; never signs an order."""

import threading
import time

from .common import Rejected, dec
from .feed_health import failure_info

TTL_US = 30_000_000


class MetadataWarmup:
    def __init__(self, create_client, *, clock, monotonic_ns=time.monotonic_ns):
        self.create_client, self.clock, self.monotonic = create_client, clock, monotonic_ns
        self.client, self._value = None, None
        self._lock = threading.Lock()
        self._status = dict(status="waiting", ttlUs=TTL_US)

    @staticmethod
    def identity(market):
        return market["conditionId"], frozenset(market["tokenByOutcome"].values())

    def refresh(self, market):
        from polymarket._internal.actions.orders.market_data import fetch_market_info_sync

        with self._lock:
            self._status.update(status="loading", lastAttemptUs=self.clock())
        try:
            if self.client is None:
                self.client = self.create_client()
            info = fetch_market_info_sync(self.client._ctx, condition_id=market["conditionId"])
            identity = self.identity(market)
            if info.asset_ids != identity[1]:
                raise Rejected("公开市场参数的Token集合不一致")
            with self._lock:
                self._value = (identity, info, self.monotonic())
                self._status = dict(status="ready", ttlUs=TTL_US, lastAttemptUs=self._status["lastAttemptUs"],
                                    lastSuccessUs=self.clock())
        except Exception as exc:
            with self._lock:
                self._value = None
                self._status.update(status="failed", failureCode=failure_info(exc)["failureCode"])
            raise

    def seed(self, client, order):
        with self._lock:
            value = self._value
        if not value or value[0] != self.identity(order["market"]) or not 0 <= self.monotonic()-value[2] <= TTL_US*1000:
            cache = getattr(getattr(client, "_ctx", None), "order_metadata", None)
            if cache is not None:
                cache._markets.discard(order["market"]["conditionId"])
            return False  # Native SDK validation remains the safe cold-cache fallback.
        identity, info, _ = value
        rules = order["execution"]["rules"]
        if (info.tick_size != dec(rules["tickSize"]) or info.fee_info.rate != dec(rules["rate"])
                or info.fee_info.exponent != dec(rules["exponent"])):
            raise Rejected("预热市场参数与当前费用或tick不一致；等待重新核验，不签名发送")
        cache = client._ctx.order_metadata
        # Native .set() uses its own locks. No HTTP, signer or mutable client is shared.
        for token in identity[1]:
            cache._conditions.set(token, identity[0])
        cache._markets.set(identity[0], info)
        return True

    def snapshot(self, market=None):
        with self._lock:
            result, value = dict(self._status), self._value
        if value:
            result["ageUs"] = max(0, (self.monotonic()-value[2])//1000)
            if result["ageUs"] > TTL_US:
                result["status"] = "expired"
            if market is None or value[0] != self.identity(market):
                result["status"] = "waiting"
        return result

    def close(self):
        if self.client:
            self.client.close()
        self.client, self._value = None, None
        self._status = dict(status="waiting", ttlUs=TTL_US)
