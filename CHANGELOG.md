# Changelog

## 0.1.1 - 2026-12-15

Corrective release following independent review of 0.1.0.

- Removed executor emergency fallback that could invoke a local model excluded by context or tool-capability filters.
- Ollama now advertises configured `num_ctx` (4096 by default), not the model's theoretical context maximum.
- Reduced default Ollama `keep_alive` from 30 minutes to 5 minutes.
- Fixed OpenAI tool-call argument serialisation to avoid double-encoding JSON strings.
- Added fresh OpenRouter catalogue and full endpoint-price verification immediately before cloud inference. Every listed endpoint must be provably zero-priced.
- Added account-wide OpenRouter quota refresh before cloud inference. Missing credentials, unavailable status, or malformed quota data fail closed. Effective quota ceiling respects reported `used + remaining`.
- Reduced default benchmark allowance to 16 requests/day under the 40-request internal ceiling and 60% route reserve.
- Disabled automatic canaries by default.
- Removed model-generated Python execution from the benchmark grader, including legacy opt-in behaviour.
- Updated Windows defaults to `E:\MIRL\runtime`; Hermes configuration remains untouched and integration is manual.
- Updated maintenance script ordering and no-inference defaults.
- Added regression coverage for failover exclusions, endpoint price checks, account quota sync, tool-argument serialisation, context reporting, and code-execution refusal.

Validation: 90 offline tests pass; Python compilation and CLI init/status/benchmark-dry-run smoke checks pass in the Linux build environment. Windows PowerShell, real Ollama, authenticated OpenRouter inference, and Hermes end-to-end remain unverified.

## 0.1.0 - supplied baseline

Initial release supplied for independent audit. See `MIRL_ARCHITECTURE.md` for the original design and baseline evidence.
