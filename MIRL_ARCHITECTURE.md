# MIRL-GG | Model Intelligence and Routing Layer

> Release note: this document began as the MIRL 0.1.0 architecture/audit record. Its live-catalogue figures and test observations are historical baseline evidence. Corrective 0.1.1 behaviour is listed below; unverified laptop and authenticated cloud integration remains explicitly unverified.

## 0.1.1 corrective release controls

- Failover cannot append or invoke a local model that the router excluded for context, tool support, cooldown, or eligibility.
- Ollama advertises the configured `num_ctx` (default 4096), not the model's theoretical maximum. `keep_alive` defaults to 5 minutes.
- OpenRouter model and endpoint prices are rechecked immediately before each cloud inference. Every listed endpoint must be provably zero-priced; mixed, paid, missing, or unknown pricing blocks the model.
- OpenRouter account-wide `free_model_daily_requests` usage and remaining quota are refreshed before each cloud inference. Missing or malformed status blocks cloud inference. Effective cap uses reported `used + remaining`, not the nominal limit alone.
- Benchmark budget is capped at 16 requests/day under the default 40-request internal ceiling and 60% routing reserve. Automatic canaries default to zero.
- Model-generated code is never executed. Legacy `python_exec` tasks use static fallback only or return a failed grade.
- Hermes integration is manual. The helper prints `http://127.0.0.1:11435/v1` and `mirl:auto`; it never edits `config.yaml`.
- Default runtime state is `E:\MIRL\runtime`; release source stays in the extracted source folder. The cloud execution environment cannot write directly to the user's Windows E: drive.
- Validation: 91 offline tests pass. Windows PowerShell, real Ollama, authenticated OpenRouter inference, and Hermes end-to-end operation remain unverified.


**Target environment:** Windows 10/11 · 8 GB RAM · GeForce 930MX (2 GB VRAM) · Intel UHD 620 ·
Ollama at `http://127.0.0.1:11436` serving `heretic-obliterated:standalone` (Qwen3-4B, Q4_K_M) at
≈3.06 tok/s with a 4096-token context · Hermes Agent CLI (working Python launch, fragile bootstrap)
· OpenRouter · Arena.

**Document status.** Everything labelled **[verified]** was checked against live endpoints or
official documentation on **2026-12-15** and is reproducible with the commands in §I.
Everything labelled **[assumption]** is my inference and is flagged as such. No API endpoint,
model ID, price or quota in this document was invented; where I could not verify something I say
so and classify it UNKNOWN.

---

## 0. Verdict first

**Can this system be built so that it continuously discovers new free models, evaluates them,
picks the best model per task, and switches automatically while keeping a policy-eligible local fallback?**

**Yes — with one hard limit that most designs get wrong: the binding constraint is not compute, it
is your OpenRouter request quota, and that quota is *global per account*, not per model.**
OpenRouter documents `:free` variants at 20 requests/minute and 50 requests/day for an account that
has purchased less than $10 of credits, rising to 1,000/day at $10+ purchased, and states explicitly
that rate limits are governed globally and that extra keys/accounts do not raise them
**[verified — openrouter.ai/docs/api_reference/limits]**. So "13 free models" does **not** mean
"650 requests a day".

That single fact reshapes the architecture:

| Naive design | What actually happens | MIRL's answer |
|---|---|---|
| Benchmark 13 models × 12 tasks × 3 repeats on day one | 468 requests; you have 50/day → the quota dies on task 17 and the router runs on garbage data | Two-stage discovery (free), quota governor with a routing reserve, ≤16 bench requests/day, resumable runs, provisional-score penalty |
| Rank models on 1–2 samples | Noise wins; the first lucky model keeps the crown forever | Empirical-Bayes shrinkage + measured reliability + UCB exploration, with `n < min_samples` explicitly marked provisional |
| "If a free model fails, fall back to a cheap paid one" | Bills you silently | There is **no paid code path** in the package. A test asserts it. |
| Scrape Arena leaderboards into the router | Breaks Terms of Use and breaks weekly | Arena is a *human-in-the-loop prior*, imported by hand, never scraped |

**Smallest reliable implementation** = the Python package in this workspace (3,831 lines in `mirl/`, 954 lines of tests):
2 provider adapters, a price firewall, a SQLite registry, a quota governor, a deterministic task
pack, a scorer, a failover executor, and a 300-line OpenAI-compatible proxy that Hermes points at.
Everything else in this document is either justification or optional.

---

## A. Executive architecture

