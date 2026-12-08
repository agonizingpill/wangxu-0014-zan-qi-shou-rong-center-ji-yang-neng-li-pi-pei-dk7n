"""Shift-handoff batch planning: distribute a batch of intake animals to households.

The ticket requirements (see /workspace/README.md scenario) are implemented here as
a framework-agnostic engine so the same code powers the command line, the FastAPI
routes and the PostgreSQL worker:

* Every animal ends with exactly one disposition: an assigned qualified bed
  (``status="assigned"`` with a deterministic ``bed_code``) or an explicit
  ``reason_code`` / Chinese ``reason`` for why no bed could be arranged.
* Hard constraints mirror ``domain.eligibility``: active home, species, weight
  limit, quiet days and isolation room, plus remaining capacity (including
  occupancy carried over from the database).
* Allocation is a **global capacity-aware balanced assignment**.  The old
  per-animal "rank homes and take #1" loop lets one high-scoring household repeat
  forever; here a scarcity-first order plus increasing marginal load cost and an
  opening bonus spread the batch across households.  An augmenting-path repair
  restores maximum cardinality and a new-household opportunity pass guarantees
  that eligible fresh households are not starved by thin records.
* Forecast probabilities are **Beta-shrunk and conservatively calibrated**:
  shallow-tree leaf rates and per-household track records are regressed toward the
  species base rate, then discounted by a calibration factor and capped.  A
  household with three-for-three history cannot look like certainty; a household
  with no records still receives the species prior and gets allocation
  opportunity.
* Everything is deterministic: fixed tree seed, sorted codes, explicit tie keys,
  no wall-clock or randomness in the manifest.  Input fingerprint + parameters
  identify a batch; chunk checkpoints allow interruption and resume with an
  identical manifest, bed accounting and forecasts.
* ``reconcile`` compares the forecast total against recovered completion results
  and enforces the "predicted must not exceed actual by more than 5%" guard.

The module only depends on the standard library; scikit-learn/numpy are imported
lazily for the documented depth-3 seed-29 tree and a transparent fallback is used
when they are unavailable or the history is degenerate.
"""

from __future__ import annotations

import csv
import hashlib
import io
import json
import math
import os
from dataclasses import dataclass, field
from typing import Any, Callable, Sequence

ENGINE_VERSION = "handoff-batch/1.0"
SCHEMA_VERSION = "1.0"
DEFAULT_SEED = 29
TOLERANCE = 0.05  # predicted_successes <= actual_completed * (1 + 0.05)

# Parameter defaults.  They are part of the batch fingerprint so changing the
# policy produces a distinct, reproducible batch.
DEFAULT_PARAMS: dict[str, float | int | bool] = {
    "seed": DEFAULT_SEED,
    "tree_max_depth": 3,
    "tree_min_samples_leaf": 4,
    # Beta shrinkage strengths (in pseudo-observations) toward the species prior.
    "leaf_prior_strength": 6.0,
    "home_prior_strength": 14.0,
    # Weight of a household's own track record in the combined forecast:
    # w_home = history_n / (history_n + home_blend_strength).  Strong shrinkage
    # keeps a 3-for-3 new household near the species base rate.
    "home_blend_strength": 10.0,
    # Out-of-sample calibration derived from the history itself (down-only).
    "oos_calibration": True,
    "oos_scale_floor": 0.75,
    # Global conservative safety discount after model combination.  Chosen so the
    # aggregate forecast stays <= 1.05x recovered completions across seeded
    # rule / stochastic / household-quality recovery simulations.
    "calibration_factor": 0.92,
    "prob_floor": 0.02,
    "prob_ceiling": 0.90,
    # Balanced allocation knobs (see _choice_key).
    "balance_lambda": 0.18,        # marginal cost of the k-th occupied slot
    "opening_bonus": 0.06,         # reward for placing into an empty home
    "fresh_home_records": 6,       # homes with fewer observed outcomes are "new"
    "fresh_bonus": 0.03,           # extra opening reward for a new household
    "new_home_opportunity": True,  # fairness swap pass for unused fresh homes
    "checkpoint_chunk": 25,        # animals per durable checkpoint
    "history_min_rows": 8,         # below this the tree model is not fitted
    "tolerance": TOLERANCE,
}

REASON_NO_ELIGIBLE = "NO_ELIGIBLE_HOME"
REASON_CAPACITY_FULL = "CAPACITY_EXHAUSTED"
REASON_INACTIVE = "HOME_INACTIVE"


class HandoffInputError(ValueError):
    """The batch inputs are missing required fields or have impossible values."""


class BatchInterrupted(Exception):
    """Raised by the optional crash injection after a checkpoint was persisted."""

    def __init__(self, batch_id: str, cursor: int, checkpoint: dict[str, Any]):
        super().__init__(f"batch {batch_id} interrupted at cursor {cursor}")
        self.batch_id = batch_id
        self.cursor = cursor
        self.checkpoint = checkpoint


# ---------------------------------------------------------------------------
# Input normalization and identity
# ---------------------------------------------------------------------------


def _as_bool(value: Any, default: bool = False) -> bool:
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return value != 0
    text = str(value).strip().lower()
    return text in {"1", "true", "yes", "y", "t", "是", "需要"}


def _as_float(value: Any, field_name: str, code: str) -> float:
    try:
        number = float(value)
    except (TypeError, ValueError) as exc:
        raise HandoffInputError(f"{code}: field {field_name} must be numeric") from exc
    if not math.isfinite(number):
        raise HandoffInputError(f"{code}: field {field_name} must be finite")
    return number


def _as_int(value: Any, field_name: str, code: str) -> int:
    number = _as_float(value, field_name, code)
    if abs(number - round(number)) > 1e-9:
        raise HandoffInputError(f"{code}: field {field_name} must be an integer")
    return int(round(number))


def _pick(row: dict[str, Any], *names: str, default: Any = None) -> Any:
    for name in names:
        if name in row and row[name] is not None:
            return row[name]
    return default


def normalize_animal(row: dict[str, Any], index: int) -> dict[str, Any]:
    code = str(_pick(row, "code", "animal_code", "animal", "id", default=f"ANIMAL-{index + 1:04d}")).strip()
    species = str(_pick(row, "species", default="cat")).strip().lower()
    if species not in ("cat", "dog"):
        raise HandoffInputError(f"{code}: species must be 'cat' or 'dog', got {species!r}")
    weight = _as_float(_pick(row, "weight_kg", "weight", "weight_kilograms"), "weight_kg", code)
    if not 0 < weight <= 90:
        raise HandoffInputError(f"{code}: weight_kg out of range (0, 90]")
    quiet = _as_int(_pick(row, "quiet_days", "quiet_needed", "quiet"), "quiet_days", code)
    if not 0 <= quiet <= 45:
        raise HandoffInputError(f"{code}: quiet_days out of range [0, 45]")
    return {
        "code": code,
        "species": species,
        "weight_kg": weight,
        "quiet_days": quiet,
        "needs_isolation": _as_bool(_pick(row, "needs_isolation", "isolation_required", "needs_iso")),
        "arrived_on": str(_pick(row, "arrived_on", "arrived_at", "date", default="")),
        "input_index": index,
    }


