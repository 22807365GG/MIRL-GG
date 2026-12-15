"""Deterministic graders.

Design decision: **no LLM-as-judge.** An LLM judge would (a) consume the same scarce
free quota, (b) introduce the judge's own biases, and (c) make scores non-reproducible.
Every grade here is a pure function of (task, output), so a competitor cannot "win"
by flattering a referee.

Model-generated code is never executed by MIRL. Python-code tasks use static graders only.
A subprocess timeout and stripped environment are not a security sandbox, so there is no
`--allow-code-exec` escape hatch in this release.
"""
from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

FENCE = re.compile(r"```(?:python|ps1|powershell|json)?\s*(.*?)```", re.S | re.I)


def extract_code(text: str, lang: str | None = None) -> str:
    if not text:
        return ""
    pat = FENCE if lang is None else re.compile(rf"```{lang}\s*(.*?)```", re.S | re.I)
    blocks = pat.findall(text)
    if blocks:
        return max(blocks, key=len).strip()
    return text.strip()


def extract_json(text: str) -> Any:
    if not text:
        return None
    block = extract_code(text, "json")
    for candidate in (block, text):
        candidate = candidate.strip()
        start = candidate.find("{")
        end = candidate.rfind("}")
        if start >= 0 and end > start:
            try:
                return json.loads(candidate[start:end + 1])
            except ValueError:
                continue
    return None


def _norm(s: str) -> str:
    return re.sub(r"\s+", " ", (s or "").lower()).strip()


# --------------------------------------------------------------------------- #
# Individual graders: each returns (ok, score, detail)
# --------------------------------------------------------------------------- #

def g_regex_all(g: dict, output: str, tool_calls: list[dict], ctx: dict) -> tuple[bool, float, str]:
    pats = g.get("patterns") or []
    flags = re.I if g.get("ignore_case", True) else 0
    hits = [bool(re.search(p, output or "", flags)) for p in pats]
    score = sum(hits) / len(pats) if pats else 0.0
    missing = [p for p, h in zip(pats, hits) if not h]
    return (all(hits), score, f"matched {sum(hits)}/{len(pats)}" + (f"; missing={missing}" if missing else ""))


def g_regex_any(g: dict, output: str, tool_calls: list[dict], ctx: dict) -> tuple[bool, float, str]:
    pats = g.get("patterns") or []
    flags = re.I if g.get("ignore_case", True) else 0
    hit = next((p for p in pats if re.search(p, output or "", flags)), None)
    return (hit is not None, 1.0 if hit else 0.0, f"hit={hit}")


def g_numeric(g: dict, output: str, tool_calls: list[dict], ctx: dict) -> tuple[bool, float, str]:
    target = float(g["value"])
    tol = float(g.get("tolerance", 0.0))
    nums = [float(x.replace(",", "")) for x in re.findall(r"-?\d+(?:[.,]\d+)*", output or "")]
    ok = any(abs(n - target) <= tol for n in nums)
    return (abs(nums[-1] - target) <= tol if nums else False, 1.0 if ok else 0.0,
            f"target={target} tol={tol} found={nums[-5:]}")


def g_json_keys(g: dict, output: str, tool_calls: list[dict], ctx: dict) -> tuple[bool, float, str]:
    obj = extract_json(output)
    if not isinstance(obj, dict):
        return False, 0.0, "no JSON object found"
    required = g.get("required_keys") or []
    present = [k for k in required if k in obj]
    expected = g.get("expect") or {}
    exp_ok = all(str(obj.get(k)).lower() == str(v).lower() for k, v in expected.items())
    score = (len(present) / len(required) if required else 1.0) * (1.0 if exp_ok else 0.5)
    return (bool(present == required and exp_ok), score,
            f"keys={present}/{required} expect_ok={exp_ok}")


def g_constraints(g: dict, output: str, tool_calls: list[dict], ctx: dict) -> tuple[bool, float, str]:
    checks: list[bool] = []
    detail: list[str] = []
    text = output or ""
    if "max_words" in g:
        wc = len(re.findall(r"\S+", text))
        checks.append(wc <= int(g["max_words"]))
        detail.append(f"words={wc}<={g['max_words']}")
    if "min_words" in g:
        wc = wc if "max_words" in g else len(re.findall(r"\S+", text))
        checks.append(wc >= int(g["min_words"]))
        detail.append(f"words={wc}>={g['min_words']}")
    for s in g.get("must_include") or []:
        checks.append(_norm(s) in _norm(text))
        detail.append(f"include:{s}")
    for s in g.get("must_not_include") or []:
        checks.append(_norm(s) not in _norm(text))
        detail.append(f"exclude:{s}")
    if g.get("must_start_with"):
        checks.append(_norm(text).startswith(_norm(g["must_start_with"])))
        detail.append("prefix")
    if not checks:
        return True, 1.0, "no constraints"
    return all(checks), sum(checks) / len(checks), ",".join(detail)


