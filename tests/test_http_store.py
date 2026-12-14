import json
import threading
from urllib.error import HTTPError
from urllib.request import Request, urlopen

import pytest

from arbitrage_live_v2.common import Rejected, canonical
from arbitrage_live_v2.server import make_server
from arbitrage_live_v2.store import Store
from arbitrage_live_v2.transport import VenueTransport
from conftest import bundle


@pytest.mark.parametrize("kind", ["eoa", "uups_deposit", "beacon_deposit"])
def test_http_same_account_restore_and_explicit_legacy_review_preserve_step(env, monkeypatch, kind):
    from urllib.request import build_opener, ProxyHandler
    from test_account_recovery import CREDS, Reader, pending, sdk_pending
    from arbitrage_live_v2.recovery import CONFIRMATION

    if kind == "eoa":
        key, instance, before, transport = pending(env)
        creds = CREDS
    else:
        key, instance, before, transport, creds = sdk_pending(env, kind)
    reader = Reader()
    monkeypatch.setattr(transport, "_reader", lambda: reader)
    server = make_server(env.engine, port=0)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    base = f"http://127.0.0.1:{server.server_port}"
    opener = build_opener(ProxyHandler({}))
    def get():
        with opener.open(base + "/api/state", timeout=3) as response:
            return json.load(response)
    token = get()["csrf"]
    def post(path, value, csrf=True):
        headers = {"Content-Type": "application/json"}
        if csrf:
            headers["X-CSRF-Token"] = token
        with opener.open(Request(base + path, data=canonical(value), headers=headers), timeout=3) as response:
            return json.load(response)
    try:
        assert get()["accountRecovery"]["needsCredentials"]
        with pytest.raises(HTTPError) as error:
            post("/api/orders/reconcile", dict(orderId=key))
        assert error.value.code == 400
        assert "尚未恢复原账户" in json.loads(error.value.read())["error"]
        assert post("/api/credentials", creds)["ok"]
        request = dict(orderId=key, confirmation=CONFIRMATION)
        with pytest.raises(HTTPError) as error:
            post("/api/orders/review-legacy-rejection", request, csrf=False)
        assert error.value.code == 400
        assert "会话已失效" in json.loads(error.value.read())["error"]
        assert post("/api/orders/review-legacy-rejection", request)["result"]["queued"]
        from conftest import drain
        drain(env.engine)
        state = get()
        assert state["orders"][0]["status"] == "REJECTED" and state["reserve"] == "0"
        assert not state["liveEnabled"] and env.transport.posts == 1
        assert state["instances"][0]["account"]["step"] == before["step"]
        assert env.store.read()["instances"][instance]["account"]["pending"] is None
        assert "ORDER_LEGACY_REJECTION_REVIEWED" in {e["type"] for e in env.store.events(view="entry")}
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=3)


def test_same_data_directory_cannot_run_two_writers(env):
    with pytest.raises(Rejected):
        Store(env.store.directory)


def test_audit_chain_detects_corruption(env):
    env.store.verify_events()
    env.store.db.execute("UPDATE events SET body='{}' WHERE seq=1")
    with pytest.raises(Rejected):
        env.store.verify_events()


def test_working_set_is_bounded_but_all_history_and_old_unknown_are_retained(env):
    with env.store.transaction() as s:
        for i in range(205):
            s["orders"][f"history-{i}"] = dict(id=f"history-{i}", status="CANCELED", reserve="0", createdUs=i)
        s["orders"]["old-unknown"] = dict(id="old-unknown", status="UNKNOWN", reserve="2", createdUs=-1)
    # Put the unresolved row first in history so it is outside the most recent 100.
    env.store.db.execute("UPDATE entities SET rowid=-1 WHERE kind='orders' AND id='old-unknown'")
    assert len(env.store.read()["orders"]) == 101
    assert "old-unknown" in env.store.read()["orders"]
    page, seen = env.store.history("orders"), []
    while page["items"]:
        seen.extend(page["items"])
        page = env.store.history("orders", page["nextCursor"])
    assert len(seen) == 206
    before = env.store.db.total_changes
    with env.store.transaction():
        pass
    assert env.store.db.total_changes - before == 1  # metadata only, no historical record rewrite


