"""Local Apple Silicon customer distribution. No network, private issuer files or GitHub."""

import hashlib
import json
import os
from pathlib import Path
import platform
import plistlib
import shutil
import ssl
import subprocess as sp
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "src"), str(ROOT / "scripts")]
from customer_build import stage_customer  # noqa: E402
from arbitrage_live_v2 import __version__  # noqa: E402
from arbitrage_live_v2.core import PortableCore  # noqa: E402
from arbitrage_live_v2.entitlement import ADMIN_HOME, parse_public  # noqa: E402

MAC = ROOT / "packaging/mac"
ARCHIVE = "arbitrage-live-v2-customer-macos-arm64.dmg"


def run(*args, **kwargs):
    return sp.run(args, check=True, timeout=600, **kwargs)


def digest(p):
    return hashlib.sha256(p.read_bytes()).hexdigest()


def backend(stage):
    if sys.platform != "darwin" or platform.machine() != "arm64":
        raise SystemExit("需要 Apple Silicon Mac 和原生 arm64 Python")
    public = parse_public((ADMIN_HOME / "customer-public.json").read_text("utf8"))
    core = PortableCore(ROOT / "src/arb_research/portable_strategy")
    core.require()
    source = stage_customer(stage, core, json.dumps(public))
    static = source / "arbitrage_live_v2/static"
    for path in [static / "index.html", static / "app.js", *(static.parent / name for name in (
        "time_sync.py", "readiness.py", "engine.py"))]:
        text = path.read_text("utf8")
        for old, new in [
            ("只查本地记录时，可退出后使用 Start-Offline.cmd。", "如需停止接收行情，请在 App 中点「停止并退出」。"),
            ("请用 Start-Live.cmd 启动，保持自动实盘暂停", "试单暂不可用，请检查应用运行状态"),
            ("未启动；请用Start-Observe.cmd启动行情", "行情尚未启动，请稍候或重新打开 App"),
            ("离线入口不校时，请用联网入口启动", "公共行情尚未启动，正在等待自动校时；若持续未启动，请重启 App"),
            ("进程实盘入口", "自动交易"),
            ("state.liveAllowed?'可申请开启':'未启用（--allow-live）'",
             "state.liveEnabled?'已开启':state.liveAllowed?'未开启，需手动确认':'暂不可用'"),
            ("用实盘启动入口重新打开应用", "请重新打开 App 并检查运行状态"),
            ("公共行情未启动，当前为离线模式", "公共行情尚未启动"),
            ("使用带公共行情的启动入口重新打开应用", "请稍候，若持续未启动请重启 App"),
            ("请用观察行情或实盘入口重新启动", "请稍候或重新打开 App"),
            ("本进程未带 --allow-live；真实交易入口被禁用", "暂时无法开启交易，请检查应用运行状态"),
            ("Windows使用记事本", "Mac 使用文本编辑"),
            ("ms-settings:dateandtime", "x-apple.systempreferences:com.apple.Date-Time-Settings.extension"),
            ("“立即同步”", "开启自动设置"),
            ("Windows", "macOS"),
        ]:
            text = text.replace(old, new)
        if any(token in text for token in ("Start-Offline.cmd", "Start-Live.cmd", "Start-Observe.cmd", "离线入口不校时")):
            raise RuntimeError("Mac 客户端仍有旧启动方式提示：" + path.name)
        path.write_text(text, "utf8")
    shutil.copyfile(MAC / "host.py", stage / "host.py")
    args = [
        sys.executable,
        "-m",
        "PyInstaller",
        "--noconfirm",
        "--onedir",
        "--console",
        "--name",
        "AV2Host",
        "--target-arch",
        "arm64",
        "--paths",
        source,
        "--collect-all",
        "polymarket",
        "--copy-metadata",
        "polymarket-client",
        "--add-data",
        str(static) + ":arbitrage_live_v2/static",
    ]
    # Some Python distributions load a supplemental CA policy next to ssl.py
    # on every SSLContext construction, before certifi is consulted.
    policy = Path(ssl.__file__).with_name("codex-rejected-cas.pem")
    if policy.is_file():
        args += ["--add-data", str(policy) + ":."]
    for name in [
        "arb_research.portable_strategy",
        "arb_research.execution_telemetry",
        "websockets",
        "cryptography",
    ]:
        args += ["--collect-submodules", name]
    for name in [
        "eth_hash.backends.pycryptodome",
        "statistics",
        "ctypes",
        "plistlib",
        "fcntl",
        "cryptography.hazmat.primitives.ciphers.aead",
    ]:
        args += ["--hidden-import", name]
    run(
        *args,
        "host.py",
        cwd=stage,
        env=dict(os.environ, PYTHONPATH=str(source), PYINSTALLER_CONFIG_DIR=str(stage / "cache")),
    )
    folder = stage / "dist/AV2Host"
    # PyInstaller rewrites Mach-O load commands and signatures. Our native core only
    # links system libraries. Restore the exact clang-signed binaries pinned by _integrity.
    portable = Path("arb_research/portable_strategy")
    for ext in (source / portable).glob("*.so"):
        dest = folder / "_internal" / portable / ext.name
        if not dest.is_file():
            raise RuntimeError("缺少编译策略组件：" + ext.name)
        shutil.copy2(ext, dest)
        run("codesign", "--verify", dest)
    for p in (folder / "_internal" / portable).iterdir():
        if p.suffix != ".so":
            raise RuntimeError("发现非编译核心文件：" + p.name)
    manifest = dict(
        application="arbitrage-live-v2",
        edition="customer",
        platform="macos-arm64",
        version=__version__,
        runtimes=core.descriptors,
        contents={
            p.relative_to(folder).as_posix(): digest(p) for p in sorted(folder.rglob("*")) if p.is_file()
        },
    )
    (folder / "manifest.json").write_text(json.dumps(manifest, sort_keys=True), "utf8")
    verify_host(folder)
    return folder