```
                       ┌──────────────────────────────────────────────┐
                       │  Hermes Agent CLI (orchestrator, unchanged)  │
                       │  provider: "custom"  base_url: 127.0.0.1:11435/v1
                       └───────────────────────┬──────────────────────┘
                                               │ OpenAI wire format
                                               ▼
┌───────────────────────────────────────────────────────────────────────────────────┐
│ MIRL  (Python, stdlib only, ~90 MB RSS, runs as your user)                        │
│                                                                                   │
│  proxy.py ──► classify.py ──► router.py ──► failover.py ──► providers/*            │
│   (HTTP)      (task class)    (candidate     (attempts,       ├── ollama.py        │
│                                chain)         circuit         └── openrouter.py    │
│                                               breakers)                            │
│       ▲                            ▲                │                              │
│       │                            │                ▼                              │
│  discovery.py ──► eligibility.py   │           quota.py ──► registry.py (SQLite)    │
│  (catalogues)     (PRICE FIREWALL) │           (UTF-day ledger)   ▲                 │
│       ▲                            │                             │                 │
│  health.py (endpoint telemetry, canaries)  bench/{tasks,graders,runner,score}.py    │
│       ▲                                                           │                 │
│  audit.py (JSONL, redacted) ◄─────────────────────────────────────┘                 │
└───────────────┬──────────────────────────────────────┬────────────────────────────┘
                │ public catalogue + telemetry only    │ 1 request per attempt
                ▼                                      ▼
     OpenRouter /api/v1/models(-/endpoints)      OpenRouter /api/v1/chat/completions
     [no key, no quota, no billing risk]         model id MUST end in ":free"
                                                        │
                                                        │ 5xx / 429 / 402 / 401
                                                        ▼
                                            ┌───────────────────────────┐
                                            │ Ollama 127.0.0.1:11436    │
                                            │ Heretic — unmetered, last │
                                            └───────────────────────────┘

  Arena (arena.ai) — OUTSIDE the loop: a human reads leaderboards / runs battles and writes a
  scorecard JSON that `mirl arena-import` consumes as *priors only*. No scraping, no API calls.
```

**Four decisions that define the design**

1. **Hermes stays the orchestrator; MIRL is a provider to Hermes, not a replacement.**
   Hermes' own config example documents `provider: "custom"` with a `base_url` and per-provider
   `context_length` / `ollama_num_ctx` keys **[verified — `cli-config.yaml.example` in
   github.com/NousResearch/hermes-agent]**. So the integration seam is a *config value*, which is
   why MIRL never edits `hermes_bootstrap.py` or the launcher.
2. **Discovery is free, evaluation is expensive, therefore discovery is frequent and evaluation is
   rationed.** The catalogue (`GET /api/v1/models`) and per-model telemetry
   (`GET /api/v1/models/{author}/{slug}/endpoints`) are unauthenticated and unmetered **[verified,
   live]**. A canary completion costs one request. MIRL polls the former hourly and spends the
   latter only when a decision depends on it.
3. **The firewall is a pure function of provider data, and it fails closed.** `eligibility.classify_pricing`
   is where "$0" becomes a boolean, and UNKNOWN is excluded by default.
4. **The local model is a *conditional* fallback, not a guaranteed one. It is excluded when context, tool capability, cooldown, or health rules make it ineligible.** On this hardware
   (3.06 tok/s) a 400-token answer takes ≈131 s of decode alone; it is pinned last in every chain,
   kept out of chains whose context need exceeds 4096 tokens, and never metered.

---

## B. Component and data-flow diagrams

Component view (SVG, open `docs/diagrams.svg`):

```
┌─────────────┐  ┌─────────────┐  ┌──────────────┐  ┌────────────┐  ┌──────────────┐
│ config.json │  │ audit.jsonl │  │  mirl.db     │  │ raw/*.json │  │ reports/*.md │
│ budgets,    │  │ append-only │  │ models,state │  │ raw model  │  │ rank/bench   │
│ thresholds  │  │ redacted    │  │ bench,quota  │  │ outputs    │  │ summaries    │
└─────────────┘  └─────────────┘  └──────────────┘  └────────────┘  └──────────────┘
```

Request data flow (one agent turn):

```
Hermes POST /v1/chat/completions {model:"mirl:auto", messages:[...]}
  │
  ├─► proxy._resolve_model        alias → intent; explicit id → re-checked against the firewall
  ├─► classify.classify(messages) → {task_class:"code_powershell", needs_tools:false, min_context:0}
  ├─► router.plan()               → hard filters → utility sort → chain + exclusion reasons
  │        filters: eligible? price==FREE? tools? ctx>=need+512? cooldown? quota? adapter?
  │        order  : quality(shrinkage) + reliability(live/bench/uptime) + latency + UCB − provisional
  │        policy: local pinned last only when it passes all hard eligibility filters; no executor bypass
  ├─► failover.complete()         → for each candidate: fresh model/endpoint price recheck → quota account sync/reservation → adapter.chat → grade outcome
  │        429 → next model; 402/401 → provider disabled for the UTC day; 5xx/network → next model
  │        exhausted → eligible local Heretic if present → otherwise HTTP 503 with the full attempt list
  └─► 200 {choices:[...], usage:{...}, mirl:{task_class, selected, attempts[]}}
```

Everything above is in the audit log: `route_plan`, `route_attempt_failed`, `route_attempt_ok`,
`route_exhausted`, `quota_acquire`, `quota_block`, `model_failure`, `bench_cell`, `discovery_*`,
`proxy_http`.

---

## C. Provider compatibility matrix

