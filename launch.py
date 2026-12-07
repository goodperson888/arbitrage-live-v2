"""Source/release launcher; does not need the research project or its service."""

import sys
from pathlib import Path

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parent / "src"))

from arbitrage_live_v2.cli import main  # noqa: E402 -- source/release launcher path is intentional

if __name__ == "__main__":
    main()
