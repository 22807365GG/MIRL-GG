# External review request: MIRL-GG 0.1.1

Repository: https://github.com/22807365GG/MIRL-GG

Please conduct an independent, adversarial engineering and security review of this private repository. Do not assume the README or architecture document is correct. Inspect the source and tests.

## Review objectives

1. Verify that no paid OpenRouter model or endpoint can be selected or called. Inspect model IDs, catalogue pricing, every endpoint pricing field, pre-inference revalidation, fallback behaviour, and all alternate code paths.
2. Verify that OpenRouter account-wide quota is refreshed before each cloud inference and that missing, malformed, stale, or inconsistent quota data fails closed. Identify races or provider semantics that make this guarantee incomplete.
3. Verify that the executor never bypasses router exclusions for context length, tool support, health, cooldown, eligibility, or quota.
4. Verify that model-generated code cannot execute through any benchmark, CLI, compatibility flag, or indirect path.
5. Review secret handling, loopback proxy exposure, HTTP request handling, audit redaction, SQLite state, PowerShell scripts, install/rollback safety, and dependency/supply-chain assumptions.
6. Inspect test quality. Identify tests that merely assert source strings rather than behaviour, missing boundary cases, and false confidence from mocks.
7. Assess whether the design is suitable for a Windows laptop with 8 GB RAM, local Ollama at `127.0.0.1:11436`, and a 4B Q4 model configured for 4096 context.

## Required output

Return findings ranked Critical / High / Medium / Low. For each finding, include file and line references, a concrete exploit or failure scenario, impact, confidence, and a minimal remediation. Distinguish confirmed defects from hypotheses. Do not make changes or open a pull request without explicit approval from the repository owner.

## Known validation boundary

The current maintainer-side validation reports 91 offline tests passing plus Python compilation and CLI init/status/benchmark-dry-run smoke checks in a Linux environment. Windows PowerShell execution, the owner's actual Ollama service, authenticated OpenRouter inference, and Hermes integration have not been tested in this environment. Treat those as unverified.

## Privacy and safety

Do not request, reveal, or test with live API keys. Do not run paid inference. Do not send private prompts or user data to external services. All testing must be local, deterministic, and non-billable.
