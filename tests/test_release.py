import hashlib
import json
from pathlib import Path
import subprocess
import sys
import zipfile

from arbitrage_live_v2 import __version__
from conftest import NOW, bundle, snapshot


def test_release_hashes_and_offline_activation_without_research_or_site_packages(env, tmp_path):
    root = Path(__file__).resolve().parents[1]
    archive_path = tmp_path / "release.zip"
    subprocess.run(
        [sys.executable, "-I", "-S", "-B", str(root / "scripts/package.py"), "--output", str(archive_path)],
        check=True,
        capture_output=True,
        text=True,
        timeout=30,
    )
    checksum = archive_path.with_suffix(".zip.sha256").read_text().split()
    assert checksum == [hashlib.sha256(archive_path.read_bytes()).hexdigest(), archive_path.name]
    extract = tmp_path / "extracted"
    with zipfile.ZipFile(archive_path) as archive:
        names = archive.namelist()
        assert all(n.startswith("arbitrage-live-v2/") and ".." not in Path(n).parts for n in names)
        archive.extractall(extract)
    release = extract / "arbitrage-live-v2"
    manifest = json.loads((release / "manifest.json").read_bytes())
    assert manifest["version"] == env.engine.state()["version"] == env.core.status["host"] == __version__
    actual = {p.relative_to(release).as_posix() for p in release.rglob("*") if p.is_file()}
    assert actual == set(manifest["contents"]) | {"manifest.json"}
    for name, expected in manifest["contents"].items():
        assert hashlib.sha256((release / name).read_bytes()).hexdigest() == expected
        assert not {"data", ".venv", "__pycache__", ".env", "tests"} & set(Path(name).parts)
    research = {
        p.relative_to(release / "src/arb_research").as_posix()
        for p in (release / "src/arb_research").rglob("*")
        if p.is_file()
    }
    assert research == {"__init__.py", "portable_strategy/README.md"} | {
        "portable_strategy/" + name for name in env.core.files
    } | {
        'execution_telemetry/' + name for name in ('__init__.py', 'contract.py', 'storage.py', 'observer.py')
    }
    assert manifest["runtime"] == env.core.descriptor
    assert manifest["runtimes"] == env.core.descriptors
    fixture = tmp_path / "synthetic.json"
    fixture.write_text(json.dumps(dict(bundle=bundle(env.core), snapshot=snapshot(), now=NOW)))
    code = """
import json,sys
from pathlib import Path
sys.path.insert(0,sys.argv[1])
from arbitrage_live_v2.core import PortableCore
from arbitrage_live_v2.store import Store
from arbitrage_live_v2.engine import Engine
from arbitrage_live_v2.marketdata import Feed
payload=json.loads(Path(sys.argv[2]).read_text())
core=PortableCore();core.require()
assert str(core.directory).startswith(sys.argv[1])
store=Store(Path(sys.argv[3]))
engine=Engine(store,core,Feed(core,store))
try:
    bundle=payload['bundle']
    engine.import_bundle(json.dumps(bundle).encode())
    engine.activate(bundle['contentHash'])
    engine.tick(payload['snapshot'],payload['now'])
    state=engine.state()
    assert state['core']['ready'] and not state['liveEnabled']
    assert not state['orders'] and not state['positions']
    t121 = core.t121_bundle.build_bundle('T121_S147_H4')
    engine.import_bundle(json.dumps(t121).encode())
    engine.activate(t121['contentHash'])
    start = payload['snapshot']['market']['startUs']
    candles = core.t121.CandleBuffer()
    for i in range(1,106):
        at = start-i*60000000
        candles.accept(dict(openUs=at,endUs=at+60000000,open=100,high=102,low=99,close=101,
                            volume=2 if i<=5 else 1),start)
    payload['snapshot']['data'] = {'t121':candles}
    engine.tick(payload['snapshot'],payload['now'] + 1000000)
    assert store.read()['instances'][store.read()['active']]['observer']['window']['side']=='UP'
    assert engine.state()['entryStatus']['available'] and not engine.live_enabled
    assert all(not name.startswith(('httpx','websockets','polymarket','arb_research.live')) for name in sys.modules)
    print(json.dumps(dict(core=core.descriptor,mode='observe',orders=len(state['orders']))))
finally:
    engine.close();store.close()
"""
    result = subprocess.run(
        [
            sys.executable,
            "-I",
            "-S",
            "-B",
            "-c",
            code,
            str(release / "src"),
            str(fixture),
            str(tmp_path / "data"),
        ],
        cwd=tmp_path,
        check=True,
        capture_output=True,
        text=True,
        timeout=15,
    )
    assert json.loads(result.stdout)["core"] == manifest["runtime"]
