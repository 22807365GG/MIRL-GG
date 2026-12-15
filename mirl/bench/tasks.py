"""Benchmark task-pack loading, validation and integrity hashing.

A task pack is a JSON file, versioned and hashed. The hash is recorded in every
benchmark run, so a score can always be traced to the exact task text that produced it
(this is also how you detect "I quietly edited the tests until my favourite model won").
"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from ..util import file_sha256

REQUIRED_TASK_FIELDS = ("id", "class", "prompt", "graders")


class TaskPackError(ValueError):
    pass


def load_task_pack(path: str | Path) -> dict:
    path = Path(path)
    if not path.exists():
        raise TaskPackError(f"task pack not found: {path}")
    with open(path, "r", encoding="utf-8") as fh:
        try:
            pack = json.load(fh)
        except ValueError as exc:
            raise TaskPackError(f"task pack is not valid JSON: {exc}") from exc
    validate(pack)
    pack["_path"] = str(path)
    pack["_sha256"] = file_sha256(path)
    return pack


def validate(pack: dict) -> None:
    if not isinstance(pack, dict) or "tasks" not in pack:
        raise TaskPackError("task pack must be an object with a 'tasks' array")
    ids = set()
    for t in pack["tasks"]:
        for field in REQUIRED_TASK_FIELDS:
            if field not in t:
                raise TaskPackError(f"task {t.get('id', '?')} missing field '{field}'")
        if t["id"] in ids:
            raise TaskPackError(f"duplicate task id '{t['id']}'")
        ids.add(t["id"])
        if not isinstance(t["graders"], list) or not t["graders"]:
            raise TaskPackError(f"task {t['id']} needs at least one grader")
        for g in t["graders"]:
            if "type" not in g:
                raise TaskPackError(f"task {t['id']} has a grader without 'type'")


def tasks_for(pack: dict, classes: list[str] | None = None, task_ids: list[str] | None = None) -> list[dict]:
    out = pack["tasks"]
    if classes:
        out = [t for t in out if t["class"] in classes]
    if task_ids:
        out = [t for t in out if t["id"] in task_ids]
    return out


def classes_in(pack: dict) -> list[str]:
    return sorted({t["class"] for t in pack["tasks"]})


def estimate_pack_requests(pack: dict, n_models: int, repeats: int,
                           classes: list[str] | None = None) -> int:
    return len(tasks_for(pack, classes)) * int(n_models) * int(repeats)
