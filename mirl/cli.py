"""MIRL command line.

    python -m mirl init
    python -m mirl doctor
    python -m mirl discover
    python -m mirl health [--canary 2]
    python -m mirl bench [--repeats 2] [--classes code_python]
    python -m mirl rank [--task-class code_python]
    python -m mirl route --prompt "..."
    python -m mirl serve [--port 11435]
    python -m mirl backup / restore / recover / status

Every command is idempotent and safe to re-run. None of them can spend money.
"""
from __future__ import annotations

import argparse
import json
import shutil
import sys
import zipfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from . import __version__
from .bench.score import compute as compute_scores, ranking_confidence, render_markdown
from .bench.tasks import classes_in, estimate_pack_requests, load_task_pack
from .config import DEFAULTS, Config, default_home, load_config
from .reporting import table, write_report
from .system import System, build_system
from .util import atomic_write_json, now_iso, read_json

DEFAULT_TASK_PACK = "config/bench_tasks.json"


# --------------------------------------------------------------------------- #
# helpers
# --------------------------------------------------------------------------- #

def _emit(obj: Any) -> None:
    print(json.dumps(obj, indent=2, default=str))


def _system(args: argparse.Namespace) -> System:
    home = Path(args.home) if getattr(args, "home", None) else None
    return build_system(home, Path(args.config) if getattr(args, "config", None) else None)


def _task_pack(args: argparse.Namespace) -> dict:
    pack_path = getattr(args, "pack", None)
    if not pack_path:
        pack_path = Path(args.home or default_home()) / "bench_tasks.json"
        if not Path(pack_path).exists():
            pack_path = Path(__file__).resolve().parent.parent / DEFAULT_TASK_PACK
    return load_task_pack(pack_path)


# --------------------------------------------------------------------------- #
# init / doctor
# --------------------------------------------------------------------------- #

def cmd_init(args: argparse.Namespace) -> int:
    home = Path(args.home or default_home())
    for sub in ("logs", "reports", "raw", "backups"):
        (home / sub).mkdir(parents=True, exist_ok=True)

    cfg_path = home / "config.json"
    if cfg_path.exists() and not args.force:
        print(f"[skip] {cfg_path} already exists (use --force to rewrite with defaults)")
    else:
        atomic_write_json(cfg_path, DEFAULTS)
        print(f"[ok] wrote {cfg_path}")

    pack_dst = home / "bench_tasks.json"
    pack_src = Path(__file__).resolve().parent.parent / DEFAULT_TASK_PACK
    if pack_dst.exists() and not args.force:
        print(f"[skip] {pack_dst} already exists")
    elif pack_src.exists():
        shutil.copyfile(pack_src, pack_dst)
        print(f"[ok] copied task pack -> {pack_dst}")
    else:
        print(f"[warn] shipped task pack not found at {pack_src}")

    gitignore = home / ".gitignore"
    if not gitignore.exists():
        gitignore.write_text("config.json\nmirl.db*\nlogs/\nraw/\nreports/\nbackups/\n"
                             "*.key\n.env\n", encoding="utf-8")
        print(f"[ok] wrote {gitignore} (secrets and databases never get committed)")

    system = build_system(home)
    rec = system.recover()
    system.close()
    print(f"[ok] registry ready at {home / 'mirl.db'} ({rec['counts']})")
    print("\nNext:  python -m mirl doctor && python -m mirl discover")
    return 0


