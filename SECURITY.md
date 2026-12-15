# Security Policy

## Scope

MIRL-GG is a local-first model discovery and routing layer. The 0.1.1 release is designed to reject paid or unverified OpenRouter model endpoints, enforce an account quota check before cloud inference, and keep secrets out of committed configuration.

## Reporting

Do not publish API keys, account tokens, personal data, or live configuration files in issues or pull requests. Report suspected vulnerabilities privately to the repository owner. Include the affected version, reproducible steps, expected behaviour, actual behaviour, and redacted logs.

## Current limitations

- The preflight pricing check is a fresh provider metadata check, not an atomic guarantee. A provider-side price or routing change after preflight and before request processing remains a residual risk.
- OpenRouter quota refresh is subject to a race if the same account key is used concurrently outside MIRL.
- Windows PowerShell, the target laptop's Ollama instance, authenticated OpenRouter inference, and Hermes end-to-end have not yet been validated for 0.1.1.
- MIRL does not execute model-generated code.

Never commit `.env` files, API keys, `config.json`, SQLite databases, logs, raw prompts, or benchmark outputs containing private content.
