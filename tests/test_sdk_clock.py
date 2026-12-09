from dataclasses import asdict, replace

import httpx
import pytest

from arbitrage_live_v2.sdk_clock import install
from conftest import NOW


@pytest.fixture
def sdk_client(monkeypatch):
    from polymarket import ApiKeyCreds, SecureClient

    monkeypatch.setattr(httpx.Client,"request",lambda *a,**k: pytest.fail("No network allowed in clock adapter test"))
    client = SecureClient._create(private_key="0x"+"1"*64,wallet="0x"+"2"*40,
        credentials=ApiKeyCreds(apiKey="synthetic",secret="c3ludGhldGlj",passphrase="synthetic"),
        validate_credentials=False)
    yield client
    client.close()


def test_official_sdk_l2_header_uses_calibrated_timestamp_and_same_hmac(sdk_client):
    from polymarket.clients import secure as sdk

    install(sdk_client,lambda: NOW)
    resolver = sdk_client._ctx.secure_clob._header_resolver
    headers = resolver("POST","/order",'{"synthetic":true}')
    assert headers["POLY_TIMESTAMP"] == str(NOW//1_000_000)
    assert headers["POLY_SIGNATURE"] == sdk.build_hmac_signature(secret="c3ludGhldGlj",
        timestamp=NOW//1_000_000,method="POST",path="/order",body='{"synthetic":true}')
    assert set(headers) == {"POLY_ADDRESS","POLY_API_KEY","POLY_PASSPHRASE","POLY_TIMESTAMP","POLY_SIGNATURE"}


def test_order_signature_covers_corrected_timestamp_and_preserves_every_other_field(sdk_client,monkeypatch):
    from eth_account import Account
    from eth_account.messages import encode_typed_data
    from polymarket.clients import secure as sdk
    from polymarket._internal.actions.orders.types import OrderDraft

    ctx = sdk_client._ctx
    draft = OrderDraft(chain_id=137,exchange_address="0x"+"3"*40,expiration=0,
        funder_address=ctx.wallet,offered_amount=1_910_000,order_type="FAK",side="BUY",
        signer=ctx.signer.address,requested_amount=3_820_000,asset_id="10001")
    original = sdk.create_unsigned_order(draft,wallet=ctx.wallet,wallet_type=ctx.wallet_type)
    monkeypatch.setattr(sdk,"create_unsigned_order",lambda *a,**k: original)
    baseline = sdk_client._sign_order(draft,post_only=False)
    install(sdk_client,lambda: NOW)
    signed = sdk_client._sign_order(draft,post_only=False)
    assert signed.timestamp == NOW//1000
    for key,value in asdict(baseline).items():
        if key not in {"timestamp","signature"}:
            assert getattr(signed,key) == value
    unsigned = replace(original,timestamp=NOW//1000)
    typed = sdk.build_order_typed_data(unsigned)
    raw_message = ctx.signer.sign_typed_data(full_message=typed)
    recovered = Account.recover_message(encode_typed_data(full_message=typed),signature=raw_message.signature)
    assert recovered == ctx.signer.address
    raw_hex = raw_message.signature.hex()
    signature = sdk.HexString(raw_hex if raw_hex.startswith("0x") else "0x"+raw_hex)
    expected = sdk.wrap_deposit_wallet_signature(signer=ctx.signer.address,signer_type=ctx.signer_type,
        signature=sdk.build_order_signature(unsigned,signature))
    assert signed.signature == expected
    assert sdk.create_unsigned_order(draft,wallet=ctx.wallet,wallet_type=ctx.wallet_type).timestamp == original.timestamp
