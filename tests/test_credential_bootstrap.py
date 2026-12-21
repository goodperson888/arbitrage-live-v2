"""Synthetic keys and intercepted HTTP only. No account is ever contacted."""

import json
import threading
from urllib.error import HTTPError
from urllib.request import ProxyHandler, Request, build_opener

import httpx
import pytest
from eth_account import Account
from eth_account.messages import encode_typed_data

from arbitrage_live_v2.credential_bootstrap import bootstrap, BootstrapError, CONFIRMATION
from arbitrage_live_v2.common import canonical, Rejected
from arbitrage_live_v2.transport import VenueTransport
from arbitrage_live_v2.server import make_server
from conftest import NOW, drain

PRIVATE = "0x" + "1" * 64  # Published synthetic fixture; never a funded account.
WALLET = Account.from_key(PRIVATE).address
CREDS = dict(apiKey="synthetic-test-api", secret="c3ludGhldGlj", passphrase="synthetic-test-phrase")
VALUES = dict(PRIVATE_KEY=PRIVATE, WALLET=WALLET)
REQUEST = dict(VALUES, mode="create_or_recover", confirmation=CONFIRMATION)


@pytest.fixture
def http_mock(monkeypatch):
    original = httpx.Client
    requests, options = [], []

    def install(handler):
        def fake(**kwargs):
            options.append(kwargs.copy())
            def receive(request):
                requests.append(request)
                return handler(request)
            # A MockTransport prevents socket/proxy access, including DNS.
            kwargs.pop("proxy", None)
            return original(**kwargs, transport=httpx.MockTransport(receive))
        monkeypatch.setattr(httpx, "Client", fake)
        return requests, options
    return install


