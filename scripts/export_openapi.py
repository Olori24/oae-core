"""Export the FastAPI OpenAPI schema to docs/openapi.json.

The committed schema lets AI tools (Claude, ChatGPT, code generators) and
API consumers read the contract without running the server. CI runs this
script with ``--check`` and fails if the committed copy is stale.

Usage:
    python scripts/export_openapi.py           # write docs/openapi.json
    python scripts/export_openapi.py --check   # fail if out of date
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
OUTPUT = ROOT / "docs" / "openapi.json"


def render() -> str:
    sys.path.insert(0, str(ROOT / "src"))
    from oae.api.app import app

    return json.dumps(app.openapi(), indent=2, sort_keys=True) + "\n"


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check", action="store_true", help="fail if docs/openapi.json is stale")
    args = parser.parse_args()

    rendered = render()
    if args.check:
        current = OUTPUT.read_text(encoding="utf-8") if OUTPUT.exists() else ""
        if current != rendered:
            print("docs/openapi.json is stale; run: python scripts/export_openapi.py")
            return 1
        print("docs/openapi.json is current")
        return 0

    OUTPUT.write_text(rendered, encoding="utf-8")
    print(f"wrote {OUTPUT.relative_to(ROOT)} ({len(rendered)} bytes)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
