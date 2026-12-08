"""PostgreSQL persistence and service orchestration for handoff batches.

The planning math lives in :mod:`domain.handoff_batch` (pure and deterministic).
This module snapshots the current animals / roster / history tables, runs the
engine with a per-chunk checkpoint sink that commits independently, and stores
the manifest, per-animal rows and recovery audits.  A killed worker or API
process leaves a resumable checkpoint; resuming the same ``batch_id`` reproduces
the identical manifest, bed accounting and forecasts.
"""
from __future__ import annotations

import logging
from typing import Any, Callable

from psycopg.types.json import Jsonb

from core.db import transaction
from core.errors import DomainError
from domain import handoff_batch as hb

log = logging.getLogger(__name__)

_BATCH_FIELDS = (
    "batch_id, fingerprint, params, status, source, actor, cursor, summary, "
    "animals_total, assigned, unassigned, distinct_homes_used, "
    "predicted_successes, created_at, updated_at, completed_at"
)


def _json_safe_row(row: dict[str, Any]) -> dict[str, Any]:
    out = dict(row)
    arrived = out.get("arrived_on")
    if hasattr(arrived, "isoformat"):
        out["arrived_on"] = arrived.isoformat()
    return out


def load_bundle() -> dict[str, list[dict[str, Any]]]:
    """Snapshot the operational tables into the engine's plain-data payload."""
    with transaction() as conn:
        animals = conn.execute(
            "SELECT code, species, weight_kg, quiet_days, needs_isolation, arrived_on "
            "FROM animals ORDER BY code"
        ).fetchall()
        homes = conn.execute(
            "SELECT h.code, h.species, h.max_weight_kg, h.quiet_days, "
            "h.isolation_room, h.capacity, h.active, COALESCE(p.n, 0) AS occupied "
            "FROM foster_homes h "
            "LEFT JOIN (SELECT home, count(*) AS n FROM placements "
            "           WHERE status IN ('accepted','handed_over') GROUP BY home) p "
            "  ON p.home = h.code ORDER BY h.code"
        ).fetchall()
        history = conn.execute(
            "SELECT code, species, weight_kg, weight_limit, quiet_needed, quiet_offered, "
            "isolation_required, isolation_offered, completed "
            "FROM placement_examples ORDER BY code"
        ).fetchall()
    return {
        "animals": [_json_safe_row(dict(r)) for r in animals],
        "homes": [_json_safe_row(dict(r)) for r in homes],
        "history": [dict(r) for r in history],
    }


def get_batch(batch_id: str) -> dict[str, Any]:
    with transaction() as conn:
        row = conn.execute(
            f"SELECT {_BATCH_FIELDS}, manifest, checkpoint, error "
            "FROM handoff_batches WHERE batch_id=%s",
            (batch_id,),
        ).fetchone()
    if row is None:
        raise DomainError(404, "Handoff batch not found")
    return dict(row)


def list_batches(limit: int = 50) -> list[dict[str, Any]]:
    with transaction() as conn:
        rows = conn.execute(
            f"SELECT {_BATCH_FIELDS} FROM handoff_batches "
            "ORDER BY updated_at DESC, batch_id DESC LIMIT %s",
            (max(1, min(limit, 200)),),
        ).fetchall()
    return [dict(r) for r in rows]


def list_reconciliations(batch_id: str) -> list[dict[str, Any]]:
    get_batch(batch_id)
    with transaction() as conn:
        rows = conn.execute(
            "SELECT id, batch_id, report, predicted_successes, actual_completed, "
            "ratio, within_guard, actor, created_at "
            "FROM handoff_reconciliations WHERE batch_id=%s ORDER BY id DESC",
            (batch_id,),
        ).fetchall()
    return [dict(r) for r in rows]