def g_tool_call(g: dict, output: str, tool_calls: list[dict], ctx: dict) -> tuple[bool, float, str]:
    want = g.get("name")
    required_args = g.get("args") or []
    if not tool_calls:
        return False, 0.0, "no tool_calls emitted"
    for tc in tool_calls:
        fn = (tc.get("function") or {})
        name = fn.get("name") or tc.get("name")
        args = fn.get("arguments") or tc.get("arguments") or {}
        if isinstance(args, str):
            try:
                args = json.loads(args)
            except ValueError:
                args = {}
        if name == want and all(a in args for a in required_args):
            return True, 1.0, f"tool={name} args_ok"
    names = [(tc.get("function") or {}).get("name") for tc in tool_calls]
    return False, 0.0, f"tool calls {names} did not match {want}/{required_args}"


def g_static_code(g: dict, output: str, tool_calls: list[dict], ctx: dict) -> tuple[bool, float, str]:
    """Fallback when code execution is disabled: structural checks on the snippet."""
    code = extract_code(output, g.get("lang", "python"))
    if not code:
        return False, 0.0, "no code block"
    checks = []
    for p in g.get("code_patterns") or []:
        checks.append(bool(re.search(p, code, re.M)))
    checks.append(bool(code.strip()))
    if g.get("min_lines"):
        checks.append(len(code.splitlines()) >= int(g["min_lines"]))
    return all(checks), sum(checks) / len(checks), f"static checks {sum(checks)}/{len(checks)}"


def g_needle(g: dict, output: str, tool_calls: list[dict], ctx: dict) -> tuple[bool, float, str]:
    needles = g.get("needles") or ([g["needle"]] if g.get("needle") else [])
    if not needles:
        return False, 0.0, "no needle configured"
    hits = [_norm(n) in _norm(output) for n in needles]
    return all(hits), sum(hits) / len(hits), f"needles {sum(hits)}/{len(hits)}"


def g_python_exec(g: dict, output: str, tool_calls: list[dict], ctx: dict) -> tuple[bool, float, str]:
    """Legacy grader identifier retained for compatibility; never executes code."""
    return False, 0.0, "execution disabled: external OS sandbox required"


GRADERS = {
    "regex_all": g_regex_all,
    "regex_any": g_regex_any,
    "numeric": g_numeric,
    "json_keys": g_json_keys,
    "constraints": g_constraints,
    "tool_call": g_tool_call,
    "static_code": g_static_code,
    "python_exec": g_python_exec,
    "needle": g_needle,
}


def grade(grader: dict, output: str, tool_calls: list[dict] | None = None,
          *, allow_code_exec: bool = False) -> dict:
    gtype = grader.get("type")
    fn = GRADERS.get(gtype)
    if fn is None:
        return {"ok": False, "score": 0.0, "detail": f"unknown grader '{gtype}'", "skipped": True}
    if gtype == "python_exec":
        # Do not execute model-generated code in the MIRL process environment.
        static = grader.get("static_fallback") or {}
        if static:
            ok, score, detail = g_static_code(static, output, tool_calls or [], {})
            return {"ok": ok, "score": score,
                    "detail": "static-fallback (execution disabled): " + detail}
        return {"ok": False, "score": 0.0,
                "detail": "execution disabled: external OS sandbox required", "skipped": False}
    ok, score, detail = fn(grader, output, tool_calls or [], {})
    return {"ok": bool(ok), "score": float(max(0.0, min(1.0, score))), "detail": detail}


def grade_task(task: dict, output: str, tool_calls: list[dict] | None = None,
               *, allow_code_exec: bool = False) -> dict:
    """A task passes only if all its graders pass; score is the mean of grader scores."""
    results = [grade(g, output, tool_calls, allow_code_exec=allow_code_exec)
               for g in task.get("graders", [])]
    if not results:
        return {"ok": False, "score": 0.0, "detail": "task has no graders", "graders": []}
    graded = [r for r in results if not r.get("skipped")]
    if not graded:
        return {"ok": False, "score": 0.0, "detail": "all graders skipped", "graders": results}
    ok = all(r["ok"] for r in graded)
    score = sum(r["score"] for r in graded) / len(graded)
    return {"ok": ok, "score": score, "detail": "; ".join(r["detail"] for r in graded)[:600],
            "graders": results}
