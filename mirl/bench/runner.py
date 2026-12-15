"""Benchmark runner.

Fairness invariants (all enforced in code, not documented as good intentions):
  * identical system prompt, identical task text, identical max_tokens for every model
  * temperature 0.0, fixed seed where the provider supports it
  * same repeat count per model; incomplete cells are reported, never silently averaged
  * raw outputs persisted, so any score can be re-graded offline
  * resumable: (run_id, pk, task_id, repeat) is a primary key -> a crash costs nothing
"""
from __future__ import annotations

import json
import time
import uuid
from pathlib import Path
from typing import Any

from ..audit import AuditLog
from ..config import Config
from ..errors import ProviderError
from ..providers.openrouter import OpenRouterAdapter
from ..quota import PURPOSE_BENCH, QuotaGovernor
from ..registry import Registry
from ..util import now_iso
from .graders import grade_task
from .tasks import tasks_for

SYSTEM_PROMPT = (
    "You are being evaluated. Answer the user's request exactly as asked. "
    "Be concise. If the task asks for code, return it in a single fenced code block. "
    "If the task asks for JSON, return only the JSON object."
)


class BenchRunner:
    def __init__(self, cfg: Config, registry: Registry, audit: AuditLog,
                 adapters: dict[str, Any], quota: QuotaGovernor):
        self.cfg = cfg
        self.registry = registry
        self.audit = audit
        self.adapters = adapters
        self.quota = quota
        self.raw_dir = cfg.raw_dir / "bench"
        self.raw_dir.mkdir(parents=True, exist_ok=True)

    # ---- selection ----------------------------------------------------- #
    def candidates(self, limit: int | None = None, include_local: bool = False) -> list[dict]:
        limit = limit or int(self.cfg.get("bench.max_models_per_run", 5))
        models = [m for m in self.registry.models(eligible_only=True) if m["active"]]
        remote = [m for m in models if m["provider"] != "ollama"]
        local = [m for m in models if m["provider"] == "ollama"]
        # Prefer models we know least about: maximum information per request spent.
        stats = self.registry.bench_stats()
        remote.sort(key=lambda m: (stats.get(m["pk"], {}).get("__combined__", {}).get("n", 0),
                                  m["model_id"]))
        chosen = remote[:limit]
        if include_local:
            chosen += local[:1]
        return chosen

    # ---- run ----------------------------------------------------------- #
    def run(self, pack: dict, model_pks: list[str] | None = None, *, repeats: int | None = None,
            classes: list[str] | None = None, task_ids: list[str] | None = None,
            allow_code_exec: bool | None = None, run_id: str | None = None,
            dry_run: bool = False) -> dict:
        repeats = int(repeats or self.cfg.get("bench.repeats", 2))
        if allow_code_exec is None:
            allow_code_exec = bool(self.cfg.get("bench.allow_code_exec", False))
        max_tokens = int(self.cfg.get("bench.max_tokens", 320))
        temperature = float(self.cfg.get("bench.temperature", 0.0))
        seed = self.cfg.get("bench.seed", 42)
        spacing = float(self.cfg.get("bench.request_spacing_s", 1.5))
        timeout = float(self.cfg.get("bench.timeout_s", 120))

        tasks = tasks_for(pack, classes, task_ids)
        if model_pks:
            models = [m for m in self.registry.models(eligible_only=True) if m["pk"] in set(model_pks)]
        else:
            models = self.candidates()

        run_id = run_id or f"bench-{uuid.uuid4().hex[:10]}"
        done = self.registry.bench_done(run_id)
        summary: dict[str, Any] = {
            "run_id": run_id, "started": now_iso(), "task_pack_sha256": pack.get("_sha256"),
            "tasks": [t["id"] for t in tasks], "models": [m["pk"] for m in models],
            "repeats": repeats, "dry_run": dry_run,
            "planned_requests": len(tasks) * len(models) * repeats, "made": 0, "skipped": 0,
            "failed": 0, "quota_exhausted": False, "cells": [],
        }
        if dry_run:
            summary["finished"] = now_iso()
            return summary

        self.audit.write("bench_start", run_id=run_id, models=summary["models"],
                         tasks=len(tasks), repeats=repeats, planned=summary["planned_requests"])

        for model in models:
            provider = model["provider"]
            adapter = self.adapters.get(provider)
            if adapter is None:
                continue
            for task in tasks:
                for rep in range(repeats):
                    key = (model["pk"], task["id"], rep)
                    if key in done:
                        summary["skipped"] += 1
                        continue
                    if not self._context_fits(model, task):
                        self._persist(run_id, model, task, rep, ok=False, score=0.0,
                                      error_kind="context_too_small", latency=None, raw=None,
                                      detail=f"ctx {model['context_length']} < task need")
                        summary["skipped"] += 1
                        continue
                    try:
                        self.quota.acquire(provider, purpose=PURPOSE_BENCH)
                    except ProviderError as exc:
                        summary["quota_exhausted"] = True
                        self.audit.write("bench_quota_stop", provider=provider, detail=str(exc))
                        summary["finished"] = now_iso()
                        summary["completed"] = False
                        return summary

                    messages = [
                        {"role": "system", "content": SYSTEM_PROMPT},
                        {"role": "user", "content": task["prompt"]},
                    ]
                    kwargs: dict[str, Any] = {
                        "max_tokens": int(task.get("max_tokens", max_tokens)),
                        "temperature": temperature, "seed": seed, "timeout": timeout,
                    }
                    if isinstance(adapter, OpenRouterAdapter):
                        kwargs["allow_ids"] = set()
                    if task.get("tools"):
                        kwargs["tools"] = task["tools"]
                    try:
                        res = adapter.chat(model["model_id"], messages, **kwargs)
                    except ProviderError as exc:
                        self._persist(run_id, model, task, rep, ok=False, score=0.0,
                                      error_kind=exc.kind, latency=None, raw=None, detail=str(exc)[:400])
                        summary["failed"] += 1
                        summary["made"] += 1
                        self.audit.write("bench_cell_error", pk=model["pk"], task=task["id"],
                                         kind=exc.kind)
                        continue
                    grade = grade_task(task, res.text, res.tool_calls,
                                       allow_code_exec=allow_code_exec)
                    raw_path = self._save_raw(run_id, model, task, rep, res, grade)
                    self._persist(run_id, model, task, rep, ok=grade["ok"], score=grade["score"],
                                  error_kind=None, latency=res.latency_ms,
                                  prompt_tokens=res.prompt_tokens,
                                  completion_tokens=res.completion_tokens,
                                  raw_path=str(raw_path), detail=grade["detail"])
                    summary["made"] += 1
                    summary["cells"].append({
                        "pk": model["pk"], "task": task["id"], "class": task["class"],
                        "repeat": rep, "ok": grade["ok"], "score": round(grade["score"], 3),
                        "latency_ms": round(res.latency_ms, 1),
                    })
                    done.add(key)
                    if spacing:
                        time.sleep(spacing)

        summary["finished"] = now_iso()
        summary["completed"] = True
        self.audit.write("bench_finish", run_id=run_id, made=summary["made"],
                         failed=summary["failed"], skipped=summary["skipped"])
        return summary

    # ---- helpers ------------------------------------------------------- #
    def _context_fits(self, model: dict, task: dict) -> bool:
        ctx = model.get("context_length") or 0
        if not ctx:
            return True
        need = int(task.get("est_prompt_tokens", 0)) + int(task.get("max_tokens", 320)) + \
            int(self.cfg.get("routing.min_context_headroom", 512))
        if task.get("class") == "long_context":
            from ..classify import estimate_tokens
            need = estimate_tokens(task["prompt"]) + int(task.get("max_tokens", 320)) + 512
        return ctx >= need

    def _save_raw(self, run_id: str, model: dict, task: dict, rep: int,
                  res: Any, grade: dict) -> Path:
        safe = model["pk"].replace(":", "__").replace("/", "_")
        path = self.raw_dir / f"{run_id}__{safe}__{task['id']}__r{rep}.json"
        payload = {
            "run_id": run_id, "pk": model["pk"], "task_id": task["id"], "repeat": rep,
            "output": res.text, "tool_calls": res.tool_calls,
            "prompt_tokens": res.prompt_tokens, "completion_tokens": res.completion_tokens,
            "latency_ms": res.latency_ms, "finish_reason": res.finish_reason,
            "grader": grade, "ts": now_iso(),
        }
        path.write_text(json.dumps(payload, indent=2, default=str), encoding="utf-8")
        return path

    def _persist(self, run_id: str, model: dict, task: dict, rep: int, *, ok: bool, score: float,
                 error_kind: str | None, latency: float | None, raw: Any = None,
                 raw_path: str | None = None,
                 detail: str = "", prompt_tokens: int | None = None,
                 completion_tokens: int | None = None) -> None:
        self.registry.bench_record({
            "run_id": run_id, "pk": model["pk"], "task_id": task["id"],
            "task_class": task["class"], "repeat_idx": rep, "ok": ok, "score": score,
            "latency_ms": latency, "prompt_tokens": prompt_tokens,
            "completion_tokens": completion_tokens, "error_kind": error_kind,
            "raw_path": raw_path or (str(raw) if raw else None),
        })
        self.audit.write("bench_cell", run_id=run_id, pk=model["pk"], task=task["id"],
                         repeat=rep, ok=ok, score=round(score, 3), error_kind=error_kind,
                         detail=detail[:300])
