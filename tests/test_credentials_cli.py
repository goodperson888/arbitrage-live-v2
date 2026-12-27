from concurrent.futures import Future
import json

import pytest

from arbitrage_live_v2 import cli
from arbitrage_live_v2.common import Rejected
from arbitrage_live_v2.server import make_server
from arbitrage_live_v2.transport import VenueTransport


def credentials():
    return dict(
        PRIVATE_KEY="0x" + "1" * 64,
        WALLET="0x" + "2" * 40,
        API_KEY="synthetic-key-for-local-test",
        API_SECRET="synthetic-secret-for-local-test",
        API_PASSPHRASE="synthetic-passphrase-for-local-test",
    )


def test_credentials_stay_in_memory_and_never_appear_in_state_events_or_ledger(env):
    source = {}
    transport = VenueTransport(environ=source)
    env.engine.transport = transport
    values = credentials()
    status = env.engine.configure_credentials(values)
    assert all(status.values()) and not transport.connected and source == {}
    env.engine.configure_credentials(dict(API_KEY="replacement-synthetic-key", API_SECRET=""))
    assert transport.environ["ARB_V2_API_SECRET"] == values["API_SECRET"]
    visible = json.dumps(dict(state=env.engine.state(), events=env.store.events()))
    disk = b"".join(
        p.read_bytes() for p in env.store.directory.iterdir() if p.is_file() and p.name != "writer.lock"
    )
    for value in values.values():
        assert value not in visible and value.encode() not in disk
    assert "replacement-synthetic-key" not in visible
    env.engine.configure_credentials(dict(clear=True))
    assert not any(transport.credential_status().values())
    assert env.store.read()["wallet"]["balance"] is None


def test_credential_changes_require_pause_no_open_exposure_and_no_inflight_jobs(env):
    env.engine.transport = VenueTransport(environ={})
    env.engine.live_enabled = True
    with pytest.raises(Rejected, match="暂停"):
        env.engine.configure_credentials(credentials())
    env.engine.live_enabled = False
    with env.store.transaction() as s:
        s["orders"]["old"] = dict(id="old", status="UNKNOWN", reserve="1")
    with pytest.raises(Rejected, match="未决"):
        env.engine.configure_credentials(credentials())
    with env.store.transaction() as s:
        s["orders"]["old"].update(status="CANCELED", reserve="0")
        s["positions"]["open"] = dict(id="open", status="OPEN", cost="1")
    with pytest.raises(Rejected, match="未结算"):
        env.engine.configure_credentials(dict(clear=True))
    with env.store.transaction() as s:
        s["positions"]["open"]["status"] = "RESOLVED"
    job = Future()
    env.engine.jobs["wallet:wallet"] = job
    with pytest.raises(Rejected, match="任务正在进行"):
        env.engine.configure_credentials(credentials())
    job.set_result(None)
    assert all(env.engine.configure_credentials(credentials()).values())


@pytest.mark.parametrize(
    "changes",
    [{"PRIVATE_KEY": "bad-secret"}, {"WALLET": "bad-wallet"}, {"API_KEY": "x\ny"}, {"unexpected": "secret"}],
)
def test_bad_credentials_fail_without_exposing_values(env, changes):
    env.engine.transport = VenueTransport(environ={})
    with pytest.raises(Rejected) as exc:
        env.engine.configure_credentials(changes)
    assert not any(v in str(exc.value) for v in changes.values())
    assert not any(env.engine.transport.credential_status().values())


def test_occupied_local_port_automatically_uses_an_available_port(env):
    first = make_server(env.engine, port=0)
    try:
        second = make_server(env.engine, port=first.server_port)
        try:
            assert second.server_port != first.server_port
            assert second.server_address[0] == "127.0.0.1"
        finally:
            second.server_close()
    finally:
        first.server_close()


@pytest.mark.parametrize("code", [10048, 10013])
def test_windows_address_conflict_automatically_uses_an_available_port(env, monkeypatch, code):
    from arbitrage_live_v2 import server as server_module

    original, ports = server_module.LocalHTTPServer, []

    def create(address, handler):
        ports.append(address[1])
        if address[1]:
            raise OSError(code, "synthetic Windows address conflict")
        return original(address, handler)

    monkeypatch.setattr(server_module, "LocalHTTPServer", create)
    server = make_server(env.engine, port=8782)
    try:
        assert ports == [8782, 0]
        assert server.server_port > 0
    finally:
        server.server_close()


@pytest.mark.parametrize(
    "options,expected",
    [
        ([], "http://127.0.0.1:7890"),
        (["--no-proxy"], None),
        (["--proxy", "http://127.0.0.1:17890"], "http://127.0.0.1:17890"),
    ],
)
def test_cli_proxy_choice_does_not_change_environment_or_contact_network(
    monkeypatch, tmp_path, options, expected
):
    import os

    monkeypatch.setattr('arbitrage_live_v2.system_proxy.system_address', lambda: 'http://127.0.0.1:7890')
    monkeypatch.delenv("ARB_V2_PROXY", raising=False)
    monkeypatch.setenv("HTTPS_PROXY", "http://system-proxy.invalid:1234")
    before, observed = dict(os.environ), []
    monkeypatch.setattr(
        cli.Worker, "start", lambda self: observed.append((self.feed.proxy, self.engine.transport.proxy))
    )
    monkeypatch.setattr(cli.Worker, "close", lambda self: None)
    monkeypatch.setattr(cli.signal, "signal", lambda _, handler: handler())
    cli.main(["--data-dir", str(tmp_path), "--port", "0", *options])
    assert observed == [(expected, expected)]
    assert dict(os.environ) == before
