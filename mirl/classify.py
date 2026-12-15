"""Task classification.

Honest framing: this is a *heuristic* pre-router, not a model. It exists so that a
task class can be chosen without spending a request (a classifier model call would
itself cost quota - a bad trade when the whole daily budget is 50 requests).

It is deliberately transparent: it returns the signals that fired, so a wrong
routing decision can be explained and corrected with an explicit alias
(`mirl:code_python` in the `model` field of a request).
"""
from __future__ import annotations

import re
from typing import Any

CLASSES = (
    "complex_reasoning", "code_python", "code_powershell", "debug",
    "long_context", "tool_calling", "instruction_following", "chat",
)

# Ordered: first match wins on equal score, ties broken by listed priority.
_SIGNALS: list[tuple[str, re.Pattern[str], float]] = [
    ("long_context", re.compile(r"(?i)\b(document|article|transcript|paper|report|spec|"
                               r"summari[sz]e|extract from|attached|the following text|"
                               r"長|long[- ]context)\b"), 1.2),
    ("code_powershell", re.compile(r"(?i)(powershell|\bps1\b|get-childitem|invoke-webrequest|"
                                   r"write-error|param\s*\(|\$psversiontable|cmdlet|win32_|"
                                   r"set-executionpolicy)"), 2.0),
    ("code_python", re.compile(r"(?i)(python|\bdef \b|pytest|pandas|numpy|asyncio|"
                               r"\.py\b|venv|pip install|type hints?)"), 1.6),
    ("debug", re.compile(r"(?i)(traceback|stack ?trace|exception|segfault|why (does|is) .*(fail|"
                         r"error|broken)|fix (this|the) (bug|error)|regression|"
                         r"intermittent|flaky|\berror\b)"), 1.4),
    ("tool_calling", re.compile(r"(?i)(tool[_ ]?call|function call|json schema|arguments?:|"
                                r"call the .* tool|mcp|tool_choice)"), 1.8),
    ("instruction_following", re.compile(r"(?i)(exactly \d+|do not (use|mention)|"
                                         r"respond only with|bullet points?|"
                                         r"in (under|at most|no more than) \d+ words|"
                                         r"format as|schema)"), 1.1),
    ("complex_reasoning", re.compile(r"(?i)(prove|derive|trade-?offs?|design (a|the)|architecture|"
                                     r"why (would|should)|compare and contrast|"
                                     r"step[- ]by[- ]step plan|root cause analysis|"
                                     r"mathematical|probability|algorithm)"), 1.3),
]

_CODE_FENCE = re.compile(r"```")
_TOOLS_HINT = re.compile(r"(?i)\b(tool|function)\b.*\b(call|invoke|use)\b")


def estimate_tokens(text: str) -> int:
    """Rough: ~4 chars/token for English; CJK and code run hotter, so bias up."""
    if not text:
        return 0
    return max(1, int(len(text) / 3.6))


def classify(messages: list[dict] | str, *, context_limit_hint: int | None = None) -> dict:
    if isinstance(messages, str):
        text = messages
    else:
        # Weight the last user turn highest: that is what the request is *about*.
        parts = []
        for m in messages:
            if not isinstance(m, dict):
                continue
            content = m.get("content")
            if isinstance(content, list):
                content = " ".join(str(c.get("text", "")) for c in content if isinstance(c, dict))
            role = m.get("role", "")
            weight = 2 if role == "user" else 1
            parts.append(f"{(content or '')} " * weight)
        text = " ".join(parts)

    est_tokens = estimate_tokens(text)
    scores: dict[str, float] = {c: 0.0 for c in CLASSES}
    hits: dict[str, list[str]] = {}
    for cls, pat, weight in _SIGNALS:
        for m in pat.finditer(text):
            scores[cls] += weight
            hits.setdefault(cls, []).append(m.group(0).lower())

    needs_tools = bool(_TOOLS_HINT.search(text))
    if needs_tools:
        scores["tool_calling"] += 2.0
        hits.setdefault("tool_calling", []).append("tools-mentioned")

    # Size-based overrides: a 3k-token prompt cannot be served by a 4096-ctx local
    # model with any headroom, and is *by definition* a long-context task.
    if est_tokens >= 2800:
        scores["long_context"] += 2.5
        hits.setdefault("long_context", []).append(f"prompt_tokens~{est_tokens}")
    if _CODE_FENCE.search(text) and scores["code_python"] > 0:
        scores["code_python"] += 0.4

    best = max(scores.items(), key=lambda kv: (kv[1], -CLASSES.index(kv[0])))
    task_class = best[0] if best[1] > 0 else "chat"
    total = sum(scores.values()) or 1.0
    confidence = round(min(1.0, scores[task_class] / total), 3) if best[1] > 0 else 0.25

    requirements = {
        "min_context": 0,
        "needs_tools": needs_tools or task_class == "tool_calling",
    }
    if task_class == "long_context":
        requirements["min_context"] = max(est_tokens + int(est_tokens * 0.5), 8192)
    elif est_tokens > 1500:
        requirements["min_context"] = est_tokens + 1024

    return {
        "task_class": task_class,
        "confidence": confidence,
        "est_prompt_tokens": est_tokens,
        "needs_tools": requirements["needs_tools"],
        "min_context": requirements["min_context"],
        "signals": {k: sorted(set(v))[:6] for k, v in hits.items()},
        "all_scores": {k: round(v, 2) for k, v in scores.items() if v},
    }


def parse_model_alias(model: str) -> dict[str, Any] | None:
    """`mirl:<class>` / `mirl:auto` / `mirl:local` -> routing intent."""
    if not isinstance(model, str) or not model.startswith("mirl:"):
        return None
    tail = model.split(":", 1)[1].strip().lower()
    if tail in ("", "auto"):
        return {"force_class": None, "local_only": False, "auto": True}
    if tail in ("local", "local_only"):
        return {"force_class": None, "local_only": True, "auto": True}
    if tail in CLASSES:
        return {"force_class": tail, "local_only": False, "auto": True}
    return {"force_class": None, "local_only": False, "auto": True, "unknown_alias": tail}
