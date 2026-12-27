"""Build and smoke-test the self-contained Windows x64 distribution."""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import platform
import queue
import re
import shutil
import signal
import struct
import subprocess
import sys
import tempfile
import threading
import time
import tomllib
from urllib.request import build_opener, ProxyHandler, Request
import zipfile

ROOT = Path(__file__).resolve().parents[1]
WINDOWS_ARCHIVE_NAME = "arbitrage-live-v2-windows-x64.zip"
sys.dont_write_bytecode = True
sys.path.insert(0, str(ROOT / "src"))
from arbitrage_live_v2.common import canonical  # noqa: E402
from arbitrage_live_v2.core import PortableCore  # noqa: E402
from arbitrage_live_v2.book_freshness import POLICY_VERSION  # noqa: E402
from arbitrage_live_v2.time_sync import POLICY_VERSION as CLOCK_POLICY_VERSION  # noqa: E402
from arbitrage_live_v2.liquidity_guard import policy as execution_policy  # noqa: E402
from arbitrage_live_v2.store import initial_state  # noqa: E402
from arbitrage_live_v2.readiness import VERSION as READINESS_VERSION  # noqa: E402
from arbitrage_live_v2.entry_status import VERSION as ENTRY_STATUS_VERSION  # noqa: E402
from arbitrage_live_v2.live_control import VERSION as LIVE_CONTROL_VERSION  # noqa: E402
from arbitrage_live_v2.feed_recovery import VERSION as RECOVERY_VERSION  # noqa: E402
from arbitrage_live_v2.entry_audit import VERSION as ENTRY_AUDIT_VERSION  # noqa: E402


def archive_release(folder, output):
    manifest = json.loads((folder / "manifest.json").read_bytes())
    actual = {str(p.relative_to(folder)).replace("\\", "/") for p in folder.rglob("*") if p.is_file()}
    if any(n.split("/", 1)[0].lower() in {"data", "logs", ".env"} for n in actual):
        raise RuntimeError("User data must never be included in the release directory")
    if actual != set(manifest["contents"]) | {"manifest.json"}:
        raise RuntimeError("Unexpected files in the release directory")
    for name, expected in manifest["contents"].items():
        if hashlib.sha256((folder / name).read_bytes()).hexdigest() != expected:
            raise RuntimeError("Release content changed before archiving: " + name)
    with zipfile.ZipFile(output, "w", zipfile.ZIP_DEFLATED, compresslevel=6) as archive:
        for path in sorted(folder.rglob("*")):
            if path.is_file():
                archive.write(path, str(Path(folder.name) / path.relative_to(folder)))
    checksum = hashlib.sha256(output.read_bytes()).hexdigest()
    output.with_suffix(output.suffix + ".sha256").write_text(
        checksum + "  " + output.name + "\n", encoding="ascii"
    )
    return checksum