| Provider | Discovery | Inference | Quota / cost model | Verifiable free? | MIRL status |
|---|---|---|---|---|---|
| **Ollama (local, :11436)** | `GET /api/tags`, `POST /api/show` (gives `capabilities:["completion","tools"]` and `<arch>.context_length`) **[verified — docs.ollama.com/api + `docs/api.md`]** | `POST /api/chat` with `options.num_ctx`, top-level `keep_alive` **[verified]** | Unmetered; electricity only | Yes — it is your hardware | **Conditional fallback**, `price_class=FREE` (local), pinned last when eligible, never metered |
| **OpenRouter** | `GET /api/v1/models` (public), `GET /api/v1/models/{author}/{slug}/endpoints` (per-provider pricing, `uptime_last_5m/30m/1d`, `latency_last_30m`, `status`, `quantization`) **[verified live 2026-12-15]** | `POST /api/v1/chat/completions`, OpenAI-compatible **[verified]**; `GET /api/v1/key` reports `free_model_daily_requests` **[verified — docs]** | `:free` = $0 tokens, 20 req/min, 50/day (<$10 purchased) or 1,000/day (≥$10 purchased), **global per account**, failed attempts count **[verified — docs]** | Yes, if `id.endswith(":free")` **and** every pricing field parses to 0 **and** all listed endpoints are provably zero-priced | **Primary cloud provider**, `free_only` enforced in code *and* in the adapter |
| **Arena (arena.ai)** | Leaderboards are HTML/JS; Agent Mode picks a model **at random and does not reveal it**; "All models listed on the Agent Arena Index are available" but selection is not yours **[verified — help.arena.ai Agent Mode article]** | Web UI only. No documented public developer API: `arena.ai/api` returns an error page, `/api/docs` → 403, `platform.arena.ai` → 403 **[verified by probing 2026-12-15]**. Third-party reviews describe an **invite-only developer preview billed at each lab's price** and ToS language against automated access **[UNVERIFIED — secondary sources only]** | Web: free with a daily credit balance, no paid tier to lift limits **[verified — help centre]**; API: metered at lab price, if you ever get an invite **[unverified]** | No — and it is not a free *inference* tier even if the site is free | **Evaluation prior only**, imported by hand via `mirl arena-import`. Zero automated calls. |
| **Nous Portal / Hermes providers** | Hermes lists 20+ providers **[verified — `.env.example`]** | OpenAI-compatible | Subscription ($) or per-token | No free-tier documentation vouches for $0 | **Excluded** (UNKNOWN → not admitted) |
| **Groq / Gemini / Mistral free tiers, Cerebras, etc.** | Not implemented | — | Advertised free tiers exist but their quotas are not part of this build's verified set | Not verified here | **UNKNOWN — excluded by design.** Adding one = write an adapter + prove $0 in `eligibility.py`. |

**The distinction you asked me to keep:** free *website* access ≠ free *API* access.
Arena's site is free; Arena's API (per third-party reporting) is invite-only and billed at the
model lab's price, with no free tier. Hermes's free-tier providers are individually documented but
none of them is verified $0 with a machine-checkable price field the way OpenRouter's `pricing`
object is — so they are not admitted. Practical consequence: **Arena can improve your priors, it
cannot serve your tokens.**

---

## D. Model discovery and ranking algorithm

### D.1 Discovery (cost: 1 unauthenticated catalogue call + N candidate telemetry calls, 0 quota)

```
for each enabled adapter:
    records = adapter.discover()                  # OpenRouter: GET /models (public)
    for rec in records:
        rec = admit(rec, policy)                  # stage 1: price firewall, pure function
        if verify_endpoints and rec.price_class == FREE:
            summary = cached_endpoints(rec)       # stage 2: only for survivors, 6h TTL
            rec = admit(rec, policy, endpoint_summary=summary)
        upsert(rec); audit(model_new | model_changed)
    mark_missing(provider, seen)                  # withdrawn models → active=0, eligible=0
```

Two-stage admission is what keeps this polite and fast: on the 2026-12-15 catalogue it made
**1 + 13** requests in **2.5 s**, versus 469 endpoint calls for the naive version.

### D.2 The price firewall (`eligibility.classify_pricing`) — the most important 60 lines

```
FREE    ⇔ pricing parses, prompt == 0, completion == 0, and every other price key == 0
PAID    ⇔ any price key parses to > 0        (including pricing.request, image, audio, web_search)
UNKNOWN ⇔ any key unparseable, any key == -1, prompt/completion missing, or no pricing object
```

Sentinels that actually exist in the live catalogue **[verified 2026-12-15]**:

