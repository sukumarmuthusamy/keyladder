"""Write the admin/data-plane OpenAPI schema to <repo>/openapi.json for the dashboard's type generation.

Usage: uv run python scripts/export_openapi.py [output-path]

Building the schema does not start the app (no lifespan): no database, master key or network is touched.
A throwaway data dir is used so Settings validation never reads or creates real state.
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
from pathlib import Path


def main() -> int:
    args = sys.argv[1:]
    if args and args[0] in {"-h", "--help"}:
        print(__doc__)
        return 0
    if len(args) > 1 or (args and args[0].startswith("-")):
        print("usage: export_openapi.py [output-path]", file=sys.stderr)
        return 2
    out = Path(args[0]) if args else Path(__file__).resolve().parent.parent / "openapi.json"
    with tempfile.TemporaryDirectory() as tmp:
        os.environ.setdefault("KEYLADDER_DATA_DIR", tmp)
        from keyladder.app import create_app

        schema = create_app().openapi()
    out.write_text(json.dumps(schema, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    print(f"wrote {out} ({len(schema.get('paths', {}))} paths)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
