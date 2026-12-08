"""Self-contained PostgreSQL integration check for the handoff batch store.

Invoked by ``test_handoff_api_db.py`` against a scratch database (or run
directly with a configured DATABASE_URL).  It migrates the schema, loads the
600/240/80 fixture, exercises create / idempotency / crash-resume / reconcile
through :mod:`domain.handoff_store`, and prints a JSON result.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

BACKEND_DIR = Path(__file__).resolve().parents[1] / "backend"
sys.path.insert(0, str(BACKEND_DIR))

from core.bootstrap import migrate  # noqa: E402
from domain import handoff_batch as hb  # noqa: E402
from domain import handoff_store as store  # noqa: E402
from scripts.scale_fixture import generate_scale_dataset, simulate_outcomes  # noqa: E402


def main() -> int:
    migrate()
    dataset = generate_scale_dataset(600, 240, 80, seed=20261208)

    # Load the fixture into the operational tables.
    from core.db import transaction
    with transaction() as conn:
        conn.execute("TRUNCATE handoff_reconciliations, handoff_batch_items, handoff_batches, "
                     "placements, match_reviews, animals, foster_homes, placement_examples "
                     "RESTART IDENTITY CASCADE")
        with conn.cursor() as cur:
            cur.executemany(
                "INSERT INTO animals(code,species,weight_kg,quiet_days,needs_isolation,arrived_on) "
                "VALUES (%(code)s,%(species)s,%(weight_kg)s,%(quiet_days)s,%(needs_isolation)s,%(arrived_on)s)",
                dataset["animals"])
            cur.executemany(
                "INSERT INTO foster_homes(code,species,max_weight_kg,quiet_days,isolation_room,capacity,active) "
                "VALUES (%(code)s,%(species)s,%(max_weight_kg)s,%(quiet_days)s,%(isolation_room)s,%(capacity)s,%(active)s)",
                dataset["homes"])
            cur.executemany(
                "INSERT INTO placement_examples(code,species,weight_kg,weight_limit,quiet_needed,quiet_offered,"
                "isolation_required,isolation_offered,completed) VALUES "
                "(%(code)s,%(species)s,%(weight_kg)s,%(weight_limit)s,%(quiet_needed)s,%(quiet_offered)s,"
                "%(isolation_required)s,%(isolation_offered)s,%(completed)s)",
                dataset["history"])

    # Pure-engine reference on the same in-memory fixture.
    reference = hb.run_batch({k: dataset[k] for k in ("animals", "homes", "history")})

    created = store.create_and_run(actor="db-check")
    manifest = created["manifest"]
    assert created["batch_id"] == reference["batch_id"], (created["batch_id"], reference["batch_id"])
    assert manifest["items"] == reference["items"]
    assert manifest["home_loads"] == reference["home_loads"]
    assert manifest["summary"] == reference["summary"]

    again = store.create_and_run(actor="db-check")
    assert again.get("idempotent") is True

    # Crash + resume through the store / checkpoint table.
    crash_bid = "HB-DB-RECOVER-01"
    crashed = store.create_and_run(batch_id=crash_bid, crash_after=137, actor="db-check", force=True)
    assert crashed.get("interrupted") is True and crashed["cursor"] == 137
    row = store.get_batch(crash_bid)
    assert row["status"] == "interrupted" and row["cursor"] == 137
    resumed = store.resume(crash_bid)
    rman = resumed["manifest"]
    assert rman["items"] == reference["items"]
    assert rman["home_loads"] == reference["home_loads"]
    assert rman["summary"] == reference["summary"]
    with transaction() as conn:
        n_items = conn.execute(
            "SELECT count(*) AS n FROM handoff_batch_items WHERE batch_id=%s", (crash_bid,),
        ).fetchone()["n"]
    assert n_items == 600, n_items

    outcomes = simulate_outcomes(reference, dataset, mode="rule", seed=20261208)
    report = store.reconcile(created["batch_id"], outcomes, actor="db-check")
    assert report["within__5pct_guard"] is True, report
    assert len(store.list_reconciliations(created["batch_id"])) == 1
    batches = store.list_batches()
    assert any(b["batch_id"] == created["batch_id"] and b["status"] == "succeeded" for b in batches)

    print(json.dumps({
        "ok": True,
        "batch_id": created["batch_id"],
        "assigned": manifest["summary"]["assigned"],
        "predicted": manifest["summary"]["predicted_successes"],
        "actual": report["actual_completed"],
        "ratio": report["predicted_over_actual_ratio"],
        "recovered_batch_items": n_items,
    }, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Exception as exc:  # noqa: BLE001
        print(json.dumps({"ok": False, "error": f"{type(exc).__name__}: {exc}"}), file=sys.stderr)
        raise