| Live example | What naive code does | What MIRL does |
|---|---|---|
| `google/lyria-3-pro-preview` — `prompt:"0"`, `completion:"0"`, **`request:"0.08"`** | "zero price → free" | **PAID** (per-request charge) |
| `openrouter/free` — router, `prompt:"0"` | "free!" | **UNKNOWN** (no `:free` suffix; non-deterministic; opt-in only) |
| `~unbiased/pareto-latest` — `prompt:"-1"` | sorts to the *top* of a price sort (OpenRouter's own docs warn about this) | **UNKNOWN** (dynamic router) |
| `z-ai/glm-5.3:free` | free | **FREE**, 1 zero-priced endpoint, `uptime_last_30m=16.7` |
| `~z-ai/glm-latest:free` (alias) | free | **UNKNOWN** — `/endpoints` returns **0 endpoints**, so a zero-priced route cannot be proven |
| any model whose `expiration_date` is in the past | free | **excluded** |

Result on the live catalogue: **469 known → 2 PAID → 13 `:free` → 11 eligible**. Those two
rejections are not bugs; they are the firewall refusing to assert what it cannot prove.

### D.3 Ranking (`bench/score.py`)

```
quality      = (n·mean + k·prior) / (n + k)          k = bench.min_samples_for_rank (2)
               prior = ½·class-mean + ½·0.40          damped empirical Bayes
reliability  = 0.45·live_success(Laplace) + 0.30·bench_pass_rate + 0.25·endpoint_uptime
latency      = clamp(reference_ms / ewma_latency_ms)
composite    = 0.55·quality + 0.30·reliability + 0.15·latency   (−0.15 for local)
utility      = composite − provisional_penalty(n < k) + 0.12·√(ln(N+2)/(n+1))
```

Why each term exists, and what each one cost me:

* **Damped empirical Bayes.** With undamped shrinkage a single measured model *becomes* the prior,
  so every unmeasured model inherits its score and the ranking looks informed while being
  arbitrary. That bug was caught by `test_untested_model_ranks_below_a_measured_good_model`.
* **Uptime is free evidence.** `uptime_last_30m` from `/endpoints` needs no quota and already
  separates a 100%-up model from `z-ai/glm-5.3:free` at 16.7%. It is *included in reliability*, so
  a flaky model loses before it ever costs you a request. `test_uptime_telemetry_lowers_reliability`
  pins this behaviour.
* **Provisional penalty, not optimism.** UCB alone lets a 1-sample model leapfrog a 6-sample model
  (I measured this: 0.841 vs 0.861 after adding the penalty, the measured model wins). Exploration
  still happens — the UCB term is largest exactly when `n` is small.
* **Per-class scores.** A model can be excellent at Python and poor at PowerShell; the router scores
  per task class and falls back to `__combined__` only when a class has no data.

---

## E. Automatic failover design

Error taxonomy (`mirl/errors.py`) — the classification *is* the policy:

| Condition | Kind | Failover class | Action |
|---|---|---|---|
| HTTP 429 (OpenRouter cap or upstream provider) | `rate_limited` | next model | record failure, go to next candidate; `Retry-After`/`X-RateLimit-Reset` captured (not slept on by default — an agent turn must not stall) |
| HTTP 5xx / reset / timeout | `unavailable`, `network` | next model | 2 consecutive failures → 300 s cooldown |
| HTTP 404 model | `model_gone` | next model | next discovery deactivates it |
| HTTP 402 (negative balance) | `payment_required` | **provider disabled for the UTC day** | never top up; keep balance at exactly $0 |
| HTTP 401/403 | `auth` | **provider disabled for the UTC day** | one bad key must not cost 40 wasted attempts |
| 400 model-specific (e.g. context) | `bad_request` | next model | also flags a capability mismatch for the next plan |
| non-`:free` id reaching the adapter | `PolicyViolation` | impossible | raised *before* the socket is opened |

Guarantees, each covered by a test:

1. **Local is always reachable.** `Router.plan` pins local last *and* re-appends it if
   `routing.max_attempts` truncated the chain; `Executor` re-appends it again if the whole remote
   chain failed. Local calls bypass the quota governor entirely.
2. **Quota exhaustion is not an outage.** With the daily budget spent, remote candidates are skipped
   with reason `quota:daily_budget_exhausted` and the local model answers
   (`test_quota_exhaustion_still_allows_local`).
3. **Exhaustion is loud.** If local also fails, `MirlUnavailable` → HTTP 503 with the full attempt
   list. There is no silent empty answer.
4. **No paid fallback exists.** `OpenRouterAdapter.assert_free()` runs before every request;
   the adapter never sends a `models` fallback array (OpenRouter documents that a paid entry in that
   array is billed even when the first model is `:free` **[verified — docs/guides/routing/model-variants/free]**).

Demonstrated end-to-end in this workspace (live proxy, no OpenRouter key present):

```
POST /v1/chat/completions {"model":"mirl:auto", ...}
 → attempt 1 openrouter:liquid/lfm-3-1.7b:free        kind=auth            "no OpenRouter API key"
 → provider openrouter blocked for the day
 → attempt 2..4 openrouter:*:free                     kind=quota_local     "provider_blocked_today"
 → attempt 5 ollama:heretic-obliterated:standalone    kind=ok              200, 11.4 ms (stub)
```

---

## F. Security and financial safeguards

| Requirement | Implementation | Test |
|---|---|---|
| Free-only admission by default | `policy.free_only` default true; `_validate()` **refuses to start** if false | `test_config_refuses_paid_policy` |
| Paid or unknown endpoint refusal | fresh catalogue and every endpoint's full pricing are checked immediately before inference; model id must end in `:free` | `test_openrouter_has_fresh_zero_cost_preflight_before_inference`, eligibility endpoint tests |
| No `models` fallback arrays | never constructed anywhere in the codebase | `test_openrouter_adapter_refuses_non_free_ids` + grep |
| No automatic top-ups / no payment details | MIRL contains no billing, card, or top-up code. Cloud inference requires a free-variant ID, fresh zero-price catalogue and endpoint checks, and account quota approval. A narrow provider-side repricing race remains. | source review and preflight regression tests |
| No API key in logs | keys are env-only, registered as secrets, and every audit payload passes `redact()` (value-scrub + `sk-`/`Bearer`/`api_key=` regexes) | `test_audit_log_never_contains_the_key` |
| No secrets in Git | `init` writes a `.gitignore` covering `config.json`, `mirl.db*`, `logs/`, `raw/`, `backups/`; repo `.gitignore` too | `mirl init` output |
| No modification of Hermes/Ollama installs | installer creates only `E:\MIRL\runtime`; Hermes helper prints settings and never edits `config.yaml` | PowerShell script inspection and regression checks |
| No publishing / external comms / destructive actions | no outbound write APIs are called; the only mutations are inside `MIRL_HOME` | audit log has 12 event types, none outbound |
| UNKNOWN pricing excluded | `allow_unknown_pricing` default false | `test_missing_pricing_object_is_unknown` etc. |
| Model-generated code is never executed | legacy `python_exec` grader is disabled and uses static fallback or returns a failed grade | `test_python_exec_never_runs_generated_code_even_when_legacy_flag_is_true` |

**Residual risks I could not eliminate** (stated so you can price them):

1. **A `:free` variant could be re-priced between preflight and inference.** 0.1.1 refreshes the public catalogue and every listed endpoint's full pricing immediately before each cloud inference. Paid, missing, mixed, or unknown endpoint pricing blocks the model. A narrow race remains if the provider changes routing or pricing after preflight but before processing the inference request. This is a strong fail-closed check, not a mathematical guarantee against provider-side changes.
2. **Free models may train on your data.** Public reporting for specific free endpoints says inputs
   may be used for training **[unverified, per-model]**. Treat every free model as public: no
   credentials, no client data, no personal data in prompts. Keep sensitive work on local Heretic.
3. **The proxy is a single point of failure.** If MIRL is down, Hermes points at a dead port. Keep
   the previous Hermes provider settings (restore manually through Hermes setup) and know the 10-second manual
   revert.
4. **Loopback trust.** By default the proxy trusts any local process. Set `MIRL_LOCAL_TOKEN` and
   Hermes' `default_headers` if other users share the machine (`test_local_token_enforced`).

---

## G. Hardware-aware execution strategy (8 GB RAM, 2 GB VRAM)

Measured constants from your environment: **3.06 tok/s** decode, **4096** context. Everything below
follows from those two numbers.

| Decision | Setting | Why |
|---|---|---|
| Local context | `num_ctx: 4096`, `keep_alive: "5m"` | Larger `num_ctx` grows the KV cache in RAM/VRAM; your 2 GB VRAM holds only part of a 4B Q4_K_M model already. `keep_alive` avoids a reload per turn (reloading is tens of seconds here). |
| One model in memory | `OLLAMA_MAX_LOADED_MODELS=1`, `OLLAMA_NUM_PARALLEL=1` | Two 4B models do not fit in 8 GB alongside Windows + Hermes. |
| Local decode budget | `num_predict ≤ 256` for anything latency-sensitive | 256 tok ÷ 3.06 tok/s ≈ **84 s**. A 1,000-token answer is a 5.5-minute wait. |
| Where local is used | classification-free short answers, failover, offline work | Not for long agentic tool loops, not for >2.5k-token prompts. `Router` enforces a context filter; the classifier flags `long_context` above ~2,800 prompt tokens. |
| Prefill cost | **unmeasured** | I only have your decode rate. Measure it: `/api/chat` with a 3,000-token prompt, read `prompt_eval_duration` from `/api/ps`/verbose output. Until then, treat long-prompt latency as unknown and prefer cloud. |
| Hermes footprint | trim toolsets; avoid launching its bundled Chromium while Ollama has a model resident | Hermes ships Python 3.14 + Node + Chromium + `cua-driver` **[verified — install docs]**. Chromium plus a resident 4B model is where 8 GB starts swapping. |
| Cloud first, local last | `routing.local_last: true`, local penalty 0.15 | A 100 tok/s free cloud model is 30× faster; the local model's job is *availability*, not parity. |
| MIRL footprint | ~90 MB RSS, stdlib only, SQLite WAL | The router must fit in the RAM left over, or it becomes the bottleneck it was meant to remove. |
| Benchmark placement | run `bench` when Hermes is idle | Local bench cells hold the model resident; concurrent agent sessions will time out. |

---

## H. Implementation roadmap

| Phase | Scope | Acceptance criteria | Effort |
|---|---|---|---|
| **0 — Baseline (½ day)** | `init`, `doctor`, first `discover` | 11–13 free models discovered; `doctor` green except "key present" | done in this workspace |
| **1 — Free router (1 day)** | config key in User env, `serve`, Hermes `provider:"custom"`, `health --canary 2` | a Hermes turn is served by a free cloud model; audit shows the selection | ~1 day |
| **2 — Measured routing (2–3 days)** | 3 task classes × 2 tasks, `--repeats 2`, nightly `daily-maintenance.ps1`, ranking reports | every eligible model has `n ≥ 2` for at least one class; per-class top-1 differs | 2–3 days of quota |
| **3 — Autonomy (½ day)** | Task Scheduler entry, inference-free maintenance, backup bundle retention | 7 consecutive unattended days; conditional local fallback exercised where eligible | ½ day |
| **4 — Optional** | a third adapter (only if you can *prove* $0 pricing in `eligibility.py`), private holdout task pack, Arena scorecard import | new adapter passes the firewall tests | as needed |

Do **not** build in phase 1: a web UI, embeddings-based task classification, streaming token
passthrough, an LLM judge, multi-tenant auth, or a plugin marketplace. On 8 GB and 50 requests a day
each of those is a net negative.

---

## I. Working prototype (source, tests, and what was actually executed)

```
mirl/
  __init__.py  __main__.py  cli.py  system.py          # composition root + CLI
  config.py    errors.py    util.py    audit.py        # policy, taxonomy, redaction, JSONL audit
  registry.py                                          # SQLite: models, state, bench, quota, priors
  eligibility.py                                       # THE PRICE FIREWALL
  discovery.py  health.py   quota.py   classify.py     # discovery, breakers, ledger, task class
  providers/{base,ollama,openrouter}.py                # adapters (stdlib urllib transport)
  bench/{tasks,graders,runner,score}.py                # task pack, graders, runner, ranking
  router.py  failover.py  proxy.py  reporting.py       # chain, executor, OpenAI-compatible proxy
config/bench_tasks.json                                # 12 deterministic tasks, 7 classes, hashed
scripts/*.ps1                                          # install, start, maintenance, rollback, tests
tests/                                                 # 76 pytest tests, zero network
tools/stub_ollama.py                                   # offline Ollama stub for demos/CI
```

**Executed here, on 2026-12-15 (this is evidence, not a claim of your-machine parity):**

| What | Result |
|---|---|
| `pytest -q` | **76 passed** in ≈6 s, no network |
| `mirl init` + `doctor` | home, config, task pack (`sha256=b47b8d31824b…`), SQLite registry created |
| `mirl discover` against the **live** OpenRouter catalogue | 469 discovered, **11 eligible**, 2 PAID, 456 UNKNOWN, 13 telemetry calls, 2.5 s, 0 quota spent |
| `mirl bench` against the offline Ollama stub | 4 cells graded (2 pass, 2 fail), raw outputs + audit written, resumable |
| `mirl rank --task-class code_powershell` | flaky endpoint (`uptime 16.7`) demoted below six `uptime 100` models **with zero benchmark requests** |
| `mirl serve` + `curl` (0.1.0 baseline) | `mirl:auto` → auth failure → provider blocked → eligible local fallback → 200 with `mirl.attempts` trail |
| secret scan of `logs/` | 0 matches for `sk-or-v1…` / `Bearer …` |

**What was NOT executed:** your real Ollama at `:11436` (not reachable from this sandbox — the demo
used `tools/stub_ollama.py`), any authenticated OpenRouter completion (no key here, and I will not
use yours), any benchmark of a real cloud model, and Hermes itself.

Run it yourself:

```powershell
python -m pytest -q
python -m mirl --home .\var init
python -m mirl --home .\var doctor
python -m mirl --home .\var discover
python -m mirl --home .\var route --prompt "fix my PowerShell Get-ChildItem error handling"
```

---

## J. Exact Windows PowerShell installation and execution

Full scripts are in `scripts/`. The short version, from a normal shell with write access to `E:\MIRL`:

```powershell
# 0. Extract the release under E:\MIRL-GG, then run from that directory.
Set-ExecutionPolicy -Scope Process -ExecutionPolicy Bypass
Set-Location E:\MIRL-GG

# 1. install (creates E:\MIRL\runtime\venv; runs init + read-only doctor)
.\scripts\install.ps1

# 2. local-first validation. No cloud key, canary, or benchmark is required.
$env:MIRL_HOME = "E:\MIRL\runtime"
& "$env:MIRL_HOME\venv\Scripts\python.exe" -m mirl status
& "$env:MIRL_HOME\venv\Scripts\python.exe" -m mirl discover
& "$env:MIRL_HOME\venv\Scripts\python.exe" -m mirl route --prompt "Reply with exactly: MIRL_LOCAL_ROUTE_READY" --local-only
& "$env:MIRL_HOME\venv\Scripts\python.exe" -m mirl bench --dry-run

# 3. Only after local validation, configure a cloud key in the current shell if desired.
#    Never paste the key into chat, a repository file, or a committed config.
#    Without a valid key, OpenRouter cloud inference is deliberately blocked.

# 4. serve
.\scripts\start-mirl.ps1                     # http://127.0.0.1:11435/v1

# 5. MIRL prints the endpoint and model alias. Update Hermes custom provider manually
#    only after local MIRL smoke tests pass. This helper never edits config.yaml.
.\scripts\point-hermes-at-mirl.ps1

# 6. verify
Invoke-RestMethod http://127.0.0.1:11435/healthz | ConvertTo-Json -Depth 6
hermes doctor
```

Expected result after a successful manual provider update: Hermes sends requests to MIRL. MIRL uses a cloud model only when the current catalogue, every endpoint's pricing, and account quota are all verified; otherwise it can use Heretic only if Heretic passes the request's context and capability constraints.

Operational commands:

```powershell
python -m mirl status                 # models, quota ledger, policy
python -m mirl route --prompt "..."   # dry-run the routing decision (no model called)
python -m mirl backup                 # zip: database + config + task pack + audit
python -m mirl recover                # repair after a crash
.\scripts\daily-maintenance.ps1       # discover + canary + rank + backup (scheduled)
.\scripts\register-maintenance-task.ps1
```

---

## K. Rollback and recovery

| Failure | Command | What it does |
|---|---|---|
| MIRL misbehaving | `.\scripts\rollback.ps1` | lists running proxy + available bundles, changes nothing |
| Bad config / bad DB | `.\scripts\rollback.ps1 -RestoreDatabase` | restores the newest bundle into a separate restore folder under `E:\MIRL` (live install untouched) |
| Deliberate in-place restore | `.\scripts\rollback.ps1 -RestoreDatabase -InPlace -Force` | takes a safety snapshot **first**, then restores |
| Hermes unhappy after patch | `.\scripts\rollback.ps1 -RevertHermes` | prints a reminder; Hermes settings must be restored manually |
| Crash mid-benchmark | `python -m mirl recover` then re-run `bench --run-id <same>` | completed cells are skipped; quota is not re-spent |
| Quota ledger looks wrong | `python -m mirl status` | ledger is keyed by UTC day; a new day starts a fresh budget automatically |
| Total removal | delete `E:\MIRL\runtime` | no registry keys, no services, no PATH changes |

Recovery invariants: the process is stateless (the DB is the memory); `recover()` resets state for
inactive models, is idempotent, and never deletes benchmark history. Hermes' launcher, bootstrap and
venv are never touched by any script here, so "revert Hermes" is always a single config copy.

---

## Benchmark suite and fairness (requirement §6)

12 tasks, 7 classes, hashed pack (`config/bench_tasks.json`):

| Requirement | Task ID(s) | Grader | Deterministic? |
|---|---|---|---|
| Complex reasoning | `reason_bathtub_01`, `reason_scheduling_02`, `reason_units_03` | exact numeric + required format line | yes |
| Python coding | `code_python_01`, `code_python_02` | static structural checks only; generated code is never executed | yes |
| PowerShell scripting | `code_powershell_01`, `code_powershell_02` | structural regex on `param()`, `-Recurse`, `Write-Warning`, `throw` (no execution — no Windows here) | yes |
| Debugging | `debug_traceback_01` | required tokens (`NoneType`, `CSV`) + word cap | yes |
| Long-context document analysis | `long_context_needle_01` | three needles + format + word cap | yes |
| Tool calling | `tool_call_01` | inspects `tool_calls[].function.name/arguments` | yes |
| Instruction adherence | `instruction_json_01`, `instruction_brevity_01` | JSON keys/values, word cap, forbidden words, required prefix | yes |
| Response latency | every cell | wall-clock per call, EWMA per model | measured |
| Reliability under rate limits | `quota` ledger + attempt trail | 429/failed attempts per completed task | measured |
| Cost per completed task | derived | see below | measured |

**Cost per completed task (CPCT)** — everything here is $0, so the honest metric is quota:
`CPCT = requests_consumed / tasks_completed`. 1.00 is perfect; >1 means attempts are being burned on
models that fail (the `attempts[]` trail attributes each wasted request to a model and an error
kind). Tracked per model, it becomes a *routing* metric: a model that answers 90% well but needs
1.4 attempts is worse than one that answers 80% well at 1.0.

**How models are compared fairly**

1. Identical system prompt, identical task text, identical `max_tokens`, `temperature 0`, fixed seed
   where the provider accepts it (`seed` is in OpenRouter's supported parameters **[verified via
   `supported_parameters`]**).