def _upsert_checkpoint(ckpt: dict[str, Any]) -> None:
    db_status = "interrupted" if ckpt.get("status") == "interrupted" else "running"
    with transaction() as conn:
        conn.execute(
            "INSERT INTO handoff_batches (batch_id, fingerprint, params, status, cursor, checkpoint) "
            "VALUES (%s,%s,%s,%s,%s,%s) "
            "ON CONFLICT (batch_id) DO UPDATE SET "
            "fingerprint=EXCLUDED.fingerprint, params=EXCLUDED.params, "
            "status=EXCLUDED.status, cursor=EXCLUDED.cursor, "
            "checkpoint=EXCLUDED.checkpoint, updated_at=now()",
            (ckpt["batch_id"], ckpt["fingerprint"], Jsonb(ckpt["params"]), db_status,
             int(ckpt.get("cursor", 0)), Jsonb(ckpt)),
        )


def _create_row(batch_id: str, fingerprint: str, params: dict[str, Any], actor: str | None) -> None:
    with transaction() as conn:
        conn.execute(
            "INSERT INTO handoff_batches (batch_id, fingerprint, params, status, actor) "
            "VALUES (%s,%s,%s,'running',%s) ON CONFLICT (batch_id) DO NOTHING",
            (batch_id, fingerprint, Jsonb(params), actor),
        )


def _persist_manifest(batch_id: str, manifest: dict[str, Any]) -> None:
    summary = manifest["summary"]
    with transaction() as conn:
        with conn.transaction():
            conn.execute(
                "UPDATE handoff_batches SET status='succeeded', summary=%s, manifest=%s, "
                "checkpoint=%s, cursor=%s, animals_total=%s, assigned=%s, unassigned=%s, "
                "distinct_homes_used=%s, predicted_successes=%s, error=NULL, "
                "updated_at=now(), completed_at=now() WHERE batch_id=%s",
                (Jsonb(summary), Jsonb(manifest),
                 Jsonb({"status": "complete", "cursor": summary["animals_total"]}),
                 summary["animals_total"], summary["animals_total"], summary["assigned"],
                 summary["unassigned"], summary["distinct_homes_used"],
                 summary["predicted_successes"], batch_id),
            )
            conn.execute("DELETE FROM handoff_batch_items WHERE batch_id=%s", (batch_id,))
            item_rows = [
                (batch_id, index, item["animal_code"], item["species"], item["disposition"],
                 item.get("home_code"), item.get("bed_code"), item.get("probability"),
                 item.get("reason_code"), item.get("reason"), item.get("allocation_seq"),
                 item.get("eligible_home_count", 0),
                 Jsonb({k: v for k, v in item.items()
                        if k in ("probability_leaf", "probability_home", "probability_model",
                                 "oos_scale", "home_weight", "excluded_homes")}))
                for index, item in enumerate(manifest["items"], start=1)
            ]
            with conn.cursor() as cur:
                cur.executemany(
                    "INSERT INTO handoff_batch_items (batch_id, seq, animal_code, species, disposition, "
                    "home_code, bed_code, probability, reason_code, reason, allocation_seq, "
                    "eligible_home_count, detail) VALUES "
                    "(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
                    item_rows,
                )


def _interrupted_payload(batch_id: str, exc: hb.BatchInterrupted) -> dict[str, Any]:
    return {
        "ok": False,
        "interrupted": True,
        "batch_id": batch_id,
        "cursor": exc.cursor,
        "status": "interrupted",
        "message": "Batch stopped after a checkpoint; call the resume endpoint to continue.",
    }


