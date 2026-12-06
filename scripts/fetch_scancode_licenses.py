#!/usr/bin/env python3
"""Build licenses/scancode-categories.json from the ScanCode LicenseDB.

    python3 scripts/fetch_scancode_licenses.py [INDEX_JSON]

Reads https://scancode-licensedb.aboutcode.org/index.json (or a local copy
given as INDEX_JSON) and writes a lookup from lowercased SPDX identifier to the
ScanCode license key and category. The viewer uses it to color points by
license category.

Each SPDX identifier is taken from an entry's `spdx_license_key` and its
`other_spdx_license_keys` (which cover deprecated identifiers like GPL-3.0).
A non-deprecated entry wins over a deprecated one with the same identifier,
and an entry's own `spdx_license_key` wins over another entry's alias.
"""

import json
import sys
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

INDEX_URL = "https://scancode-licensedb.aboutcode.org/index.json"
OUT = Path(__file__).resolve().parent.parent / "licenses" / "scancode-categories.json"


def load_index(path):
    if path:
        return json.loads(Path(path).read_text(encoding="utf-8")), path
    with urllib.request.urlopen(INDEX_URL) as response:
        return json.load(response), INDEX_URL


def main():
    index, source = load_index(sys.argv[1] if len(sys.argv) > 1 else None)

    # Lower rank wins: own key before alias, then not deprecated before deprecated.
    best = {}
    for entry in index:
        if not entry.get("category"):
            continue
        keys = [(entry.get("spdx_license_key"), 0)]
        keys += [(alias, 2) for alias in entry.get("other_spdx_license_keys") or []]
        for spdx, rank in keys:
            # ScanCode uses LicenseRef-scancode-* for licenses SPDX doesn't list.
            if not spdx or spdx.lower().startswith("licenseref-"):
                continue
            rank += 1 if entry.get("is_deprecated") else 0
            key = spdx.lower()
            if key not in best or rank < best[key][0]:
                best[key] = (rank, {
                    "spdx": spdx,
                    "key": entry["license_key"],
                    "category": entry["category"],
                })

    licenses = {key: value for key, (_, value) in sorted(best.items())}
    OUT.parent.mkdir(exist_ok=True)
    OUT.write_text(json.dumps({
        "source": source,
        "generated": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "licenses": licenses,
    }, indent=0, ensure_ascii=False) + "\n", encoding="utf-8")
    print(f"wrote {len(licenses)} SPDX identifiers to {OUT}")


if __name__ == "__main__":
    main()