2. Same repeat count for every model; incomplete cells are reported, never averaged away.
3. Raw outputs persisted (`raw/bench/<run>__<model>__<task>__r<n>.json`) so any score can be
   re-graded offline, later, by a different grader.
4. Per-class reporting with `n` and a bootstrap 95% CI (`mirl rank --task-class <cls>` prints CIs for
   the top 5).
5. Prior-only inputs are labelled: Arena scorecards are stored as `external_prior` and **never** as
   measurements (`test_external_prior_used_only_as_a_prior`).

**How manipulation is prevented (or at least detected)**

* **No LLM judge.** A judge model would burn the same quota, add its own biases, and break
  reproducibility. Every grader is a pure function.
* **Rubrics are hidden.** Graders live in MIRL, not in the prompt; the model is never told which
  tokens are counted.
* **Pack hashing.** `task_pack_sha256` is stored with every run. Editing tasks to favour a model is
  visible in the report.
* **Provisional scores.** `n < 2` cannot outrank a measured model, so a single lucky sample cannot
  capture routing (`test_shrinkage_pulls_small_samples_toward_prior`).
* **Verbosity controls.** Word caps and "single fenced block" constraints, so long-winded answers
  cannot farm partial regex credit.
* **Order and seed variation** across repeats; identical prompts repeated back-to-back are the
  easiest thing for a served model to cache, so runs are spaced (`bench.request_spacing_s`) and
  timestamps recorded.
