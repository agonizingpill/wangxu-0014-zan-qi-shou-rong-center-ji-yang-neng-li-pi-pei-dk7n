"""Invariants for the deterministic shift-handoff batch engine.

These tests encode the ticket's acceptance criteria:
* 600 animals / 240 households / 80 histories finish fast and stay under 512MB;
* every animal gets an assigned qualified bed or an explicit reason;
* hard constraints and capacity (including carried occupancy) always hold;
* the global balanced allocation does not repeat one household like the old
  per-animal greedy top-1 loop;
* reruns and checkpoint-resume produce identical lists, beds and forecasts;
* recovered outcomes satisfy predicted <= actual * 1.05;
* tiny all-success records cannot inflate a new household, and record-poor
  new households still receive opportunities.
"""
from __future__ import annotations

import resource
import time

import pytest

from domain import handoff_batch as hb
from scripts.scale_fixture import simulate_outcomes


def _run(scale_dataset, **params):
    payload = {k: scale_dataset[k] for k in ("animals", "homes", "history")}
    started = time.perf_counter()
    manifest = hb.run_batch(payload, params or None)
    elapsed = time.perf_counter() - started
    rss_mb = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024
    return manifest, elapsed, rss_mb


def _normalized(dataset):
    bundle = hb.normalize_inputs(
        {"animals": dataset["animals"], "homes": dataset["homes"], "history": dataset["history"]})
    return bundle["animals"], bundle["homes"]


def _check_constraints(manifest, dataset):
    animals_list, homes_list = _normalized(dataset)
    animals = {a["code"]: a for a in animals_list}
    homes = {h["code"]: h for h in homes_list}
    assert len(manifest["items"]) == len(dataset["animals"]) == 600
    bed_codes = set()
    loads: dict[str, int] = {}
    for item in manifest["items"]:
        assert item["animal_code"] in animals
        if item["disposition"] == "assigned":
            assert item["status"] == "assigned"
            home = homes[item["home_code"]]
            animal = animals[item["animal_code"]]
            assert not hb.hard_reasons(animal, home), (item, hb.hard_reasons(animal, home))
            assert item["bed_code"]
            assert item["bed_code"] not in bed_codes
            bed_codes.add(item["bed_code"])
            assert 0.0 <= item["probability"] <= 1.0
            loads[home["code"]] = loads.get(home["code"], 0) + 1
        else:
            assert item["status"] == "unassigned"
            assert item["home_code"] is None and item["bed_code"] is None
            assert item["reason_code"] in (hb.REASON_NO_ELIGIBLE, hb.REASON_CAPACITY_FULL)
            assert item["reason"]
    for code, load in loads.items():
        assert load <= homes[code]["capacity"]
    # Manifest home_loads must agree with the item-level accounting.
    for row in manifest["home_loads"]:
        assert row["batch_load"] == loads.get(row["home_code"], 0)
        assert row["occupied_after"] == row["occupied_before"] + row["batch_load"]
        assert row["free_after"] == row["capacity"] - row["occupied_before"] - row["batch_load"]
        assert len(row["bed_codes"]) == row["batch_load"]
    assert len(bed_codes) == manifest["summary"]["assigned"]


def test_scale_sla_and_every_animal_disposition(scale_dataset):
    manifest, elapsed, rss_mb = _run(scale_dataset)
    s = manifest["summary"]
    assert s["animals_total"] == 600
    assert s["homes_total"] == 240
    assert s["history_rows"] == 80
    assert s["assigned"] + s["unassigned"] == 600
    assert s["assigned"] == 600  # loose synthetic capacity: every card gets a bed
    assert elapsed < 20.0, f"plan took {elapsed:.2f}s"
    assert rss_mb < 512, f"peak RSS {rss_mb:.0f}MB exceeds 512MB"
    _check_constraints(manifest, scale_dataset)


