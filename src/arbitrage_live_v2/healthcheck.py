"""Offline distribution check. Does not read credentials or create account clients."""

from importlib.metadata import version
from pathlib import Path

from .core import PortableCore
from .book_freshness import POLICY_VERSION


def check():
    core = PortableCore()
    core.require()
    static = Path(__file__).with_name("static")
    for name in ("index.html", "app.js", "style.css"):
        if not (static / name).is_file() or not (static / name).read_bytes():
            raise RuntimeError("Missing UI resource: " + name)
    # These lazy runtime imports must survive freezing, including native dependencies.
    from polymarket import SecureClient  # noqa: F401
    from websockets.asyncio.client import connect  # noqa: F401
    from eth_hash.backends.pycryptodome import keccak256
    import httpx  # noqa: F401

    assert len(keccak256(b"V2 offline build check")) == 32
    sdk = version("polymarket-client")
    if sdk != "0.21.0":
        raise RuntimeError("Unexpected SDK version")
    return dict(
        application="arbitrage-live-v2", version="0.2.5", runtime=core.descriptor, sdk=sdk, offline=True,
        bookFreshnessPolicyVersion=POLICY_VERSION,
    )
