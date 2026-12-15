"""Model discovery: adapters -> eligibility firewall -> registry.

Discovery is intentionally cheap and repeatable:
  * OpenRouter's /models catalogue is public and unauthenticated (no quota).
  * /models/{id}/endpoints gives per-provider uptime/latency telemetry (no quota).
  * A discovery cycle therefore costs 0 requests, and can run every few hours.
"""
from __future__ import annotations

import time
from typing import Any

from .audit import AuditLog
from .config import Config
from .eligibility import FREE, admit
from .errors import ProviderError
from .providers import build_adapters
from .providers.openrouter import OpenRouterAdapter
from .registry import Registry
from .util import now_iso


class Discovery:
    def __init__(self, cfg: Config, registry: Registry, audit: AuditLog,
                 adapters: dict[str, Any] | None = None):
        self.cfg = cfg
        self.registry = registry
        self.audit = audit
        self.adapters = adapters if adapters is not None else build_adapters(cfg)

    # ------------------------------------------------------------------ #
    def run(self, *, verify_endpoints: bool | None = None, dry_run: bool = False) -> dict:
        policy = self.cfg.get("policy", {})
        or_spec = self.cfg.provider("openrouter")
        require_suffix = bool(policy.get("require_free_suffix", True))
        min_uptime = float(self.cfg.get("health.min_uptime_pct", 0.0))
        if verify_endpoints is None:
            verify_endpoints = bool(or_spec.get("verify_endpoints", True))
        stale_s = float(self.cfg.get("health.endpoint_stale_s", 21600))

        report: dict[str, Any] = {
            "started": now_iso(), "providers": {}, "new": [], "changed": [], "removed": [],
            "telemetry_calls": 0, "errors": [],
        }

        for name, adapter in self.adapters.items():
            prov_report = {"discovered": 0, "eligible": 0, "ineligible": 0}
            try:
                records = adapter.discover()
            except ProviderError as exc:
                report["errors"].append({"provider": name, "error": exc.as_dict()})
                self.audit.write("discovery_failed", provider=name, error=exc.as_dict())
                report["providers"][name] = prov_report
                continue

            seen: set[str] = set()
            for rec in records:
                if name == "openrouter":
                    # Two-stage admission: the price firewall runs first (pure function of
                    # the catalogue payload), and only candidates that survive it are worth a
                    # telemetry call. On a 469-model catalogue this is ~13 calls, not 469.
                    rec = admit(rec, policy, require_free_suffix=require_suffix)
                    summary = None
                    if (verify_endpoints and rec["price_class"] == FREE
                            and isinstance(adapter, OpenRouterAdapter)):
                        summary = self._endpoint_summary(adapter, rec, stale_s)
                        if summary is not None:
                            report["telemetry_calls"] += 1
                            rec = admit(rec, policy, require_free_suffix=require_suffix,
                                        endpoint_summary=summary, min_uptime_pct=min_uptime)
                else:
                    rec = admit(rec, policy, require_free_suffix=require_suffix)

                seen.add(rec["pk"])
                if dry_run:
                    if rec.get("eligible"):
                        prov_report["eligible"] += 1
                    else:
                        prov_report["ineligible"] += 1
                    prov_report["discovered"] += 1
                    continue

                is_new, changed = self.registry.upsert_model(rec)
                if rec.get("eligible"):
                    prov_report["eligible"] += 1
                else:
                    prov_report["ineligible"] += 1
                prov_report["discovered"] += 1
                if is_new:
                    report["new"].append({"pk": rec["pk"], "price_class": rec["price_class"],
                                          "eligible": rec["eligible"], "reasons": rec["reasons"]})
                    self.audit.write("model_new", pk=rec["pk"], price_class=rec["price_class"],
                                     eligible=rec["eligible"], reasons=rec["reasons"])
                elif changed:
                    report["changed"].append({"pk": rec["pk"], "price_class": rec["price_class"],
                                              "eligible": rec["eligible"], "reasons": rec["reasons"]})
                    self.audit.write("model_changed", pk=rec["pk"], price_class=rec["price_class"],
                                     eligible=rec["eligible"], reasons=rec["reasons"])

            if not dry_run:
                for pk in self.registry.mark_missing(name, seen):
                    report["removed"].append(pk)
                    self.audit.write("model_removed", pk=pk)
            report["providers"][name] = prov_report

        report["finished"] = now_iso()
        if not dry_run:
            self.registry.kv_set("last_discovery", report["finished"])
            self.audit.write("discovery_complete",
                             counts={k: v for k, v in report["providers"].items()},
                             new=len(report["new"]), changed=len(report["changed"]),
                             removed=len(report["removed"]), telemetry_calls=report["telemetry_calls"])
        return report

    # ------------------------------------------------------------------ #
    def _endpoint_summary(self, adapter: OpenRouterAdapter, rec: dict, stale_s: float) -> dict | None:
        """Cached, quota-free availability telemetry for one model."""
        pk = rec["pk"]
        try:
            st = self.registry.state(pk)
        except Exception:                                        # pragma: no cover
            st = {}
        ts = st.get("telemetry_ts") or 0
        if ts and (time.time() - float(ts)) < stale_s:
            cached = self.registry.kv_get(f"epsum:{pk}")
            if cached:
                return cached
        try:
            summary = adapter.free_endpoint_summary(rec["model_id"])
        except ProviderError as exc:
            self.audit.write("telemetry_failed", pk=pk, error=exc.as_dict())
            return None
        self.registry.kv_set(f"epsum:{pk}", summary)
        self.registry.set_uptime(pk, summary.get("best_uptime_30m"))
        return summary

    # ------------------------------------------------------------------ #
    def summary_table(self) -> list[dict]:
        rows = []
        for m in self.registry.models(active_only=True):
            st = self.registry.state(m["pk"]) if m["eligible"] else {}
            rows.append({
                "pk": m["pk"],
                "price_class": m["price_class"],
                "eligible": m["eligible"],
                "ctx": m["context_length"],
                "tools": m["supports_tools"],
                "uptime_30m": st.get("uptime_pct"),
                "reasons": ",".join(m["reasons"]),
            })
        return rows
