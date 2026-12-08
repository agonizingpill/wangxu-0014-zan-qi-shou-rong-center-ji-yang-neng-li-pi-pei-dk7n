"""Pytest fixtures for the shift-handoff batch feature.

The backend package lives under ``/workspace/backend`` (the Docker build context
and the ``python -m ...`` working directory).  We add it to ``sys.path`` so the
tests import ``domain.handoff_batch`` exactly like the application does.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

BACKEND_DIR = Path(__file__).resolve().parents[1] / "backend"
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from scripts.scale_fixture import (  # noqa: E402
    generate_scale_dataset,
    simulate_outcomes,
)


@pytest.fixture(scope="session")
def scale_dataset():
    """Canonical 600 animals / 240 homes / 80 history fixture."""
    return generate_scale_dataset(600, 240, 80, seed=20261208, home_history=False)


@pytest.fixture(scope="session")
def scale_dataset_home_history():
    return generate_scale_dataset(600, 240, 80, seed=20261209, home_history=True)


def write_json(path: Path, value) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2), encoding="utf-8")
    return path


@pytest.fixture
def write_fixture_files(tmp_path: Path, scale_dataset):
    data_dir = tmp_path / "data"
    write_json(data_dir / "animals.json", scale_dataset["animals"])
    write_json(data_dir / "homes.json", scale_dataset["homes"])
    write_json(data_dir / "history.json", scale_dataset["history"])
    return data_dir


__all__ = ["write_json", "simulate_outcomes", "generate_scale_dataset"]
