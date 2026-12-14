"""Synthetic keys, temporary ledgers and intercepted transports only."""

from copy import deepcopy
from decimal import Decimal as D
import json
import socket
from types import SimpleNamespace

from eth_account import Account
import httpx
import pytest

from arbitrage_live_v2 import recovery
from arbitrage_live_v2.common import Rejected
from arbitrage_live_v2.credential_bootstrap import CONFIRMATION
from arbitrage_live_v2.engine import Engine
from arbitrage_live_v2.transport import VenueTransport
from conftest import NOW, activate, drain

PRIVATE = "0x" + "1" * 64  # Published synthetic fixture; never a funded account.
WALLET = Account.from_key(PRIVATE).address
CREDS = dict(PRIVATE_KEY=PRIVATE, WALLET=WALLET, API_KEY="mock-api",
             API_SECRET="mock-secret", API_PASSPHRASE="mock-passphrase")
MESSAGE = recovery.PREFIX + "invalid amount for a marketable BUY order ($0.96), min size: 1"


@pytest.fixture(autouse=True)
def forbid_sockets(monkeypatch):
    def forbidden(*args, **kwargs):
        pytest.fail("Account recovery tests must never contact any account or network")
    monkeypatch.setattr(socket.socket, "connect", forbidden)
    monkeypatch.setattr(socket.socket, "connect_ex", forbidden)
    monkeypatch.setattr(socket, "getaddrinfo", forbidden)


def pending(env):
    instance = activate(env, sizing="martin11")
    env.engine.configure(dict(baseAmount="1"))
    env.engine.sync_wallet()
    env.engine.enable("开启真实交易")
    env.transport.fail_submit = True
    env.engine.tick()
    drain(env.engine)
    with env.store.transaction() as s:
        order = next(iter(s["orders"].values()))
        order["reason"] = MESSAGE
        order["prepared"] = dict(maker=WALLET, signer=WALLET, makerAmount="960000",
                                 takerAmount="1920000", orderType="FOK")
        order.pop("accountIdentity", None)
        key = order["id"]
    before = deepcopy(env.store.read()["instances"][instance]["account"])
    transport = VenueTransport(environ={}, clock=lambda: NOW)
    env.engine.transport = transport
    return key, instance, before, transport


def money_unchanged(env, key, instance, before, frozen=True):
    state = env.store.read()
    account = state["instances"][instance]["account"]
    assert {k: v for k, v in account.items() if k != "pending"} == {k: v for k, v in before.items() if k != "pending"}
    assert state["pnl"] == "0" and not state["fills"] and not state["positions"] and not state["cycles"]
    assert not env.engine.live_enabled and env.transport.posts == 1
    assert D(state["orders"][key]["reserve"]) == int(frozen)
    assert bool(account["pending"]) == frozen


def test_same_account_can_be_restored_with_unknown_without_unlocking_it(env):
    key, instance, before, transport = pending(env)
    assert all(env.engine.configure_credentials(CREDS).values())
    assert not transport.connected and env.store.read()["wallet"]["atUs"] == 0
    money_unchanged(env, key, instance, before)
    public = json.dumps(dict(state=env.engine.state(), events=env.store.events()))
    for secret in (PRIVATE, CREDS["API_SECRET"], CREDS["API_KEY"], CREDS["API_PASSPHRASE"]):
        assert secret not in public
    assert "CREDENTIALS_RESTORED" in {e["type"] for e in env.store.events()}


@pytest.mark.parametrize("changes", [{"PRIVATE_KEY": "0x" + "3" * 64}, {"WALLET": "0x" + "4" * 40}])
def test_another_signer_or_trading_wallet_cannot_replace_the_original(env, changes):
    key, instance, before, transport = pending(env)
    with pytest.raises(Rejected, match="只能恢复原签名"):
        env.engine.configure_credentials(dict(CREDS, **changes))
    assert not any(transport.credential_status().values())
    money_unchanged(env, key, instance, before)


def test_restart_allows_original_credentials_and_retains_all_money(env):
    key, instance, before, _ = pending(env)
    env.engine.configure_credentials(CREDS)
    env.engine.close()
    env.engine = Engine(env.store, env.core, env.feed, transport=VenueTransport(environ={}),
                        allow_live=True, clock=lambda: NOW)
    assert env.engine.state()["accountRecovery"]["needsCredentials"]
    env.engine.configure_credentials(CREDS)
    money_unchanged(env, key, instance, before)


def test_same_account_restoration_works_for_confirmed_open_position(env):
    key, _, _, _ = pending(env)
    with env.store.transaction() as s:
        s["orders"][key]["status"] = "FILLED"
        s["positions"][key] = dict(id=key, orderId=key, status="OPEN", cost="1")
    env.engine.configure_credentials(CREDS)
    assert env.store.read()["positions"][key]["status"] == "OPEN"
    with pytest.raises(Rejected, match="未结算"):
        env.engine.configure_credentials(dict(clear=True))