def smoke_test(executable, descriptor, runtimes, *, customer=False):
    # No account material is passed to the build check, even on a developer machine.
    environ = {k: v for k, v in os.environ.items() if not k.startswith("ARB_V2_")}
    environ["PYTHONUTF8"] = "1"
    check = subprocess.run(
        [str(executable), "--self-check"],
        env=environ,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=60,
        check=True,
    )
    health = json.loads(check.stdout)
    if not health.get("tlsSelfCheck") or health["runtime"] != descriptor or health.get('runtimes') != runtimes or not health["offline"]:
        raise RuntimeError("Frozen distribution core mismatch")
    if health.get("bookFreshnessPolicyVersion") != POLICY_VERSION:
        raise RuntimeError("Frozen distribution is missing the current book evidence policy")
    if health.get("clockPolicyVersion") != CLOCK_POLICY_VERSION or health.get("automaticClockSelfCheck") is not True:
        raise RuntimeError("Frozen distribution is missing automatic clock compensation")
    if health.get("sdkMetadataPolicyVersion") != 1 or health.get("sdkMetadata", {}).get("source") != "verified-frozen-manifest":
        raise RuntimeError("Frozen distribution did not verify its own SDK files")
    if health.get("executionPolicy") != execution_policy(initial_state()['config']):
        raise RuntimeError("Frozen distribution is missing the current FOK execution options")
    if health.get("readinessPolicyVersion") != READINESS_VERSION:
        raise RuntimeError("Frozen distribution is missing the current enable/entry checks")
    if health.get("entryStatusPolicyVersion") != ENTRY_STATUS_VERSION:
        raise RuntimeError("Frozen distribution is missing the entry explanation")
    if health.get("entryAuditPolicyVersion") != ENTRY_AUDIT_VERSION:
        raise RuntimeError("Frozen distribution is missing bounded entry audit evidence")
    if health.get("amountPolicyVersion") != 2 or health.get("principalAmountSelfCheck") is not True:
        raise RuntimeError("Frozen distribution is missing principal plus fee reserve checks")
    if health.get("accountRecoveryPolicyVersion") != 2:
        raise RuntimeError("Frozen distribution is missing same-account recovery")
    if health.get("liveControlPolicyVersion") != LIVE_CONTROL_VERSION:
        raise RuntimeError("Frozen distribution is missing persisted live stop evidence")
    if health.get("publicRecoveryPolicyVersion") != RECOVERY_VERSION:
        raise RuntimeError("Frozen distribution is missing public connection recovery")
    with tempfile.TemporaryDirectory(prefix="arb-v2-exe-smoke-") as temp:
        if customer:
            environ['LOCALAPPDATA'] = temp
        for attempt in range(2):
            process = subprocess.Popen(
                [str(executable), "--port", "0", "--data-dir", temp],
                env=environ,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                encoding="utf-8",
                errors="replace",
                creationflags=subprocess.CREATE_NEW_PROCESS_GROUP if os.name == "nt" else 0,
            )
            lines, output = queue.Queue(), []

            def read():
                for line in process.stdout:
                    lines.put(line.rstrip())

            reader = threading.Thread(target=read, daemon=True)
            reader.start()
            try:
                deadline, address = time.monotonic() + 60, None
                while time.monotonic() < deadline:
                    try:
                        line = lines.get(timeout=0.25)
                    except queue.Empty:
                        if process.poll() is not None:
                            break
                        continue
                    output.append(line)
                    match = re.search(r"V2 console: (http://127\.0\.0\.1:\d+)", line)
                    if match:
                        address = match.group(1)
                        break
                if not address:
                    raise RuntimeError("Frozen app did not start: " + "\n".join(output[-20:]))
                opener = build_opener(ProxyHandler({}))
                with opener.open(address + "/api/state", timeout=10) as response:
                    state = json.load(response)
                if (
                    not state["core"]["ready"]
                    or state["core"]["runtime"] != descriptor
                    or state["config"]["capitalMode"] != "auto"
                    or state["liveEnabled"]
                    or state["liveAllowed"]
                    or state["orders"]
                    or state["positions"]
                    or any(state["credentialStatus"].values())
                    or state["feed"]["status"] != "offline"
                    or state["readiness"]["version"] != READINESS_VERSION
                    or state["readiness"]["canEnable"]
                    or state["readiness"]["conditionsPassed"]
                    or state["readiness"]["status"] != "blocked"
                    or state["executionPolicy"] != health["executionPolicy"]
                    or "entryBlockers" not in state["readiness"]
                    or "entryBlockingCount" not in state["readiness"]
                    or state["entryStatus"]["version"] != ENTRY_STATUS_VERSION
                    or state["liveControl"]["version"] != LIVE_CONTROL_VERSION
                ):
                    raise RuntimeError("Frozen app is not in the expected empty offline state")
                if bool(state.get('license')) != customer or (customer and state['license']['active']):
                    raise RuntimeError('Frozen package has incorrect edition or authorization')
                network = state["network"]
                if network["publicEnabled"] or network["restartRequired"]:
                    raise RuntimeError("Unexpected frozen network mode")
                diagnostic_request = Request(address + "/api/diagnostics/export", data=b"{}",
                                             headers={"Content-Type": "application/json", "X-CSRF-Token": state["csrf"]})
                with opener.open(diagnostic_request, timeout=10) as response:
                    diagnostic_export = json.load(response)
                    diagnostic = diagnostic_export["result"]
                if diagnostic["schemaVersion"] != 1 or diagnostic["runtime"] != descriptor or diagnostic["liveEnabled"]:
                    raise RuntimeError("Frozen diagnostic export is invalid")
                if diagnostic.get("bookFreshnessPolicyVersion") != POLICY_VERSION or any(
                    "lastCheck" not in diagnostic["bookTiming"][side] for side in ("UP", "DOWN")
                ):
                    raise RuntimeError("Frozen book diagnostic evidence is missing")
                if diagnostic.get("publicFeedPolicyVersion") != 1 or "publicConnectionTest" not in diagnostic or "marketTiming" not in diagnostic:
                    raise RuntimeError("Frozen public connection diagnostic evidence is missing")
                if diagnostic.get("publicRecovery", {}).get("version") != RECOVERY_VERSION:
                    raise RuntimeError("Frozen public recovery diagnostic evidence is missing")
                if diagnostic.get("entryDecision", {}).get("version") != ENTRY_AUDIT_VERSION:
                    raise RuntimeError("Frozen diagnostic is missing anonymous entry evidence")
                if (diagnostic.get("execution", {}).get("policyVersion") != 1
                        or diagnostic["execution"].get("sampleScope") != "current-process"
                        or diagnostic["execution"].get("sampleCount") != 0):
                    raise RuntimeError("Frozen execution timing report is missing or fabricated")
                if {"wallet", "orders", "positions", "credentialStatus", "csrf"} & diagnostic.keys():
                    raise RuntimeError("Frozen diagnostic export includes account material")
                download = diagnostic_export["download"]
                saved_report = diagnostic_export["localFile"]
                saved_body = Path(saved_report["path"]).read_bytes()
                if (not saved_report["saved"] or len(saved_body) != saved_report["byteLength"] or len(saved_body) < 1000
                        or not saved_body.startswith(b"\xef\xbb\xbf") or b"\r\n" not in saved_body
                        or json.loads(saved_body.decode("utf-8-sig")) != diagnostic
                        or hashlib.sha256(saved_body).hexdigest() != saved_report["sha256"]):
                    raise RuntimeError("Frozen local text report is empty or not Notepad-compatible")
                with opener.open(address + download["url"], timeout=10) as response:
                    body = response.read()
                    if (len(body) < 1000 or len(body) != download["byteLength"]
                            or len(body) != int(response.headers["Content-Length"])
                            or hashlib.sha256(body).hexdigest() != download["sha256"]
                            or json.loads(body) != diagnostic or not response.headers.get("Content-Disposition", "").startswith("attachment;")):
                        raise RuntimeError("Frozen diagnostic attachment is empty or inconsistent")
                if attempt == 0:
                    if network["source"] != "default" or not network["automatic"] or network["saved"]["mode"] != "auto":
                        raise RuntimeError("Unexpected first-run proxy")
                    request = Request(address + "/api/network", data=canonical(dict(mode="direct", proxyUrl=None)),
                                      headers={"Content-Type": "application/json", "X-CSRF-Token": state["csrf"]})
                    with opener.open(request, timeout=10) as response:
                        saved = json.load(response)["result"]
                    if not saved["restartRequired"] or saved["active"] != network["active"] or saved["saved"]["mode"] != "direct":
                        raise RuntimeError("Frozen proxy save did not preserve the active connection")
                elif network["source"] != "saved" or network["active"]["mode"] != "direct":
                    raise RuntimeError("Frozen app did not restore the saved direct connection")
                for resource in ("/", "/app.js", "/style.css"):
                    with opener.open(address + resource, timeout=10) as response:
                        if response.status != 200 or not response.read():
                            raise RuntimeError("Missing frozen UI resource")
                if attempt == 0:
                    from browser_smoke import verify_browser_download

                    browser_check = verify_browser_download(address, Path(temp), health["version"])
                process.send_signal(signal.CTRL_BREAK_EVENT if os.name == "nt" else signal.SIGINT)
                if process.wait(timeout=30) != 0:
                    raise RuntimeError("Frozen app did not shut down cleanly")
                reader.join(timeout=3)
            finally:
                if process.poll() is None:
                    process.terminate()
                    try:
                        process.wait(timeout=5)
                    except subprocess.TimeoutExpired:
                        process.kill()
                        process.wait(timeout=5)
                process.stdout.close()
    return dict(
        selfCheck=True, localHttp=True, uiResources=True, offline=True, realOrders=0, gracefulExit=True,
        networkSettings=True, restartPersistence=True, publicDiagnostics=True, bookFreshnessPolicyVersion=POLICY_VERSION,
        diagnosticAttachment=True, localDiagnosticFile=True, notepadTextEncoding="UTF-8 BOM CRLF", nativeBrowserDownload=browser_check,
        clockPolicyVersion=CLOCK_POLICY_VERSION, automaticClockSelfCheck=health["automaticClockSelfCheck"],
        publicFeedPolicyVersion=health["publicFeedPolicyVersion"],
        publicRecoveryPolicyVersion=RECOVERY_VERSION,
        executionTimingPolicyVersion=health["executionTimingPolicyVersion"],
        executionPolicy=health["executionPolicy"],
        readinessPolicyVersion=READINESS_VERSION,
        entryStatusPolicyVersion=ENTRY_STATUS_VERSION,
        entryAuditPolicyVersion=ENTRY_AUDIT_VERSION,
        amountPolicyVersion=health["amountPolicyVersion"],
        principalAmountSelfCheck=health["principalAmountSelfCheck"],
        accountRecoveryPolicyVersion=health["accountRecoveryPolicyVersion"],
        liveControlPolicyVersion=LIVE_CONTROL_VERSION,
    )


