"""macOS customer process. Normal launch connects public feeds; trading still requires UI confirmation."""

import os
import sys

from arbitrage_live_v2.cli import main
from arbitrage_live_v2.edition import PUBLIC_KEYS
from arbitrage_live_v2.mac_desktop import Desktop


def launch():
    os.umask(0o077)
    if not PUBLIC_KEYS:
        raise RuntimeError("Missing customer edition")
    if not sys.argv[1:]:
        return main(["--network", "--allow-live"], desktop=Desktop())
    if sys.argv[1:] == ["--self-check"]:
        return main(["--self-check"])
    if sys.argv[1:] == ["--verify-offline"]:
        # Always disposable, always offline. No keychain access or persisted identity.
        from tempfile import TemporaryDirectory
        from pathlib import Path
        from arbitrage_live_v2.mac_vault import MacVault

        class Ephemeral:
            def get(self, create):
                if not create:
                    raise RuntimeError("Expected empty test vault")
                return os.urandom(32)

        with TemporaryDirectory(prefix="av2-offline-") as tmp:

            def temporary(public):
                return MacVault(public, directory=Path(tmp), keychain=Ephemeral())

            return main(["--port", "0"], desktop=Desktop(temporary))
    raise RuntimeError("Unknown launcher argument")


if __name__ == "__main__":
    try:
        launch()
    except Exception as exc:
        reason = "busy" if "客户版已运行" in str(exc) else "vault" if "设备授权" in str(exc) else "startup"
        print("AV2_ERROR:" + reason, flush=True)
        raise SystemExit(1) from None