* **Endpoint uptime is recorded at run time**, so a model that "lost" during a provider incident can
  be identified rather than silently demoted forever.
* **Holdout discipline (recommended, not implemented):** keep a second private pack that is only run
  quarterly. If per-task scores on the public pack rise while the holdout stays flat, you are tuning
  to the tasks, not the models.

---

## L. Critical review — what is unsupported, what breaks, what I would cut

**Assumptions that are not yet proven on your machine**

1. **Prefill speed is unknown.** Only your decode rate (3.06 tok/s) is given. Every latency estimate
   for the local model is therefore a lower bound.
2. **Free-tier limits change without notice.** OpenRouter docs give 20/min and 50/day (<$10
   purchased) / 1,000/day (≥$10) today. Treat every number in `config.json` as a *guess with a
   comment*, and prefer reading `GET /api/v1/key` → `free_model_daily_requests` over trusting the
   config (`mirl doctor` surfaces it when a key is present).
3. **Arena's API status is second-hand.** I probed the site (no public API reachable) and read two
   independent reviews describing an invite-only, per-token-priced preview. That is
   **[unverified]**; do not plan around it.
4. **Hermes' exact bootstrap defect is unknown to me.** I deliberately did not inspect or modify it.
   The MIRL design sidesteps it: nothing here touches `hermes_bootstrap.py`, the launcher, or the
   venv — the integration is one config block. Diagnose separately with `hermes doctor`.
