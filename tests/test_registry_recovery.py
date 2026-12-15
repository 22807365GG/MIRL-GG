"""Persistence, resume-after-crash, backup/restore and recovery."""
from __future__ import annotations

from pathlib import Path

from mirl.bench.runner import BenchRunner
from mirl.bench.tasks import load_task_pack
from mirl.system import build_system
from tests.helpers import FakeAdapter, add_model, make_system

PACK = Path(__file__).resolve().parent.parent / "config" / "bench_tasks.json"
FREE_A = "openrouter:alpha/model:free"


def test_bench_run_is_resumable(tmp_path):
    orouter = FakeAdapter("openrouter", script=[("ok", "{}")] * 100)
    system = make_system(tmp_path, adapters={"openrouter": orouter},
                         overrides={"providers": {"openrouter": {"daily_request_budget": 500,
                                                                 "per_minute": 6000}},
                                    "bench": {"request_spacing_s": 0}})
    add_model(system, FREE_A)
    pack = load_task_pack(PACK)
    runner = system.bench_runner()
    first = runner.run(pack, [FREE_A], repeats=1, task_ids=["instruction_json_01"],
                       run_id="run-A")
    assert first["made"] == 1
    before = len(orouter.calls)
    second = runner.run(pack, [FREE_A], repeats=1, task_ids=["instruction_json_01"],
                        run_id="run-A")
    assert second["made"] == 0 and second["skipped"] == 1
    assert len(orouter.calls) == before, "resume must not re-spend quota"


def test_bench_stops_when_quota_is_exhausted(tmp_path):
    orouter = FakeAdapter("openrouter", script=[("ok", "{}")] * 100)
    system = make_system(tmp_path, adapters={"openrouter": orouter},
                         overrides={"providers": {"openrouter": {"daily_request_budget": 4,
                                                                 "per_minute": 6000}},
                                    "quota": {"route_reserve_ratio": 0.0,
                                              "max_bench_requests_per_day": 1},
                                    "bench": {"request_spacing_s": 0}})
    add_model(system, FREE_A)
    pack = load_task_pack(PACK)
    summary = system.bench_runner().run(pack, [FREE_A], repeats=1,
                                        task_ids=["instruction_json_01", "instruction_brevity_01"])
    assert summary["quota_exhausted"] is True
    assert summary["completed"] is False
    assert summary["made"] == 1


def test_database_backup_and_restore(tmp_path):
    system = make_system(tmp_path, adapters={})
    add_model(system, FREE_A)
    dest = Path(tmp_path) / "backups" / "snapshot.db"
    system.registry.backup_to(dest)
    assert dest.exists()
    system.registry.close()

    restored_home = Path(tmp_path) / "restored"
    restored_home.mkdir()
    import shutil
    shutil.copyfile(dest, restored_home / "mirl.db")
    shutil.copyfile(Path(tmp_path) / "config.json", restored_home / "config.json")
    system2 = build_system(restored_home, adapters={})
    assert [m["pk"] for m in system2.registry.models()] == [FREE_A]


def test_recover_clears_state_for_inactive_models(tmp_path):
    system = make_system(tmp_path, adapters={})
    add_model(system, FREE_A)
    system.registry.update_state(FREE_A, cooldown_until=9_999_999_999.0, consecutive_fail=5)
    system.registry.mark_missing("openrouter", set())        # model disappeared upstream
    rec = system.recover()
    assert any("reset state" in n for n in rec["notes"])
    assert system.registry.state(FREE_A)["cooldown_until"] == 0


def test_recovery_after_process_restart_keeps_scores(tmp_path):
    orouter = FakeAdapter("openrouter", script=[("ok", '{"a": 1}')] * 10)
    system = make_system(tmp_path, adapters={"openrouter": orouter},
                         overrides={"providers": {"openrouter": {"daily_request_budget": 100}},
                                    "bench": {"request_spacing_s": 0}})
    add_model(system, FREE_A)
    pack = load_task_pack(PACK)
    system.bench_runner().run(pack, [FREE_A], repeats=1, task_ids=["instruction_json_01"])
    system.registry.close()

    orouter2 = FakeAdapter("openrouter", script=[("ok", '{"a": 1}')] * 10)
    system2 = build_system(tmp_path, adapters={"openrouter": orouter2})
    rows = system2.registry.bench_rows(pk=FREE_A)
    assert len(rows) == 1 and rows[0]["score"] > 0
