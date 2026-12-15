"""Persistent model registry + quota ledger + benchmark store (SQLite, WAL).

Everything MIRL learns lives here, which is what makes restart-recovery trivial:
the process is stateless, the database is the memory.
"""
from __future__ import annotations

import json
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any, Iterable

from .util import now_iso, utc_day

SCHEMA = """
CREATE TABLE IF NOT EXISTS kv (k TEXT PRIMARY KEY, v TEXT NOT NULL);

CREATE TABLE IF NOT EXISTS models (
    pk              TEXT PRIMARY KEY,          -- "<provider>:<model_id>"
    provider        TEXT NOT NULL,
    model_id        TEXT NOT NULL,
    display_name    TEXT,
    context_length  INTEGER,
    max_completion  INTEGER,
    supports_tools  INTEGER DEFAULT 0,
    price_class     TEXT NOT NULL,             -- FREE | UNKNOWN | PAID
    price_detail    TEXT,
    eligible        INTEGER NOT NULL DEFAULT 0,
    reasons         TEXT,
    meta            TEXT,
    first_seen      TEXT NOT NULL,
    last_seen       TEXT NOT NULL,
    seen_count      INTEGER NOT NULL DEFAULT 1,
    active          INTEGER NOT NULL DEFAULT 1
);

CREATE TABLE IF NOT EXISTS model_state (
    pk                TEXT PRIMARY KEY,
    consecutive_fail  INTEGER NOT NULL DEFAULT 0,
    cooldown_until    REAL NOT NULL DEFAULT 0,
    ewma_latency_ms   REAL,
    success_count     INTEGER NOT NULL DEFAULT 0,
    fail_count        INTEGER NOT NULL DEFAULT 0,
    last_ok           TEXT,
    last_error        TEXT,
    last_kind         TEXT,
    uptime_pct        REAL,
    telemetry_ts      REAL
);

CREATE TABLE IF NOT EXISTS bench_runs (
    run_id          TEXT NOT NULL,
    pk              TEXT NOT NULL,
    task_id         TEXT NOT NULL,
    task_class      TEXT NOT NULL,
    repeat_idx      INTEGER NOT NULL,
    ok              INTEGER NOT NULL,
    score           REAL NOT NULL DEFAULT 0,
    latency_ms      REAL,
    prompt_tokens   INTEGER,
    completion_tokens INTEGER,
    error_kind      TEXT,
    raw_path        TEXT,
    ts              TEXT NOT NULL,
    PRIMARY KEY (run_id, pk, task_id, repeat_idx)
);

CREATE TABLE IF NOT EXISTS quota (
    provider TEXT NOT NULL,
    day      TEXT NOT NULL,
    used     INTEGER NOT NULL DEFAULT 0,
    blocked  INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (provider, day)
);

CREATE TABLE IF NOT EXISTS external_scores (
    source     TEXT NOT NULL,      -- e.g. "arena_manual"
    model_key  TEXT NOT NULL,      -- model name as written on the leaderboard
    task_class TEXT NOT NULL,      -- "overall" or a MIRL class
    score      REAL NOT NULL,      -- normalised 0..1 prior
    note       TEXT,
    imported   TEXT NOT NULL,
    PRIMARY KEY (source, model_key, task_class)
);
"""


