"""Scoring: shrinkage, reliability weighting, exploration bonus, confidence intervals."""
from __future__ import annotations

from mirl.bench.score import compute, ranking_confidence
from tests.helpers import add_bench, add_model, make_system


def test_untested_model_ranks_below_a_measured_good_model(tmp_path):
    system = make_system(tmp_path, adapters={})
    add_model(system, "openrouter:tried/model:free")
    add_model(system, "openrouter:untested/model:free")
    add_bench(system, "openrouter:tried/model:free", "chat", [0.9, 0.85, 0.88])
    rows = compute(system.registry, system.cfg, task_class="chat")
    by_pk = {r["pk"]: r for r in rows}
    tried = by_pk["openrouter:tried/model:free"]
    untested = by_pk["openrouter:untested/model:free"]
    assert tried["quality"] > untested["quality"]
    assert tried["utility"] > untested["utility"]
    assert untested["n_samples"] == 0


def test_shrinkage_pulls_small_samples_toward_prior(tmp_path):
    system = make_system(tmp_path, adapters={})
    add_model(system, "openrouter:lucky/model:free")
    add_model(system, "openrouter:solid/model:free")
    add_bench(system, "openrouter:lucky/model:free", "chat", [1.0])          # n=1 perfect
    add_bench(system, "openrouter:solid/model:free", "chat", [0.8] * 6)      # n=6 solid
    rows = {r["pk"]: r for r in compute(system.registry, system.cfg, task_class="chat")}
    lucky, solid = rows["openrouter:lucky/model:free"], rows["openrouter:solid/model:free"]
    # A single perfect sample may still have a marginally higher posterior mean, but the
    # selection utility (which prices in uncertainty) must prefer the measured model.
    assert solid["utility"] > lucky["utility"]
    assert solid["provisional"] is False and lucky["provisional"] is True


def test_failing_model_gets_low_reliability(tmp_path):
    system = make_system(tmp_path, adapters={})
    add_model(system, "openrouter:flaky/model:free")
    add_model(system, "openrouter:stable/model:free")
    add_bench(system, "openrouter:flaky/model:free", "chat", [0.0, 0.0, 0.0])
    add_bench(system, "openrouter:stable/model:free", "chat", [0.7, 0.7, 0.7])
    rows = {r["pk"]: r for r in compute(system.registry, system.cfg, task_class="chat")}
    assert rows["openrouter:stable/model:free"]["reliability"] > \
        rows["openrouter:flaky/model:free"]["reliability"]


def test_task_specific_scores_are_separate(tmp_path):
    system = make_system(tmp_path, adapters={})
    add_model(system, "openrouter:code/model:free")
    add_bench(system, "openrouter:code/model:free", "code_python", [0.95, 0.9])
    add_bench(system, "openrouter:code/model:free", "chat", [0.2, 0.2])
    code = compute(system.registry, system.cfg, task_class="code_python")[0]
    chat = compute(system.registry, system.cfg, task_class="chat")[0]
    assert code["quality"] > chat["quality"]


def test_local_model_is_penalised_but_ranked(tmp_path):
    system = make_system(tmp_path, adapters={})
    add_model(system, "ollama:heretic-obliterated:standalone", ctx=4096)
    add_model(system, "openrouter:vendor/model:free")
    rows = {r["pk"]: r for r in compute(system.registry, system.cfg, task_class="chat")}
    local, cloud = rows["ollama:heretic-obliterated:standalone"], rows["openrouter:vendor/model:free"]
    assert local["composite"] < cloud["composite"]


def test_confidence_interval_needs_samples(tmp_path):
    system = make_system(tmp_path, adapters={})
    add_model(system, "openrouter:x/model:free")
    add_bench(system, "openrouter:x/model:free", "chat", [0.5, 0.6, 0.7])
    ci = ranking_confidence(system.registry, "openrouter:x/model:free", "chat")
    assert ci["n"] == 3 and ci["ci95"][0] <= ci["mean"] <= ci["ci95"][1]


def test_external_prior_used_only_as_a_prior(tmp_path):
    system = make_system(tmp_path, adapters={})
    add_model(system, "openrouter:vendor/glm:free")
    system.registry.import_external_score("arena_manual", "vendor/glm", "overall", 0.9, "manual")
    rows = compute(system.registry, system.cfg, task_class="chat")
    row = rows[0]
    assert row["external_prior"] == 0.9
    assert row["n_samples"] == 0            # prior is not a measurement
    assert row["quality"] == 0.9


def test_uptime_telemetry_lowers_reliability(tmp_path):
    system = make_system(tmp_path, adapters={})
    add_model(system, "openrouter:flaky-endpoint/model:free")
    add_model(system, "openrouter:healthy-endpoint/model:free")
    system.registry.set_uptime("openrouter:flaky-endpoint/model:free", 16.7)
    system.registry.set_uptime("openrouter:healthy-endpoint/model:free", 100.0)
    rows = {r["pk"]: r for r in compute(system.registry, system.cfg, task_class="chat")}
    assert rows["openrouter:healthy-endpoint/model:free"]["reliability"] > \
        rows["openrouter:flaky-endpoint/model:free"]["reliability"]
