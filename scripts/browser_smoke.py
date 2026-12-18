"""Check a real Chromium attachment download with a fresh, disposable profile."""

from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
import subprocess
import time


def browser_executable():
    for base in (os.environ.get("PROGRAMFILES(X86)"), os.environ.get("PROGRAMFILES")):
        if base:
            for name in ("Microsoft/Edge/Application/msedge.exe", "Google/Chrome/Application/chrome.exe"):
                candidate = Path(base) / name
                if candidate.is_file():
                    return candidate
    raise RuntimeError("A Chromium browser is required to verify the Windows diagnostic download")


async def _check(address, websocket_url, downloads, version):
    from websockets.asyncio.client import connect
    from arbitrage_live_v2.book_freshness import POLICY_VERSION as BOOK_VERSION
    from arbitrage_live_v2.feed_recovery import VERSION as RECOVERY_VERSION
    from arbitrage_live_v2.live_control import VERSION as LIVE_CONTROL_VERSION

    events, sequence = [], 0
    async with connect(websocket_url, proxy=None, open_timeout=10, close_timeout=3) as socket:
        async def receive():
            value = json.loads(await asyncio.wait_for(socket.recv(), 15))
            if value.get("method", "").startswith("Browser.download"):
                events.append(value)
            return value

        async def call(method, params=None, session=None):
            nonlocal sequence
            sequence += 1
            message = dict(id=sequence, method=method, params=params or {})
            if session:
                message["sessionId"] = session
            await socket.send(json.dumps(message))
            while True:
                reply = await receive()
                if reply.get("id") == message["id"]:
                    if "error" in reply:
                        raise RuntimeError("Browser verification command failed: " + method)
                    return reply.get("result", {})

        try:
            await call("Browser.setDownloadBehavior", dict(behavior="allow", downloadPath=str(downloads), eventsEnabled=True))
            target = await call("Target.createTarget", dict(url=address))
            session = (await call("Target.attachToTarget", dict(targetId=target["targetId"], flatten=True)))["sessionId"]

            async def evaluate(expression):
                result = await call("Runtime.evaluate", dict(expression=expression, returnByValue=True, userGesture=True), session)
                if "exceptionDetails" in result:
                    raise RuntimeError("Browser diagnostic page raised an exception")
                return result.get("result", {}).get("value")

            deadline = time.monotonic() + 30
            while not await evaluate("typeof csrf==='string' && typeof exportDiagnostics==='function'"):
                if time.monotonic() > deadline:
                    location = await evaluate("JSON.stringify({protocol:location.protocol,hostname:location.hostname,ready:document.readyState})")
                    raise RuntimeError("Browser did not load the diagnostic export UI: " + str(location))
                await asyncio.sleep(.1)
            if await evaluate("document.getElementById('app-version')?.textContent") != version:
                raise RuntimeError("Browser displayed a stale or missing runtime version")
            if not await evaluate("document.getElementById('execution-policy-summary').textContent.includes('FOK') && document.querySelector('[name=maxDepthUsagePct]').value==='80'"):
                raise RuntimeError("Browser did not show FOK and saved aggregate depth headroom")
            if not await evaluate("document.getElementById('public-recovery').textContent.includes('公共连接自动恢复') && document.getElementById('public-recovery-history')!==null"):
                raise RuntimeError("Browser did not show public connection recovery")
            await evaluate("document.getElementById('export-diagnostics').click(); true")
            while not await evaluate("!document.getElementById('diagnostics-download').hidden"):
                if time.monotonic() > deadline:
                    raise RuntimeError("Browser did not generate the local report and download link")
                await asyncio.sleep(.1)
            await evaluate("document.getElementById('diagnostics-download').click(); true")
            while not any(e.get("params", {}).get("state") == "completed" for e in events):
                if time.monotonic() > deadline:
                    raise RuntimeError("Browser did not finish the diagnostic attachment download")
                await receive()
            began = next(e["params"] for e in events if e["method"] == "Browser.downloadWillBegin")
            if not began["url"].startswith(address + "/api/diagnostics/download/"):
                raise RuntimeError("Diagnostic download must use the native local HTTP attachment")
            file = downloads / "arbitrage-live-v2-diagnostics.json"
            body = file.read_bytes()
            value = json.loads(body)
            preview = await evaluate("document.getElementById('diagnostics-text').value")
            if (len(body) < 1000 or value != json.loads(preview) or value["application"] != "arbitrage-live-v2"
                    or value["version"] != version or value["liveEnabled"]):
                raise RuntimeError("Browser downloaded an empty or inconsistent diagnostic report")
            if value.get("publicRecovery", {}).get("version") != RECOVERY_VERSION:
                raise RuntimeError(f"Browser diagnostic recovery version does not match {RECOVERY_VERSION}")
            if (value.get("liveControl", {}).get("version") != LIVE_CONTROL_VERSION or "clockTransitions" not in value
                    or not await evaluate("document.getElementById('mode').dataset.phase==='observe'")
                    or value.get("bookFreshnessPolicyVersion") != BOOK_VERSION
                    or not {'lastEndUs', 'blocked', 'recent'} <= value.get('candles', {}).keys()
                    or any("lastMinute" not in value["bookTiming"][side] for side in ("UP", "DOWN"))
                    or not await evaluate("document.getElementById('book-minute').textContent.includes('快照')")):
                raise RuntimeError("Browser diagnostic report is missing public recovery evidence")
            return dict(completed=True, bytes=len(body), localHttpAttachment=True, matchesPreview=True,
                        renderedVersion=True, fokDepthPolicy=True, publicRecovery=True)
        finally:
            try:
                await call("Browser.close")
            except Exception:
                pass  # Browser.close may close the socket before its response.


def verify_browser_download(address, directory, version, *, executable=None):
    executable = Path(executable) if executable else browser_executable()
    profile, downloads = directory / "browser-profile", directory / "browser-downloads"
    profile.mkdir()
    downloads.mkdir()
    process = subprocess.Popen([
        str(executable), "--headless=new", "--disable-gpu", "--no-first-run", "--no-default-browser-check",
        "--disable-background-networking", "--disable-component-update", "--disable-sync", "--disable-extensions",
        "--no-proxy-server", "--host-resolver-rules=MAP * ~NOTFOUND, EXCLUDE localhost, EXCLUDE 127.0.0.1",
        "--remote-debugging-address=127.0.0.1", "--remote-debugging-port=0", "--user-data-dir=" + str(profile),
        "about:blank",
    ], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        deadline = time.monotonic() + 30
        while True:
            try:
                lines = (profile / "DevToolsActivePort").read_text().splitlines()
                port, endpoint = int(lines[0]), lines[1]
                if 0 < port < 65536 and endpoint.startswith("/devtools/browser/"):
                    break
            except (OSError, ValueError, IndexError):
                pass
            if process.poll() is not None or time.monotonic() > deadline:
                raise RuntimeError("Disposable browser did not expose a local debugging endpoint")
            time.sleep(.1)
        result = asyncio.run(_check(address, f"ws://127.0.0.1:{port}{endpoint}", downloads, version))
        return dict(result, browser=executable.name)
    finally:
        try:
            process.wait(timeout=10)
        except subprocess.TimeoutExpired:
            if os.name == "nt":
                subprocess.run(["taskkill", "/PID", str(process.pid), "/T", "/F"],
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=10)
            else:
                process.terminate()
            process.wait(timeout=10)