def verify_host(folder):
    info = json.loads(run(folder / "AV2Host", "--self-check", stdout=sp.PIPE).stdout)
    if (
        not info["offline"]
        or not info["tlsSelfCheck"]
        or info["version"] != __version__
        or info["sdkMetadata"]["source"] != "verified-frozen-manifest"
        or info["runtimes"] != json.loads((ROOT / "core-snapshot.json").read_bytes())["runtimes"]
    ):
        raise RuntimeError("Mac 客户端离线自检失败")


APP = "Arbitrage Live V2.app"


def assemble(stage, host):
    volume = stage / "volume"
    app = volume / APP
    contents = app / "Contents"
    resources, binary = contents / "Resources", contents / "MacOS/Launcher"
    resources.mkdir(parents=True)
    binary.parent.mkdir()
    run(
        "swiftc",
        "-O",
        "-target",
        "arm64-apple-macosx13.0",
        "-module-cache-path",
        stage / "swiftcache",
        MAC / "Launcher.swift",
        "-o",
        binary,
    )
    icons = stage / "App.iconset"
    icons.mkdir()
    run("swift", "-module-cache-path", stage / "swiftcache", MAC / "Icon.swift", icons)
    run("iconutil", "-c", "icns", icons, "-o", resources / "App.icns")
    info = dict(
        CFBundleName="Arbitrage Live V2",
        CFBundleDisplayName="Arbitrage Live V2",
        CFBundleExecutable="Launcher",
        CFBundleIdentifier="com.arbitrage.livev2.customer",
        CFBundleIconFile="App.icns",
        CFBundlePackageType="APPL",
        CFBundleVersion=__version__,
        CFBundleShortVersionString=__version__,
        LSMinimumSystemVersion="13.0",
        LSArchitecturePriority=["arm64"],
        NSHighResolutionCapable=True,
        LSMultipleInstancesProhibited=True,
    )
    (contents / "Info.plist").write_bytes(plistlib.dumps(info))
    shutil.copytree(host, resources / "Host", symlinks=True)
    for item in app.rglob("*"):
        if not item.resolve().is_relative_to(app.resolve()):
            raise RuntimeError("应用包含外部链接")
        if item.name in {
            "device.dat",
            "issuer-private.json",
            "customer-public.json",
            "paper-issuer.json",
            "private-tools",
            ".env",
            "history.jsonl",
            "ledger",
            "secrets.json",
        } or item.suffix in {".sqlite", ".db", ".enc", ".activation"}:
            raise RuntimeError("应用包含不应交付的文件")
    run("codesign", "--force", "--sign", "-", "--timestamp=none", app)
    (volume / "Applications").symlink_to("/Applications")
    shutil.copyfile(MAC / "使用说明.txt", volume / "使用说明.txt")
    return app


