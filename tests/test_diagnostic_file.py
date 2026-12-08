import codecs
import hashlib
import json
import threading
from urllib.error import HTTPError
from urllib.request import ProxyHandler, Request, build_opener

import pytest

from arbitrage_live_v2.common import Rejected
from arbitrage_live_v2.diagnostic_files import DiagnosticFile
from arbitrage_live_v2.server import make_server


def test_atomic_local_text_report_has_bom_crlf_actual_bytes_and_fixed_path(tmp_path, monkeypatch):
    sink = DiagnosticFile(tmp_path)
    value = dict(application="arbitrage-live-v2", schemaVersion=1, detail="脱敏报告")
    saved = sink.save(value)
    body = sink.path.read_bytes()
    assert body.startswith(codecs.BOM_UTF8) and b"\r\n" in body
    assert json.loads(body.decode("utf-8-sig")) == value
    assert saved["byteLength"] == len(body) and saved["sha256"] == hashlib.sha256(body).hexdigest()
    opened = []
    monkeypatch.setattr("arbitrage_live_v2.diagnostic_files.open_text_file", lambda p: opened.append(p))
    assert sink.open()["openRequested"] and opened == [sink.path]
    assert sink.save(dict(value, detail="新版"))["path"] == saved["path"]
    assert not list(sink.directory.glob(".report-*"))
    sink.path.write_text("Changed")
    with pytest.raises(Rejected):
        sink.open()


def test_missing_or_symlink_report_directory_cannot_open_or_overwrite_elsewhere(tmp_path):
    sink = DiagnosticFile(tmp_path)
    with pytest.raises(Rejected):
        sink.open()
    outside = tmp_path / "other"
    outside.mkdir()
    try:
        sink.directory.symlink_to(outside, target_is_directory=True)
    except OSError:
        pytest.skip("Creating symlinks requires permission on this Windows host")
    with pytest.raises(Rejected):
        sink.save(dict(application="arbitrage-live-v2", schemaVersion=1))
    assert not list(outside.iterdir())


def test_http_saves_report_opens_only_fixed_verified_text_and_preserves_ledger(env, monkeypatch):
    server = make_server(env.engine, port=0)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    base = f"http://127.0.0.1:{server.server_port}"
    http = build_opener(ProxyHandler({}))
    before = env.store.read()
    opened = []
    monkeypatch.setattr("arbitrage_live_v2.diagnostic_files.open_text_file", lambda p: opened.append(p))
    try:
        with http.open(base + "/api/state", timeout=3) as r:
            csrf = json.load(r)["csrf"]

        def post(path, token=csrf, body=b"{}"):
            request = Request(
                base + path, data=body, headers={"Content-Type": "application/json", "X-CSRF-Token": token}
            )
            with http.open(request, timeout=3) as r:
                return json.load(r)

        with pytest.raises(HTTPError):
            post("/api/diagnostics/open")
        value = post("/api/diagnostics/export")
        local = value["localFile"]
        assert local["saved"] and local["byteLength"] > 1000
        from pathlib import Path

        assert Path(local["path"]).is_relative_to(env.store.directory)
        assert json.loads(Path(local["path"]).read_text(encoding="utf-8-sig")) == value["result"]
        assert "localFile" not in value["result"] and "path" not in value["result"]
        with pytest.raises(HTTPError):
            post("/api/diagnostics/open", token="bad")
        assert not opened
        assert post("/api/diagnostics/open", body=b'{"path":"untrusted.exe"}')["result"]["openRequested"]
        assert opened == [Path(local["path"])]
        monkeypatch.setattr(
            "arbitrage_live_v2.diagnostic_files.DiagnosticFile.save",
            lambda *_: (_ for _ in ()).throw(OSError("SYNTHETIC_SECRET")),
        )
        failed = post("/api/diagnostics/export")
        assert not failed["localFile"]["saved"] and failed["result"]["application"] == "arbitrage-live-v2"
        assert "SYNTHETIC_SECRET" not in json.dumps(failed)
        assert env.store.read() == before and env.transport.posts == 0
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=3)