def test_balanced_allocation_beats_per_animal_greedy(scale_dataset):
    manifest, _elapsed, _rss = _run(scale_dataset)
    s = manifest["summary"]
    balance = s["balance"]
    # The batch reaches nearly the whole roster instead of a handful of repeats.
    assert s["distinct_homes_used"] >= 200
    assert balance["max_home_batch_load"] <= 6
    assert balance["max_home_share"] <= 0.02

    # Reference buggy behavior: animal-by-animal argmax probability with only
    # hard capacity enforced and no global balancing.
    params = hb.merge_params(None)
    models = hb.build_models(scale_dataset["history"], params)
    animals, homes = _normalized(scale_dataset)
    loads = {h["code"]: 0 for h in homes}
    naive_max = 0
    naive_used = 0
    for animal in animals:
        candidates = [h for h in hb.qualified_homes(animal, homes)
                      if loads[h["code"]] + h["occupied_before"] < h["capacity"]]
        if not candidates:
            continue
        best = max(candidates,
                   key=lambda h: (hb.pair_probability(animal, h, models[animal["species"]],
                                                     params)["probability"],
                                   h["code"]))
        loads[best["code"]] += 1
        naive_max = max(naive_max, loads[best["code"]])
    naive_used = sum(1 for v in loads.values() if v)
    ours_max = balance["max_home_batch_load"]
    assert ours_max < naive_max or s["distinct_homes_used"] > naive_used
    # The specific failure mode in the ticket -- one household repeatedly first --
    # cannot dominate our manifest.
    top = max(manifest["home_loads"], key=lambda r: r["batch_load"])
    assert top["batch_load"] <= top["capacity"]


def test_rerun_is_byte_identical(scale_dataset):
    payload = {k: scale_dataset[k] for k in ("animals", "homes", "history")}
    first = hb.run_batch(payload)
    second = hb.run_batch(payload)
    assert first == second
    assert hb.dump_manifest(first) == hb.dump_manifest(second)
    assert first["batch_id"] == second["batch_id"]


def test_checkpoint_resume_matches_uninterrupted(scale_dataset):
    payload = {k: scale_dataset[k] for k in ("animals", "homes", "history")}
    canonical = hb.run_batch(payload)

    sink_calls = []

    def sink(ckpt):
        sink_calls.append(ckpt["cursor"])

    with pytest.raises(hb.BatchInterrupted) as excinfo:
        hb.run_batch(payload, crash_after=137, checkpoint_sink=sink)
    interrupted = excinfo.value.checkpoint
    assert interrupted["cursor"] == 137
    assert interrupted["status"] == "interrupted"
    assert sink_calls  # at least the chunk/checkpoint write happened

    resumed = hb.resume_batch(interrupted, payload, checkpoint_sink=sink)
    assert resumed == canonical
    assert interrupted["batch_id"] == canonical["batch_id"]


@pytest.mark.parametrize("outcome_seed", [11, 22, 33, 44])
def test_recovered_prediction_within_5pct(scale_dataset, outcome_seed):
    manifest, _elapsed, _rss = _run(scale_dataset)
    outcomes = simulate_outcomes(manifest, scale_dataset, mode="rule", seed=outcome_seed)
    report = hb.reconcile(manifest, outcomes)
    assert report["actual_completed"] > 0
    assert report["within__5pct_guard"] is True, report
    assert report["predicted_over_actual_ratio"] <= 1.05 + 1e-9
    # The forecast stays in a plausible range (not a degenerate near-zero plan).
    assert manifest["summary"]["predicted_successes"] > report["actual_completed"] * 0.4


def test_reconcile_flags_over_prediction():
    payload = {
        "animals": [{"code": f"A-{i}", "species": "cat", "weight_kg": 4.0,
                     "quiet_days": 2, "needs_isolation": False} for i in range(4)],
        "homes": [{"code": "HOME-1", "species": "cat", "max_weight_kg": 10.0,
                   "quiet_days": 10, "isolation_room": True, "capacity": 8}],
        "history": _canonical_history(),
    }
    manifest = hb.run_batch(payload)
    report = hb.reconcile(manifest, [{"animal_code": a["code"], "completed": False}
                                     for a in payload["animals"]])
    assert report["actual_completed"] == 0
    assert report["guard"] == "FAIL"
    assert report["within__5pct_guard"] is False


def test_new_home_tiny_success_record_is_shrunk_not_certain(scale_dataset):
    history = scale_dataset["history"]
    params = hb.merge_params(None)
    models = hb.build_models(history, params)
    model = models["cat"]
    assert abs(model.prior - 0.4762) < 0.01

    perfect_animal = {"code": "CAT-PERFECT", "species": "cat", "weight_kg": 3.0,
                      "quiet_days": 2, "needs_isolation": True}
    new_all_success = {"code": "HOME-NEW3", "species": "cat", "max_weight_kg": 9.0,
                       "quiet_days": 12, "isolation_room": True, "capacity": 2,
                       "active": True, "occupied_before": 0,
                       "history_n": 3, "history_completed": 3}
    rate, is_new = hb.home_track_rate(new_all_success, model.prior, params)
    assert is_new is True
    assert rate < 0.75  # three wins are regressed hard toward the base rate
    scored = hb.pair_probability(perfect_animal, new_all_success, model, params)
    assert scored["probability"] < 0.85
    assert scored["probability"] < 1.0

    zero_record_home = {"code": "HOME-NEW0", "species": "cat", "max_weight_kg": 10.0,
                        "quiet_days": 15, "isolation_room": True, "capacity": 2,
                        "active": True, "occupied_before": 0,
                        "history_n": 0, "history_completed": 0}
    scored_zero = hb.pair_probability(perfect_animal, zero_record_home, model, params)
    assert 0.05 < scored_zero["probability"] < 0.95  # not pushed to zero