def smoke_sdk_overlay(app):
    """Exercise a real frozen exe with upgrade residue, then restore the build stage."""
    environ = {k: v for k, v in os.environ.items() if not k.startswith("ARB_V2_")}
    environ["PYTHONUTF8"] = "1"
    old = app / "_internal/polymarket_client-0.21.0.dist-info"
    old.mkdir()  # Stage is fresh; never delete an existing user installation.
    try:
        (old / "METADATA").write_text("Metadata-Version: 2.1\nName: polymarket-client\nVersion: 0.21.0\n")
        result = subprocess.run([str(app / "ArbitrageLiveV2.exe"), "--self-check"], env=environ,
                                capture_output=True, text=True, encoding="utf-8", timeout=60, check=True)
        health = json.loads(result.stdout)
        if health.get("sdk") != "0.22.0" or health.get("sdkMetadata", {}).get("ignoredMetadataVersions") != ["0.21.0"]:
            raise RuntimeError("Frozen upgrade selected stale SDK metadata")
    finally:
        shutil.rmtree(old)
    code = app / "_internal/polymarket/version.py"
    original = code.read_bytes()
    try:
        code.write_bytes(b"# synthetic mismatched SDK file\n")
        result = subprocess.run([str(app / "ArbitrageLiveV2.exe"), "--self-check"], env=environ,
                                capture_output=True, timeout=60)
        try:
            failure = json.loads(result.stdout)
        except (ValueError, UnicodeError):
            raise RuntimeError("Frozen SDK rejection did not return machine-readable self-check output") from None
        error = failure.get("error", {})
        if (result.returncode != 1 or error.get("code") != "SDK_DEPENDENCY_UNAVAILABLE"
                or "清单不一致" not in error.get("message", "")):
            raise RuntimeError("Frozen SDK did not reject a mismatched runtime file with the expected reason")
    finally:
        code.write_bytes(original)
    return dict(sdkMetadataPolicyVersion=1, sdkOverlayUpgrade=True, sdkMixedFilesRejected=True)