@pytest.mark.parametrize("mode,first,expected", [
    ("recover", 200, [("GET", "/auth/derive-api-key")]),
    ("create_or_recover", 200, [("POST", "/auth/api-key")]),
    ("create_or_recover", 400, [("POST", "/auth/api-key"), ("GET", "/auth/derive-api-key")]),
])
def test_official_signatures_endpoints_proxy_and_no_secret_outbound(http_mock, mode, first, expected):
    calls = []
    def handler(req):
        calls.append(req)
        return httpx.Response(first if len(calls) == 1 else 200,
                              json=CREDS if len(calls) > 1 or first == 200 else {"error": "exists"})
    seen, options = http_mock(handler)
    result = bootstrap(VALUES, mode=mode, proxy="http://127.0.0.1:17897", clock=lambda: NOW)
    assert result == dict(VALUES, API_KEY=CREDS["apiKey"], API_SECRET=CREDS["secret"],
                          API_PASSPHRASE=CREDS["passphrase"])
    assert [(r.method, r.url.path) for r in seen] == expected
    assert options[0]["proxy"] == "http://127.0.0.1:17897"
    assert options[0]["trust_env"] is False and options[0]["follow_redirects"] is False
    from polymarket._internal.l1_auth import build_api_key_auth_typed_data
    for r in seen:
        assert r.url.host == "clob.polymarket.com" and r.url.scheme == "https"
        assert r.headers["POLY_TIMESTAMP"] == str(NOW // 1_000_000)
        assert r.headers["POLY_NONCE"] == "0" and r.content == b""
        typed = build_api_key_auth_typed_data(address=WALLET, chain_id=137, timestamp=NOW//1_000_000)
        recovered = Account.recover_message(encode_typed_data(full_message=typed),
                                             signature=r.headers["POLY_SIGNATURE"])
        assert recovered == WALLET
        assert PRIVATE not in str(r.headers) and CREDS["secret"] not in str(r.headers)


@pytest.mark.parametrize("status", [301, 401, 403, 429, 500])
def test_error_status_never_retries_or_reveals_remote_payload(http_mock, status):
    seen, _ = http_mock(lambda _: httpx.Response(status, json=dict(error=PRIVATE, **CREDS)))
    with pytest.raises(BootstrapError) as error:
        bootstrap(VALUES, mode="create_or_recover", proxy=None, clock=lambda: NOW)
    assert len(seen) == 1 and str(status) in str(error.value)
    assert not any(v in str(error.value) for v in (PRIVATE, *CREDS.values()))


def test_create_timeout_never_retries_and_advises_recover_only(http_mock):
    def handler(request):
        raise httpx.ReadTimeout(PRIVATE + CREDS["secret"], request=request)
    seen, _ = http_mock(handler)
    with pytest.raises(BootstrapError, match="仅恢复已有API") as error:
        bootstrap(VALUES, mode="create_or_recover", proxy=None, clock=lambda: NOW)
    assert len(seen) == 1 and PRIVATE not in str(error.value)


@pytest.mark.parametrize("name", ["proxy", "safe", "uups_deposit", "beacon_deposit"])
def test_supported_existing_wallet_types_use_signer_for_l1_auth(http_mock, name):
    from polymarket._internal import wallet
    from polymarket.clients.secure import get_environment_config
    from polymarket.environments import PRODUCTION

    config = get_environment_config(PRODUCTION)
    address = getattr(wallet, f"derive_{name}_wallet_address")(WALLET, config.wallet_derivation)
    seen, _ = http_mock(lambda _: httpx.Response(200, json=CREDS))
    result = bootstrap(dict(VALUES, WALLET=address), mode="recover", proxy=None, clock=lambda: NOW)
    assert result["WALLET"] == address
    assert seen[0].headers["POLY_ADDRESS"] == WALLET  # L1 signer, not funder/proxy.


@pytest.mark.parametrize("payload", [{}, dict(CREDS, secret=""), dict(CREDS, secret="bad\nsecret"), [PRIVATE]])
def test_malformed_credentials_fail_without_values(http_mock, payload):
    http_mock(lambda _: httpx.Response(200, json=payload))
    with pytest.raises(BootstrapError, match="格式异常"):
        bootstrap(VALUES, mode="recover", proxy=None, clock=lambda: NOW)


@pytest.mark.parametrize("values", [dict(VALUES, WALLET="0x"+"2"*40), dict(VALUES, PRIVATE_KEY="0"*64)])
def test_account_mismatch_and_invalid_private_key_are_rejected_before_request(http_mock, values):
    seen, _ = http_mock(lambda _: pytest.fail("No network for invalid identity"))
    with pytest.raises(BootstrapError):
        bootstrap(values, mode="recover", proxy=None, clock=lambda: NOW)
    assert seen == []


def install_transport(env):
    env.engine.transport = VenueTransport(environ={}, clock=lambda: NOW)
    return env.engine.transport


def test_success_changes_memory_only_and_requires_separate_balance_check(env, http_mock):
    transport = install_transport(env)
    http_mock(lambda _: httpx.Response(200, json=CREDS))
    assert env.engine.account_setup.start(REQUEST) == dict(queued=True, taskId=1)
    drain(env.engine)
    public = env.engine.state()
    assert public["accountSetup"]["status"] == "succeeded"
    assert public["accountSetup"]["taskId"] == 1
    assert all(public["credentialStatus"].values())
    assert not transport.connected and not public["liveEnabled"]
    assert public["wallet"]["atUs"] == 0 and public["wallet"]["balance"] is None
    assert public["orders"] == [] and public["positions"] == []
    visible = canonical(dict(state=public, events=env.store.events()))
    # Windows exclusively locks writer.lock; inspect every actual ledger/WAL file.
    disk = b"".join(p.read_bytes() for p in env.store.directory.iterdir()
                    if p.is_file() and p.name != "writer.lock")
    for value in (PRIVATE, WALLET, *CREDS.values()):
        assert value.encode() not in visible and value.encode() not in disk
    assert not any(VenueTransport(environ={}).credential_status().values())


def test_busy_and_failed_bootstrap_preserve_old_credentials_and_hide_provider_errors(env, monkeypatch):
    transport = install_transport(env)
    env.engine.configure_credentials(dict(VALUES, API_KEY="old-key", API_SECRET="old-secret", API_PASSPHRASE="old-pass"))
    before = transport.environ.copy()
    entered, release = threading.Event(), threading.Event()
    def fail(*args, **kwargs):
        entered.set()
        assert release.wait(3)
        raise Rejected(PRIVATE + CREDS["secret"])
    monkeypatch.setattr(transport, "bootstrap_credentials", fail)
    env.engine.account_setup.start(REQUEST)
    try:
        assert entered.wait(2)
        assert env.engine.state()["accountSetup"]["status"] == "running"
        for action in (lambda: env.engine.configure_credentials(dict(clear=True)),
                       lambda: env.engine.account_setup.start(REQUEST),
                       lambda: env.engine.enqueue("wallet"),
                       lambda: env.engine.enable("开启真实交易")):
            with pytest.raises(Rejected):
                action()
    finally:
        release.set()
        drain(env.engine)
    assert transport.environ == before
    public = canonical(dict(state=env.engine.state(), events=env.store.events()))
    assert PRIVATE.encode() not in public and CREDS["secret"].encode() not in public
    assert env.engine.account_setup.snapshot()["status"] == "failed"


@pytest.mark.parametrize("problem", ["clock", "generation", "unknown"])
def test_result_is_discarded_if_clock_or_account_changes_during_request(env, http_mock, problem):
    transport = install_transport(env)
    def handler(_):
        if problem == "clock":
            env.feed.value["feed"]["timeSync"]["status"] = "expired"
        elif problem == "generation":
            env.feed.value["feed"]["timeSync"]["generation"] = 1
        else:
            with env.store.transaction() as s:
                s["orders"]["old"] = dict(id="old", status="UNKNOWN", reserve="1")
        return httpx.Response(200, json=CREDS)
    http_mock(handler)
    env.engine.account_setup.start(REQUEST)
    drain(env.engine)
    assert env.engine.account_setup.snapshot()["status"] == "failed"
    assert not any(transport.credential_status().values())


@pytest.mark.parametrize("problem", ["confirmation", "extra", "clock", "live", "unknown", "positions", "external"])
def test_preflight_guards_before_any_request(env, http_mock, problem):
    install_transport(env)
    seen, _ = http_mock(lambda _: pytest.fail("Preflight must not connect"))
    data = REQUEST.copy()
    if problem == "confirmation":
        data.pop("confirmation")
    elif problem == "extra":
        data["API_SECRET"] = "must-not-be-accepted"
    elif problem == "clock":
        env.feed.value["feed"]["timeSync"]["atUs"] = NOW - 46_000_000
    elif problem == "live":
        env.engine.live_enabled = True
    else:
        with env.store.transaction() as s:
            if problem == "unknown":
                s["orders"]["old"] = dict(id="old", status="UNKNOWN", reserve="1")
            elif problem == "external":
                s["wallet"]["externalOrders"] = [dict(remoteId="synthetic-external")]
            else:
                s["positions"]["old"] = dict(id="old", status="OPEN", cost="1")
    with pytest.raises(Rejected):
        env.engine.account_setup.start(data)
    assert seen == []


def test_http_bootstrap_csrf_and_no_sensitive_response(env, http_mock):
    install_transport(env)
    http_mock(lambda _: httpx.Response(200, json=CREDS))
    server = make_server(env.engine, port=0)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    opener, base = build_opener(ProxyHandler({})), f"http://127.0.0.1:{server.server_port}"
    try:
        with opener.open(base+"/api/state", timeout=3) as r:
            csrf = json.load(r)["csrf"]
        def post(token=None, origin=None):
            headers = {"Content-Type": "application/json"}
            if token:
                headers["X-CSRF-Token"] = token
            if origin:
                headers["Origin"] = origin
            return opener.open(Request(base+"/api/credentials/bootstrap", data=canonical(REQUEST), headers=headers), timeout=3)
        with pytest.raises(HTTPError):
            post()
        with pytest.raises(HTTPError):
            post(csrf, "https://attacker.invalid")
        with post(csrf) as r:
            assert json.load(r) == dict(ok=True, result=dict(queued=True, taskId=1))
        drain(env.engine)
        for path in ("/api/state", "/api/events"):
            with opener.open(base+path, timeout=3) as r:
                visible = r.read()
            assert all(v.encode() not in visible for v in (PRIVATE, WALLET, *CREDS.values()))
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=3)