def test_zero_record_new_homes_receive_opportunity():
    payload = {
        "animals": [
            {"code": "CAT-A", "species": "cat", "weight_kg": 3.0, "quiet_days": 2,
             "needs_isolation": True},
            {"code": "CAT-B", "species": "cat", "weight_kg": 5.0, "quiet_days": 4,
             "needs_isolation": False},
            {"code": "CAT-C", "species": "cat", "weight_kg": 4.0, "quiet_days": 1,
             "needs_isolation": True},
            {"code": "CAT-D", "species": "cat", "weight_kg": 6.0, "quiet_days": 6,
             "needs_isolation": False},
        ],
        "homes": [
            {"code": "HOME-NEW01", "species": "cat", "max_weight_kg": 10.0, "quiet_days": 15,
             "isolation_room": True, "capacity": 2, "history_n": 0},
            {"code": "HOME-NEW02", "species": "cat", "max_weight_kg": 9.0, "quiet_days": 12,
             "isolation_room": True, "capacity": 2, "history_n": 2, "history_completed": 2},
            {"code": "HOME-OLD1", "species": "cat", "max_weight_kg": 8.0, "quiet_days": 10,
             "isolation_room": True, "capacity": 2, "history_n": 40, "history_completed": 30},
            {"code": "HOME-DOG", "species": "dog", "max_weight_kg": 30.0, "quiet_days": 20,
             "isolation_room": True, "capacity": 4},
        ],
        "history": _canonical_history(),
    }
    manifest = hb.run_batch(payload)
    s = manifest["summary"]
    assert s["assigned"] == 4 and s["unassigned"] == 0
    loads = {r["home_code"]: r["batch_load"] for r in manifest["home_loads"]}
    assert loads["HOME-NEW01"] >= 1  # record-poor home is not starved
    assert s["new_households"]["used"] >= 2
    # The 2/2 tiny sample is shrunk (its home rate must not read 1.0).
    new02 = next(r for r in manifest["home_loads"] if r["home_code"] == "HOME-NEW02")
    assert new02["shrunk_success_rate"] < 0.9


def test_fairness_swap_fires_and_complete_checkpoint_replay_is_identical():
    history = _canonical_history()
    payload = {
        "animals": [
            {"code": "CAT-1", "species": "cat", "weight_kg": 4.0, "quiet_days": 2,
             "needs_isolation": True},
            {"code": "CAT-2", "species": "cat", "weight_kg": 4.0, "quiet_days": 2,
             "needs_isolation": True},
            {"code": "CAT-3", "species": "cat", "weight_kg": 4.0, "quiet_days": 2,
             "needs_isolation": True},
        ],
        "homes": [
            # Three established, high-track-record homes that win the greedy wave.
            {"code": "HOME-OLD-A", "species": "cat", "max_weight_kg": 10.0, "quiet_days": 20,
             "isolation_room": True, "capacity": 2, "history_n": 40, "history_completed": 38},
            {"code": "HOME-OLD-B", "species": "cat", "max_weight_kg": 10.0, "quiet_days": 20,
             "isolation_room": True, "capacity": 2, "history_n": 40, "history_completed": 38},
            {"code": "HOME-OLD-C", "species": "cat", "max_weight_kg": 10.0, "quiet_days": 20,
             "isolation_room": True, "capacity": 2, "history_n": 40, "history_completed": 38},
            # A brand-new, barely-qualified home that greedy never opens.
            {"code": "HOME-NEW-WEAK", "species": "cat", "max_weight_kg": 4.0, "quiet_days": 2,
             "isolation_room": True, "capacity": 1, "history_n": 0},
        ],
        "history": history,
    }
    checkpoints = []
    manifest = hb.run_batch(payload, checkpoint_sink=checkpoints.append)
    s = manifest["summary"]
    assert s["assigned"] == 3
    assert s["new_households"]["opportunity_swaps"] == 1
    assert s["new_home_swap_events"] == 1
    weak = next(r for r in manifest["home_loads"] if r["home_code"] == "HOME-NEW-WEAK")
    assert weak["batch_load"] == 1 and weak["is_new_household"] is True
    # All capacity constraints still hold after the swap.
    loads = {r["home_code"]: r["batch_load"] for r in manifest["home_loads"]}
    caps = {h["code"]: h["capacity"] for h in hb.normalize_inputs(payload)["homes"]}
    assert all(loads[code] <= caps[code] for code in loads)

    # Replaying the persisted COMPLETE checkpoint must reproduce the manifest,
    # including the event-derived swap counter (no duplicate/lost event counts).
    complete = checkpoints[-1]
    assert complete["status"] == "complete"
    replayed = hb.run_batch(payload, checkpoint=complete)
    assert replayed == manifest


