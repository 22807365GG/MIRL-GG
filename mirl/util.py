"""Small, dependency-free helpers shared across MIRL.

Nothing in this module may log or return an un-redacted secret.
"""
from __future__ import annotations

import json
import os
import random
import re
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable

# --------------------------------------------------------------------------- #
# Secret handling
# --------------------------------------------------------------------------- #

_SECRET_VALUES: set[str] = set()

# Defence in depth: even secrets we never registered get scrubbed.
_GENERIC_PATTERNS = [
    re.compile(r"\bsk-[A-Za-z0-9_\-]{12,}"),
    re.compile(r"\bsk-or-v1-[A-Za-z0-9_\-]{12,}"),
    re.compile(r"(?i)\b(bearer)\s+[A-Za-z0-9_\-\.=]{12,}"),
    re.compile(r"(?i)\b(api[-_]?key\"?\s*[:=]\s*\"?)[A-Za-z0-9_\-]{12,}"),
]

REDACTED = "***REDACTED***"


def register_secret(value: str | None) -> None:
    """Register a secret value so that it is scrubbed from every log line."""
    if value and len(value) >= 8:
        _SECRET_VALUES.add(value)


def redact(text: str) -> str:
    if text is None:
        return ""
    out = str(text)
    for secret in sorted(_SECRET_VALUES, key=len, reverse=True):
        if secret and secret in out:
            out = out.replace(secret, REDACTED)
    for pat in _GENERIC_PATTERNS:
        out = pat.sub(lambda m: (m.group(1) + " " + REDACTED) if m.groups() else REDACTED, out)
    return out


def redact_obj(obj: Any) -> Any:
    """Recursively redact strings inside dicts/lists (for audit payloads)."""
    if isinstance(obj, str):
        return redact(obj)
    if isinstance(obj, dict):
        return {k: (REDACTED if _is_sensitive_key(k) else redact_obj(v)) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [redact_obj(v) for v in obj]
    return obj


_SENSITIVE_KEYS = {"authorization", "api_key", "apikey", "token", "x-api-key", "secret", "password"}


def _is_sensitive_key(key: str) -> bool:
    return str(key).strip().lower() in _SENSITIVE_KEYS


# --------------------------------------------------------------------------- #
# Time
# --------------------------------------------------------------------------- #

def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def utc_day(ts: float | None = None) -> str:
    """OpenRouter free-model quota resets at 00:00 UTC -> key ledgers by this."""
    return datetime.fromtimestamp(ts if ts is not None else time.time(), timezone.utc).strftime("%Y-%m-%d")


# --------------------------------------------------------------------------- #
# Files
# --------------------------------------------------------------------------- #

def atomic_write_json(path: str | Path, obj: Any) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=path.name, suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(obj, fh, indent=2, sort_keys=True, default=str)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


def read_json(path: str | Path, default: Any = None) -> Any:
    try:
        with open(path, "r", encoding="utf-8") as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return default


def deep_merge(base: dict, override: dict) -> dict:
    """Config merge: override wins, nested dicts merged, lists replaced."""
    out = dict(base)
    for k, v in (override or {}).items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = deep_merge(out[k], v)
        else:
            out[k] = v
    return out


# --------------------------------------------------------------------------- #
# Numbers
# --------------------------------------------------------------------------- #

def as_float(value: Any) -> float | None:
    """Parse OpenRouter price strings. Returns None for 'unparseable' (=> UNKNOWN)."""
    if value is None:
        return None
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, str):
        try:
            return float(value.strip())
        except ValueError:
            return None
    return None


def clamp(x: float, lo: float = 0.0, hi: float = 1.0) -> float:
    return max(lo, min(hi, x))


def ewma(prev: float | None, sample: float, alpha: float = 0.3) -> float:
    if prev is None:
        return float(sample)
    return alpha * float(sample) + (1.0 - alpha) * float(prev)


def bootstrap_ci(samples: Iterable[float], iters: int = 500, alpha: float = 0.05,
                 seed: int = 1234) -> tuple[float, float, float]:
    """Percentile bootstrap CI for the mean. Deterministic for a fixed seed."""
    vals = [float(x) for x in samples]
    if not vals:
        return (0.0, 0.0, 0.0)
    rng = random.Random(seed)
    means = []
    n = len(vals)
    for _ in range(iters):
        means.append(sum(vals[rng.randrange(n)] for _ in range(n)) / n)
    means.sort()
    lo = means[int((alpha / 2) * iters)]
    hi = means[min(iters - 1, int((1 - alpha / 2) * iters))]
    return (sum(vals) / n, lo, hi)


def file_sha256(path: str | Path) -> str:
    import hashlib
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()