def test_local_http_import_preview_activate_config_pause_and_csrf(env):
    server = make_server(env.engine, port=0)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    base = f"http://127.0.0.1:{server.server_port}"

    def get(path):
        with urlopen(base + path, timeout=3) as r:
            return r.status, r.read(), r.headers

    def post(path, value, token=None, origin=None):
        headers = {"Content-Type": "application/json"}
        if token:
            headers["X-CSRF-Token"] = token
        if origin:
            headers["Origin"] = origin
        req = Request(base + path, data=canonical(value), headers=headers)
        with urlopen(req, timeout=3) as r:
            return json.loads(r.read())

    try:
        status, body, headers = get("/")
        assert status == 200 and "策略执行台" in body.decode()
        assert "frame-ancestors 'none'" in headers["Content-Security-Policy"]
        state = json.loads(get("/api/state")[1])
        token = state["csrf"]
        with pytest.raises(HTTPError):
            post("/api/live/enable", dict(confirmation="开启真实交易"))
        with pytest.raises(HTTPError):
            post("/api/live/pause", {}, token, "https://attacker.invalid")
        b = bundle(env.core)
        post("/api/import", b, token)
        activated = post("/api/activate", dict(contentHash=b["contentHash"]), token)
        assert activated["result"]["instanceId"]
        before_config = json.loads(get("/api/state")[1])
        draft = post("/api/config/preview", dict(baseAmount="2", maxDepthUsagePct="65"), token)["result"]
        assert draft["executionPolicy"]["orderType"] == "FOK"
        assert draft["executionPolicy"]["maxDepthUsagePct"] == "65"
        assert json.loads(get("/api/state")[1])["config"] == before_config["config"]
        post("/api/config", dict(baseAmount="2", maxDepthUsagePct="65"), token)
        post("/api/live/pause", {}, token)
        final = json.loads(get("/api/state")[1])
        assert not final["liveEnabled"] and final["config"]["baseAmount"] == "2"
        assert final["executionPolicy"]["maxDepthUsagePct"] == "65"
        options = dict(minOrderPolicy="venue", depthHeadroomEnabled="false", fokRetryEnabled="true",
                       fokMaxRetries="2", fokRetryIntervalMs="1000", fokRetryWindowMs="5000")
        draft = post("/api/config/preview", options, token)["result"]
        assert not draft["saved"] and draft["executionPolicy"]["fokRetryEnabled"] is True
        assert draft["executionPolicy"]["depthHeadroomEnabled"] is False
        assert json.loads(get("/api/state")[1])["config"] == final["config"]
        post("/api/config", options, token)
        saved = json.loads(get("/api/state")[1])
        assert not saved["liveEnabled"] and not saved["executionPolicy"]["depthHeadroomEnabled"]
        assert saved["executionPolicy"]["fokRetryEnabled"] and saved["executionPolicy"]["fokMaxRetries"] == 2
        assert saved["executionPolicy"]["minOrderPolicy"] == "venue"
        assert final["executionPolicy"]["orderType"] == "FOK"
        principal = post("/api/config/preview", dict(amountMode="principal"), token)["result"]
        assert principal["plan"]["amountMode"] == "principal"
        assert principal["plan"]["nextAmount"] == "2"
        assert principal["plan"]["nextBudget"] == "2.08"
        assert principal["executionPreview"][0]["details"]["principal"] == "2.00"
        assert json.loads(get("/api/state")[1])["config"]["amountMode"] == "total"
        post("/api/config", dict(amountMode="principal"), token)
        updated = json.loads(get("/api/state")[1])
        assert updated["config"]["amountMode"] == "principal" and not updated["liveEnabled"]
        assert updated["capital"]["plan"]["nextBudget"] == "2.08"
        assert updated["config"]["maxOrder"] == saved["config"]["maxOrder"]
        assert updated["capital"]["plan"]["amountPolicyVersion"] == 1
        assert env.transport.posts == 0
        env.engine.transport = VenueTransport(environ={})
        synthetic = dict(API_SECRET="synthetic-http-only-secret")
        response = post("/api/credentials", synthetic, token)
        assert response["result"]["API_SECRET"] is True
        assert synthetic["API_SECRET"] not in json.dumps(response)
        assert synthetic["API_SECRET"] not in get("/api/state")[1].decode()
        assert synthetic["API_SECRET"] not in get("/api/events")[1].decode()
        legacy_events = json.loads(get("/api/events")[1])
        assert isinstance(legacy_events, list)
        first_page = json.loads(get("/api/events?afterSeq=0&limit=2")[1])
        assert len(first_page["items"]) == 2 and first_page["hasMore"] is True
        second_page = json.loads(get(
            "/api/events?afterSeq=" + str(first_page["nextAfterSeq"]) + "&limit=2")[1])
        assert second_page["items"][0]["seq"] > first_page["items"][-1]["seq"]
        assert "previousHash" in second_page["items"][0]
        assert synthetic["API_SECRET"] not in canonical(first_page).decode()
        for query in ("afterSeq=-1", "afterSeq=bad", "afterSeq=0&limit=501", "afterSeq=0&limit=bad"):
            with pytest.raises(HTTPError) as invalid:
                get("/api/events?" + query)
            assert invalid.value.code == 400
        post("/api/credentials", dict(clear=True), token)
        assert not any(json.loads(get("/api/state")[1])["credentialStatus"].values())
        with pytest.raises(HTTPError):
            get("/../pyproject.toml")
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=3)


