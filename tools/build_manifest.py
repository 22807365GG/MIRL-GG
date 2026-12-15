#!/usr/bin/env python3
"""Generate the deterministic SHA-256 release manifest."""
from __future__ import annotations
import hashlib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
EXCLUDED_DIRS = {".git", ".pytest_cache", "__pycache__", ".venv", "venv", "build", "dist"}
EXCLUDED_FILES = {"MANIFEST.txt"}

def main() -> None:
    rows = []
    for path in sorted(ROOT.rglob("*")):
        if not path.is_file() or path.name in EXCLUDED_FILES:
            continue
        rel = path.relative_to(ROOT)
        if any(part in EXCLUDED_DIRS for part in rel.parts):
            continue
        if path.suffix in {".pyc", ".pyo", ".db", ".log", ".zip"}:
            continue
        data = path.read_bytes()
        rows.append((hashlib.sha256(data).hexdigest(), len(data), rel.as_posix()))
    total = sum(size for _, size, _ in rows)
    lines = [
        "MIRL-GG 0.1.1 - SHA-256 release manifest",
        "=" * 78,
        "",
        f"Files: {len(rows)}   Bytes: {total:,}",
        "",
        "sha256                                                               bytes  path",
        "-" * 78,
    ]
    lines.extend(f"{digest} {size:>10}  {name}" for digest, size, name in rows)
    lines.extend(["", "Excluded by design: MANIFEST.txt (self-reference), runtime state,",
                  "cache directories, bytecode, databases, logs, archives, virtualenvs, secrets.", ""])
    (ROOT / "MANIFEST.txt").write_text("\n".join(lines), encoding="utf-8")
    print(f"Wrote MANIFEST.txt: {len(rows)} files, {total:,} bytes")

if __name__ == "__main__":
    main()
