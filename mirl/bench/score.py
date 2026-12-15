"""Scoring and ranking.

Three deliberate choices:

1. **Shrinkage instead of raw means.** With 2-3 samples, a model that got lucky once would
   dominate a plain average. We shrink each model's mean toward a class prior with weight
   k = bench.min_samples_for_rank:  score_hat = (n*mean + k*prior) / (n + k).
   A model with no data sits at the prior; it does not sit at the top.

2. **Reliability is measured, not assumed.** Success rate under real calls (registry
   state) and benchmark failure rate both feed the score, because a free endpoint with
   40% uptime is worthless no matter how good its answers are.

3. **Optimism under uncertainty (UCB).** A small exploration bonus lets a newly
   discovered model earn promotion. Without it the first model to be benchmarked would
   keep the crown forever (the classic multi-armed-bandit freeze).
"""
from __future__ import annotations

import math
from typing import Any

from ..registry import Registry
from ..util import bootstrap_ci, clamp

DEFAULT_PRIOR = 0.40


def _class_prior(stats: dict[str, dict], task_class: str | None, fallback: float) -> float:
    """Damped empirical-Bayes prior.

    The group mean is blended 50/50 with a neutral fallback. Without the damping, a single
    measured model would define the prior as its own score and every unmeasured model would
    inherit it - which makes the ranking look informed when it is not.
    """
    vals = []
    for by_class in stats.values():
        cell = by_class.get(task_class) if task_class else by_class.get("__combined__")
        if cell and cell.get("n"):
            vals.append(cell["mean_score"])
    if not vals:
        return fallback
    return 0.5 * (sum(vals) / len(vals)) + 0.5 * fallback


def compute(registry: Registry, cfg: Any, task_class: str | None = None,
            *, only_eligible: bool = True) -> list[dict]:
    rcfg = cfg.get("routing", {})
    w_q = float(rcfg.get("weight_quality", 0.55))
    w_r = float(rcfg.get("weight_reliability", 0.30))
    w_l = float(rcfg.get("weight_latency", 0.15))
    expl = float(rcfg.get("exploration_bonus", 0.12))
    lat_ref = float(rcfg.get("latency_reference_ms", 15000)) or 15000.0
    local_penalty = float(rcfg.get("local_penalty", 0.15))
    k = max(1, int(cfg.get("bench.min_samples_for_rank", 2)))

    stats = registry.bench_stats(task_class)
    prior = _class_prior(stats, task_class, DEFAULT_PRIOR)
    ext = {e["model_key"].lower(): e for e in registry.external_scores()}

    rows: list[dict] = []
    for m in registry.models(eligible_only=only_eligible, active_only=True):
        pk = m["pk"]
        by_class = stats.get(pk, {})
        cell = by_class.get(task_class) if task_class else by_class.get("__combined__")
        n = int(cell["n"]) if cell else 0
        mean = float(cell["mean_score"]) if cell else None
        bench_ok_rate = (cell["ok_n"] / n) if (cell and n) else None

        # External human-preference prior (e.g. an Arena scorecard the human filled in).
        model_prior = prior
        ext_hit = None
        for key, entry in ext.items():
            if key and key in pk.lower():
                model_prior = float(entry["score"])
                ext_hit = entry
                break

        if n:
            quality = (n * (mean or 0.0) + k * model_prior) / (n + k)
        else:
            quality = model_prior

        st = registry.state(pk)
        succ = int(st.get("success_count") or 0)
        fail = int(st.get("fail_count") or 0)
        live_rate = (succ + 1.0) / (succ + fail + 2.0)          # Laplace-smoothed
        bench_component = bench_ok_rate if bench_ok_rate is not None else live_rate
        # Free, quota-less telemetry from OpenRouter's /endpoints: a model whose free
        # endpoint was up 17% of the last 30 minutes should not be trusted like one at 100%.
        uptime = st.get("uptime_pct")
        uptime_component = (float(uptime) / 100.0) if uptime is not None else 0.5
        reliability = clamp(0.45 * live_rate + 0.30 * bench_component + 0.25 * uptime_component)

        latency = st.get("ewma_latency_ms") or (cell or {}).get("avg_latency")
        if latency:
            latency_score = clamp(lat_ref / float(latency))
        else:
            latency_score = 0.5

        composite = w_q * quality + w_r * reliability + w_l * latency_score
        if m["provider"] == "ollama":
            composite -= local_penalty

        # Provisional penalty: a model measured fewer than `min_samples` times must not
        # outrank a proven one merely because it was lucky once. Exploration still gets a
        # say through the UCB bonus, which is largest exactly when n is small.
        provisional_penalty = float(rcfg.get("provisional_penalty", 0.08)) if n < k else 0.0
        total_n = sum(int(v.get("n", 0)) for v in [cell or {}]) or 0
        ucb = expl * math.sqrt(math.log(total_n + 2.0) / (n + 1.0))
        utility = composite - provisional_penalty + ucb

        cooldown = float(st.get("cooldown_until") or 0)
        rows.append({
            "pk": pk, "provider": m["provider"], "model_id": m["model_id"],
            "price_class": m["price_class"], "eligible": m["eligible"],
            "n_samples": n, "mean_score": None if mean is None else round(mean, 3),
            "quality": round(quality, 3), "reliability": round(reliability, 3),
            "latency_score": round(latency_score, 3),
            "latency_ms": None if not latency else round(float(latency), 1),
            "composite": round(composite, 3), "ucb": round(ucb, 3),
            "provisional": n < k,
            "utility": round(utility, 3), "in_cooldown": cooldown > 0,
            "context_length": m["context_length"], "supports_tools": m["supports_tools"],
            "uptime_30m": st.get("uptime_pct"),
            "external_prior": (round(float(ext_hit["score"]), 3) if ext_hit else None),
            "external_source": (ext_hit["source"] if ext_hit else None),
            "reasons": m["reasons"],
        })
    rows.sort(key=lambda r: r["utility"], reverse=True)
    for i, r in enumerate(rows, 1):
        r["rank"] = i
    return rows


def ranking_confidence(registry: Registry, pk: str, task_class: str | None = None) -> dict:
    rows = [r for r in registry.bench_rows(pk=pk)
            if task_class is None or r["task_class"] == task_class]
    scores = [float(r["score"]) for r in rows]
    mean, lo, hi = bootstrap_ci(scores)
    return {"n": len(scores), "mean": round(mean, 3), "ci95": [round(lo, 3), round(hi, 3)]}


def render_markdown(rows: list[dict], task_class: str | None = None) -> str:
    title = f"Model ranking — task class: {task_class or 'all (combined)'}"
    lines = [f"# {title}", "",
             "| # | model | n | mean | quality | reliab. | latency | utility | ctx | tools | uptime30m |",
             "|---|-------|---|------|---------|---------|---------|---------|-----|-------|-----------|"]
    for r in rows[:40]:
        lines.append(
            f"| {r['rank']} | `{r['pk']}` | {r['n_samples']} | {r['mean_score'] if r['mean_score'] is not None else '-'} "
            f"| {r['quality']} | {r['reliability']} | {r['latency_ms'] or '-'} | **{r['utility']}** "
            f"| {r['context_length'] or '-'} | {'Y' if r['supports_tools'] else 'n'} "
            f"| {r['uptime_30m'] if r['uptime_30m'] is not None else '-'} |")
    lines += ["", "_utility = weighted quality/reliability/latency + UCB exploration bonus._",
              "_models marked ineligible by the free-only firewall are excluded here._"]
    return "\n".join(lines)
