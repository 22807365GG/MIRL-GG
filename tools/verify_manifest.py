#!/usr/bin/env python3
"""Verify SHA-256 and byte sizes recorded in MANIFEST.txt."""
from __future__ import annotations
import hashlib
import re
import sys
from pathlib import Path

def main() -> int:
    root = Path(__file__).resolve().parents[1]
    manifest = root / "MANIFEST.txt"
    if not manifest.exists():
        print("MANIFEST.txt missing", file=sys.stderr)
        return 2
    checked = 0
    for line in manifest.read_text(encoding="utf-8").splitlines():
        match = re.match(r"^([0-9a-f]{64})\s+(\d+)\s{2,}(.+)$", line)
        if not match:
            continue
        expected_hash, expected_size, rel = match.groups()
        path = root / rel
        if not path.is_file():
            print(f"MISSING {rel}", file=sys.stderr)
            return 1
        data = path.read_bytes()
        actual_hash = hashlib.sha256(data).hexdigest()
        if len(data) != int(expected_size) or actual_hash != expected_hash:
            print(f"MISMATCH {rel}", file=sys.stderr)
            return 1
        checked += 1
    if checked == 0:
        print("No manifest entries found", file=sys.stderr)
        return 2
    print(f"PASS: {checked} files verified")
    return 0

if __name__ == "__main__":
    raise SystemExit(main())
