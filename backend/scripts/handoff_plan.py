"""Command line entry point for the shift-handoff batch manifest.

Examples
--------
Generate the acceptance fixture and produce the list::

    python -m scripts.scale_fixture --outdir artifacts/fixture --outcomes rule
    python -m scripts.handoff_plan plan \\
        --animals artifacts/fixture/animals.json \\
        --homes artifacts/fixture/homes.json \\
        --history artifacts/fixture/history.json \\
        --outdir artifacts/handoff

Recovered results come back and the 5% guard is checked::

    python -m scripts.handoff_plan reconcile \\
        --manifest artifacts/handoff/manifest-HB-*.json \\
        --outcomes artifacts/fixture/outcomes-rule.json

Interruption / resume (same batch id, identical manifest)::

    python -m scripts.handoff_plan plan ... --crash-after 137
    python -m scripts.handoff_plan plan ...          # resumes from checkpoint
    python -m scripts.handoff_plan plan ...          # idempotent rerun
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

BACKEND_DIR = Path(__file__).resolve().parents[1]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from domain import handoff_batch as hb  # noqa: E402


def _load(path: str) -> Any:
    return hb.load_json_file(path)


def _cmd_plan(args: argparse.Namespace) -> int:
    payload = {
        "animals": _load(args.animals),
        "homes": _load(args.homes),
        "history": _load(args.history) if args.history else [],
    }
    params = hb.merge_params(json.loads(args.params) if args.params else None)
    bundle = hb.normalize_inputs(payload)
    fingerprint = hb.input_fingerprint(bundle, params)
    batch_id = args.batch_id or hb.default_batch_id(fingerprint)

    outdir = Path(args.outdir)
    outdir.mkdir(parents=True, exist_ok=True)
    ckpt_dir = Path(args.checkpoint_dir) if args.checkpoint_dir else outdir / "checkpoints"
    ckpt_dir.mkdir(parents=True, exist_ok=True)
    ckpt_path = ckpt_dir / f"checkpoint-{batch_id}.json"
    manifest_path = outdir / f"manifest-{batch_id}.json"
    csv_path = outdir / f"manifest-{batch_id}.csv"

    checkpoint = None
    if args.checkpoint and not args.fresh and ckpt_path.exists():
        try:
            checkpoint = hb.load_json_file(ckpt_path)
        except (json.JSONDecodeError, OSError):
            checkpoint = None

    sink = (lambda ckpt: hb.atomic_write_json(ckpt_path, ckpt)) if args.checkpoint else (lambda _ck: None)

    interrupted: hb.BatchInterrupted | None = None
    manifest = None
    try:
        manifest = hb.run_batch(
            payload, params, batch_id=batch_id, checkpoint=checkpoint,
            checkpoint_sink=sink, crash_after=args.crash_after,
        )
    except hb.BatchInterrupted as exc:
        interrupted = exc

    if interrupted is not None:
        result = {
            "ok": False,
            "interrupted": True,
            "batch_id": batch_id,
            "cursor": interrupted.cursor,
            "checkpoint": str(ckpt_path),
            "next_action": "rerun the same command to resume from the checkpoint",
        }
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return args.crash_exit_code

    assert manifest is not None
    hb.atomic_write_json(manifest_path, manifest)
    csv_path.write_text(hb.manifest_to_csv(manifest), encoding="utf-8")
    summary = manifest["summary"]
    print(json.dumps({
        "ok": True,
        "batch_id": batch_id,
        "fingerprint": fingerprint,
        "manifest": str(manifest_path),
        "csv": str(csv_path),
        "checkpoint": str(ckpt_path) if args.checkpoint else None,
        "summary": summary,
    }, ensure_ascii=False, indent=2, sort_keys=True))
    return 0


def _cmd_plan_db(args: argparse.Namespace) -> int:
    # Imported lazily so the file-based commands work without database env vars.
    from domain import handoff_store

    params = hb.merge_params(json.loads(args.params) if args.params else None)
    result = handoff_store.create_and_run(
        batch_id=args.batch_id, params=params, crash_after=args.crash_after, actor="cli",
    )
    if result.get("interrupted"):
        print(json.dumps({"ok": False, "interrupted": True,
                          "batch_id": result["batch_id"], "cursor": result["cursor"]},
                         ensure_ascii=False, indent=2))
        return args.crash_exit_code
    manifest = result["manifest"]
    paths: dict[str, str] = {}
    if args.outdir:
        outdir = Path(args.outdir)
        outdir.mkdir(parents=True, exist_ok=True)
        manifest_path = outdir / f"manifest-{result['batch_id']}.json"
        csv_path = outdir / f"manifest-{result['batch_id']}.csv"
        hb.atomic_write_json(manifest_path, manifest)
        csv_path.write_text(hb.manifest_to_csv(manifest), encoding="utf-8")
        paths = {"manifest": str(manifest_path), "csv": str(csv_path)}
    print(json.dumps({"ok": True, "batch_id": result["batch_id"],
                      "idempotent": result.get("idempotent", False),
                      "paths": paths, "summary": manifest["summary"]},
                     ensure_ascii=False, indent=2, sort_keys=True))
    return 0


def _cmd_reconcile(args: argparse.Namespace) -> int:
    manifest = _load(args.manifest)
    outcomes = _load(args.outcomes)
    report = hb.reconcile(manifest, outcomes, tolerance=args.tolerance)
    if args.out:
        hb.atomic_write_json(args.out, report)
    print(json.dumps(report, ensure_ascii=False, indent=2, sort_keys=True))
    if args.strict_guard and not report["within__5pct_guard"]:
        return 4
    return 0


def _cmd_fixture(args: argparse.Namespace) -> int:
    from scripts import scale_fixture
    argv = [
        "--outdir", args.outdir, "--animals", str(args.animals),
        "--homes", str(args.homes), "--history", str(args.history),
        "--seed", str(args.seed), "--outcomes", args.outcomes,
    ]
    if args.home_history:
        argv.append("--home-history")
    return scale_fixture.main(argv)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="handoff_plan",
                                     description="Shift-handoff batch manifest planner")
    sub = parser.add_subparsers(dest="command", required=True)

    p_plan = sub.add_parser("plan", help="Build the deterministic batch manifest")
    p_plan.add_argument("--animals", required=True, help="Intake cards JSON (list)")
    p_plan.add_argument("--homes", required=True, help="Household roster JSON (list)")
    p_plan.add_argument("--history", required=True, help="Placement history JSON (list)")
    p_plan.add_argument("--outdir", default="artifacts/handoff")
    p_plan.add_argument("--batch-id", default=None,
                        help="Override the fingerprint-derived batch id")
    p_plan.add_argument("--params", default=None, help="JSON object of planning parameter overrides")
    p_plan.add_argument("--checkpoint-dir", default=None,
                        help="Directory for resume checkpoints (default: <outdir>/checkpoints)")
    p_plan.add_argument("--no-checkpoint", dest="checkpoint", action="store_false",
                        help="Disable checkpoint writing")
    p_plan.set_defaults(checkpoint=True)
    p_plan.add_argument("--fresh", action="store_true",
                        help="Ignore any existing checkpoint and start a new batch")
    p_plan.add_argument("--crash-after", type=int, default=None,
                        help="Fault injection: persist checkpoint then stop after N animals")
    p_plan.add_argument("--crash-exit-code", type=int, default=3)
    p_plan.set_defaults(func=_cmd_plan)

    p_db = sub.add_parser("plan-db", help="Build the batch from the PostgreSQL intake/roster/history tables")
    p_db.add_argument("--batch-id", default=None)
    p_db.add_argument("--params", default=None, help="JSON object of planning parameter overrides")
    p_db.add_argument("--crash-after", type=int, default=None)
    p_db.add_argument("--crash-exit-code", type=int, default=3)
    p_db.add_argument("--outdir", default=None, help="Also write manifest JSON/CSV to this directory")
    p_db.set_defaults(func=_cmd_plan_db)

    p_rec = sub.add_parser("reconcile", help="Check recovered outcomes against the forecast")
    p_rec.add_argument("--manifest", required=True)
    p_rec.add_argument("--outcomes", required=True)
    p_rec.add_argument("--out", default=None, help="Write the reconciliation report JSON here")
    p_rec.add_argument("--tolerance", type=float, default=None)
    p_rec.add_argument("--strict-guard", action="store_true",
                       help="Exit code 4 when predicted exceeds actual by more than tolerance")
    p_rec.set_defaults(func=_cmd_reconcile)

    p_fix = sub.add_parser("fixture", help="Generate the 600/240/80 acceptance fixture")
    p_fix.add_argument("--outdir", default="artifacts/fixture")
    p_fix.add_argument("--animals", type=int, default=600)
    p_fix.add_argument("--homes", type=int, default=240)
    p_fix.add_argument("--history", type=int, default=80)
    p_fix.add_argument("--seed", type=int, default=20261208)
    p_fix.add_argument("--home-history", action="store_true")
    p_fix.add_argument("--outcomes", choices=("rule", "stochastic", "home_quality", "none"),
                       default="rule")
    p_fix.set_defaults(func=_cmd_fixture)
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