def cmd_doctor(args: argparse.Namespace) -> int:
    system = _system(args)
    cfg = system.cfg
    checks: list[dict] = []

    checks.append({"check": "python", "ok": sys.version_info >= (3, 10),
                   "detail": sys.version.split()[0]})
    checks.append({"check": "home writable", "ok": _writable(cfg.home), "detail": str(cfg.home)})
    checks.append({"check": "registry", "ok": cfg.db_path.exists(), "detail": str(cfg.db_path)})

    for name, adapter in system.adapters.items():
        h = adapter.health()
        detail = h.get("version") or h.get("catalog_status") or h.get("error", {})
        checks.append({"check": f"{name} reachable", "ok": bool(h.get("ok")), "detail": str(detail)[:120]})
        if name == "openrouter":
            key_present = bool(cfg.api_key("openrouter"))
            checks.append({"check": "openrouter key present", "ok": key_present,
                           "detail": "env OPENROUTER_API_KEY" if key_present
                                     else "not set: cloud routing disabled until you export it"})
            if h.get("free_model_daily_requests"):
                checks.append({"check": "openrouter free quota", "ok": True,
                               "detail": str(h["free_model_daily_requests"])})

    counts = system.registry.counts()
    checks.append({"check": "eligible models", "ok": counts["eligible"] > 0,
                   "detail": f"{counts['eligible']} eligible / {counts['models']} known"})

    pack_ok = False
    try:
        pack = _task_pack(args)
        pack_ok = len(pack["tasks"]) > 0
        detail = f"{len(pack['tasks'])} tasks, sha256={pack['_sha256'][:12]}"
    except Exception as exc:                                     # noqa: BLE001
        detail = str(exc)
    checks.append({"check": "task pack", "ok": pack_ok, "detail": detail})

    print(table(checks, ["check", "ok", "detail"], ["check", "ok", "detail"]))
    system.close()
    return 0 if all(c["ok"] or "key present" in c["check"] for c in checks) else 1


def _writable(path: Path) -> bool:
    try:
        path.mkdir(parents=True, exist_ok=True)
        probe = path / ".write_probe"
        probe.write_text("ok", encoding="utf-8")
        probe.unlink()
        return True
    except OSError:
        return False


# --------------------------------------------------------------------------- #
# discovery / health
# --------------------------------------------------------------------------- #

def cmd_discover(args: argparse.Namespace) -> int:
    system = _system(args)
    report = system.discovery.run(verify_endpoints=not args.no_verify, dry_run=args.dry_run)
    if args.json:
        _emit(report)
    else:
        for prov, stats in report["providers"].items():
            print(f"[{prov}] discovered={stats['discovered']} eligible={stats['eligible']} "
                  f"ineligible={stats['ineligible']}")
        print(f"new={len(report['new'])} changed={len(report['changed'])} "
              f"removed={len(report['removed'])} telemetry_calls={report['telemetry_calls']}")
        for e in report["errors"]:
            print(f"[error] {e['provider']}: {e['error'].get('message')}")
        if not args.dry_run:
            rows = system.discovery.summary_table()
            print()
            print(table(rows, ["pk", "price_class", "eligible", "ctx", "tools", "uptime_30m", "reasons"]))
            write_report(system.cfg, "discovery-latest.md",
                         "# Discovery report\n\n" + table(rows, ["pk", "price_class", "eligible",
                                                                  "ctx", "tools", "uptime_30m", "reasons"]))
    system.close()
    return 0


def cmd_health(args: argparse.Namespace) -> int:
    system = _system(args)
    prov = system.health.provider_health()
    for name, h in prov.items():
        print(f"[{name}] ok={h.get('ok')} {json.dumps({k: v for k, v in h.items() if k not in ('ok',)}, default=str)[:300]}")
    if args.canary:
        cands = [m for m in system.registry.models(eligible_only=True) if m["provider"] != "ollama"]
        for m in cands[: args.canary]:
            res = system.health.canary(m["pk"])
            print(f"[canary] {m['pk']}: ok={res.get('ok')} kind={res.get('kind')} "
                  f"{res.get('latency_ms') or ''} {res.get('detail') or ''}")
    snap = system.health.snapshot()
    if snap:
        print()
        print(table(snap, ["pk", "eligible", "cooldown_s", "fails", "successes", "failures",
                           "ewma_latency_ms", "uptime_30m", "last_kind"]))
    system.close()
    return 0


