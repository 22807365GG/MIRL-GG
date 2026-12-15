# MIRL-GG | Model Intelligence and Routing Layer

A free-only model router for one constrained Windows laptop: **Hermes Agent** stays the
orchestrator, **Ollama** stays the local fallback, **OpenRouter free variants** do the heavy
lifting, and **MIRL** decides which model answers each task — then fails over automatically
with a fail-closed policy against paid or unverified cloud endpoints.

* Full design, evidence, and the critical review: **[MIRL_ARCHITECTURE.md](MIRL_ARCHITECTURE.md)**
* Diagram: **[docs/diagrams.svg](docs/diagrams.svg)**
* Runtime dependencies: **none** (Python 3.10+, standard library only). Development/test dependency: pytest.

## Quick start

```powershell
# Extract the release under E:\MIRL-GG, then run from that directory.
Set-ExecutionPolicy -Scope Process -ExecutionPolicy Bypass
.\scripts\install.ps1                     # runtime state and venv under E:\MIRL\runtime
.\scripts\start-mirl.ps1                  # serves http://127.0.0.1:11435/v1
.\scripts\point-hermes-at-mirl.ps1        # prints settings; does not edit Hermes config
```

Or run the package directly:

```bash
python -m pytest -q                        # 91 tests, no network
python -m mirl --home ./var init
python -m mirl --home ./var discover       # live catalogue, 0 quota spent
python -m mirl --home ./var doctor
python -m mirl --home ./var route --prompt "fix my PowerShell error handling"
python -m mirl --home ./var bench --dry-run     # prints the request cost first
python -m mirl --home ./var rank --task-class code_python
python -m mirl --home ./var serve --port 11435
```

## Operational safeguards in 0.1.1

- Default install/runtime home: `E:\MIRL\runtime`. Source remains in the extracted release directory.
- Runtime setup installs no third-party packages and does not upgrade pip. The installer runs a diagnostic that probes the public OpenRouter catalogue and local Ollama endpoint.
- Automatic canaries default to zero. Scheduled maintenance does not spend inference quota.
- OpenRouter account quota is refreshed before each cloud inference. Missing credentials, unavailable quota status, or malformed quota fields block cloud inference.
- Current model pricing and every listed endpoint's pricing are rechecked immediately before cloud inference. Any paid or unknown endpoint blocks that model. A provider-side change after preflight remains a narrow residual risk.
- Local Heretic is used only when it passes the same context and capability filters as every other candidate.
- Model-generated Python is never executed by MIRL. Python-code benchmark tasks use static checks only.
- Hermes integration is manual until the exact `config.yaml` schema is inspected. The helper never edits Hermes configuration.

## What it guarantees

| Guarantee | Where it is enforced |
|---|---|
| Paid or uncertain cloud endpoints are refused | `providers/openrouter.py:verify_zero_cost()`, `assert_free()`, and `eligibility.py`; current catalogue and all listed endpoints are checked before inference |
| Unverifiable pricing is excluded | `eligibility.classify_pricing()` — `FREE`/`PAID`/`UNKNOWN`, UNKNOWN excluded |
| Local fallback is policy-eligible only | Router includes local Heretic only when context, tool support, cooldown, and eligibility filters pass; executor never bypasses exclusions. No fallback is promised when the local model cannot satisfy the request. |
| Quota survives restarts | SQLite ledger keyed by UTC day; provider-reported account-wide usage and remaining quota are refreshed before cloud inference |
| Selections are explainable | `audit.jsonl` (`route_plan`, attempts, exclusions with reasons) |
| Keys never leak into logs | env-only keys + `util.redact()` on every audit payload |
| Hermes is untouched | MIRL prints the endpoint/model settings; the user updates the existing Hermes custom provider manually after smoke tests |

## Layout

```
mirl/            the package (proxy, router, failover, discovery, eligibility, bench, registry)
config/          bench_tasks.json — deterministic, hashed benchmark tasks
tests/           91 offline regression tests
scripts/         PowerShell: install, start, maintenance, scheduler, rollback, smoke test
tools/           stub_ollama.py — offline Ollama stand-in for demos/CI
docs/            diagrams.svg
```

Runtime state lives in `MIRL_HOME` (installer default `E:\MIRL\runtime`; direct CLI default `./var`):
`config.json`, `mirl.db`, `logs/audit.jsonl`, `raw/bench/*.json`, `reports/*.md`, `backups/*.zip`.
It is git-ignored, and `init` writes a `.gitignore` for you.

## Status of the evidence

MIRL-GG 0.1.1 has 91 passing offline tests. The tests use deterministic fakes and do not make network calls.

Not independently verified in this environment: Windows PowerShell execution, your real Ollama server at `127.0.0.1:11436`, authenticated OpenRouter calls, and Hermes end-to-end integration. The earlier live catalogue and stub results in `MIRL_ARCHITECTURE.md` are historical 0.1.0 baseline observations, not a claim that 0.1.1 has been run against your laptop or live cloud inference.
