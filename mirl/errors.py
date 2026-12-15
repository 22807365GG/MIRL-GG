"""Error taxonomy. The `kind` drives failover policy, so keep it small and explicit."""
from __future__ import annotations

# Retryable on another model/provider in the same request:
RETRY_NEXT = "next_model"
# Retryable only after a delay (do not hammer):
RETRY_AFTER_DELAY = "retry_after"
# Fatal for the provider for the rest of the day (auth/billing/misconfiguration):
PROVIDER_DISABLED = "provider_disabled"

KINDS = {
    "rate_limited": RETRY_NEXT,      # 429 from OpenRouter or upstream provider
    "unavailable": RETRY_NEXT,       # 5xx / connection reset / timeout
    "network": RETRY_NEXT,           # DNS / TLS / socket
    "model_gone": RETRY_NEXT,        # 404 model-not-found
    "bad_request": RETRY_NEXT,       # 400 that is model-specific (e.g. context too small)
    "auth": PROVIDER_DISABLED,       # 401 / 403
    "payment_required": PROVIDER_DISABLED,   # 402 (negative balance) - never top up
    "config": PROVIDER_DISABLED,     # our own misconfiguration
    "policy_blocked": RETRY_NEXT,    # free-only guard refused to call a paid model
    "quota_local": RETRY_NEXT,       # local budget exhausted
}


class ProviderError(Exception):
    def __init__(self, kind: str, message: str, *, status: int | None = None,
                 retry_after: float | None = None, model: str | None = None,
                 provider: str | None = None, body_snippet: str | None = None):
        super().__init__(message)
        self.kind = kind
        self.status = status
        self.retry_after = retry_after
        self.model = model
        self.provider = provider
        self.body_snippet = body_snippet

    @property
    def failover_class(self) -> str:
        return KINDS.get(self.kind, RETRY_NEXT)

    def as_dict(self) -> dict:
        return {
            "kind": self.kind,
            "status": self.status,
            "message": str(self),
            "retry_after": self.retry_after,
            "model": self.model,
            "provider": self.provider,
        }


class PolicyViolation(RuntimeError):
    """Raised when code would violate the free-only / no-paid-model contract."""