def normalize_home(row: dict[str, Any], index: int) -> dict[str, Any]:
    code = str(_pick(row, "code", "home_code", "home", "household", "id", default=f"HOME-{index + 1:04d}")).strip()
    species = str(_pick(row, "species", default="cat")).strip().lower()
    if species not in ("cat", "dog"):
        raise HandoffInputError(f"{code}: species must be 'cat' or 'dog', got {species!r}")
    max_weight = _as_float(_pick(row, "max_weight_kg", "weight_limit", "max_weight", "weight_limit_kg"),
                           "max_weight_kg", code)
    if not 0 < max_weight <= 90:
        raise HandoffInputError(f"{code}: max_weight_kg out of range (0, 90]")
    quiet = _as_int(_pick(row, "quiet_days", "quiet_offered", "quiet", "quiet_capacity"),
                    "quiet_days", code)
    if not 0 <= quiet <= 45:
        raise HandoffInputError(f"{code}: quiet_days out of range [0, 45]")
    capacity = _as_int(_pick(row, "capacity", "beds", "bed_capacity"), "capacity", code)
    if not 1 <= capacity <= 64:
        raise HandoffInputError(f"{code}: capacity must be in [1, 64]")
    history = _pick(row, "history", "observations", "records")
    history_n = _pick(row, "history_n", "record_count", "samples", "n_history")
    history_done = _pick(row, "history_completed", "successes", "completed_count", "positive_count")
    if isinstance(history, Sequence) and not isinstance(history, (str, bytes, dict)):
        flags = [_as_bool(item) if not isinstance(item, dict)
                 else _as_bool(_pick(item, "completed", "success", "outcome"))
                 for item in history]
        history_n = len(flags)
        history_done = sum(1 for flag in flags if flag)
    home = {
        "code": code,
        "species": species,
        "max_weight_kg": max_weight,
        "quiet_days": quiet,
        "isolation_room": _as_bool(_pick(row, "isolation_room", "isolation_offered", "has_isolation")),
        "capacity": capacity,
        "active": _as_bool(_pick(row, "active", "enabled", "is_active"), default=True),
        # Existing accepted/handed-over placements occupy beds before this batch.
        "occupied_before": max(0, _as_int(_pick(row, "occupied", "occupied_before", "current_occupied",
                                                default=0), "occupied", code)),
        "history_n": max(0, _as_int(history_n if history_n is not None else 0, "history_n", code)),
        "history_completed": 0,
        "input_index": index,
    }
    if history_done is not None:
        home["history_completed"] = min(home["history_n"],
                                        max(0, _as_int(history_done, "history_completed", code)))
    return home


def normalize_history_row(row: dict[str, Any], index: int) -> dict[str, Any]:
    species = str(_pick(row, "species", default="cat")).strip().lower()
    if species not in ("cat", "dog"):
        raise HandoffInputError(f"history[{index}]: species must be 'cat' or 'dog'")
    completed = _as_bool(_pick(row, "completed", "success", "outcome", "ok"))
    return {
        "code": str(_pick(row, "code", "example_code", "id", default=f"EX-{index + 1:04d}")).strip(),
        "species": species,
        "weight_kg": _as_float(_pick(row, "weight_kg", "weight"), "weight_kg", f"history[{index}]"),
        "weight_limit": _as_float(_pick(row, "weight_limit", "max_weight_kg", "limit"),
                                  "weight_limit", f"history[{index}]"),
        "quiet_needed": _as_int(_pick(row, "quiet_needed", "quiet_days_needed", "quiet_needed_days"),
                                "quiet_needed", f"history[{index}]"),
        "quiet_offered": _as_int(_pick(row, "quiet_offered", "quiet_days", "quiet_offered_days"),
                                 "quiet_offered", f"history[{index}]"),
        "isolation_required": _as_bool(_pick(row, "isolation_required", "needs_isolation")),
        "isolation_offered": _as_bool(_pick(row, "isolation_offered", "isolation_room")),
        "completed": completed,
    }


def normalize_inputs(payload: dict[str, Any]) -> dict[str, list[dict[str, Any]]]:
    if not isinstance(payload, dict):
        raise HandoffInputError("batch payload must be an object with animals/homes/history")
    raw_animals = payload.get("animals") or payload.get("intake_cards") or []
    raw_homes = payload.get("homes") or payload.get("roster") or payload.get("households") or []
    raw_history = payload.get("history") or payload.get("examples") or payload.get("placement_examples") or []
    if not isinstance(raw_animals, list) or not isinstance(raw_homes, list) or not isinstance(raw_history, list):
        raise HandoffInputError("animals, homes and history must be lists")
    animals = [normalize_animal(row, i) for i, row in enumerate(raw_animals)]
    homes = [normalize_home(row, i) for i, row in enumerate(raw_homes)]
    history = [normalize_history_row(row, i) for i, row in enumerate(raw_history)]
    for collection, rows, label in ((animals, animals, "animal"), (homes, homes, "home")):
        seen: set[str] = set()
        for row in collection:
            if row["code"] in seen:
                raise HandoffInputError(f"duplicate {label} code: {row['code']}")
            seen.add(row["code"])
    return {"animals": animals, "homes": homes, "history": history}


def merge_params(params: dict[str, Any] | None) -> dict[str, Any]:
    merged = dict(DEFAULT_PARAMS)
    if params:
        for key, value in params.items():
            if key not in DEFAULT_PARAMS:
                raise HandoffInputError(f"unknown planning parameter: {key}")
            merged[key] = value
    # Coerce numeric knobs coming from JSON.
    for key in ("leaf_prior_strength", "home_prior_strength", "home_blend_strength",
                "oos_scale_floor", "calibration_factor",
                "prob_floor", "prob_ceiling", "balance_lambda", "opening_bonus",
                "fresh_bonus", "tolerance"):
        merged[key] = float(merged[key])
    for key in ("seed", "tree_max_depth", "tree_min_samples_leaf",
                "fresh_home_records", "checkpoint_chunk", "history_min_rows"):
        merged[key] = int(merged[key])
    merged["new_home_opportunity"] = _as_bool(merged["new_home_opportunity"])
    merged["oos_calibration"] = _as_bool(merged["oos_calibration"])
    if not 0 < merged["calibration_factor"] <= 1:
        raise HandoffInputError("calibration_factor must be in (0, 1]")
    if not 0 <= merged["prob_floor"] <= merged["prob_ceiling"] <= 1:
        raise HandoffInputError("require 0 <= prob_floor <= prob_ceiling <= 1")
    return merged


