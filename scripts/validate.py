"""Validate generated feeds against MobilityData's official GBFS JSON schemas.

Usage: python scripts/validate.py public [--version 2.3]
Needs `pip install jsonschema` and network access to raw.githubusercontent.com.
"""

import argparse
import json
import sys
import urllib.request
from pathlib import Path

import jsonschema

SCHEMA_URL = "https://raw.githubusercontent.com/MobilityData/gbfs-json-schema/master/v{version}/{name}.json"


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("feed_dir")
    ap.add_argument("--version", default=None, help="GBFS version (default: read from gbfs.json)")
    args = ap.parse_args()
    d = Path(args.feed_dir)
    version = args.version or json.loads((d / "gbfs.json").read_text())["version"]
    failed = 0
    for path in sorted(d.glob("*.json")):
        name = path.stem
        with urllib.request.urlopen(SCHEMA_URL.format(version=version, name=name), timeout=20) as r:
            schema = json.load(r)
        doc = json.loads(path.read_text())
        errors = list(jsonschema.Draft7Validator(schema).iter_errors(doc))
        print(f"{'OK  ' if not errors else 'FAIL'} {name}.json (GBFS {version})")
        for e in errors[:10]:
            print(f"     {'/'.join(map(str, e.absolute_path))}: {e.message}")
        failed += bool(errors)
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