@pytest.mark.parametrize("kind", ["eoa", "uups_deposit", "beacon_deposit"])
def test_pending_bootstrap_uses_recover_only_and_never_creates_api(env, monkeypatch, kind):
    if kind == "eoa":
        key, instance, before, transport = pending(env)
        creds = CREDS
    else:
        key, instance, before, transport, creds = sdk_pending(env, kind, saved=True)
    request = dict(PRIVATE_KEY=PRIVATE, WALLET=creds["WALLET"], confirmation=CONFIRMATION)
    with pytest.raises(Rejected, match="仅恢复已有API"):
        env.engine.account_setup.start(dict(request, mode="create_or_recover"))
    calls = []
    original = httpx.Client
    def client(**kwargs):
        def receive(req):
            calls.append((req.method, req.url.path))
            return httpx.Response(200, json=dict(apiKey=CREDS["API_KEY"], secret=CREDS["API_SECRET"],
                                                passphrase=CREDS["API_PASSPHRASE"]))
        kwargs.pop("proxy", None)
        return original(**kwargs, transport=httpx.MockTransport(receive))
    monkeypatch.setattr(httpx, "Client", client)
    env.engine.account_setup.start(dict(request, mode="recover"))
    drain(env.engine)
    assert calls == [("GET", "/auth/derive-api-key")]
    assert env.engine.account_setup.snapshot()["status"] == "succeeded"
    assert all(transport.credential_status().values())
    money_unchanged(env, key, instance, before)


def test_no_credentials_produces_actionable_order_status_instead_of_false_success(env):
    key, instance, before, _ = pending(env)
    with pytest.raises(Rejected, match="尚未恢复原账户"):
        env.engine.reconcile(key)
    status = env.store.read()["orders"][key]["reconciliation"]
    assert status["code"] == "credentials_missing" and status["status"] == "waiting"
    env.engine.configure_credentials(CREDS)
    env.engine.reconcile(key)
    drain(env.engine)
    assert env.store.read()["orders"][key]["reconciliation"]["code"] == "legacy_review_required"
    money_unchanged(env, key, instance, before)


class Rows:
    def __init__(self, rows):
        self.rows = rows

    def iter_items(self):
        return iter(self.rows)


class Reader:
    def __init__(self):
        self.opens, self.trades, self.calls = [], [], []

    def list_open_orders(self):
        self.calls.append("orders")
        return Rows(self.opens)

    def list_account_trades(self, **filters):
        self.calls.append(("trades", filters))
        return Rows(self.trades)


def install_reader(env, monkeypatch):
    key, instance, before, transport = pending(env)
    env.engine.configure_credentials(CREDS)
    reader = Reader()
    monkeypatch.setattr(transport, "_reader", lambda: reader)
    return key, instance, before, reader


def test_legacy_rejection_requires_confirmation_then_only_releases_its_own_reserve(env, monkeypatch):
    key, instance, before, reader = install_reader(env, monkeypatch)
    with pytest.raises(Rejected, match="明确确认"):
        env.engine.review_legacy_rejection(key, "")
    assert reader.calls == []
    env.engine.review_legacy_rejection(key, recovery.CONFIRMATION)
    drain(env.engine)
    order = env.store.read()["orders"][key]
    assert order["status"] == "REJECTED" and order["rejectionCode"] == "legacy_market_buy_minimum_reviewed"
    assert order["legacyRejectionReview"]["operatorConfirmed"] is True
    assert order["legacyRejectionReview"]["originalReason"] == MESSAGE
    assert order["reconciliation"]["code"] == "legacy_review_complete"
    assert len(reader.calls) == 2
    money_unchanged(env, key, instance, before, frozen=False)
    with pytest.raises(Rejected):
        env.engine.review_legacy_rejection(key, recovery.CONFIRMATION)
    assert len(reader.calls) == 2
    env.store.verify_events()


@pytest.mark.parametrize("kind", ["opens", "trades", "timeout", "scan_limit"])
def test_conflicting_activity_failed_or_incomplete_scans_never_unlock(env, monkeypatch, kind):
    key, instance, before, reader = install_reader(env, monkeypatch)
    order = env.store.read()["orders"][key]
    row = SimpleNamespace(market=order["market"]["conditionId"], asset_id=order["tokenId"])
    if kind in {"opens", "trades"}:
        getattr(reader, kind).append(row)
    elif kind == "scan_limit":
        reader.trades = [SimpleNamespace(market="other", asset_id="other")] * 5001
    else:
        def timeout():
            raise TimeoutError("mock timeout")
        reader.list_open_orders = timeout
    env.engine.review_legacy_rejection(key, recovery.CONFIRMATION)
    drain(env.engine)
    assert env.store.read()["orders"][key]["status"] == "UNKNOWN"
    assert env.store.read()["orders"][key]["reconciliation"]["status"] == "failed"
    money_unchanged(env, key, instance, before)


