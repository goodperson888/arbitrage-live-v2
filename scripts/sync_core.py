"""Copy the authoritative paper-owned core; never edit its release snapshot by hand."""

from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path
import shutil
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.dont_write_bytecode = True
sys.path.insert(0, str(ROOT / "src"))
from arbitrage_live_v2.common import canonical  # noqa: E402
from arbitrage_live_v2.core import PortableCore  # noqa: E402


def sync(source):
    core = PortableCore(source)
    core.require()
    descriptor = core.descriptor
    target = ROOT / "src/arb_research/portable_strategy"
    target.mkdir(parents=True, exist_ok=True)
    (target.parent / "__init__.py").write_bytes(b'"""Minimal namespace for the portable strategy core."""\n')
    for name in (*core.bundle.HASHED_RUNTIME_FILES, "README.md"):
        shutil.copyfile(core.directory / name, target / name)
    shutil.copyfile(
        core.directory.parents[2] / "docs/integration/strategy_bundle_v1.md",
        ROOT / "docs/strategy_bundle_v1.md",
    )
    check = subprocess.run(
        [
            sys.executable,
            "-I",
            "-S",
            "-B",
            "-c",
            "import json,sys;sys.path.insert(0,sys.argv[1]);"
            "from arbitrage_live_v2.core import PortableCore;"
            "c=PortableCore();c.require();print(json.dumps(c.descriptor))",
            str(ROOT / "src"),
        ],
        check=True,
        capture_output=True,
        text=True,
        timeout=15,
    )
    if json.loads(check.stdout) != descriptor or descriptor != core.bundle.runtime_descriptor():
        raise RuntimeError("Core changed during snapshot; do not commit this copy")
    provenance = dict(
        authority="arbitrage-research/src/arb_research/portable_strategy",
        usage="Build snapshot only; update with scripts/sync_core.py from the authoritative source",
        runtime=descriptor,
        files={
            name: hashlib.sha256((target / name).read_bytes()).hexdigest()
            for name in core.bundle.HASHED_RUNTIME_FILES
        },
    )
    (ROOT / "core-snapshot.json").write_bytes(canonical(provenance))
    return provenance


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--source", type=Path, default=ROOT.parent / "arbitrage-research/src/arb_research/portable_strategy"
    )
    args = parser.parse_args()
    print(json.dumps(sync(args.source), ensure_ascii=False))
