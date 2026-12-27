"""Compile an isolated customer tree. Inputs are two public verification keys only."""

import hashlib
import json
from pathlib import Path
import shutil
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[1]


def stage_customer(stage, core, public):
    from arbitrage_live_v2.entitlement import parse_public

    keys = parse_public(public)
    proof = json.loads((ROOT / "core-snapshot.json").read_bytes())
    if proof["runtimes"] != core.descriptors or set(proof["files"]) != set(core.files):
        raise ValueError("策略核心清单不一致")
    src = stage / "src"
    shutil.copytree(
        ROOT / "src/arbitrage_live_v2",
        src / "arbitrage_live_v2",
        ignore=shutil.ignore_patterns("__pycache__", "*.pyc"),
    )
    pkg = src / "arb_research/portable_strategy"
    pkg.mkdir(parents=True)
    shutil.copyfile(ROOT / "src/arb_research/__init__.py", pkg.parent / "__init__.py")
    shutil.copytree(
        ROOT / "src/arb_research/execution_telemetry",
        pkg.parent / "execution_telemetry",
        ignore=shutil.ignore_patterns("__pycache__"),
    )
    shutil.copyfile(ROOT / "launch.py", stage / "launch.py")
    modules = []
    for name in core.files:
        raw = (core.directory / name).read_bytes()
        if hashlib.sha256(raw).hexdigest() != proof["files"][name]:
            raise ValueError("核心源文件与可信清单不一致")
        if name in ("bundle.py", "t121_bundle.py"):
            # Both original descriptors hash source files. For the compiled distribution,
            # bind those verified build fingerprints to the actual extension binaries.
            family = "inventory" if name == "bundle.py" else "t121"
            start = raw.index(b"    digest = hashlib.sha256()", raw.index(b"def runtime_descriptor("))
            end = raw.index(b"\n\n", start)
            raw = (
                raw[:start]
                + (
                    "    from ._integrity import verify\n    verify()\n    return "
                    + repr(proof["runtimes"][family])
                ).encode()
                + raw[end:]
            )
        (pkg / name).write_bytes(raw)
        if name != "__init__.py":
            modules.append("arb_research/portable_strategy/" + name)
    (src / "arbitrage_live_v2/edition.py").write_text("PUBLIC_KEYS = " + repr(keys) + "\n", "utf8")
    modules += ["arbitrage_live_v2/" + n + ".py" for n in ("edition", "entitlement", "device_vault")]
    if sys.platform == 'darwin':
        modules.append('arbitrage_live_v2/mac_vault.py')
    build = stage / "compile_customer.py"
    build.write_text(
        """from setuptools import setup,Extension
from Cython.Build import cythonize
import sys
mods=[Extension(p[:-3].replace('/','.'),[p]) for p in sys.argv[1:]]
setup(name='av2',packages=[],script_args=['build_ext','--inplace'],ext_modules=cythonize(mods,
    compiler_directives={'language_level':3,'annotation_typing':False,'binding':True},build_dir='../generated'))
""",
        "utf8",
    )

    def compile_files(names):
        subprocess.run([sys.executable, str(build), *names], cwd=src, check=True, timeout=750)
        for name in names:
            (src / name).unlink()
        shutil.rmtree(src / "build", ignore_errors=True)

    compile_files(modules)
    for binary in pkg.glob("*.pyd"):
        binary.rename(pkg / (binary.name.split(".")[0] + ".pyd"))
    digests = {
        p.name: hashlib.sha256(p.read_bytes()).hexdigest()
        for p in pkg.iterdir()
        if p.suffix in (".pyd", ".so")
    }
    if len(digests) != len(core.files) - 1:
        raise RuntimeError("未完整编译策略核心")
    (pkg / "_integrity.py").write_text(
        "EXPECTED = "
        + repr(digests)
        + """
import hashlib
from pathlib import Path
_seen = None

def verify():
    global _seen
    root=Path(__file__).parent
    paths=[root/name for name in EXPECTED]
    signature=tuple((s.st_size,s.st_mtime_ns,s.st_ctime_ns) for s in map(Path.stat,paths))
    if _seen!=signature:
        for p in paths:
            if hashlib.sha256(p.read_bytes()).hexdigest()!=EXPECTED[p.name]:
                raise OSError('核心组件校验失败')
        _seen=signature
""",
        "utf8",
    )
    compile_files(["arb_research/portable_strategy/_integrity.py"])
    check = subprocess.run(
        [
            sys.executable,
            "-I",
            "-B",
            "-c",
            "import sys,json;sys.path.insert(0,sys.argv[1]);from arbitrage_live_v2.core import PortableCore;"
            "from arbitrage_live_v2.edition import PUBLIC_KEYS;assert PUBLIC_KEYS;"
            "c=PortableCore();c.require();c.t121_bundle.validate_bundle(c.t121_bundle.build_bundle('T121_S147_H4'));"
            "print(json.dumps(c.descriptors))",
            str(src),
        ],
        cwd=stage,
        check=True,
        capture_output=True,
        timeout=30,
    )
    if json.loads(check.stdout) != core.descriptors:
        raise RuntimeError("编译后策略版本不一致")
    return src