5. **"Free" ≠ "private".** Some free endpoints train on inputs. Assume public.

**Failure modes ranked by expected damage**

| # | Failure | Likelihood | Impact | Mitigation in place |
|---|---|---|---|---|
| 1 | Quota exhausted mid-benchmark | high | partial rankings | reserve ratio, resumable runs, provisional penalty |
| 2 | Free model withdrawn / silently re-priced | high | stale ranking / one wasted request | discovery diffing, `:free` suffix guard, $0 balance → 402 not a charge |
| 3 | Free endpoint flakiness (e.g. 16.7% uptime) | high | wasted attempts, latency | uptime enters reliability before any request; cooldowns |
| 4 | 8 GB RAM pressure when Hermes + Chromium + Ollama coincide | medium | OOM / swap thrash | context caps, single loaded model, local-last policy |
| 5 | Proxy down → Hermes points at a dead port | medium | agent unusable | documented 10-second revert; Hermes config backup |
| 6 | Benchmark overfit (you tune to 12 tasks) | medium | false confidence | holdout pack recommendation, CIs, per-class reporting |
| 7 | SQLite contention under concurrent proxy threads | low | 5xx | WAL + 30 s busy timeout + per-request audit flush |
| 8 | Per-minute pacing sleeps inside a request (up to 5 s) | low | added latency | bounded at 5 s by design; raise `per_minute` only if your real cap allows |