def build(*, customer_public=None):
    if os.name != "nt" or struct.calcsize("P") != 8 or platform.machine().lower() not in {"amd64", "x86_64"}:
        raise RuntimeError("Build this distribution on Windows x64 (use the manual GitHub workflow)")
    core = PortableCore()
    core.require()
    version = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]["version"]
    build_dir, output_dir = ROOT / "build/windows", ROOT / "dist"
    build_dir.mkdir(parents=True, exist_ok=True)
    output_dir.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="stage-", dir=build_dir) as temp:
        stage = Path(temp)
        source = ROOT / 'src'
        launch = ROOT / 'launch.py'
        if customer_public is not None:
            from customer_build import stage_customer
            source = stage_customer(stage, core, customer_public)
            launch = stage / 'launch.py'
        command = [
            sys.executable,
            "-m",
            "PyInstaller",
            "--noconfirm",
            "--clean",
            "--onedir",
            "--console",
            "--name",
            "ArbitrageLiveV2",
            "--distpath",
            str(stage / "dist"),
            "--workpath",
            str(stage / "work"),
            "--specpath",
            str(stage / "spec"),
            "--paths",
            str(source),
            "--collect-all",
            "polymarket",
            "--collect-submodules",
            "websockets",
            "--collect-submodules",
            "arb_research.execution_telemetry",
            "--hidden-import",
            "eth_hash.backends.pycryptodome",
            "--copy-metadata",
            "polymarket-client",
            "--add-data",
            str(ROOT / "src/arbitrage_live_v2/static") + os.pathsep + "arbitrage_live_v2/static",
        ]
        if customer_public is not None:
            command.extend(['--collect-submodules','arb_research.portable_strategy',
                            '--collect-submodules','cryptography','--hidden-import','statistics',
                            '--hidden-import','winreg','--hidden-import','ctypes'])
        else:
            command.extend(['--add-data',str(core.directory)+os.pathsep+'arb_research/portable_strategy'])
        command.append(str(launch))
        subprocess.run(command, cwd=source.parent, check=True, timeout=900,
                       env=dict(os.environ,PYTHONPATH=str(source)))
        app = stage / "dist/ArbitrageLiveV2"
        for path in (ROOT / "packaging/windows").glob("*.cmd"):
            shutil.copyfile(path, app / path.name)
        if customer_public is None:
            for name in ("README.md", "requirements-live.lock", "core-snapshot.json"):
                shutil.copyfile(ROOT / name, app / name)
            shutil.copytree(ROOT / "docs", app / "docs")
        else:
            if any(p.suffix in ('.py','.pyc','.c') for p in app.rglob('*') if 'portable_strategy' in p.parts):
                raise RuntimeError('Customer package includes uncompiled strategy sources')
            shutil.copyfile(ROOT/'packaging/customer.txt',app/'使用说明.txt')
        manifest = dict(
            application="arbitrage-live-v2", edition='customer' if customer_public is not None else 'internal',
            version=version,
            platform="windows-x64",
            commit=os.environ.get("GITHUB_SHA"),
            runtime=core.descriptor,
            runtimes=core.descriptors,
            verification={},
            contents={
                str(p.relative_to(app)).replace("\\", "/"): hashlib.sha256(p.read_bytes()).hexdigest()
                for p in sorted(app.rglob("*"))
                if p.is_file()
            },
        )
        (app / "manifest.json").write_bytes(canonical(manifest))
        verification = smoke_test(app / "ArbitrageLiveV2.exe", core.descriptor, core.descriptors,
                                  customer=customer_public is not None)
        verification.update(smoke_sdk_overlay(app))
        core.require()
        manifest["verification"] = verification
        (app / "manifest.json").write_bytes(canonical(manifest))
        output = output_dir / (WINDOWS_ARCHIVE_NAME if customer_public is None else
                               'arbitrage-live-v2-customer-windows-x64.zip')
        if customer_public is not None:
            app = app.rename(app.with_name('ArbitrageLiveV2Customer'))
        checksum = archive_release(app, output)
    return dict(output=str(output), sha256=checksum, runtime=core.descriptor, verification=verification)


if __name__ == "__main__":
    import argparse
    parser = argparse.ArgumentParser()
    parser.add_argument('--customer',action='store_true',help='Use AV2_BUILD_PUBLIC verification keys only')
    args = parser.parse_args()
    print(json.dumps(build(customer_public=os.environ['AV2_BUILD_PUBLIC'] if args.customer else None), sort_keys=True))