# --------------------------------------------------------------------------- #
# benchmark / rank
# --------------------------------------------------------------------------- #

def cmd_bench(args: argparse.Namespace) -> int:
    system = _system(args)
    pack = _task_pack(args)
    models = args.models.split(",") if args.models else None
    repeats = args.repeats
    if repeats is None:
        runner = system.bench_runner()
        n_models = len(models or runner.candidates())
        planned = estimate_pack_requests(pack, n_models, system.cfg.get("bench.repeats", 2),
                                        args.classes.split(",") if args.classes else None)
        print(f"[plan] {n_models} model(s) x tasks x repeats = ~{planned} requests; "
              f"bench budget today: {system.quota.bench_remaining('openrouter')} "
              f"(of {system.quota.bench_budget('openrouter')})")
    if args.dry_run:
        runner = system.bench_runner()
        summary = runner.run(pack, models, repeats=repeats or system.cfg.get("bench.repeats", 2),
                             classes=args.classes.split(",") if args.classes else None,
                             run_id=args.run_id, dry_run=True)
        _emit(summary)
        system.close()
        return 0

    runner = system.bench_runner()
    summary = runner.run(pack, models, repeats=repeats,
                         classes=args.classes.split(",") if args.classes else None,
                         task_ids=args.tasks.split(",") if args.tasks else None,
                         allow_code_exec=args.allow_code_exec, run_id=args.run_id)
    if args.json:
        _emit(summary)
    else:
        print(f"run {summary['run_id']}: made={summary['made']} failed={summary['failed']} "
              f"skipped={summary['skipped']} completed={summary.get('completed')} "
              f"quota_exhausted={summary['quota_exhausted']}")
        for c in summary["cells"][:40]:
            print(f"  {c['pk']:<45} {c['task']:<24} r{c['repeat']} ok={c['ok']} "
                  f"score={c['score']} {c['latency_ms']}ms")
    text = ["# Benchmark run", "", f"- run_id: `{summary['run_id']}`",
            f"- started: {summary['started']}  finished: {summary['finished']}",
            f"- task pack sha256: `{summary['task_pack_sha256']}`",
            f"- models: {', '.join(summary['models'])}",
            f"- repeats: {summary['repeats']}  requests made: {summary['made']}",
            f"- quota exhausted early: {summary['quota_exhausted']}", "",
            table(summary["cells"], ["pk", "task", "class", "repeat", "ok", "score", "latency_ms"])]
    write_report(system.cfg, f"bench-{summary['run_id']}.md", "\n".join(text))
    system.close()
    return 0


def cmd_rank(args: argparse.Namespace) -> int:
    system = _system(args)
    rows = compute_scores(system.registry, system.cfg, task_class=args.task_class)
    if args.json:
        _emit(rows)
    else:
        md = render_markdown(rows, args.task_class)
        print(md)
        write_report(system.cfg, f"rank-{args.task_class or 'combined'}.md", md)
        if args.task_class:
            for r in rows[:5]:
                print(f"  CI {r['pk']}: {ranking_confidence(system.registry, r['pk'], args.task_class)}")
    system.close()
    return 0


def cmd_route(args: argparse.Namespace) -> int:
    system = _system(args)
    plan = system.router.plan(args.prompt, force_class=args.task_class,
                              local_only=args.local_only)
    _emit(plan)
    system.close()
    return 0


# --------------------------------------------------------------------------- #
# serving
# --------------------------------------------------------------------------- #

def cmd_serve(args: argparse.Namespace) -> int:
    from .proxy import run_forever
    system = _system(args)
    rec = system.recover()
    print(f"[recover] {rec['notes'] or 'clean start'}")
    print(f"[serve] http://{system.cfg.get('proxy.host')}:{args.port or system.cfg.get('proxy.port')}/v1 "
          f"(point Hermes at it: provider 'custom', base_url above)")
    run_forever(system, port=args.port)
    return 0


