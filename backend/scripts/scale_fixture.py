"""Generate the 600-animal / 240-household / 80-history acceptance fixture.

The history generator mirrors the deterministic synthetic rule used by
``domain/seed.py`` (fixed seed 29 tree methodology); the scale roster/intake
generator produces the same feature families at the handoff scale.  It is a
verification/demo tool: tests and the CLI use it to exercise the 20s / 512MB
and recovery requirements without PostgreSQL.

Usage:
    python -m scripts.scale_fixture --outdir artifacts/fixture \
        --animals 600 --homes 240 --history 80 --seed 20261208 [--home-history] \
        [--outcomes rule|stochastic|none]
"""
from __future__ import annotations

import argparse
import json
import random
import sys
from pathlib import Path

BACKEND_DIR = Path(__file__).resolve().parents[1]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))


def generate_history(per_species: int = 40) -> list[dict]:
    """The canonical 80-row (40 cat + 40 dog) history used by the demo seed."""
    rows: list[dict] = []
    for species, size in (("cat", 6.0), ("dog", 22.0)):
        count = per_species // 2 if per_species % 2 == 0 else per_species
        for index in range(count):
            weight = round(size * (.48 + (index % 8) * .07), 2)
            quiet_needed = 3 + (index % 5)
            quiet_offered = 4 + ((index * 7) % 12)
            isolation_needed = index % 3 == 0
            isolation_offered = index % 4 != 2
            completed = (
                quiet_offered - quiet_needed >= 2
                and weight / size < 0.91
                and (not isolation_needed or isolation_offered)
                and index not in {11, 27}
            )
            rows.append({
                "code": f"EX-{species}-{index:02d}",
                "species": species,
                "weight_kg": weight,
                "weight_limit": size,
                "quiet_needed": quiet_needed,
                "quiet_offered": quiet_offered,
                "isolation_required": isolation_needed,
                "isolation_offered": isolation_offered,
                "completed": bool(completed),
            })
    return rows


def canonical_rule_completed(animal: dict, home: dict) -> bool:
    return (
        home["quiet_days"] - animal["quiet_days"] >= 2
        and animal["weight_kg"] / home["max_weight_kg"] < 0.91
        and (not animal["needs_isolation"] or home["isolation_room"])
    )


def generate_scale_dataset(n_animals: int = 600, n_homes: int = 240,
                           n_history: int = 80, seed: int = 20261208,
                           home_history: bool = False) -> dict:
    rng = random.Random(seed)
    animals: list[dict] = []
    for i in range(n_animals):
        species = "cat" if i % 2 == 0 else "dog"
        size = 6.0 if species == "cat" else 22.0
        ratio = rng.choice([0.48, 0.55, 0.62, 0.69, 0.76, 0.83, 0.90, 0.97])
        weight = round(max(0.5, size * ratio + rng.uniform(-0.15, 0.15)), 2)
        animals.append({
            "code": f"AN-{i:04d}",
            "species": species,
            "weight_kg": weight,
            "quiet_days": rng.randint(0, 12),
            "needs_isolation": rng.random() < 0.33,
            "arrived_on": f"2026-12-{1 + (i % 8):02d}",
        })
    homes: list[dict] = []
    for j in range(n_homes):
        species = "cat" if j % 2 == 0 else "dog"
        size = 6.0 if species == "cat" else 22.0
        max_weight = round(size * rng.choice([0.8, 0.9, 1.0, 1.1, 1.25]), 2)
        home = {
            "code": f"HOME-{j:03d}",
            "species": species,
            "max_weight_kg": max_weight,
            "quiet_days": rng.randint(2, 16),
            "isolation_room": rng.random() < 0.6,
            "capacity": rng.choice([1, 1, 2, 2, 3, 3, 4, 5, 6, 8]),
            "active": True,
        }
        if home_history:
            roll = rng.random()
            if roll < 0.15:
                home["history_n"] = 0
                home["history_completed"] = 0  # brand-new household
            elif roll < 0.30:
                home["history_n"] = 3
                home["history_completed"] = 3  # dangerous tiny all-success sample
            else:
                n = rng.randint(5, 40)
                home["history_n"] = n
                home["history_completed"] = rng.randint(max(0, n - 6), n)
        homes.append(home)
    history = generate_history(n_history)
    return {"animals": animals, "homes": homes, "history": history, "seed": seed}


