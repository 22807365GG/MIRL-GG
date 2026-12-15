# MIRL-GG independent audit report

Date: 2026-12-15  
Audited baseline: supplied `mirl-0.1.0.zip`  
Corrective release: `0.1.1`

## Scope and provenance

The original ZIP was inspected in the current build environment. Its SHA-256 was `66a80aa70cd0dac09c6936eae6060e09ed88f7e34871d55c894f57ead7476ace`. The archive integrity and its original file manifest were verified before editing. The original baseline test suite passed 76 tests.

The 0.1.1 source is a separate working copy. The original archive was preserved unchanged.

## Confirmed 0.1.0 findings

| Severity | Finding | Evidence / impact | 0.1.1 correction |
|---|---|---|---|
| Critical | Executor could invoke local fallback after router excluded it | Reproduced with a prompt requiring 8,855 tokens against configured 4,096 context. The router excluded local, remote failed, executor still invoked local. This bypassed a hard eligibility decision. | Removed emergency fallback path. Executor only attempts the router-approved chain. Regression tests cover context and tool-capability exclusions. |
| High | Ollama advertised theoretical context instead of configured runtime context | Model reported 40,960 maximum while Ollama was configured with 4,096. Router could overestimate what the running process could accept. | Advertises configured `num_ctx`; theoretical model context is retained separately as metadata. |
| High | OpenAI tool arguments could be double-encoded | Valid JSON argument strings were passed through `json.dumps`, turning the JSON object into a JSON string literal. | Valid JSON strings are preserved, mappings are serialised once, malformed values become `{}`. |
| High | Generated Python could execute in the benchmark process environment | A subprocess timeout and stripped environment are not an OS security sandbox. | Removed the execution implementation. Legacy `python_exec` grading uses static fallback or returns a failed grade. |
| High | Cloud quota ledger did not synchronise provider account usage | Local SQLite usage could not see requests made elsewhere on the same OpenRouter account. | Refreshes account quota before cloud inference. Missing, malformed, or unavailable quota status blocks cloud inference. Uses reported `used + remaining` as the effective ceiling. |
| High | Discovery-time pricing could become stale before inference | Cached model pricing alone did not prove current endpoint pricing. A model could have mixed or unknown endpoint prices. | Fresh catalogue and endpoint pricing recheck before each cloud inference. Every listed endpoint must be provably zero-priced. |
| Medium | Benchmark allowance and automatic canaries were too aggressive for the stated quota | Original defaults allowed up to 24 benchmark requests and scheduled canaries. | Benchmark cap is 16/day under the default 40-request internal ceiling and 60% route reserve. Canary default is zero. |
| Medium | Local keep-alive default was 30 minutes | A long-lived model can retain scarce RAM on an 8 GB machine. | Default reduced to 5 minutes. |
| Medium | Hermes integration script assumed a different config file/schema | User's Hermes setup reports `config.yaml`; automated rewrite assumptions were not verified. | Script only prints provider settings. Hermes config must be updated manually after local smoke tests. |
| Medium | Maintenance helper was defined after an exit path / scheduling flow | Optional benchmark logic could not reliably call the helper. | Moved helper before use and made maintenance inference-free by default. |

## 0.1.1 validation performed

- 91 offline regression tests pass.
- `python -m compileall -q mirl tests tools` passes.
- CLI help, init, status, and benchmark dry-run smoke checks pass in the Linux build environment.
- Tests include failover exclusion, configured context reporting, tool-argument encoding, generated-code non-execution, quota sync, missing quota status, mixed endpoint pricing, missing endpoint pricing, and fresh preflight checks.

## Not verified

- Windows PowerShell parsing or execution. `pwsh` is not available in this build environment.
- The user's actual Ollama service at `127.0.0.1:11436`.
- Authenticated OpenRouter inference. No live key was used.
- Hermes CLI end-to-end operation or any modification to Hermes configuration.
- Arena AI review. The review brief is prepared, but no Arena submission or review has occurred.

## Residual risks

1. A provider can change pricing or routing after MIRL's metadata preflight but before processing the inference request. The check is strong and fail-closed, but not atomic with provider-side execution.
2. Account-wide quota can change concurrently if the same API key is used by another client between quota refresh and inference.
3. A private GitHub repository is not automatically visible to Arena AI. Do not make it public solely to enable a review.
4. A passing offline suite does not establish Windows or live-service compatibility.

## Release decision

0.1.1 is suitable for repository review and controlled local testing. It is not yet approved for Hermes cutover or cloud inference on the user's machine. First validate the local-only path on Windows, then review the private repository, then consider cloud access with the strict free-only and quota gates intact.