def test_capital_preview_full_draft_resume_and_explicit_new_over_http(env):
    server = make_server(env.engine, port=0)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    base = f'http://127.0.0.1:{server.server_port}'
    def get():
        with urlopen(base+'/api/state', timeout=3) as r:
            return json.loads(r.read())
    token = get()['csrf']
    def post(path, value):
        req = Request(base+path, data=canonical(value), headers={
            'Content-Type':'application/json', 'X-CSRF-Token':token})
        with urlopen(req, timeout=3) as r:
            return json.loads(r.read())['result']
    try:
        b = bundle(env.core, sizing='martin11')
        post('/api/import', b)
        one = post('/api/activate', dict(contentHash=b['contentHash']))['instanceId']
        with env.store.transaction() as s:
            s['instances'][one]['account'].update(step=3, cycleTrades=3, cyclePnl='-7', cycleInvested='7')
            s['pnl']='-7'
        before = get()
        draft = post('/api/config/preview', {})
        assert draft['saved'] is False and draft['plan']['fullRound'] == '2047'
        assert get()['config'] == before['config']
        preview = post('/api/config/preview', draft['suggestedConfig'])
        assert preview['plan']['fullCompatible']
        assert not get()['liveEnabled']
        assert post('/api/activate', dict(contentHash=b['contentHash']))['instanceId'] == one
        assert get()['capital']['plan']['currentLevel'] == 4
        two = post('/api/activate', dict(contentHash=b['contentHash'], newInstance=True))['instanceId']
        assert one != two and get()['pnl']=='-7'
        post('/api/activate', dict(contentHash=b['contentHash'], instanceId=one))
        assert get()['capital']['cycle']['pnl']=='-7'
        with pytest.raises(HTTPError):
            post('/api/activate', dict(contentHash=b['contentHash'], newInstance='true'))
        with pytest.raises(HTTPError):
            post('/api/config', dict(capitalMode='full'))
        assert env.transport.posts == 0
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=3)