def canonical_json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"),
                      default=_json_default)


def _json_default(value: Any) -> Any:
    if hasattr(value, "item"):  # numpy scalar
        return value.item()
    if isinstance(value, (set, tuple)):
        return list(value)
    raise TypeError(f"not JSON serializable: {type(value)!r}")


def input_fingerprint(bundle: dict[str, list[dict[str, Any]]], params: dict[str, Any]) -> str:
    material = {
        "engine": ENGINE_VERSION,
        "params": params,
        "animals": [{k: a[k] for k in ("code", "species", "weight_kg", "quiet_days",
                                      "needs_isolation", "arrived_on")} for a in bundle["animals"]],
        "homes": [{k: h[k] for k in ("code", "species", "max_weight_kg", "quiet_days",
                                     "isolation_room", "capacity", "active",
                                     "occupied_before", "history_n", "history_completed")}
                  for h in bundle["homes"]],
        "history": [{k: r[k] for k in ("code", "species", "weight_kg", "weight_limit",
                                       "quiet_needed", "quiet_offered", "isolation_required",
                                       "isolation_offered", "completed")} for r in bundle["history"]],
    }
    return hashlib.sha256(canonical_json(material).encode("utf-8")).hexdigest()


def default_batch_id(fingerprint: str) -> str:
    return "HB-" + fingerprint[:12].upper()


# ---------------------------------------------------------------------------
# Hard eligibility (same business rules as domain.eligibility)
# ---------------------------------------------------------------------------


def qualification_reasons(animal: dict[str, Any], home: dict[str, Any]) -> list[str]:
    """Failed matching qualifications (independent of bed occupancy)."""
    reasons: list[str] = []
    if not home["active"]:
        reasons.append("home inactive")
    if animal["species"] != home["species"]:
        reasons.append("different species")
    if animal["weight_kg"] > home["max_weight_kg"] + 1e-9:
        reasons.append("weight capacity insufficient")
    if animal["quiet_days"] > home["quiet_days"]:
        reasons.append("quiet period too short")
    if animal["needs_isolation"] and not home["isolation_room"]:
        reasons.append("isolation room required")
    return reasons


def hard_reasons(animal: dict[str, Any], home: dict[str, Any]) -> list[str]:
    """All hard failures including pre-existing occupancy at snapshot time."""
    reasons = qualification_reasons(animal, home)
    if home["occupied_before"] >= home["capacity"]:
        reasons.append("capacity exhausted")
    return reasons


def eligible_homes(animal: dict[str, Any], homes: Sequence[dict[str, Any]]) -> list[dict[str, Any]]:
    return [h for h in homes if not hard_reasons(animal, h)]


def qualified_homes(animal: dict[str, Any], homes: Sequence[dict[str, Any]]) -> list[dict[str, Any]]:
    """Homes meeting the match qualifications, regardless of current/batch load."""
    return [h for h in homes if not qualification_reasons(animal, h)]


def exclusion_summary(animal: dict[str, Any], homes: Sequence[dict[str, Any]]) -> list[dict[str, Any]]:
    """Compact per-home exclusion rationale for unassigned animals."""
    excluded = []
    for home in sorted(homes, key=lambda h: h["code"]):
        reasons = hard_reasons(animal, home)
        if reasons:
            excluded.append({"home_code": home["code"], "reasons": reasons})
    return excluded


# ---------------------------------------------------------------------------
# Calibrated success model
# ---------------------------------------------------------------------------


def feature_vector(weight: float, limit: float, quiet_needed: int, quiet_offered: int,
                   isolation_required: bool, isolation_offered: bool) -> list[float]:
    return [weight / limit, float(quiet_offered - quiet_needed),
            float(int(isolation_required)), float(int(isolation_offered))]


def _heuristic_probability(features: Sequence[float], prior: float) -> float:
    """Transparent fallback used when sklearn is absent or history is degenerate."""
    ratio, quiet_margin, iso_needed, iso_offered = features
    score = prior
    score += 0.22 * max(0.0, 1.0 - min(ratio, 1.2) / 1.2)
    score += 0.025 * max(0.0, min(quiet_margin, 15))
    if iso_needed and not iso_offered:
        score -= 0.30
    elif iso_needed and iso_offered:
        score += 0.05
    return min(0.95, max(0.05, score))


@dataclass
class SpeciesModel:
    species: str
    rows: list[dict[str, Any]]
    n: int
    positives: int
    prior: float
    tree: Any = None
    leaf_rate: dict[int, float] = field(default_factory=dict)
    leaf_stats: dict[int, tuple[int, int]] = field(default_factory=dict)
    model_kind: str = "prior"
    notes: list[str] = field(default_factory=list)
    oos_scale: float = 1.0
    oos_predicted: float = 0.0
    oos_actual: int = 0

    def leaf_id(self, features: Sequence[float]) -> int | None:
        """Pure-Python traversal of the fitted depth-3 tree (same splits as apply)."""
        if self.tree is None:
            return None
        tree = self.tree.tree_
        node = 0
        while tree.children_left[node] != tree.children_right[node]:
            feature_index = int(tree.feature[node])
            if features[feature_index] <= float(tree.threshold[node]):
                node = int(tree.children_left[node])
            else:
                node = int(tree.children_right[node])
        return node

    def leaf_probability(self, features: Sequence[float], params: dict[str, Any]) -> float:
        leaf = self.leaf_id(features)
        if leaf is not None and leaf in self.leaf_rate:
            return self.leaf_rate[leaf]
        return self.prior if self.tree is not None else _heuristic_probability(features, self.prior)


def _fit_leaf_model(rows: Sequence[dict[str, Any]], params: dict[str, Any],
                    prior: float) -> tuple[Any, dict[int, float], dict[int, tuple[int, int]]] | None:
    """Fit the documented depth-3 seed-29 tree and Beta-shrunk leaf rates."""
    try:
        import numpy as np
        from sklearn.tree import DecisionTreeClassifier
        x = np.asarray([
            feature_vector(r["weight_kg"], r["weight_limit"], r["quiet_needed"],
                            r["quiet_offered"], r["isolation_required"], r["isolation_offered"])
            for r in rows
        ], dtype=float)
        y = np.asarray([int(r["completed"]) for r in rows], dtype=int)
        if len(rows) < int(params["history_min_rows"]) or len(set(y.tolist())) < 2:
            return None
        tree = DecisionTreeClassifier(
            max_depth=int(params["tree_max_depth"]),
            min_samples_leaf=int(params["tree_min_samples_leaf"]),
            random_state=int(params["seed"]),
        )
        tree.fit(x, y)
        train_leaf = tree.apply(x).tolist()
        leaf_n: dict[int, int] = {}
        leaf_pos: dict[int, int] = {}
        for leaf, label in zip(train_leaf, y.tolist(), strict=True):
            leaf_n[leaf] = leaf_n.get(leaf, 0) + 1
            leaf_pos[leaf] = leaf_pos.get(leaf, 0) + int(label)
        k_leaf = float(params["leaf_prior_strength"])
        leaf_stats = {leaf: (leaf_n[leaf], leaf_pos.get(leaf, 0)) for leaf in leaf_n}
        leaf_rate = {
            leaf: (leaf_pos.get(leaf, 0) + k_leaf * prior) / (leaf_n[leaf] + k_leaf)
            for leaf in leaf_n
        }
        return tree, leaf_rate, leaf_stats
    except Exception:  # pragma: no cover - environment dependent
        return None


