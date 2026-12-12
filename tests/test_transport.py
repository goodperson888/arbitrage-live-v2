from decimal import Decimal as D
from types import SimpleNamespace as Obj

import pytest

from arbitrage_live_v2.common import Rejected
from arbitrage_live_v2.transport import VenueTransport
from conftest import NOW, snapshot


def request():
    return dict(
        id="local",
        tokenId="10001",
        budget="2",
        cap=".5",
        quote=dict(principal="1.91"),
        fee=dict(exponent="1"),
        execution=dict(rules=dict(tickSize=".01", minShares="1", rate=".07", exponent="1")),
        market=snapshot()["market"],
        remoteId="0x" + "b" * 64,
    )


class SDKStub:
    def __init__(self):
        self.calls = []
        self.trade_status = "MATCHED"

    def fetch_api_keys(self):
        self.calls.append(("read_api_keys", {}))
        return ("synthetic-only",)

    def close(self):
        self.calls.append(("close", {}))

    def create_market_order(self, **kw):
        from polymarket.models.clob.orders import SignedOrder

        self.calls.append(("sign", kw))
        return SignedOrder(
            builder="0x" + "0" * 64,
            expiration=0,
            maker="0x" + "a" * 40,
            maker_amount=1910000,
            metadata="0x" + "0" * 64,
            order_type="FOK",
            salt=1,
            side="BUY",
            signature="0xTEST",
            signature_type=0,
            signer="0x" + "a" * 40,
            taker_amount=3820000,
            timestamp=NOW // 1000,
            token_id="10001",
        )

    def post_order(self, signed):
        self.calls.append(("post", signed))
        return Obj(ok=True, order_id="0x" + "b" * 64, status="matched", trade_ids=("trade1",))

    def get_order(self, **kw):
        return Obj(
            asset_id="10001",
            market=snapshot()["market"]["conditionId"],
            side="BUY",
            associate_trades=("trade1",),
            size_matched=D("2"),
            original_size=D("5"),
            status="MATCHED",
        )

    def list_account_trades(self, **kw):
        t = Obj(
            id="trade1",
            asset_id="10001",
            market=snapshot()["market"]["conditionId"],
            side="BUY",
            trader_side="TAKER",
            taker_order_id="0x" + "b" * 64,
            fee_rate_bps=D("700"),
            price=D(".4"),
            size=D("2"),
            status=self.trade_status,
            transaction_hash="0x" + "c" * 64,
        )
        return Obj(iter_items=lambda: iter([t]))


def test_official_sdk_signing_boundary_is_fok_capped_and_one_send():
    sdk = SDKStub()
    transport = VenueTransport(client=sdk)
    prepared = transport.prepare(request())
    assert "signature" not in str(prepared) and prepared["salt"] == "1"
    result = transport.submit(request())
    assert result["remoteId"] == request()["remoteId"]
    assert [c[0] for c in sdk.calls] == ["sign", "post"]
    kw = sdk.calls[0][1]
    assert kw["order_type"] == "FOK" and kw["side"] == "BUY"
    assert kw["amount"] == D("1.91") and kw["max_spend"] == "2" and kw["max_price"] == ".5"
    with pytest.raises(KeyError):
        transport.submit(request())  # A signed request cannot be reused.


def test_official_matched_status_waits_for_confirmed_trades():
    sdk = SDKStub()
    transport = VenueTransport(client=sdk)
    report = transport.reconcile(request())
    assert not report["terminal"] and report["fills"][0]["status"] == "MATCHED"
    sdk.trade_status = "CONFIRMED"
    report = transport.reconcile(request())
    assert report["terminal"] and D(report["fills"][0]["fee"]) == D(".0336")


def test_client_creation_does_not_deploy_derive_or_auto_approve(monkeypatch):
    from polymarket import SecureClient

    calls = []

    sdk = SDKStub()

    def create(**kw):
        calls.append(kw)
        return sdk

    monkeypatch.setattr(SecureClient, "_create", create)
    monkeypatch.setattr(VenueTransport, "_configure_proxy", lambda self, client: None)
    monkeypatch.setattr(
        SecureClient, "create", lambda **kw: pytest.fail("automatic wallet deployment helper called")
    )
    env = {
        "ARB_V2_" + k: "synthetic-only"
        for k in ("PRIVATE_KEY", "API_KEY", "API_SECRET", "API_PASSPHRASE", "WALLET")
    }
    transport = VenueTransport(environ=env)
    assert not calls
    transport.connect()
    assert len(calls) == 1 and calls[0]["validate_credentials"] is False
    assert calls[0]["credentials"].key == "synthetic-only"
    assert [c[0] for c in sdk.calls] == ["read_api_keys"]


@pytest.mark.parametrize("active", [True, False])
def test_real_sdk_bootstrap_has_no_credential_fallback_and_uses_explicit_proxy(monkeypatch, active):
    import os
    import httpx
    from polymarket import SecureClient
    from polymarket.clients import secure

    seen = []
    original = httpx.Client.__init__

    def init(self, *args, **kwargs):
        seen.append(kwargs)
        original(self, *args, **kwargs)

    monkeypatch.setattr(httpx.Client, "__init__", init)
    monkeypatch.setattr(httpx.Client, "request", lambda *a, **k: pytest.fail("unexpected network call"))
    monkeypatch.setattr(
        secure._auth_actions,
        "create_or_derive_api_key_sync",
        lambda *a, **k: pytest.fail("existing credentials must never be replaced"),
    )
    monkeypatch.setattr(SecureClient, "fetch_api_keys", lambda self: ("synthetic-only",) if active else ())
    source = {
        "ARB_V2_PRIVATE_KEY": "0x" + "1" * 64,
        "ARB_V2_WALLET": "0x" + "2" * 40,
        "ARB_V2_API_KEY": "synthetic-only",
        "ARB_V2_API_SECRET": "c3ludGhldGlj",
        "ARB_V2_API_PASSPHRASE": "synthetic-passphrase",
    }
    before = dict(os.environ)
    transport = VenueTransport(environ=source, proxy="http://127.0.0.1:17890")
    try:
        if active:
            transport.connect()
            assert transport.connected
        else:
            with pytest.raises(Rejected, match="只读核验"):
                transport.connect()
            assert not transport.connected and transport.client is None
        assert len(seen) == 19  # bootstrap + 9 SDK clients + 9 explicit replacements
        assert all(k.get("proxy") == transport.proxy and k.get("trust_env") is False for k in seen[-9:])
        assert dict(os.environ) == before
    finally:
        transport.close()


def test_old_environment_credentials_are_never_loaded():
    transport = VenueTransport(environ={"POLYMARKET_PRIVATE_KEY": "old-secret", "LIVE_TRADING_ENABLE": "1"})
    assert not any(transport.credential_status().values())
    with pytest.raises(Rejected):
        transport.connect()
