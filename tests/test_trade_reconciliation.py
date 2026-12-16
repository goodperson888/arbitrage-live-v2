"""Official SDK models/stubs only, with no sockets or funded credentials."""

from copy import copy
from decimal import Decimal as D
from types import SimpleNamespace as Obj

import pytest

from arbitrage_live_v2.common import Rejected
from arbitrage_live_v2.transport import VenueTransport
from test_transport import SDKStub, request


def trade(**changes):
    base = next(SDKStub().list_account_trades().iter_items())
    base.status = "CONFIRMED"
    base.__dict__.update(changes)
    return base


class WithoutAssociations(SDKStub):
    def __init__(self):
        super().__init__()
        self.trades = [trade()]
        self.remote = super().get_order()
        del self.remote.associate_trades
        self.lookups = []

    def get_order(self, **kw):
        return self.remote

    def list_account_trades(self, **kw):
        self.lookups.append(kw)
        return Obj(iter_items=lambda: iter(self.trades))


def test_missing_deprecated_associations_uses_exact_taker_order_lookup():
    sdk = WithoutAssociations()
    sdk.trades.insert(0, trade(id="unrelated", taker_order_id="0x" + "c" * 64))
    report = VenueTransport(client=sdk).reconcile(request())
    assert report["terminal"] and len(report["fills"]) == 1
    assert report["fills"][0]["id"] == "trade1"
    assert sdk.lookups == [dict(market=request()["market"]["conditionId"], asset_id="10001")]


def test_receipt_trade_ids_remain_obligations_if_remote_list_and_size_lag():
    sdk = WithoutAssociations()
    sdk.remote.size_matched = D(0)
    sdk.remote.status = "CANCELED"
    sdk.trades = []
    order = dict(request(), tradeIds=["trade1"])
    report = VenueTransport(client=sdk).reconcile(order)
    assert not report["terminal"] and report["fills"] == []
    assert sdk.lookups[0] == dict(id="trade1")


def test_missing_trade_evidence_never_turns_a_matched_order_into_zero_fill():
    sdk = WithoutAssociations()
    sdk.remote.size_matched = D(0)
    sdk.trades = []
    report = VenueTransport(client=sdk).reconcile(request())
    assert not report["terminal"] and not report["fills"]


def test_independently_confirmed_zero_cancel_is_terminal_without_a_loss():
    sdk = WithoutAssociations()
    sdk.remote.size_matched = D(0)
    sdk.remote.status = "CANCELED"
    sdk.trades = []
    report = VenueTransport(client=sdk).reconcile(request())
    assert report["terminal"] and not report["fills"]


@pytest.mark.parametrize("status", ["MATCHED", "MINED", "RETRYING"])
def test_paginated_trade_lookup_waits_for_chain_confirmation(status):
    sdk = WithoutAssociations()
    sdk.trades = [trade(status=status)]
    report = VenueTransport(client=sdk).reconcile(request())
    assert not report["terminal"] and report["fills"][0]["status"] == status


@pytest.mark.parametrize("changes", [dict(asset_id="other"), dict(market="other"), dict(side="SELL"), dict(trader_side="MAKER")])
def test_exact_order_id_with_wrong_identity_never_affects_accounting(changes):
    sdk = WithoutAssociations()
    sdk.trades = [trade(**changes)]
    with pytest.raises(Rejected, match="不一致"):
        VenueTransport(client=sdk).reconcile(request())


def test_duplicate_scan_rows_are_deduplicated_and_confirmation_never_downgrades():
    sdk = WithoutAssociations()
    sdk.trades = [trade(), trade(status="MATCHED"), trade()]
    report = VenueTransport(client=sdk).reconcile(request())
    assert report["terminal"] and len(report["fills"]) == 1
    assert report["fills"][0]["status"] == "CONFIRMED"


def test_conflicting_duplicate_scan_rows_freeze_instead_of_guessing():
    sdk = WithoutAssociations()
    sdk.trades = [trade(), trade(size=D(3))]
    with pytest.raises(Rejected, match="冲突"):
        VenueTransport(client=sdk).reconcile(request())


def test_scan_limit_exhaustion_cannot_return_a_terminal_zero_fill(monkeypatch):
    sdk = WithoutAssociations()
    sdk.trades = [trade(id="other", taker_order_id="other")] * 4
    monkeypatch.setattr("arbitrage_live_v2.trade_reconciliation.MAX_SCAN_ROWS", 3)
    with pytest.raises(Rejected, match="扫描上限"):
        VenueTransport(client=sdk).reconcile(request())


def test_absent_associations_and_multiple_sdk_pages_find_all_actual_fills():
    sdk = WithoutAssociations()
    sdk.remote.size_matched = D(3)

    def pages(**kw):
        def all_items():
            yield trade(id="unrelated", taker_order_id="other")  # First page.
            yield trade()  # A later page.
            yield trade(id="trade2", size=D(1))
        return Obj(iter_items=all_items)

    sdk.list_account_trades = pages
    report = VenueTransport(client=sdk).reconcile(request())
    assert report["terminal"] and sum(D(t["quantity"]) for t in report["fills"]) == D(3)


def test_pinned_sdk_recognizes_official_canceled_placement_without_retry():
    import httpx
    from arbitrage_live_v2 import fok_receipt
    from polymarket._internal.actions.orders.post import parse_order_response

    sdk = SDKStub()
    calls = []

    def post(signed):
        calls.append(signed)
        body = dict(success=True, errorMsg="", orderID="fixture", status="canceled", makingAmount="0", takingAmount="0")
        fok_receipt.observe(httpx.Response(200, request=httpx.Request('POST', 'https://mock.invalid/order'), json=body))
        return parse_order_response(body)

    sdk.post_order = post
    transport = VenueTransport(client=sdk)
    transport.prepare(request())
    result = transport.submit(request())
    assert result.pop('receipt')['reason'] == 'sdk_rejected'
    assert result == dict(rejected=True, code="canceled", message="Order canceled at placement") and len(calls) == 1
    with pytest.raises(KeyError):
        transport.submit(request())


def test_receipt_and_remote_associations_are_both_checked():
    sdk = WithoutAssociations()
    sdk.remote.associate_trades = ("trade1",)
    queried = []

    def trades(**kw):
        queried.append(kw)
        rows = [trade()] if kw.get("id") == "trade1" else []
        return Obj(iter_items=lambda: iter(rows))

    sdk.list_account_trades = trades
    order = copy(request())
    order["tradeIds"] = ["not-yet-indexed"]
    report = VenueTransport(client=sdk).reconcile(order)
    assert not report["terminal"] and len(report["fills"]) == 1
    assert set(q["id"] for q in queried) == {"trade1", "not-yet-indexed"}