@pytest.mark.parametrize("change", ["timeout", "maker", "remote", "trade", "cost", "position", "missing_signer"])
def test_legacy_review_never_accepts_ambiguous_or_contradictory_evidence(env, change):
    key, _, _, _ = pending(env)
    with env.store.transaction() as s:
        o = s["orders"][key]
        if change == "timeout":
            o["reason"] = "request timeout"
        elif change == "maker":
            o["prepared"]["makerAmount"] = "1920000"
        elif change == "missing_signer":
            o["prepared"].pop("signer")
        elif change == "remote":
            o["remoteId"] = "0x" + "a" * 64
        elif change == "trade":
            o["tradeIds"] = ["mock-trade"]
        elif change == "cost":
            o["confirmedCost"] = "0.01"
        else:
            s["positions"][key] = dict(orderId=key, status="OPEN")
    assert recovery.legacy_candidate(env.store.read(), env.store.read()["orders"][key]) is None
    with pytest.raises(Rejected, match="不符合"):
        env.engine.review_legacy_rejection(key, recovery.CONFIRMATION)


def test_sdk_style_reconcile_failure_is_visible_and_background_waits_are_bounded(env, monkeypatch):
    key, _, _, transport = pending(env)
    env.engine.configure_credentials(CREDS)
    with env.store.transaction() as s:
        s["orders"][key]["reason"] = "request timeout"
        s["orders"][key]["remoteId"] = "0x" + "a" * 64
    calls = []
    def fail(_):
        calls.append(True)
        raise Rejected("mock query failed")
    monkeypatch.setattr(transport, "reconcile", fail)
    env.engine.reconcile(key)
    drain(env.engine)
    for _ in range(5):
        env.engine._reconcile(key)
    assert len(calls) == 1
    assert env.store.read()["orders"][key]["reconciliation"]["message"] == "mock query failed"
    env.engine.reconcile(key)  # Manual request bypasses background cooldown.
    drain(env.engine)
    assert len(calls) == 2


def test_original_account_external_orders_are_retained_during_credential_restore(env):
    pending(env)
    env.engine.configure_credentials(CREDS)
    external = [dict(remoteId="mock-external", tokenId="other", marketId="other")]
    with env.store.transaction() as s:
        s["wallet"]["externalOrders"] = external
    env.engine.configure_credentials(CREDS)
    assert env.store.read()["wallet"]["externalOrders"] == external
    with pytest.raises(Rejected, match="只能恢复原签名"):
        env.engine.configure_credentials(dict(CREDS, WALLET="0x" + "4" * 40))


def test_review_does_not_release_other_orders_or_permit_credential_changes_inflight(env, monkeypatch):
    key, instance, before, _ = install_reader(env, monkeypatch)
    original = deepcopy(env.store.read()["orders"][key])
    with env.store.transaction() as s:
        other = dict(original, id="other", reason="request timeout")
        s["orders"]["other"] = other
    def checked(order):
        with pytest.raises(Rejected, match="任务正在进行"):
            env.engine.configure_credentials(CREDS)
        return dict(scanComplete=True, matchingOpenOrders=0, matchingTrades=0)
    monkeypatch.setattr(env.engine.transport, "review_legacy_rejection", checked)
    env.engine.review_legacy_rejection(key, recovery.CONFIRMATION)
    drain(env.engine)
    state = env.store.read()
    assert state["orders"]["other"] == other
    money_unchanged(env, key, instance, before, frozen=False)


def test_review_conflict_appearing_during_query_keeps_order_frozen(env, monkeypatch):
    key, _, _, _ = install_reader(env, monkeypatch)
    def changed(order):
        with env.store.transaction() as s:
            s["orders"][key]["tradeIds"] = ["new-conflicting-trade"]
        return dict(scanComplete=True, matchingOpenOrders=0, matchingTrades=0)
    monkeypatch.setattr(env.engine.transport, "review_legacy_rejection", changed)
    env.engine.review_legacy_rejection(key, recovery.CONFIRMATION)
    drain(env.engine)
    assert env.store.read()["orders"][key]["status"] == "UNKNOWN"
    assert D(env.store.read()["orders"][key]["reserve"]) == 1