class Registry:
    def __init__(self, path: str | Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(str(self.path), check_same_thread=False, timeout=30)
        self._conn.row_factory = sqlite3.Row
        with self._lock:
            self._conn.execute("PRAGMA journal_mode=WAL")
            self._conn.execute("PRAGMA synchronous=NORMAL")
            self._conn.executescript(SCHEMA)
            self._conn.commit()

    # ------------------------------------------------------------------ #
    def close(self) -> None:
        with self._lock:
            self._conn.close()

    def _exec(self, sql: str, params: Iterable[Any] = ()) -> sqlite3.Cursor:
        with self._lock:
            cur = self._conn.execute(sql, tuple(params))
            self._conn.commit()
            return cur

    # ---- kv ----------------------------------------------------------- #
    def kv_get(self, key: str, default: Any = None) -> Any:
        row = self._exec("SELECT v FROM kv WHERE k=?", (key,)).fetchone()
        return json.loads(row["v"]) if row else default

    def kv_set(self, key: str, value: Any) -> None:
        self._exec("INSERT INTO kv(k,v) VALUES(?,?) ON CONFLICT(k) DO UPDATE SET v=excluded.v",
                   (key, json.dumps(value, default=str)))

    # ---- models ------------------------------------------------------- #
    def upsert_model(self, rec: dict) -> tuple[bool, bool]:
        """Insert/refresh a model row. Returns (is_new, changed)."""
        pk = rec["pk"]
        row = self._exec("SELECT * FROM models WHERE pk=?", (pk,)).fetchone()
        blob_meta = json.dumps(rec.get("meta") or {}, sort_keys=True, default=str)
        blob_price = json.dumps(rec.get("price_detail") or {}, sort_keys=True, default=str)
        reasons = json.dumps(rec.get("reasons") or [])
        ts = now_iso()
        if row is None:
            self._exec(
                """INSERT INTO models(pk,provider,model_id,display_name,context_length,max_completion,
                       supports_tools,price_class,price_detail,eligible,reasons,meta,first_seen,last_seen,seen_count,active)
                   VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,1,1)""",
                (pk, rec["provider"], rec["model_id"], rec.get("display_name"), rec.get("context_length"),
                 rec.get("max_completion"), int(bool(rec.get("supports_tools"))), rec["price_class"],
                 blob_price, int(bool(rec.get("eligible"))), reasons, blob_meta, ts, ts),
            )
            return True, True
        changed = (
            row["price_class"] != rec["price_class"]
            or int(row["eligible"]) != int(bool(rec.get("eligible")))
            or row["context_length"] != rec.get("context_length")
            or int(row["supports_tools"]) != int(bool(rec.get("supports_tools")))
            or row["reasons"] != reasons
        )
        self._exec(
            """UPDATE models SET display_name=?, context_length=?, max_completion=?, supports_tools=?,
                   price_class=?, price_detail=?, eligible=?, reasons=?, meta=?, last_seen=?,
                   seen_count=seen_count+1, active=1 WHERE pk=?""",
            (rec.get("display_name"), rec.get("context_length"), rec.get("max_completion"),
             int(bool(rec.get("supports_tools"))), rec["price_class"], blob_price,
             int(bool(rec.get("eligible"))), reasons, blob_meta, ts, pk),
        )
        return False, changed

    def mark_missing(self, provider: str, seen_pks: set[str]) -> list[str]:
        """Deactivate models a provider no longer advertises."""
        rows = self._exec("SELECT pk FROM models WHERE provider=? AND active=1", (provider,)).fetchall()
        stale = [r["pk"] for r in rows if r["pk"] not in seen_pks]
        for pk in stale:
            self._exec("UPDATE models SET active=0, eligible=0 WHERE pk=?", (pk,))
        return stale

    def models(self, eligible_only: bool = False, active_only: bool = True) -> list[dict]:
        sql = "SELECT * FROM models WHERE 1=1"
        if eligible_only:
            sql += " AND eligible=1"
        if active_only:
            sql += " AND active=1"
        sql += " ORDER BY provider, model_id"
        out = []
        for row in self._exec(sql).fetchall():
            out.append({
                "pk": row["pk"], "provider": row["provider"], "model_id": row["model_id"],
                "display_name": row["display_name"], "context_length": row["context_length"],
                "max_completion": row["max_completion"], "supports_tools": bool(row["supports_tools"]),
                "price_class": row["price_class"],
                "price_detail": json.loads(row["price_detail"] or "{}"),
                "eligible": bool(row["eligible"]), "reasons": json.loads(row["reasons"] or "[]"),
                "meta": json.loads(row["meta"] or "{}"),
                "first_seen": row["first_seen"], "last_seen": row["last_seen"],
                "seen_count": row["seen_count"], "active": bool(row["active"]),
            })
        return out

    def get_model(self, pk: str) -> dict | None:
        for m in self.models(active_only=False):
            if m["pk"] == pk:
                return m
        return None

    # ---- health state -------------------------------------------------- #
    def state(self, pk: str) -> dict:
        row = self._exec("SELECT * FROM model_state WHERE pk=?", (pk,)).fetchone()
        if row is None:
            self._exec("INSERT OR IGNORE INTO model_state(pk) VALUES(?)", (pk,))
            row = self._exec("SELECT * FROM model_state WHERE pk=?", (pk,)).fetchone()
        return dict(row)

    def update_state(self, pk: str, **fields: Any) -> None:
        if not fields:
            return
        self.state(pk)          # ensure the row exists, otherwise UPDATE is a silent no-op
        cols = ", ".join(f"{k}=?" for k in fields)
        self._exec(f"UPDATE model_state SET {cols} WHERE pk=?", (*fields.values(), pk))

    def on_success(self, pk: str, latency_ms: float | None, alpha: float = 0.35) -> None:
        st = self.state(pk)
        ew = st["ewma_latency_ms"]
        new_ew = (alpha * float(latency_ms) + (1 - alpha) * float(ew)) if (ew is not None and latency_ms is not None) else (latency_ms if latency_ms is not None else ew)
        self.update_state(pk, consecutive_fail=0, cooldown_until=0, ewma_latency_ms=new_ew,
                          success_count=st["success_count"] + 1, last_ok=now_iso(), last_kind=None)

    def on_failure(self, pk: str, kind: str, message: str, cooldown_s: float,
                   fail_threshold: int = 2) -> None:
        st = self.state(pk)
        fails = st["consecutive_fail"] + 1
        cooldown = time.time() + cooldown_s if fails >= fail_threshold or kind in ("auth", "payment_required") else st["cooldown_until"]
        self.update_state(pk, consecutive_fail=fails, cooldown_until=cooldown,
                          fail_count=st["fail_count"] + 1, last_error=str(message)[:400],
                          last_kind=kind)

    def set_uptime(self, pk: str, uptime_pct: float | None) -> None:
        self.update_state(pk, uptime_pct=uptime_pct, telemetry_ts=time.time())

    # ---- benchmark store ---------------------------------------------- #
    def bench_record(self, rec: dict) -> bool:
        try:
            self._exec(
                """INSERT INTO bench_runs(run_id,pk,task_id,task_class,repeat_idx,ok,score,latency_ms,
                       prompt_tokens,completion_tokens,error_kind,raw_path,ts)
                   VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (rec["run_id"], rec["pk"], rec["task_id"], rec["task_class"], rec["repeat_idx"],
                 int(bool(rec.get("ok"))), float(rec.get("score", 0.0)), rec.get("latency_ms"),
                 rec.get("prompt_tokens"), rec.get("completion_tokens"), rec.get("error_kind"),
                 rec.get("raw_path"), now_iso()),
            )
            return True
        except sqlite3.IntegrityError:
            return False    # already done -> resume-safe

    def bench_done(self, run_id: str) -> set[tuple[str, str, int]]:
        rows = self._exec("SELECT pk,task_id,repeat_idx FROM bench_runs WHERE run_id=?", (run_id,)).fetchall()
        return {(r["pk"], r["task_id"], r["repeat_idx"]) for r in rows}

    def bench_rows(self, pk: str | None = None, task_class: str | None = None,
                   days: int | None = None) -> list[dict]:
        sql = "SELECT * FROM bench_runs WHERE 1=1"
        params: list[Any] = []
        if pk:
            sql += " AND pk=?"
            params.append(pk)
        if task_class:
            sql += " AND task_class=?"
            params.append(task_class)
        rows = self._exec(sql, params).fetchall()
        return [dict(r) for r in rows]

    def bench_stats(self, task_class: str | None = None) -> dict[str, dict]:
        """Per-model aggregate used by the scorer."""
        rows = self._exec(
            """SELECT pk, task_class, COUNT(*) n, AVG(score) mean_score,
                      SUM(ok) ok_n, AVG(CASE WHEN ok=1 THEN latency_ms END) avg_latency
               FROM bench_runs GROUP BY pk, task_class""").fetchall()
        out: dict[str, dict] = {}
        for r in rows:
            out.setdefault(r["pk"], {})[r["task_class"]] = {
                "n": r["n"], "mean_score": r["mean_score"] or 0.0,
                "ok_n": r["ok_n"] or 0, "avg_latency": r["avg_latency"],
            }
            if task_class and r["task_class"] != task_class:
                continue
            agg = out[r["pk"]].setdefault("__combined__", {"n": 0, "score_sum": 0.0, "ok": 0, "lat_sum": 0.0, "lat_n": 0})
            agg["n"] += r["n"]
            agg["score_sum"] += (r["mean_score"] or 0.0) * r["n"]
            agg["ok"] += (r["ok_n"] or 0)
            if r["avg_latency"]:
                agg["lat_sum"] += r["avg_latency"] * r["n"]
                agg["lat_n"] += r["n"]
        for pk, by_class in out.items():
            agg = by_class.get("__combined__")
            if agg and agg["n"]:
                agg["mean_score"] = agg["score_sum"] / agg["n"]
                agg["avg_latency"] = (agg["lat_sum"] / agg["lat_n"]) if agg["lat_n"] else None
                agg["success_rate"] = agg["ok"] / agg["n"]
        return out

    # ---- quota -------------------------------------------------------- #
    def quota_used(self, provider: str, day: str | None = None) -> int:
        day = day or utc_day()
        row = self._exec("SELECT used FROM quota WHERE provider=? AND day=?", (provider, day)).fetchone()
        return int(row["used"]) if row else 0

    def quota_consume(self, provider: str, n: int = 1, day: str | None = None) -> int:
        day = day or utc_day()
        self._exec("INSERT INTO quota(provider,day,used) VALUES(?,?,0) ON CONFLICT(provider,day) DO NOTHING",
                   (provider, day))
        self._exec("UPDATE quota SET used=used+? WHERE provider=? AND day=?", (n, provider, day))
        return self.quota_used(provider, day)

    def quota_block(self, provider: str, day: str | None = None) -> None:
        day = day or utc_day()
        self._exec("INSERT INTO quota(provider,day,used,blocked) VALUES(?,?,0,1) "
                   "ON CONFLICT(provider,day) DO UPDATE SET blocked=1", (provider, day))

    def quota_blocked(self, provider: str, day: str | None = None) -> bool:
        day = day or utc_day()
        row = self._exec("SELECT blocked FROM quota WHERE provider=? AND day=?", (provider, day)).fetchone()
        return bool(row and row["blocked"])

    # ---- external (manual) scores ------------------------------------- #
    def import_external_score(self, source: str, model_key: str, task_class: str, score: float,
                              note: str = "") -> None:
        self._exec(
            """INSERT INTO external_scores(source,model_key,task_class,score,note,imported)
               VALUES(?,?,?,?,?,?) ON CONFLICT(source,model_key,task_class)
               DO UPDATE SET score=excluded.score, note=excluded.note, imported=excluded.imported""",
            (source, model_key, task_class, float(score), note, now_iso()),
        )

    def external_scores(self, source: str = "arena_manual") -> list[dict]:
        rows = self._exec("SELECT * FROM external_scores WHERE source=?", (source,)).fetchall()
        return [dict(r) for r in rows]

    # ---- maintenance --------------------------------------------------- #
    def backup_to(self, dest: str | Path) -> Path:
        dest = Path(dest)
        dest.parent.mkdir(parents=True, exist_ok=True)
        with self._lock:
            target = sqlite3.connect(str(dest))
            try:
                self._conn.backup(target)
            finally:
                target.close()
        return dest

    def counts(self) -> dict:
        def one(sql: str) -> int:
            row = self._exec(sql).fetchone()
            return int(row[0]) if row else 0
        return {
            "models": one("SELECT COUNT(*) FROM models"),
            "eligible": one("SELECT COUNT(*) FROM models WHERE eligible=1 AND active=1"),
            "bench_runs": one("SELECT COUNT(*) FROM bench_runs"),
            "quota_rows": one("SELECT COUNT(*) FROM quota"),
        }