def test_unassigned_reasons_no_eligible_and_capacity():
    history = _canonical_history()
    impossible = {
        "animals": [{"code": "DOG-ONLY-ANIMAL", "species": "dog", "weight_kg": 20.0,
                     "quiet_days": 5, "needs_isolation": False}],
        "homes": [{"code": "CAT-HOME", "species": "cat", "max_weight_kg": 10.0,
                   "quiet_days": 12, "isolation_room": True, "capacity": 2}],
        "history": history,
    }
    m1 = hb.run_batch(impossible)
    item = m1["items"][0]
    assert item["disposition"] == "unassigned"
    assert item["reason_code"] == hb.REASON_NO_ELIGIBLE
    assert item["excluded_homes"] and item["reason"]

    starved = {
        "animals": [
            {"code": f"CAT-TIGHT-{i}", "species": "cat", "weight_kg": 4.0, "quiet_days": 2,
             "needs_isolation": False} for i in range(3)
        ],
        "homes": [
            {"code": "CAT-ONLY-BED", "species": "cat", "max_weight_kg": 10.0, "quiet_days": 10,
             "isolation_room": True, "capacity": 1},
            {"code": "DOG-HOME", "species": "dog", "max_weight_kg": 30.0, "quiet_days": 20,
             "isolation_room": True, "capacity": 4},
        ],
        "history": history,
    }
    m2 = hb.run_batch(starved)
    assigned = [it for it in m2["items"] if it["disposition"] == "assigned"]
    unassigned = [it for it in m2["items"] if it["disposition"] == "unassigned"]
    assert len(assigned) == 1
    assert all(it["reason_code"] == hb.REASON_CAPACITY_FULL for it in unassigned)
    assert assigned[0]["home_code"] == "CAT-ONLY-BED"
    assert {it["animal_code"] for it in unassigned} == {
        "CAT-TIGHT-1", "CAT-TIGHT-2"}


def test_existing_occupancy_reduces_capacity():
    payload = {
        "animals": [{"code": "CAT-X", "species": "cat", "weight_kg": 4.0, "quiet_days": 2,
                     "needs_isolation": False}],
        "homes": [{"code": "CAT-FULL", "species": "cat", "max_weight_kg": 10.0,
                   "quiet_days": 10, "isolation_room": True, "capacity": 1,
                   "occupied_before": 1}],
        "history": _canonical_history(),
    }
    manifest = hb.run_batch(payload)
    assert manifest["items"][0]["reason_code"] == hb.REASON_CAPACITY_FULL
    row = manifest["home_loads"][0]
    assert row["occupied_before"] == 1 and row["free_after"] == 0


def test_fingerprint_stable_and_sensitive(scale_dataset):
    payload = {k: scale_dataset[k] for k in ("animals", "homes", "history")}
    params = hb.merge_params(None)
    fp1 = hb.input_fingerprint(hb.normalize_inputs(payload), params)
    fp2 = hb.input_fingerprint(hb.normalize_inputs(payload), params)
    assert fp1 == fp2 and len(fp1) == 64
    changed = json_deep_copy(payload)
    changed["animals"][0]["quiet_days"] += 1
    fp3 = hb.input_fingerprint(hb.normalize_inputs(changed), params)
    assert fp3 != fp1
    assert hb.default_batch_id(fp1).startswith("HB-")


def json_deep_copy(value):
    import json
    return json.loads(json.dumps(value))


def _canonical_history():
    from scripts.scale_fixture import generate_history
    return generate_history(80)
