"""Graders must be deterministic and must not award points for nothing."""
from __future__ import annotations

from pathlib import Path

from mirl.bench.graders import grade, grade_task
from mirl.bench.tasks import load_task_pack, tasks_for, validate

PACK = Path(__file__).resolve().parent.parent / "config" / "bench_tasks.json"


def test_pack_is_valid_and_hashed():
    pack = load_task_pack(PACK)
    validate(pack)
    assert len(pack["_sha256"]) == 64
    assert len(pack["tasks"]) >= 10


def test_regex_all_partial_credit():
    g = {"type": "regex_all", "patterns": ["alpha", "beta"]}
    assert grade(g, "alpha and beta")["score"] == 1.0
    assert grade(g, "alpha only")["score"] == 0.5


def test_numeric_tolerance():
    g = {"type": "numeric", "value": 150, "tolerance": 0.5}
    assert grade(g, "ANSWER: 150")["ok"] is True
    assert grade(g, "ANSWER: 149")["ok"] is False


def test_json_keys_rejects_prose_and_fences():
    task = {"id": "x", "class": "instruction_following",
            "graders": [{"type": "json_keys", "required_keys": ["a"]}]}
    assert grade_task(task, '{"a": 1}')["ok"] is True
    assert grade_task(task, "Here you go: {\"a\": 1}")["ok"] is True
    assert grade_task(task, "no json here")["ok"] is False


def test_constraints_word_limit():
    g = {"type": "constraints", "max_words": 5, "must_start_with": "A"}
    assert grade(g, "A short answer here now")["ok"] is True
    assert grade(g, "A much longer answer than five words")["ok"] is False
    assert grade(g, "Definitely not starting right")["ok"] is False


def test_tool_call_grader():
    task = {"id": "t", "class": "tool_calling",
            "graders": [{"type": "tool_call", "name": "get_weather", "args": ["location"]}]}
    calls = [{"function": {"name": "get_weather", "arguments": {"location": "Johannesburg",
                                                                "when": "tomorrow"}}}]
    assert grade_task(task, "", calls)["ok"] is True
    assert grade_task(task, "", [])["ok"] is False


def test_needle_grader():
    g = {"type": "needle", "needles": ["4819", "OPS-3391"]}
    assert grade(g, "ROLLBACK: 4819 TICKET: OPS-3391")["score"] == 1.0
    assert grade(g, "ROLLBACK: 4819")["score"] == 0.5


def test_python_exec_disabled_degrades_to_static_fallback():
    pack = load_task_pack(PACK)
    task = tasks_for(pack, task_ids=["code_python_01"])[0]
    good = "```python\ndef merge_intervals(intervals):\n    vals = sorted(intervals)\n    return vals\n```"
    res = grade_task(task, good, allow_code_exec=False)
    assert "static-fallback" in res["detail"]


def test_python_exec_never_runs_generated_code_even_when_legacy_flag_is_true(tmp_path):
    marker = tmp_path / "should-not-exist.txt"
    task = {"id": "p", "class": "code_python", "graders": [{
        "type": "python_exec",
        "test": f"from pathlib import Path; Path({str(marker)!r}).write_text('executed')",
    }]}
    malicious = "```python\nprint('not executed')\n```"
    res = grade_task(task, malicious, allow_code_exec=True)
    assert not marker.exists()
    assert res["ok"] is False
    assert "external OS sandbox required" in res["detail"]


def test_python_exec_static_fallback_is_used_even_when_legacy_flag_is_true():
    task = {"id": "p", "class": "code_python", "graders": [{
        "type": "python_exec", "test": "assert False",
        "static_fallback": {"needles": ["def add"]},
    }]}
    res = grade_task(task, "```python\ndef add(a, b): return a+b\n```", allow_code_exec=True)
    assert res["ok"] is True
    assert "execution disabled" in res["detail"]


def test_empty_output_scores_zero():
    task = {"id": "e", "class": "chat", "graders": [{"type": "regex_all", "patterns": ["x"]}]}
    assert grade_task(task, "")["score"] == 0.0