# --------------------------------------------------------------------------- #
# status / backup / restore / recover
# --------------------------------------------------------------------------- #

def cmd_status(args: argparse.Namespace) -> int:
    system = _system(args)
    _emit(system.status())
    system.close()
    return 0


def cmd_backup(args: argparse.Namespace) -> int:
    system = _system(args)
    cfg = system.cfg
    cfg.backups_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    db_snapshot = cfg.backups_dir / f"mirl-{stamp}.db"
    system.registry.backup_to(db_snapshot)          # SQLite online backup API
    bundle = Path(args.out) if args.out else cfg.backups_dir / f"mirl-backup-{stamp}.zip"
    with zipfile.ZipFile(bundle, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.write(db_snapshot, db_snapshot.name)
        for extra in (cfg.config_path, cfg.home / "bench_tasks.json"):
            if Path(extra).exists():
                zf.write(extra, Path(extra).name)
        if cfg.audit_path.exists():
            zf.write(cfg.audit_path, f"logs/{cfg.audit_path.name}")
    db_snapshot.unlink(missing_ok=True)
    manifest = {"created": now_iso(), "bundle": str(bundle), "counts": system.registry.counts(),
                "config": cfg.redacted()}
    atomic_write_json(cfg.backups_dir / f"manifest-{stamp}.json", manifest)
    print(f"[ok] backup -> {bundle}")
    system.close()
    return 0


def cmd_restore(args: argparse.Namespace) -> int:
    bundle = Path(args.file)
    if not bundle.exists():
        print(f"[error] no such bundle: {bundle}")
        return 2
    home = Path(args.home or default_home())
    if home.exists() and any(home.iterdir()) and not args.force:
        print(f"[error] {home} is not empty; refusing to overwrite without --force")
        return 2
    home.mkdir(parents=True, exist_ok=True)
    staging = home / "_restore_staging"
    if staging.exists():
        shutil.rmtree(staging)
    with zipfile.ZipFile(bundle) as zf:
        for member in zf.namelist():
            if member.startswith("/") or ".." in Path(member).parts:
                print(f"[error] unsafe path in bundle: {member}")
                return 2
        zf.extractall(staging)
    db = next(staging.glob("mirl-*.db"), None)
    if db is None:
        print("[error] bundle has no database snapshot")
        return 2
    shutil.copyfile(db, home / "mirl.db")
    for name in ("config.json", "bench_tasks.json"):
        src = staging / name
        if src.exists():
            shutil.copyfile(src, home / name)
    audit = staging / "logs" / "audit.jsonl"
    if audit.exists():
        (home / "logs").mkdir(exist_ok=True)
        shutil.copyfile(audit, home / "logs" / "audit.jsonl")
    shutil.rmtree(staging)
    print(f"[ok] restored database + config into {home}")
    return 0


def cmd_recover(args: argparse.Namespace) -> int:
    system = _system(args)
    rec = system.recover()
    _emit(rec)
    system.close()
    return 0


def cmd_arena_import(args: argparse.Namespace) -> int:
    """Import a *human-collected* Arena scorecard (no scraping, no API abuse).

    Expected JSON: [{"model_key": "z-ai/glm-5.3", "score": 0.72, "note": "text arena rank ..."}]
    Scores must be normalised 0..1 by the human; MIRL only uses them as a *prior*.
    """
    system = _system(args)
    data = read_json(args.file, None)
    if not isinstance(data, list) or not data:
        print("[error] scorecard must be a JSON array of {model_key, score}")
        return 2
    imported = 0
    for row in data:
        key = str(row.get("model_key", "")).strip()
        score = row.get("score")
        if not key or not isinstance(score, (int, float)) or not (0 <= float(score) <= 1):
            print(f"[skip] invalid row: {row}")
            continue
        system.registry.import_external_score("arena_manual", key, row.get("task_class", "overall"),
                                              float(score), str(row.get("note", ""))[:200])
        imported += 1
    system.audit.write("arena_import", rows=imported, file=str(args.file))
    print(f"[ok] imported {imported} manual score(s) as priors (never as measurements)")
    system.close()
    return 0


# --------------------------------------------------------------------------- #
# parser
# --------------------------------------------------------------------------- #

def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="mirl", description=__doc__,
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--home", help="MIRL home directory (default: $MIRL_HOME or ./var)")
    p.add_argument("--config", help="explicit config.json path")
    p.add_argument("--version", action="version", version=f"mirl {__version__}")
    sub = p.add_subparsers(dest="cmd", required=True)

    s = sub.add_parser("init", help="create home, config, task pack, database")
    s.add_argument("--force", action="store_true")
    s.set_defaults(func=cmd_init)

    s = sub.add_parser("doctor", help="environment and provider diagnostics")
    s.set_defaults(func=cmd_doctor)

    s = sub.add_parser("discover", help="scan providers for free-eligible models")
    s.add_argument("--json", action="store_true")
    s.add_argument("--dry-run", action="store_true")
    s.add_argument("--no-verify", action="store_true", help="skip /endpoints telemetry")
    s.set_defaults(func=cmd_discover)

    s = sub.add_parser("health", help="provider + model health, optional canaries")
    s.add_argument("--canary", type=int, default=0, help="number of canary requests (each costs 1; default: 0)")
    s.set_defaults(func=cmd_health)

    s = sub.add_parser("bench", help="run the deterministic benchmark suite")
    s.add_argument("--models", help="comma-separated '<provider>:<model_id>' pks")
    s.add_argument("--classes", help="comma-separated task classes")
    s.add_argument("--tasks", help="comma-separated task ids")
    s.add_argument("--repeats", type=int)
    s.add_argument("--run-id")
    s.add_argument("--allow-code-exec", action="store_true",
                   help="deprecated; generated code is never executed (external OS sandbox required)")
    s.add_argument("--dry-run", action="store_true")
    s.add_argument("--json", action="store_true")
    s.add_argument("--pack", help="path to a task pack JSON")
    s.set_defaults(func=cmd_bench)

    s = sub.add_parser("rank", help="score and rank models")
    s.add_argument("--task-class", choices=classes_hint())
    s.add_argument("--json", action="store_true")
    s.set_defaults(func=cmd_rank)

    s = sub.add_parser("route", help="show the routing plan for a prompt (no model call)")
    s.add_argument("--prompt", required=True)
    s.add_argument("--task-class", choices=classes_hint())
    s.add_argument("--local-only", action="store_true")
    s.set_defaults(func=cmd_route)

    s = sub.add_parser("serve", help="run the OpenAI-compatible proxy for Hermes")
    s.add_argument("--port", type=int)
    s.set_defaults(func=cmd_serve)

    s = sub.add_parser("status", help="registry, quota and policy snapshot")
    s.set_defaults(func=cmd_status)

    s = sub.add_parser("backup", help="zip the database, config and audit log")
    s.add_argument("--out")
    s.set_defaults(func=cmd_backup)

    s = sub.add_parser("restore", help="restore from a backup bundle")
    s.add_argument("file")
    s.add_argument("--force", action="store_true")
    s.set_defaults(func=cmd_restore)

    s = sub.add_parser("recover", help="repair state after a crash/restart")
    s.set_defaults(func=cmd_recover)

    s = sub.add_parser("arena-import", help="import a human-collected Arena scorecard as priors")
    s.add_argument("file")
    s.set_defaults(func=cmd_arena_import)

    return p


def classes_hint() -> list[str]:
    from .classify import CLASSES
    return list(CLASSES)


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        return int(args.func(args) or 0)
    except KeyboardInterrupt:
        print("\n[interrupted]")
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