def create_and_run(*, batch_id: str | None = None, params: dict[str, Any] | None = None,
                   crash_after: int | None = None, actor: str | None = None,
                   force: bool = False) -> dict[str, Any]:
    """Snapshot the DB and run a fresh batch (or return an existing completed one)."""
    merged = hb.merge_params(params)
    payload = load_bundle()
    bundle = hb.normalize_inputs(payload)
    fingerprint = hb.input_fingerprint(bundle, merged)
    bid = batch_id or hb.default_batch_id(fingerprint)

    if not force:
        existing = _fetch_manifest_if_succeeded(bid)
        if existing is not None:
            return {"ok": True, "idempotent": True, "batch_id": bid, "manifest": existing}

    _create_row(bid, fingerprint, merged, actor)
    sink: Callable[[dict[str, Any]], None] = _upsert_checkpoint
    try:
        manifest = hb.run_batch(
            payload, merged, batch_id=bid, checkpoint_sink=sink, crash_after=crash_after,
        )
    except hb.BatchInterrupted as exc:
        return _interrupted_payload(bid, exc)
    _persist_manifest(bid, manifest)
    return {"ok": True, "idempotent": False, "batch_id": bid, "manifest": manifest}


def resume(batch_id: str, *, params: dict[str, Any] | None = None,
           crash_after: int | None = None) -> dict[str, Any]:
    """Resume an interrupted/running batch from its persisted checkpoint."""
    row = get_batch(batch_id)
    stored_params = row.get("params") or {}
    merged = hb.merge_params(params if params is not None else stored_params)
    payload = load_bundle()
    bundle = hb.normalize_inputs(payload)
    fingerprint = hb.input_fingerprint(bundle, merged)
    if row["fingerprint"] and row["fingerprint"] != fingerprint and params is None:
        # Inputs changed since the batch was created: refuse to mix snapshots.
        raise DomainError(409, "Current intake/roster/history no longer matches this batch fingerprint; "
                                "create a new handoff batch")
    checkpoint = row.get("checkpoint")
    if not checkpoint:
        raise DomainError(409, "Batch has no checkpoint; create a new batch")
    try:
        manifest = hb.resume_batch(
            checkpoint, payload, merged,
            checkpoint_sink=_upsert_checkpoint,
        ) if crash_after is None else hb.run_batch(
            payload, merged, batch_id=batch_id, checkpoint=checkpoint,
            checkpoint_sink=_upsert_checkpoint, crash_after=crash_after,
        )
    except hb.BatchInterrupted as exc:
        return _interrupted_payload(batch_id, exc)
    _persist_manifest(batch_id, manifest)
    return {"ok": True, "resumed": True, "batch_id": batch_id, "manifest": manifest}


def reconcile(batch_id: str, outcomes: Any, actor: str | None = None,
              tolerance: float | None = None) -> dict[str, Any]:
    row = get_batch(batch_id)
    manifest = row.get("manifest")
    if not manifest:
        raise DomainError(409, "Batch has no completed manifest yet")
    report = hb.reconcile(manifest, outcomes, tolerance=tolerance)
    with transaction() as conn:
        conn.execute(
            "INSERT INTO handoff_reconciliations (batch_id, report, predicted_successes, "
            "actual_completed, ratio, within_guard, actor) VALUES (%s,%s,%s,%s,%s,%s,%s)",
            (batch_id, Jsonb(report), report["predicted_successes"], report["actual_completed"],
             report["predicted_over_actual_ratio"], bool(report["within__5pct_guard"]), actor),
        )
    return report


def _fetch_manifest_if_succeeded(batch_id: str) -> dict[str, Any] | None:
    with transaction() as conn:
        row = conn.execute(
            "SELECT status, manifest FROM handoff_batches WHERE batch_id=%s", (batch_id,),
        ).fetchone()
    if row is None or row["status"] != "succeeded" or not row["manifest"]:
        return None
    return dict(row["manifest"])


def run_job(_conn: Any, payload: dict[str, Any]) -> dict[str, Any]:
    """Worker entry for the ``plan_handoff_batch`` job kind."""
    result = create_and_run(
        batch_id=payload.get("batch_id"),
        params=payload.get("params"),
        crash_after=payload.get("crash_after"),
        actor="worker",
        force=bool(payload.get("force", False)),
    )
    if result.get("interrupted"):
        return result
    manifest = result["manifest"]
    return {"batch_id": result["batch_id"], "summary": manifest["summary"],
            "idempotent": result.get("idempotent", False)}