def verify_app(app):
    import socket
    import urllib.request

    run("codesign", "--verify", "--deep", "--strict", app)
    host = app / "Contents/Resources/Host"
    verify_host(host)
    m = json.loads((host / "manifest.json").read_bytes())
    for name, expected in m["contents"].items():
        if digest(host / name) != expected:
            raise RuntimeError("交付文件核验失败：" + name)
    exe = app / "Contents/MacOS/Launcher"
    with sp.Popen([exe, "--verify-offline"], stdout=sp.PIPE, text=True) as proc:
        try:
            import select

            if not select.select([proc.stdout], [], [], 45)[0]:
                raise TimeoutError("启动器未就绪")
            line = proc.stdout.readline().strip()
            if not line.startswith("READY http://127.0.0.1:"):
                raise RuntimeError("启动失败：" + line[:80])
            url = line.split()[1]
            local = urllib.request.build_opener(urllib.request.ProxyHandler({}))
            with local.open(url + "/api/state", timeout=5) as response:
                state = json.load(response)
            if (
                not state["core"]["ready"]
                or state["liveEnabled"]
                or state["liveAllowed"]
                or state["orders"]
                or state["positions"]
                or state["feed"]["status"] != "offline"
                or state["license"]["active"]
                or not state["license"]["device"].startswith("AV2D1.")
                or state["version"] != __version__
            ):
                raise RuntimeError("离线启动校验未通过")
            with local.open(url + "/", timeout=5) as response:
                if "macOS" not in response.read().decode():
                    raise RuntimeError("缺少 Mac 页面资源")
            if proc.wait(timeout=30) != 0:
                raise RuntimeError("启动器未正常退出")
            with socket.socket() as sock:
                if sock.connect_ex(("127.0.0.1", int(url.rsplit(":", 1)[1]))) == 0:
                    raise RuntimeError("退出后端口仍在使用")
        finally:
            if proc.poll() is None:
                proc.terminate()
    print(f"Mac 应用自检通过：{len(m['contents'])} 个文件；离线启动、控制台、退出、端口释放。")


def image(stage, app):
    disk = stage / ARCHIVE
    run(
        "hdiutil",
        "create",
        "-quiet",
        "-format",
        "UDZO",
        "-fs",
        "HFS+",
        "-volname",
        "Arbitrage Live V2",
        "-srcfolder",
        app.parent,
        disk,
    )
    run("hdiutil", "verify", "-quiet", disk)
    mount = stage / "mount"
    mount.mkdir()
    run("hdiutil", "attach", "-quiet", "-readonly", "-nobrowse", "-noautoopen", "-mountpoint", mount, disk)
    try:
        verify_app(mount / APP)
        if os.readlink(mount / "Applications") != "/Applications" or not (mount / "使用说明.txt").is_file():
            raise RuntimeError("安装布局不完整")
    finally:
        run("hdiutil", "detach", "-quiet", mount)
    checksum = digest(disk)
    output = ROOT / "dist/mac-customer"
    output.mkdir(exist_ok=True, parents=True)
    hashes = stage / (ARCHIVE + ".sha256")
    hashes.write_text(f"{checksum}  {ARCHIVE}\n", encoding="ascii")
    os.replace(disk, output / ARCHIVE)
    os.replace(hashes, output / hashes.name)
    print("已生成：", output / ARCHIVE, "SHA-256:", checksum, sep="\n")


def main():
    os.umask(0o022)
    (ROOT / "output").mkdir(exist_ok=True)
    with tempfile.TemporaryDirectory(dir=ROOT / "output", prefix="mac-customer-") as tmp:
        stage = Path(tmp)
        print("1/3 正在编译 Apple Silicon 客户版…", flush=True)
        host = backend(stage)
        print("2/3 正在编译启动器并检查本机签名…", flush=True)
        app = assemble(stage, host)
        verify_app(app)
        print("3/3 正在生成和回读 DMG…", flush=True)
        image(stage, app)


if __name__ == "__main__":
    main()
