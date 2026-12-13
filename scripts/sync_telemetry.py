"""Mechanically mirror the paper-owned, independent diagnostic package."""
import argparse
import hashlib
import json
from pathlib import Path
import shutil

ROOT = Path(__file__).resolve().parents[1]
FILES = ('__init__.py', 'contract.py', 'storage.py', 'observer.py')


def sync(source=None):
    source = Path(source or ROOT.parent/'arbitrage-research/src/arb_research/execution_telemetry').resolve()
    if not all((source/name).is_file() for name in FILES):
        raise ValueError('诊断模块不完整')
    target = ROOT/'src/arb_research/execution_telemetry'
    target.mkdir(parents=True, exist_ok=True)
    for name in FILES:
        shutil.copyfile(source/name, target/name)
    result = dict(authority='arbitrage-research/src/arb_research/execution_telemetry',
                  files={name: hashlib.sha256((target/name).read_bytes()).hexdigest() for name in FILES})
    (ROOT/'telemetry-snapshot.json').write_text(json.dumps(result, indent=2)+'\n', encoding='utf-8')
    return result


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--source', type=Path)
    args = parser.parse_args()
    print(json.dumps(sync(args.source)))
