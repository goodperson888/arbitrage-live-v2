import hashlib
import json
import threading
from urllib.error import HTTPError
from urllib.request import ProxyHandler, Request, build_opener

import pytest

from arbitrage_live_v2.diagnostics import DiagnosticDownloads
from arbitrage_live_v2.server import make_server


def test_download_tickets_are_bounded_expire_and_retain_nonempty_bytes():
    clock = [0]
    cache = DiagnosticDownloads(monotonic=lambda: clock[0])
    report = dict(application="arbitrage-live-v2", schemaVersion=1, detail="公开行情")
    links = [cache.prepare(report) for _ in range(cache.capacity+1)]
    assert cache.get(links[0]["url"].rsplit("/", 1)[-1]) is None
    link = links[-1]
    token = link["url"].rsplit("/", 1)[-1]
    body = cache.get(token)
    assert body and len(body) == link["byteLength"] and hashlib.sha256(body).hexdigest() == link["sha256"]
    assert json.loads(body) == report and cache.get(token) == body
    assert cache.get("invalid") is None
    clock[0] = cache.lifetime
    assert cache.get(token) is None


@pytest.mark.parametrize("value", [{}, None, [], dict(application="arbitrage-live-v2", schemaVersion=2)])
def test_download_rejects_empty_or_invalid_report(value):
    with pytest.raises(ValueError):
        DiagnosticDownloads().prepare(value)


def test_native_http_attachment_has_actual_bytes_and_matches_preview_without_account_reads(env, monkeypatch):
    server = make_server(env.engine, port=0)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    opener = build_opener(ProxyHandler({}))
    base = f"http://127.0.0.1:{server.server_port}"
    before = env.store.read()
    try:
        with opener.open(base+"/api/state", timeout=3) as response:
            csrf = json.load(response)["csrf"]
        request = Request(base+"/api/diagnostics/export", data=b"{}",
                          headers={"Content-Type": "application/json", "X-CSRF-Token": csrf})
        with opener.open(request, timeout=3) as response:
            value = json.load(response)
        download = value["download"]
        assert download["byteLength"] > 1000 and csrf not in download["url"]
        monkeypatch.setattr(env.feed, "snapshot", lambda: pytest.fail("Download regenerated feed report"))
        monkeypatch.setattr(env.transport, "wallet", lambda: pytest.fail("Download contacted account"))
        for _ in range(2):
            with opener.open(base+download["url"], timeout=3) as response:
                body = response.read()
                assert int(response.headers["Content-Length"]) == len(body) == download["byteLength"]
                assert response.headers["Content-Disposition"] == 'attachment; filename="arbitrage-live-v2-diagnostics.json"'
                assert response.headers["Cache-Control"] == "no-store"
                assert hashlib.sha256(body).hexdigest() == download["sha256"]
                assert json.loads(body) == value["result"]
        with pytest.raises(HTTPError) as error:
            opener.open(base+"/api/diagnostics/download/"+"a"*43, timeout=3)
        assert error.value.code == 404
        request = Request(base+download["url"], headers={"Origin": "https://attacker.invalid"})
        with pytest.raises(HTTPError) as error:
            opener.open(request, timeout=3)
        assert error.value.code == 400
        assert env.store.read() == before and env.transport.posts == 0
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=3)
