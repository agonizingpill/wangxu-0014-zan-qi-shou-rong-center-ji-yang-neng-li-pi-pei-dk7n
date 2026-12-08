"""End-to-end CLI tests: fixture generation, manifest, crash/resume, reconcile."""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

BACKEND_DIR = Path(__file__).resolve().parents[1] / "backend"
PYTHON = sys.executable


def _run_cli(*args: str, cwd: Path = BACKEND_DIR, timeout: int = 120,
             env_extra: dict | None = None) -> subprocess.CompletedProcess:
    env = dict(os.environ)
    # Ensure the repo backend is importable even if the caller has no cwd setup.
    env["PYTHONPATH"] = str(BACKEND_DIR) + os.pathsep + env.get("PYTHONPATH", "")
    if env_extra:
        env.update(env_extra)
    return subprocess.run(
        [PYTHON, "-m", "scripts.handoff_plan", *args],
        cwd=str(cwd), env=env, capture_output=True, text=True, timeout=timeout,
    )


def _run_fixture(outdir: Path, *extra: str) -> None:
    proc = subprocess.run(
        [PYTHON, "-m", "scripts.scale_fixture", "--outdir", str(outdir),
         "--animals", "600", "--homes", "240", "--history", "80",
         "--seed", "20261208", "--outcomes", "rule", *extra],
        cwd=str(BACKEND_DIR), env={**os.environ, "PYTHONPATH": str(BACKEND_DIR)},
        capture_output=True, text=True, timeout=180,
    )
    assert proc.returncode == 0, proc.stderr + proc.stdout


def test_cli_plan_csv_json_and_reconcile(tmp_path: Path):
    data = tmp_path / "data"
    out = tmp_path / "handoff"
    _run_fixture(data)
    plan = _run_cli(
        "plan", "--animals", str(data / "animals.json"),
        "--homes", str(data / "homes.json"), "--history", str(data / "history.json"),
        "--outdir", str(out),
    )
    assert plan.returncode == 0, plan.stderr + plan.stdout
    result = json.loads(plan.stdout)
    assert result["ok"] is True
    manifest_path = Path(result["manifest"])
    csv_path = Path(result["csv"])
    assert manifest_path.exists() and csv_path.exists()
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    assert manifest["summary"]["animals_total"] == 600
    assert manifest["summary"]["assigned"] == 600
    csv_lines = csv_path.read_text(encoding="utf-8").strip().splitlines()
    assert len(csv_lines) == 601  # header + 600 animals

    recon = _run_cli(
        "reconcile", "--manifest", str(manifest_path),
        "--outcomes", str(data / "outcomes-rule.json"),
        "--out", str(out / "report.json"),
    )
    assert recon.returncode == 0, recon.stderr
    report = json.loads(recon.stdout)
    assert report["guard"] == "PASS"
    assert report["within__5pct_guard"] is True
    assert (out / "report.json").exists()


def test_cli_crash_resume_and_idempotent_rerun(tmp_path: Path):
    data = tmp_path / "data"
    out = tmp_path / "handoff"
    fresh_out = tmp_path / "fresh"
    _run_fixture(data)

    common = [
        "--animals", str(data / "animals.json"),
        "--homes", str(data / "homes.json"),
        "--history", str(data / "history.json"),
    ]
    crash = _run_cli("plan", *common, "--outdir", str(out), "--crash-after", "137")
    assert crash.returncode == 3, crash.stderr
    crash_json = json.loads(crash.stdout)
    assert crash_json["interrupted"] is True and crash_json["cursor"] == 137
    ckpt = Path(crash_json["checkpoint"])
    assert ckpt.exists()

    resume = _run_cli("plan", *common, "--outdir", str(out))
    assert resume.returncode == 0, resume.stderr + resume.stdout
    resumed = json.loads(resume.stdout)
    resumed_manifest = json.loads(Path(resumed["manifest"]).read_text(encoding="utf-8"))

    fresh = _run_cli("plan", *common, "--outdir", str(fresh_out), "--no-checkpoint")
    assert fresh.returncode == 0, fresh.stderr
    fresh_json = json.loads(fresh.stdout)
    fresh_manifest = json.loads(Path(fresh_json["manifest"]).read_text(encoding="utf-8"))

    # Same batch id (fingerprint derived) and identical list / beds / forecasts.
    assert resumed_manifest["batch_id"] == fresh_manifest["batch_id"]
    assert resumed_manifest == fresh_manifest

    # A third run over the completed checkpoint stays identical.
    rerun = _run_cli("plan", *common, "--outdir", str(out))
    assert rerun.returncode == 0, rerun.stderr
    rerun_json = json.loads(rerun.stdout)
    rerun_manifest = json.loads(Path(rerun_json["manifest"]).read_text(encoding="utf-8"))
    assert rerun_manifest == resumed_manifest
