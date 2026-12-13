"""Build a self-contained source release with a verified portable core snapshot."""

from __future__ import annotations

import argparse
import hashlib
import json
import shutil
import subprocess
import sys
import tempfile
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.dont_write_bytecode = True
sys.path.insert(0, str(ROOT / "src"))
from arbitrage_live_v2 import __version__  # noqa: E402
from arbitrage_live_v2.common import canonical  # noqa: E402
from arbitrage_live_v2.core import PortableCore  # noqa: E402


def build(output: Path, core_dir=None):
    core = PortableCore(core_dir)
    core.require()
    descriptor = core.bundle.runtime_descriptor()
    output = output.resolve()
    output.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="arb-v2-build-") as temp:
        stage = Path(temp) / "arbitrage-live-v2"
        (stage / "src").mkdir(parents=True)
        shutil.copytree(
            ROOT / "src/arbitrage_live_v2",
            stage / "src/arbitrage_live_v2",
            ignore=shutil.ignore_patterns("__pycache__", "*.pyc"),
        )
        target = stage / "src/arb_research/portable_strategy"
        target.mkdir(parents=True)
        (target.parent / "__init__.py").write_text(
            '"""Minimal namespace for the portable strategy core."""\n'
        )
        for name in core.bundle.HASHED_RUNTIME_FILES:
            shutil.copyfile(core.directory / name, target / name)
        shutil.copytree(ROOT/'src/arb_research/execution_telemetry', target.parent/'execution_telemetry',
                        ignore=shutil.ignore_patterns('__pycache__', '*.pyc'))
        readme = core.directory / "README.md"
        if readme.exists():
            shutil.copyfile(readme, target / "README.md")
        for name in ("pyproject.toml", "launch.py", "README.md", "requirements-live.lock", "core-snapshot.json", "telemetry-snapshot.json"):
            shutil.copyfile(ROOT / name, stage / name)
        shutil.copytree(ROOT / "docs", stage / "docs")
        contract = core.directory.parents[2] / "docs/integration/strategy_bundle_v1.md"
        if contract.exists():
            shutil.copyfile(contract, stage / "docs/strategy_bundle_v1.md")
        # Isolated process proves this copy resolves without the original namespace or sys.path.
        code = (
            "import sys,json;sys.path.insert(0,sys.argv[1]);"
            "from arb_research.portable_strategy.bundle import runtime_descriptor;"
            "from arbitrage_live_v2.core import PortableCore;"
            "c=PortableCore();c.require();assert c.descriptor==runtime_descriptor();"
            "print(json.dumps(c.descriptor,sort_keys=True))"
        )
        check = subprocess.run(
            [sys.executable, "-I", "-S", "-B", "-c", code, str(stage / "src")],
            capture_output=True,
            text=True,
            timeout=15,
            check=True,
        )
        if json.loads(check.stdout) != descriptor or descriptor != core.bundle.runtime_descriptor():
            raise RuntimeError("Core changed during build; no release was produced")
        manifest = dict(
            application="arbitrage-live-v2",
            version=__version__,
            runtime=descriptor,
            contents={
                p.relative_to(stage).as_posix(): hashlib.sha256(p.read_bytes()).hexdigest()
                for p in sorted(stage.rglob("*"))
                if p.is_file()
            },
        )
        (stage / "manifest.json").write_bytes(canonical(manifest))
        with zipfile.ZipFile(output, "w", zipfile.ZIP_DEFLATED) as archive:
            for path in sorted(stage.rglob("*")):
                if path.is_file():
                    archive.write(path, (Path(stage.name) / path.relative_to(stage)).as_posix())
    output.with_suffix(output.suffix + ".sha256").write_text(
        hashlib.sha256(output.read_bytes()).hexdigest() + "  " + output.name + "\n", encoding="ascii"
    )
    return manifest


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--output", type=Path, default=ROOT / "dist/arbitrage-live-v2-source.zip")
    parser.add_argument("--core-dir", type=Path)
    args = parser.parse_args()
    result = build(args.output, args.core_dir)
    print(json.dumps(dict(output=str(args.output), runtime=result["runtime"], files=len(result["contents"]))))