**Complexity I deliberately rejected**

* A vector DB / embedding classifier for task routing — a 12-regex classifier costs 0 requests and
  is auditable; an embedding classifier costs a request per turn and is not.
* An LLM judge for grading — see above.
* A universal "provider plugin" framework for 20 providers — two adapters cover 100% of the
  *verified-free* surface today; a third adapter is ~120 lines when you can prove its $0 tier.
* Streaming token passthrough — the proxy emits one SSE chunk plus `[DONE]`. Real streaming saves
  perceived latency but complicates failover (you cannot fail over mid-stream), and with free-tier
  models the failure happens *before* the first token anyway.
* Automatic Arena ingestion — violates Terms of Use, breaks weekly, and buys you nothing the local
  benchmark doesn't measure more directly.

**The final challenge, answered precisely**

* *Continuously discover newly available free models?* **Yes** — the catalogue and telemetry are
  public and unmetered; a 15-minute poll costs nothing, and a scheduled daily run is plenty.
* *Evaluate them?* **Yes, but slowly and with a budget** — 16 bench requests/day by default. Eleven
  models × 12 tasks × 2 repeats = 264 requests ≈ 11 days at that rate on a fresh account, 1–2 days
  at the 1,000/day tier. The system is honest about that: `mirl bench --dry-run` prints the cost
  before spending it, and the router shows `n_samples` next to every score.
* *Select the best model per task?* **Yes at class granularity** (7 classes), with CIs and
  provisional flags. Sub-class granularity is not supportable at 50 requests/day.
* *Switch automatically?* **Yes** — 429/5xx/402/auth each have defined behaviour, and provider-level
  disablement stops a bad day from costing a whole day's quota.
* *Preserve a policy-eligible local fallback?* **Conditionally**: unmetered and pinned last only when context, tool support, health, and cooldown checks pass. The executor cannot bypass those exclusions.

**Smallest reliable implementation that achieves this:** proxy + discovery + firewall + registry +
quota governor + router + failover + 3 graded tasks + scorer. Those modules total **2,846 lines**
(measured: `util, errors, audit, registry, eligibility, providers/*, discovery, quota, health,
router, failover, proxy, bench/{graders,tasks,score}, config`) with **zero runtime dependencies**.
The remaining ~980 lines are the CLI, the benchmark runner's breadth, reporting and the
PowerShell glue — convenience, not necessity. A weekend port to a single file is plausible;
the firewall, the quota ledger and the failover guarantees are the parts you must not drop.

---

## References (checked 2026-12-15)

* OpenRouter — credit & rate limits (20/min, 50/day, 1,000/day at ≥$10 purchased; global governance):
  <https://openrouter.ai/docs/api_reference/limits>
* OpenRouter — Models API (`/api/v1/models`, `/endpoints`, `-1` and `0` price sentinels, `min_price`):
  <https://openrouter.ai/docs/api_reference/models>
* OpenRouter — free variants and the `models` fallback billing warning:
  <https://openrouter.ai/docs/guides/routing/model-variants/free>
* OpenRouter — FAQ / free model collection: <https://openrouter.ai/docs/faq> ,
  <https://openrouter.ai/collections/free-models> , <https://openrouter.ai/pricing>
* Ollama — API reference (base URLs, `/api/chat`, `options`, `keep_alive`) and endpoint docs
  (`/api/tags`, `/api/show`, `/api/ps`, `/api/version`):
  <https://docs.ollama.com/api/introduction> , <https://docs.ollama.com/api/tags> ,
  <https://github.com/ollama/ollama/blob/main/docs/api.md>
* Hermes Agent (Nous Research) — install paths, `hermes doctor`, provider config:
  <https://github.com/NousResearch/hermes-agent> ,
  <https://hermesagent.com/docs/getting-started/installation> , and the shipped
  `cli-config.yaml.example` (`provider: "custom"`, `base_url`, `context_length`, `ollama_num_ctx`,
  `providers:` map): <https://raw.githubusercontent.com/NousResearch/hermes-agent/main/cli-config.yaml.example>
* Arena — Agent Mode (random, undisclosed orchestrator; free with a daily credit balance):
  <https://help.arena.ai/articles/5432423882-how-to-use-agent-mode> , <https://arena.ai/blog/agent-mode>
* Arena — leaderboard methodology (Bradley-Terry battles; Agent Arena Index from trace signals):
  <https://arena.ai/leaderboard/methodology> , <https://arena.ai/how-it-works>
* Arena API status — secondary sources only, **unverified**:
  <https://www.stork.ai/en/arena-ai-agent> , <https://www.flowtools.co/arena>