def _oos_calibration(rows: Sequence[dict[str, Any]], params: dict[str, Any]) -> tuple[float, float, int]:
    """Deterministic 5-fold out-of-sample audit of the probability estimator.

    Returns a down-only multiplier so a model that over-forecasts on held-out
    history is conservative on the batch too.  Fold assignment uses a fixed seed.
    """
    import random as _random
    n = len(rows)
    k_folds = min(5, max(2, n // 4))
    indices = list(range(n))
    _random.Random(int(params["seed"]) + 101).shuffle(indices)
    folds = [indices[i::k_folds] for i in range(k_folds)]
    pred_sum = 0.0
    actual_sum = 0
    scored = 0
    for fold in folds:
        test_idx = set(fold)
        train_rows = [r for i, r in enumerate(rows) if i not in test_idx]
        test_rows = [rows[i] for i in fold]
        train_pos = sum(1 for r in train_rows if r["completed"])
        train_prior = (train_pos + 1.0) / (len(train_rows) + 2.0)
        fitted = _fit_leaf_model(train_rows, params, train_prior)
        if fitted is None:
            continue
        tree, leaf_rate, _stats = fitted
        try:
            import numpy as np
            x_test = np.asarray([
                feature_vector(r["weight_kg"], r["weight_limit"], r["quiet_needed"],
                               r["quiet_offered"], r["isolation_required"], r["isolation_offered"])
                for r in test_rows
            ], dtype=float)
            leaves = tree.apply(x_test).tolist()
        except Exception:  # pragma: no cover
            continue
        for leaf, row in zip(leaves, test_rows, strict=True):
            pred_sum += float(leaf_rate.get(leaf, train_prior))
            actual_sum += int(row["completed"])
            scored += 1
    if scored == 0 or pred_sum <= 0:
        return 1.0, pred_sum, actual_sum
    scale = min(1.0, actual_sum / pred_sum)
    scale = max(float(params["oos_scale_floor"]), scale)
    return round(scale, 4), round(pred_sum, 4), actual_sum


def build_species_model(species: str, rows: Sequence[dict[str, Any]],
                       params: dict[str, Any]) -> SpeciesModel:
    rows = sorted(rows, key=lambda r: r["code"])
    n = len(rows)
    positives = sum(1 for r in rows if r["completed"])
    # Smoothed species base rate (Beta(1,1) style Laplace smoothing).
    prior = (positives + 1.0) / (n + 2.0) if n else 0.5
    model = SpeciesModel(species=species, rows=list(rows), n=n, positives=positives, prior=prior)
    if n < int(params["history_min_rows"]) or positives == 0 or positives == n:
        model.notes.append("history too sparse or one-sided for a tree; using shrunk prior/heuristic")
        return model
    fitted = _fit_leaf_model(rows, params, prior)
    if fitted is None:
        model.notes.append("tree model unavailable; using heuristic probability")
        model.model_kind = "heuristic"
    else:
        model.tree, model.leaf_rate, model.leaf_stats = fitted
        model.model_kind = "decision_tree_depth3_seed29_beta_shrunk"
    if params.get("oos_calibration", True) and model.tree is not None:
        scale, oos_pred, oos_actual = _oos_calibration(rows, params)
        model.oos_scale = scale
        model.oos_predicted = oos_pred
        model.oos_actual = oos_actual
        if scale < 1.0:
            model.notes.append(f"out-of-sample calibration scale {scale} (oos pred {oos_pred} vs actual {oos_actual})")
    return model


def build_models(history: Sequence[dict[str, Any]], params: dict[str, Any]) -> dict[str, SpeciesModel]:
    return {
        species: build_species_model(species, [r for r in history if r["species"] == species], params)
        for species in ("cat", "dog")
    }


def home_track_rate(home: dict[str, Any], prior: float, params: dict[str, Any]) -> tuple[float, bool]:
    """Beta-shrunk household track record.

    New homes (``history_n == 0``) receive the species prior rather than 0 or 1;
    a handful of wins cannot push a thin record to certainty.
    """
    n = int(home["history_n"])
    done = int(home["history_completed"])
    k = float(params["home_prior_strength"])
    rate = (done + k * prior) / (n + k)
    is_new = n < int(params["fresh_home_records"])
    return rate, is_new


def pair_probability(animal: dict[str, Any], home: dict[str, Any],
                    model: SpeciesModel | None, params: dict[str, Any]) -> dict[str, float]:
    """Conservative calibrated forecast for one animal-home pair.

    Layered guards against optimism:
    1. depth-3 seed-29 tree leaf rate, Beta-shrunk to the species prior;
    2. the household's own track record, Beta-shrunk and blended with a weight
       that grows with its sample size (a 3/3 new home stays far from 1);
    3. a down-only out-of-sample calibration scale learned from the history;
    4. a global safety discount and a hard probability ceiling.
    A household with no records contributes no home signal (the pair feature
    model still speaks), so record-poor new homes are not pushed to zero.
    """
    prior = model.prior if model is not None else 0.5
    features = feature_vector(animal["weight_kg"], home["max_weight_kg"],
                              animal["quiet_days"], home["quiet_days"],
                              animal["needs_isolation"], home["isolation_room"])
    if model is None:
        leaf_p = _heuristic_probability(features, 0.5)
        oos_scale = 1.0
    else:
        leaf_p = model.leaf_probability(features, params)
        oos_scale = float(model.oos_scale)
    home_p, is_new = home_track_rate(home, prior, params)
    n_home = int(home["history_n"])
    if n_home > 0:
        w_home = n_home / (n_home + float(params["home_blend_strength"]))
        model_p = (1.0 - w_home) * leaf_p + w_home * home_p
    else:
        model_p = leaf_p
    p = float(params["calibration_factor"]) * oos_scale * model_p
    p = min(float(params["prob_ceiling"]), max(float(params["prob_floor"]), p))
    return {"probability": round(p, 4), "leaf_rate": round(leaf_p, 4),
            "home_rate": round(home_p, 4), "combined": round(model_p, 4),
            "oos_scale": round(oos_scale, 4), "home_weight": round(w_home if n_home else 0.0, 4)}


# ---------------------------------------------------------------------------
# Balanced global allocation with resumable checkpoints
# ---------------------------------------------------------------------------


@dataclass
class AllocationState:
    order: list[str] = field(default_factory=list)            # allocation processing order
    cursor: int = 0                                           # animals committed in order
    loads: dict[str, int] = field(default_factory=dict)       # batch assignments per home
    assignments: dict[str, str] = field(default_factory=dict)  # animal_code -> home_code
    seq: dict[str, int] = field(default_factory=dict)         # allocation sequence per animal
    events: list[dict[str, Any]] = field(default_factory=list)

    def to_checkpoint(self, batch_id: str, fingerprint: str, params: dict[str, Any],
                      status: str = "running") -> dict[str, Any]:
        return {
            "version": 1,
            "schema": ENGINE_VERSION,
            "batch_id": batch_id,
            "fingerprint": fingerprint,
            "params": params,
            "status": status,
            "cursor": self.cursor,
            "order": list(self.order),
            "loads": dict(self.loads),
            "assignments": dict(self.assignments),
            "seq": dict(self.seq),
            "events": list(self.events),
        }

    @classmethod
    def from_checkpoint(cls, ckpt: dict[str, Any]) -> "AllocationState":
        return cls(
            order=list(ckpt["order"]),
            cursor=int(ckpt["cursor"]),
            loads={k: int(v) for k, v in ckpt.get("loads", {}).items()},
            assignments=dict(ckpt.get("assignments", {})),
            seq={k: int(v) for k, v in ckpt.get("seq", {}).items()},
            events=list(ckpt.get("events", [])),
        )


def _scarcity_order(animals: Sequence[dict[str, Any]], homes: Sequence[dict[str, Any]]) -> list[str]:
    """Most constrained animals first; deterministic code tie-break."""
    indexed = [(a["input_index"], a) for a in animals]
    ordered = sorted(indexed, key=lambda ia: (len(qualified_homes(ia[1], homes)),
                                              ia[1]["code"], ia[0]))
    return [a["code"] for _i, a in ordered]


def _choice_key(animal: dict[str, Any], home: dict[str, Any], pair_p: float,
                loads: dict[str, int], params: dict[str, Any], is_new: bool) -> tuple[Any, ...]:
    load = int(loads.get(home["code"], 0))
    # Negative probability (maximize quality) plus increasing marginal load cost
    # (convex balance) minus opening/novelty rewards for empty fresh homes.
    cost = -pair_p + float(params["balance_lambda"]) * load
    if load == 0:
        cost -= float(params["opening_bonus"])
        if is_new:
            cost -= float(params["fresh_bonus"])
    return (round(cost, 9), home["code"])


def allocate_greedy(
    bundle: dict[str, list[dict[str, Any]]],
    models: dict[str, SpeciesModel],
    params: dict[str, Any],
    *,
    state: AllocationState | None = None,
    batch_id: str = "HB-RESUME",
    fingerprint: str = "",
    checkpoint_sink: Callable[[dict[str, Any]], None] | None = None,
    crash_after: int | None = None,
) -> AllocationState:
    animals = bundle["animals"]
    homes = bundle["homes"]
    animal_by_code = {a["code"]: a for a in animals}
    # Batch load starts from pre-existing occupancy (capacity already consumed).
    fresh_flag: dict[str, bool] = {}
    home_rate_prior: dict[str, float] = {}
    for h in homes:
        prior = models[h["species"]].prior if h["species"] in models else 0.5
        rate, is_new = home_track_rate(h, prior, params)
        fresh_flag[h["code"]] = is_new
        home_rate_prior[h["code"]] = rate

    if state is None:
        state = AllocationState(order=_scarcity_order(animals, homes))
        for h in homes:
            state.loads[h["code"]] = 0  # batch-only counts; occupied_before stays on home

    start = state.cursor
    chunk = int(params["checkpoint_chunk"])
    processed_since_checkpoint = 0
    for position in range(start, len(state.order)):
        code = state.order[position]
        animal = animal_by_code[code]
        candidates = [h for h in qualified_homes(animal, homes)
                      if state.loads.get(h["code"], 0) + int(h["occupied_before"]) < h["capacity"]]
        if not candidates:
            state.events.append({"animal_code": code, "type": "unassigned",
                                 "reason": REASON_CAPACITY_FULL if qualified_homes(animal, homes)
                                 else REASON_NO_ELIGIBLE})
        else:
            best = min(
                (h for h in candidates),
                key=lambda h: _choice_key(
                    animal, h,
                    pair_probability(animal, h, models.get(animal["species"]), params)["probability"],
                    state.loads, params, fresh_flag[h["code"]]),
            )
            state.assignments[code] = best["code"]
            state.seq[code] = len(state.assignments)
            state.loads[best["code"]] = state.loads.get(best["code"], 0) + 1
            state.events.append({"animal_code": code, "type": "assigned", "home_code": best["code"],
                                 "allocation_seq": state.seq[code]})
        state.cursor = position + 1
        processed_since_checkpoint += 1
        if checkpoint_sink is not None and (
            processed_since_checkpoint >= chunk or state.cursor == len(state.order)
        ):
            checkpoint_sink(state.to_checkpoint(batch_id, fingerprint, params, status="running"))
            processed_since_checkpoint = 0
        if crash_after is not None and state.cursor >= int(crash_after):
            ckpt = state.to_checkpoint(batch_id, fingerprint, params, status="interrupted")
            if checkpoint_sink is not None:
                checkpoint_sink(ckpt)
            raise BatchInterrupted(batch_id, state.cursor, ckpt)
    if checkpoint_sink is not None:
        checkpoint_sink(state.to_checkpoint(batch_id, fingerprint, params, status="greedy_done"))
    return state


def repair_matching(bundle: dict[str, list[dict[str, Any]]], state: AllocationState) -> list[str]:
    """Augmenting-path repair: maximize the number of assigned animals.

    Mutates ``state.assignments`` and ``state.loads`` and returns the still
    unassigned animal codes in input order.  Deterministic BFS over sorted codes.
    """
    animals = bundle["animals"]
    homes = bundle["homes"]
    animal_by_code = {a["code"]: a for a in animals}
    home_by_code = {h["code"]: h for h in homes}

    def free_slots(home_code: str) -> int:
        h = home_by_code[home_code]
        return h["capacity"] - h["occupied_before"] - state.loads.get(home_code, 0)

    def assigned_animals(home_code: str) -> list[str]:
        return sorted(a for a, h in state.assignments.items() if h == home_code)

    unassigned = [a["code"] for a in animals if a["code"] not in state.assignments]
    changed = True
    while changed:
        changed = False
        for u in list(unassigned):
            if u in state.assignments:
                continue
            # BFS alternating path.
            home_parent: dict[str, str] = {}   # home -> animal that would move into it
            animal_parent: dict[str, str] = {}  # animal -> home it currently occupies (chain)
            seen_homes: set[str] = set()
            queue: list[str] = [u]
            endpoint: str | None = None
            head = 0
            while head < len(queue) and endpoint is None:
                current_animal = queue[head]
                head += 1
                ca = animal_by_code[current_animal]
                for h in sorted(eligible_homes(ca, homes), key=lambda x: x["code"]):
                    hc = h["code"]
                    if hc in seen_homes:
                        continue
                    seen_homes.add(hc)
                    home_parent[hc] = current_animal
                    if free_slots(hc) > 0:
                        endpoint = hc
                        break
                    for moved in assigned_animals(hc):
                        if moved not in animal_parent and moved != u:
                            animal_parent[moved] = hc
                            queue.append(moved)
            if endpoint is None:
                continue
            # Flip the chain: endpoint home receives home_parent[endpoint], etc.
            chain_moves: dict[str, str] = {}
            hc: str | None = endpoint
            while hc is not None:
                mover = home_parent[hc]
                chain_moves[mover] = hc
                hc = animal_parent.get(mover)
            for mover, target_home in chain_moves.items():
                state.assignments[mover] = target_home
                state.events.append({"animal_code": mover, "type": "repair_move",
                                     "home_code": target_home})
            unassigned = [a["code"] for a in animals if a["code"] not in state.assignments]
            changed = True
    # Recompute batch loads from the final assignment map.
    state.loads = {h["code"]: 0 for h in homes}
    for hc in state.assignments.values():
        state.loads[hc] = state.loads.get(hc, 0) + 1
    # Refresh sequence numbers for moved/new assignments deterministically.
    ordered_codes = [a["code"] for a in animals]
    for seq, code in enumerate((c for c in ordered_codes if c in state.assignments), start=1):
        state.seq[code] = seq
    return [a["code"] for a in animals if a["code"] not in state.assignments]


def new_home_opportunity_pass(bundle: dict[str, list[dict[str, Any]]],
                              models: dict[str, SpeciesModel], params: dict[str, Any],
                              state: AllocationState) -> list[dict[str, Any]]:
    """Give every eligible-but-empty new household one assignment via a swap.

    The move relocates an already assigned animal into the fresh home (which has a
    free bed), so no animal loses its disposition and capacity stays valid.  The
    best (smallest forecast loss) deterministic candidate is chosen.
    """
    if not params.get("new_home_opportunity", True):
        return []
    animals = bundle["animals"]
    homes = bundle["homes"]
    animal_by_code = {a["code"]: a for a in animals}
    swaps: list[dict[str, Any]] = []
    for home in sorted(homes, key=lambda h: h["code"]):
        prior = models[home["species"]].prior if home["species"] in models else 0.5
        _rate, is_new = home_track_rate(home, prior, params)
        if not is_new or state.loads.get(home["code"], 0) > 0:
            continue
        if home["occupied_before"] >= home["capacity"]:
            continue
        candidates: list[tuple[float, str, str]] = []
        for animal_code, old_home in state.assignments.items():
            animal = animal_by_code[animal_code]
            if hard_reasons(animal, home):
                continue
            p_old = pair_probability(animal, next(h for h in homes if h["code"] == old_home),
                                     models.get(animal["species"]), params)["probability"]
            p_new = pair_probability(animal, home, models.get(animal["species"]), params)["probability"]
            candidates.append((round(p_old - p_new, 9), animal_code, old_home))
        if not candidates:
            continue
        _loss, animal_code, old_home = min(candidates, key=lambda t: (t[0], t[1]))
        state.assignments[animal_code] = home["code"]
        state.events.append({"animal_code": animal_code, "type": "new_home_swap",
                             "home_code": home["code"], "from_home": old_home})
        swaps.append({"animal_code": animal_code, "from_home": old_home, "to_home": home["code"]})
    if swaps:
        state.loads = {h["code"]: 0 for h in homes}
        for hc in state.assignments.values():
            state.loads[hc] = state.loads.get(hc, 0) + 1
        for seq, code in enumerate((a["code"] for a in animals if a["code"] in state.assignments), 1):
            state.seq[code] = seq
    return swaps


# ---------------------------------------------------------------------------
# Manifest assembly
# ---------------------------------------------------------------------------


def _gini(values: Sequence[int]) -> float:
    nums = sorted(v for v in values if v >= 0)
    total = sum(nums)
    if total == 0 or not nums:
        return 0.0
    n = len(nums)
    weighted = sum((i + 1) * v for i, v in enumerate(nums))
    return round((2 * weighted) / (n * total) - (n + 1) / n, 4)


def build_manifest(bundle: dict[str, list[dict[str, Any]]], params: dict[str, Any],
                    fingerprint: str, batch_id: str, state: AllocationState,
                    unassigned_codes: Sequence[str],
                    models: dict[str, SpeciesModel]) -> dict[str, Any]:
    animals = bundle["animals"]
    homes = bundle["homes"]
    home_by_code = {h["code"]: h for h in homes}
    unassigned_set = set(unassigned_codes)

    # Bed codes: stable per-home slot ordinal following allocation sequence.
    home_members: dict[str, list[str]] = {h["code"]: [] for h in homes}
    for code in sorted(state.assignments, key=lambda c: (state.seq.get(c, 0), c)):
        home_members[state.assignments[code]].append(code)
    bed_code_map: dict[str, str] = {}
    for hc, members in home_members.items():
        for slot, animal_code in enumerate(sorted(members, key=lambda c: (state.seq.get(c, 0), c)), start=1):
            bed_code_map[animal_code] = f"BED-{hc}-{slot:02d}"

    items: list[dict[str, Any]] = []
    predicted_total = 0.0
    for animal in animals:  # canonical list order = intake card order
        code = animal["code"]
        if code in unassigned_set or code not in state.assignments:
            reasons_by_home = exclusion_summary(animal, homes)
            qualified = qualified_homes(animal, homes)
            reason_code = REASON_CAPACITY_FULL if qualified else REASON_NO_ELIGIBLE
            detail = "；".join(
                f"{entry['home_code']}:{','.join(entry['reasons'])}"
                for entry in reasons_by_home[:12]
            )
            if reason_code == REASON_NO_ELIGIBLE:
                reason = f"无满足匹配条件的合格家庭（物种/体重/安静天数/隔离/停用）。{detail}"
            else:
                reason = f"有 {len(qualified)} 户条件合格，但床位已占满（含批次分配与既有占床）。{detail}"
            items.append({
                "animal_code": code,
                "species": animal["species"],
                "disposition": "unassigned",
                "status": "unassigned",
                "home_code": None,
                "bed_code": None,
                "probability": None,
                "reason_code": reason_code,
                "reason": reason[:1000],
                "eligible_home_count": len(qualified),
                "allocation_seq": None,
                "excluded_homes": reasons_by_home,
            })
        else:
            hc = state.assignments[code]
            home = home_by_code[hc]
            scored = pair_probability(animal, home, models.get(animal["species"]), params)
            p = float(scored["probability"])
            predicted_total += p
            items.append({
                "animal_code": code,
                "species": animal["species"],
                "disposition": "assigned",
                "status": "assigned",
                "home_code": hc,
                "bed_code": bed_code_map[code],
                "probability": p,
                "probability_leaf": scored["leaf_rate"],
                "probability_home": scored["home_rate"],
                "probability_model": scored["combined"],
                "reason_code": None,
                "reason": "硬约束全部满足且容量可用",
                "eligible_home_count": len(qualified_homes(animal, homes)),
                "allocation_seq": state.seq.get(code),
                "excluded_homes": [],
            })

    home_loads: list[dict[str, Any]] = []
    load_values: list[int] = []
    total_capacity = 0
    total_occupied_before = 0
    fresh_total = fresh_used = fresh_assignments = 0
    fresh_rates: list[float] = []
    for home in sorted(homes, key=lambda h: h["code"]):
        load = int(state.loads.get(home["code"], 0))
        before = int(home["occupied_before"])
        prior = models[home["species"]].prior if home["species"] in models else 0.5
        home_rate, is_new = home_track_rate(home, prior, params)
        total_capacity += int(home["capacity"])
        total_occupied_before += before
        load_values.append(load)
        members = home_members.get(home["code"], [])
        bed_codes = [bed_code_map[c] for c in sorted(members, key=lambda c: (state.seq.get(c, 0), c))
                     if c in bed_code_map]
        if is_new:
            fresh_total += 1
            fresh_rates.append(home_rate)
            if load > 0:
                fresh_used += 1
                fresh_assignments += load
        home_loads.append({
            "home_code": home["code"],
            "species": home["species"],
            "active": home["active"],
            "capacity": int(home["capacity"]),
            "occupied_before": before,
            "batch_load": load,
            "occupied_after": before + load,
            "free_after": int(home["capacity"]) - before - load,
            "bed_codes": bed_codes,
            "history_n": int(home["history_n"]),
            "history_completed": int(home["history_completed"]),
            "shrunk_success_rate": round(home_rate, 4),
            "is_new_household": is_new,
        })

    assigned = len(state.assignments)
    distinct_used = sum(1 for v in load_values if v > 0)
    max_load = max(load_values) if load_values else 0
    summary = {
        "animals_total": len(animals),
        "homes_total": len(homes),
        "history_rows": sum(m.n for m in models.values()),
        "assigned": assigned,
        "unassigned": len(animals) - assigned,
        "assignment_rate": round(assigned / len(animals), 4) if animals else 0.0,
        "distinct_homes_used": distinct_used,
        "homes_unused": len(homes) - distinct_used,
        "total_capacity": total_capacity,
        "occupied_before": total_occupied_before,
        "batch_beds_occupied": assigned,
        "occupied_after_total": total_occupied_before + assigned,
        "capacity_utilization": round((total_occupied_before + assigned) / total_capacity, 4)
        if total_capacity else 0.0,
        "predicted_successes": round(predicted_total, 4),
        "predicted_success_rate": round(predicted_total / assigned, 4) if assigned else 0.0,
        "balance": {
            "max_home_batch_load": max_load,
            "max_home_load_ratio": round(max_load / max(1, max(h["capacity"] for h in homes)), 4),
            "max_home_share": round(max_load / assigned, 4) if assigned else 0.0,
            "mean_load_per_used_home": round(assigned / distinct_used, 3) if distinct_used else 0.0,
            "gini_load": _gini(load_values),
            "load_histogram": {str(k): sum(1 for v in load_values if v == k)
                               for k in sorted(set(load_values))},
        },
        "new_households": {
            "total": fresh_total,
            "used": fresh_used,
            "assignments": fresh_assignments,
            "opportunity_swaps": sum(1 for e in state.events
                                      if e["type"] == "new_home_swap"),
            "max_shrunk_rate": round(max(fresh_rates), 4) if fresh_rates else None,
        },
        "calibration": {
            "engine": ENGINE_VERSION,
            "model_kind": {s: m.model_kind for s, m in models.items()},
            "species_prior": {s: round(m.prior, 4) for s, m in models.items()},
            "history_positives": {s: m.positives for s, m in models.items()},
            "oos_scale": {s: m.oos_scale for s, m in models.items()},
            "oos_audit": {s: {"predicted": m.oos_predicted, "actual": m.oos_actual}
                          for s, m in models.items()},
            "notes": {s: m.notes for s, m in models.items() if m.notes},
            "calibration_factor": float(params["calibration_factor"]),
            "shrinkage": {"leaf_prior_strength": float(params["leaf_prior_strength"]),
                          "home_prior_strength": float(params["home_prior_strength"]),
                          "home_blend_strength": float(params["home_blend_strength"])},
            "tolerance": float(params["tolerance"]),
        },
        "repair_events": sum(1 for e in state.events if e["type"] == "repair_move"),
        "new_home_swap_events": sum(1 for e in state.events if e["type"] == "new_home_swap"),
    }
    return {
        "schema": "wangxu.handoff-manifest",
        "schema_version": SCHEMA_VERSION,
        "engine_version": ENGINE_VERSION,
        "batch_id": batch_id,
        "fingerprint": fingerprint,
        "seed": int(params["seed"]),
        "params": {k: v for k, v in params.items()},
        "summary": summary,
        "home_loads": home_loads,
        "items": items,
        "reconciliation": None,
    }


# ---------------------------------------------------------------------------
# Top-level run / resume
# ---------------------------------------------------------------------------


def run_batch(payload: dict[str, Any], params: dict[str, Any] | None = None,
              *, batch_id: str | None = None,
              checkpoint: dict[str, Any] | AllocationState | None = None,
              checkpoint_sink: Callable[[dict[str, Any]], None] | None = None,
              crash_after: int | None = None) -> dict[str, Any]:
    """Plan one batch from plain input data.  Pure function except sink/crash.

    When ``checkpoint`` is supplied (a persisted checkpoint dict), the greedy
    allocator resumes at its cursor; all later stages are deterministic so the
    returned manifest equals an uninterrupted run.
    """
    merged = merge_params(params)
    bundle = normalize_inputs(payload)
    fingerprint = input_fingerprint(bundle, merged)
    bid = batch_id or default_batch_id(fingerprint)
    models = build_models(bundle["history"], merged)

    if checkpoint is None:
        state = AllocationState(order=_scarcity_order(bundle["animals"], bundle["homes"]))
    elif isinstance(checkpoint, AllocationState):
        state = checkpoint
    else:
        state = AllocationState.from_checkpoint(checkpoint)
        if checkpoint.get("fingerprint") and checkpoint["fingerprint"] != fingerprint:
            raise HandoffInputError("checkpoint fingerprint does not match the current inputs")
        if checkpoint.get("params") and canonical_json(checkpoint["params"]) != canonical_json(merged):
            raise HandoffInputError("checkpoint parameters do not match the current run parameters")

    allocate_greedy(
        bundle, models, merged, state=state, batch_id=bid, fingerprint=fingerprint,
        checkpoint_sink=checkpoint_sink, crash_after=crash_after,
    )
    unassigned = repair_matching(bundle, state)
    new_home_opportunity_pass(bundle, models, merged, state)
    manifest = build_manifest(bundle, merged, fingerprint, bid, state, unassigned, models)
    if checkpoint_sink is not None:
        checkpoint_sink(state.to_checkpoint(bid, fingerprint, merged, status="complete"))
    return manifest


def resume_batch(checkpoint: dict[str, Any], payload: dict[str, Any],
                 params: dict[str, Any] | None = None,
                 *, checkpoint_sink: Callable[[dict[str, Any]], None] | None = None) -> dict[str, Any]:
    """Convenience wrapper: resume a persisted checkpoint and finish the batch."""
    merged = merge_params(params)
    bid = checkpoint.get("batch_id") or default_batch_id(checkpoint.get("fingerprint", ""))
    return run_batch(payload, merged, batch_id=bid, checkpoint=checkpoint,
                     checkpoint_sink=checkpoint_sink)


# ---------------------------------------------------------------------------
# Recovery reconciliation (回收后校准核对)
# ---------------------------------------------------------------------------


def normalize_outcomes(outcomes: Any) -> dict[str, bool]:
    """Accept [{animal_code, completed}] or {animal_code: bool}."""
    result: dict[str, bool] = {}
    if isinstance(outcomes, dict):
        for key, value in outcomes.items():
            if isinstance(value, dict):
                result[str(key)] = _as_bool(_pick(value, "completed", "success", "ok"))
            else:
                result[str(key)] = _as_bool(value)
    elif isinstance(outcomes, list):
        for row in outcomes:
            code = str(_pick(row, "animal_code", "animal", "code", "id")).strip()
            result[code] = _as_bool(_pick(row, "completed", "success", "ok", "result"))
    else:
        raise HandoffInputError("outcomes must be a list of {animal_code, completed} or a mapping")
    return result


def reconcile(manifest: dict[str, Any], outcomes: Any,
              tolerance: float | None = None) -> dict[str, Any]:
    """Compare forecast totals with recovered completion results.

    The guard is one-sided and strict per the ticket:
    ``predicted_successes <= actual_completed * (1 + tolerance)`` (default 5%).
    """
    params = manifest.get("params", {})
    tol = float(tolerance if tolerance is not None else params.get("tolerance", TOLERANCE))
    actual_map = normalize_outcomes(outcomes)
    items = {item["animal_code"]: item for item in manifest["items"]}

    evaluated: list[dict[str, Any]] = []
    predicted_total = 0.0
    actual_total = 0
    missing: list[str] = []
    for code, completed in sorted(actual_map.items()):
        item = items.get(code)
        if item is None:
            missing.append(code)
            continue
        if item["disposition"] != "assigned" or item.get("probability") is None:
            continue  # no bed -> no forecasted success for this batch placement
        p = float(item["probability"])
        predicted_total += p
        actual_total += int(completed)
        evaluated.append({"animal_code": code, "home_code": item["home_code"],
                          "probability": p, "completed": int(completed),
                          "error": round(p - int(completed), 4)})

    full_predicted = float(manifest["summary"]["predicted_successes"])
    ratio = round(predicted_total / actual_total, 6) if actual_total > 0 else None
    bound = actual_total * (1.0 + tol)
    within = bool(predicted_total <= bound + 1e-9)
    by_home: dict[str, dict[str, float | int]] = {}
    for row in evaluated:
        home = row["home_code"]
        bucket = by_home.setdefault(home, {"evaluated": 0, "completed": 0, "predicted": 0.0})
        bucket["evaluated"] += 1
        bucket["completed"] += row["completed"]
        bucket["predicted"] = round(bucket["predicted"] + row["probability"], 4)
    home_report = [{"home_code": h, **v,
                    "ratio": round(v["predicted"] / v["completed"], 4) if v["completed"] else None}
                   for h, v in sorted(by_home.items())]

    # Suggested conservative factor for the NEXT batch from the observed calibration.
    suggested_factor = None
    if actual_total > 0 and predicted_total > 0:
        suggested_factor = round(min(1.0, max(0.4, actual_total / predicted_total * 0.98)), 4)

    report = {
        "batch_id": manifest.get("batch_id"),
        "tolerance": tol,
        "evaluated_placements": len(evaluated),
        "outcome_records": len(actual_map),
        "missing_animals": missing,
        "predicted_successes": round(predicted_total, 4),
        "full_batch_predicted_successes": full_predicted,
        "actual_completed": actual_total,
        "over_prediction": round(predicted_total - actual_total, 4),
        "predicted_over_actual_ratio": ratio,
        "allowed_predicted_max": round(bound, 4),
        "within__5pct_guard": within,
        "guard": "PASS" if within else "FAIL",
        "by_home": home_report,
        "suggested_calibration_factor_next_batch": suggested_factor,
    }
    manifest["reconciliation"] = report
    return report


# ---------------------------------------------------------------------------
# Serialization helpers
# ---------------------------------------------------------------------------


def manifest_to_csv(manifest: dict[str, Any]) -> str:
    buffer = io.StringIO()
    writer = csv.writer(buffer, lineterminator="\n")
    writer.writerow(["animal_code", "species", "disposition", "home_code", "bed_code",
                     "probability", "reason_code", "reason", "allocation_seq",
                     "eligible_home_count"])
    for item in manifest["items"]:
        writer.writerow([
            item["animal_code"], item["species"], item["disposition"],
            item.get("home_code") or "", item.get("bed_code") or "",
            item["probability"] if item.get("probability") is not None else "",
            item.get("reason_code") or "", item.get("reason") or "",
            item.get("allocation_seq") if item.get("allocation_seq") is not None else "",
            item.get("eligible_home_count", ""),
        ])
    return buffer.getvalue()


def dump_manifest(manifest: dict[str, Any]) -> str:
    return json.dumps(manifest, ensure_ascii=False, indent=2, sort_keys=True, default=_json_default) + "\n"


def atomic_write_json(path: str | os.PathLike[str], value: Any) -> None:
    path = os.fspath(path)
    directory = os.path.dirname(os.path.abspath(path))
    os.makedirs(directory, exist_ok=True)
    tmp = f"{path}.tmp-{os.getpid()}"
    with open(tmp, "w", encoding="utf-8") as handle:
        json.dump(value, handle, ensure_ascii=False, indent=2, sort_keys=True, default=_json_default)
        handle.write("\n")
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(tmp, path)


def load_json_file(path: str | os.PathLike[str]) -> Any:
    with open(path, "r", encoding="utf-8") as handle:
        return json.load(handle)