def test_manual_restore_never_writes_private_or_api_credentials_to_disk(env):
    pending(env)
    env.engine.configure_credentials(CREDS)
    body = b"".join(p.read_bytes() for p in env.store.directory.iterdir() if p.is_file() and p.name != "writer.lock")
    for secret in (PRIVATE, CREDS["API_SECRET"], CREDS["API_KEY"], CREDS["API_PASSPHRASE"]):
        assert secret.encode() not in body


def sdk_pending(env, kind, *, saved=False):
    """Use the pinned SDK's real order encoding with no IO or submission."""
    from polymarket._internal import wallet
    from polymarket._internal.actions.orders.types import OrderDraft
    from polymarket.clients.secure import get_environment_config, create_unsigned_order
    from polymarket.environments import PRODUCTION

    key, instance, before, transport = pending(env)
    config = get_environment_config(PRODUCTION).wallet_derivation
    maker = getattr(wallet, f"derive_{kind}_wallet_address")(WALLET, config)
    typ = wallet.try_classify_wallet_type(signer=WALLET, wallet=maker, config=config)
    draft = OrderDraft(chain_id=137, exchange_address="0x" + "3" * 40, expiration=0,
                       funder_address=maker, offered_amount=960000, order_type="FOK", side="BUY",
                       signer=WALLET, requested_amount=1920000, asset_id="10001")
    wire = create_unsigned_order(draft, wallet=maker, wallet_type=typ)
    with env.store.transaction() as s:
        o = s["orders"][key]
        o["prepared"].update(maker=wire.maker, signer=wire.signer)
        if saved:
            o["accountIdentity"] = recovery.identity(wire.maker, wire.signer)
    return key, instance, before, transport, dict(CREDS, WALLET=maker.lower())


@pytest.mark.parametrize("kind", ["proxy", "safe", "beacon_deposit", "uups_deposit"])
@pytest.mark.parametrize("saved", [False, True])
def test_original_sdk_order_recovers_then_reviews_without_rewriting_history(env, monkeypatch, kind, saved):
    key, instance, before, transport, creds = sdk_pending(env, kind, saved=saved)
    original = env.store.read()["orders"][key]
    reader = Reader()
    monkeypatch.setattr(transport, "_reader", lambda: reader)
    env.engine.configure_credentials(creds)
    assert env.store.read()["accountIdentity"] == recovery.identity(creds["WALLET"], WALLET)
    money_unchanged(env, key, instance, before)
    env.engine.review_legacy_rejection(key, recovery.CONFIRMATION)
    drain(env.engine)
    order = env.store.read()["orders"][key]
    assert order["prepared"] == original["prepared"]
    assert order["status"] == "REJECTED" and len(reader.calls) == 2
    money_unchanged(env, key, instance, before, frozen=False)


@pytest.mark.parametrize("change,code", [("owner", "signer_mismatch"), ("wallet", "wallet_mismatch"),
                                         ("type", "signer_type_conflict"), ("external", "external_account_mismatch")])
def test_deposit_wrong_account_or_conflict_never_unlocks(env, change, code):
    key, instance, before, transport, creds = sdk_pending(env, "beacon_deposit", saved=True)
    if change == "owner":
        creds["PRIVATE_KEY"] = "0x" + "3" * 64
    elif change == "wallet":
        creds["WALLET"] = WALLET
    elif change == "type":
        with env.store.transaction() as s:
            s["orders"][key]["prepared"]["orderSignerType"] = 0
    else:
        with env.store.transaction() as s:
            s["wallet"]["externalOrders"] = [dict(remoteId="other")]
            s["accountIdentity"] = s["orders"][key]["accountIdentity"]
    with pytest.raises(recovery.RecoveryError) as error:
        env.engine.configure_credentials(creds)
    assert error.value.code == code
    assert not any(transport.credential_status().values())
    money_unchanged(env, key, instance, before)


def test_deposit_restart_with_position_and_old_external_owner_hash(env):
    key, _, _, _, creds = sdk_pending(env, "uups_deposit", saved=True)
    with env.store.transaction() as s:
        s["orders"][key]["status"] = "FILLED"
        s["orders"][key]["prepared"]["orderSignerType"] = 3
        s["positions"][key] = dict(id=key, orderId=key, status="OPEN", cost="1")
        s["wallet"]["externalOrders"] = [dict(remoteId="external")]
        s["accountIdentity"] = recovery.identity(creds["WALLET"], WALLET)
    env.engine.close()
    env.engine = Engine(env.store, env.core, env.feed, transport=VenueTransport(environ={}), clock=lambda: NOW)
    env.engine.configure_credentials(creds)
    assert env.store.read()["positions"][key]["status"] == "OPEN"
    assert env.store.read()["wallet"]["externalOrders"] == [dict(remoteId="external")]