def simulate_outcomes(manifest: dict, dataset: dict, mode: str = "rule",
                      seed: int = 424242) -> list[dict]:
    """Recovered results for the planned assignments (the '回收' step)."""
    import math
    rng = random.Random(seed)
    animals = {a["code"]: a for a in dataset["animals"]}
    homes = {h["code"]: h for h in dataset["homes"]}
    home_q: dict[str, float] = {}
    outcomes = []
    for item in manifest["items"]:
        if item["disposition"] != "assigned":
            continue
        animal = animals[item["animal_code"]]
        home = homes[item["home_code"]]
        if mode == "rule":
            completed = canonical_rule_completed(animal, home)
            if rng.random() < 0.03:  # a few unrecorded exceptions
                completed = not completed
            completed = int(completed)
        elif mode == "stochastic":
            rule = canonical_rule_completed(animal, home)
            z = 2.2 if rule else -1.2
            p = min(0.98, max(0.02, 1 / (1 + math.exp(-z)) + rng.uniform(-0.05, 0.05)))
            completed = int(rng.random() < p)
        elif mode == "home_quality":
            q = home_q.get(home["code"])
            if q is None:
                q = rng.uniform(0.35, 0.95)
                home_q[home["code"]] = q
            completed = int(rng.random() < q)
        else:
            raise ValueError(f"unknown outcome mode: {mode}")
        outcomes.append({"animal_code": item["animal_code"], "home_code": item["home_code"],
                         "completed": completed})
    return outcomes


def write_dataset(dataset: dict, outdir: str | Path) -> dict[str, str]:
    out = Path(outdir)
    out.mkdir(parents=True, exist_ok=True)
    paths = {}
    for name in ("animals", "homes", "history"):
        path = out / f"{name}.json"
        path.write_text(json.dumps(dataset[name], ensure_ascii=False, indent=2) + "\n",
                        encoding="utf-8")
        paths[name] = str(path)
    meta = out / "fixture-meta.json"
    meta.write_text(json.dumps({"seed": dataset["seed"],
                                "counts": {k: len(dataset[k]) for k in ("animals", "homes", "history")}},
                               ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    paths["meta"] = str(meta)
    return paths


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Generate the handoff scale fixture")
    parser.add_argument("--outdir", default="artifacts/fixture")
    parser.add_argument("--animals", type=int, default=600)
    parser.add_argument("--homes", type=int, default=240)
    parser.add_argument("--history", type=int, default=80)
    parser.add_argument("--seed", type=int, default=20261208)
    parser.add_argument("--home-history", action="store_true",
                        help="attach small per-household track records (new-home stress)")
    parser.add_argument("--outcomes", choices=("rule", "stochastic", "home_quality", "none"),
                        default="none", help="also simulate recovered outcomes after planning")
    args = parser.parse_args(argv)

    dataset = generate_scale_dataset(args.animals, args.homes, args.history,
                                      args.seed, args.home_history)
    paths = write_dataset(dataset, args.outdir)
    result = {"ok": True, "paths": paths,
              "counts": {k: len(dataset[k]) for k in ("animals", "homes", "history")}}
    if args.outcomes != "none":
        from domain import handoff_batch as hb
        manifest = hb.run_batch(dataset)
        outcomes = simulate_outcomes(manifest, dataset, args.outcomes, seed=args.seed + 1)
        opath = Path(args.outdir) / f"outcomes-{args.outcomes}.json"
        opath.write_text(json.dumps(outcomes, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        report = hb.reconcile(manifest, outcomes)
        result["outcomes"] = str(opath)
        result["reconcile"] = {k: report[k] for k in
                               ("predicted_successes", "actual_completed",
                                "predicted_over_actual_ratio", "within__5pct_guard", "guard")}
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
