import json
import threading
from urllib.error import HTTPError
from urllib.request import urlopen

import pytest

from arbitrage_live_v2.diagnostics import report
from arbitrage_live_v2.engine import Engine
from arbitrage_live_v2.live_control import snapshot
from arbitrage_live_v2.server import make_server
from conftest import NOW, activate, drain


def test_important_event_filter_precedes_limit_and_can_page_old_records(env):
    original_count = env.store.db.execute("SELECT COUNT(*) FROM events").fetchone()[0]
    with env.store.transaction():
        env.store.event("LIVE_PAUSED", reason="historical reason")
        stop = env.store.events(1)[0]
        for i in range(600):
            env.store.event("WALLET_RECONCILED", balance=str(i))
        env.store.event("LIVE_ENABLED")
    assert all(e["type"] == "WALLET_RECONCILED" for e in env.store.events(20)[1:])
    first = env.store.events(1, important=True)
    second = env.store.events(1, important=True, before_seq=first[0]["seq"])
    assert second[0] == stop
    assert env.store.db.execute("SELECT COUNT(*) FROM events").fetchone()[0] == original_count + 602
    env.store.verify_events()


def test_pause_persists_actual_transition_and_routine_events_cannot_hide_it(env):
    activate(env, live=True)
    env.engine.pause()
    with env.store.transaction():
        for _ in range(600):
            env.store.event("WALLET_RECONCILED", secret="SYNTHETIC_SECRET")
    result = snapshot(env.store, False)
    assert result["current"]["code"] == "user_pause"
    assert result["lastStop"]["evidence"] == "recorded_transition"
    assert result["lastStop"]["atUs"] == NOW
    env.engine.pause("进程退出，新增交易停止；重启需重新授权")
    assert snapshot(env.store, False)["lastStop"] == result["lastStop"]


def test_legacy_reanchor_evidence_is_read_without_rewriting_history(env):
    with env.store.transaction():
        env.store.event("LIVE_ENABLED")
        env.store.event("APPLICATION_CLOCK_ANCHORED", returnedToObserve=True,
                        reason="SYNTHETIC_SECRET", generation=2)
    before = env.store.events()
    view = snapshot(env.store, False)
    assert view["current"]["code"] == "clock_reanchored"
    assert view["current"]["evidence"] == "legacy_event"
    assert "SYNTHETIC_SECRET" not in json.dumps(view)
    assert env.store.events() == before


def test_first_anchor_and_legacy_missing_evidence_are_not_invented(env):
    with env.store.transaction():
        env.store.event("LIVE_ENABLED")
        env.store.event("APPLICATION_CLOCK_ANCHORED", returnedToObserve=False)
    view = snapshot(env.store, False)
    assert view["current"]["code"] == "unknown"
    assert view["lastStop"] is None


def test_report_contains_stop_code_but_never_raw_errors_or_identity(env, monkeypatch):
    with env.store.transaction():
        env.store.event("LIVE_STOPPED", code="unknown_order", reason="SYNTHETIC_SECRET", remoteId="PRIVATE_ORDER")
    monkeypatch.setattr(env.store, "read", lambda: pytest.fail("financial state read"))
    monkeypatch.setattr(env.transport, "wallet", lambda: pytest.fail("account request"))
    value = report(env.engine)
    assert value["liveControl"]["current"]["code"] == "unknown_order"
    raw = json.dumps(value)
    assert "SYNTHETIC_SECRET" not in raw and "PRIVATE_ORDER" not in raw


def test_real_engine_mock_timeout_records_stop_and_preserves_level(env):
    key = activate(env, live=True)
    before = env.store.read()["instances"][key]["account"]
    env.transport.fail_submit = True
    env.engine.tick()
    drain(env.engine)
    assert not env.engine.live_enabled
    view = env.engine.state()["liveControl"]
    assert view["current"]["code"] == "unknown_order"
    after = env.store.read()["instances"][key]["account"]
    for field in ("step", "cash", "cyclePnl", "cycleTrades", "cycleInvested"):
        assert after[field] == before[field]


def test_local_prepare_rejection_keeps_existing_live_behavior_and_does_not_invent_stop(env):
    activate(env, live=True)
    env.transport.fail_prepare = True
    env.engine.tick()
    drain(env.engine)
    assert env.engine.live_enabled
    assert snapshot(env.store, True)["lastStop"] is None
    assert env.transport.posts == 0
    assert {o["status"] for o in env.store.read()["orders"].values()} == {"REJECTED"}


def test_actual_clock_generation_change_records_stop_without_sending(env):
    activate(env, live=True)
    for book in env.feed.value["books"].values():
        book["asks"] = []
    env.feed.value["feed"]["timeSync"].update(generation=1)
    env.engine.tick()
    assert env.engine.live_enabled
    env.feed.value["feed"]["timeSync"]["generation"] = 2
    env.engine.tick(now=NOW + 1_000_000)
    assert not env.engine.live_enabled
    assert snapshot(env.store, False)["current"]["code"] == "clock_reanchored"
    assert env.transport.posts == 0


def test_restart_keeps_historical_stop_and_reports_default_observe(env):
    activate(env, live=True)
    env.engine.pause()
    previous = snapshot(env.store, False)["lastStop"]
    env.engine.close()
    env.engine = Engine(env.store, env.core, env.feed, transport=env.transport,
                        allow_live=True, clock=lambda: NOW + 1_000_000)
    view = snapshot(env.store, env.engine.live_enabled)
    assert view["current"]["code"] == "process_started"
    assert view["lastStop"] == previous


def test_important_http_query_pages_before_routine_noise_and_rejects_bad_cursor(env):
    server = make_server(env.engine, port=0)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    with env.store.transaction():
        env.store.event("LIVE_PAUSED", reason="fixture")
        for _ in range(125):
            env.store.event("WALLET_RECONCILED")
    base = f"http://127.0.0.1:{server.server_port}"
    try:
        with urlopen(base + "/api/events?view=important&limit=1", timeout=3) as response:
            first = json.load(response)
        assert first[0]["type"] == "LIVE_PAUSED"
        with urlopen(base + f"/api/events?view=important&limit=1&beforeSeq={first[0]['seq']}", timeout=3) as response:
            assert json.load(response)[0]["type"] == "PROCESS_STARTED"
        with pytest.raises(HTTPError) as error:
            urlopen(base + "/api/events?beforeSeq=-1", timeout=3)
        assert error.value.code == 400
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=3)


def test_entry_http_query_uses_category_before_paging_and_preserves_after_seq(env):
    with env.store.transaction():
        env.store.event('ORDER_ACK', status='REJECTED', reason='synthetic minimum')
        old = env.store.events(1)[0]
        for _ in range(125):
            env.store.event('WALLET_RECONCILED')
            env.store.event('DATA_GAP')
        env.store.event('ENTRY_CHECK', code='probe')
    server = make_server(env.engine, port=0)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    base = f'http://127.0.0.1:{server.server_port}'
    try:
        with urlopen(base + '/api/events?view=entry&limit=1', timeout=3) as response:
            first = json.load(response)[0]
        assert first['type'] == 'ENTRY_CHECK'
        with urlopen(base + f'/api/events?view=entry&limit=1&beforeSeq={first["seq"]}', timeout=3) as response:
            assert json.load(response) == [old]
        with urlopen(base + f'/api/events?afterSeq={old["seq"]}&limit=1', timeout=3) as response:
            assert json.load(response)['items'][0]['type'] == 'WALLET_RECONCILED'
        with pytest.raises(HTTPError) as error:
            urlopen(base + '/api/events?view=invalid', timeout=3)
        assert error.value.code == 400
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=3)
