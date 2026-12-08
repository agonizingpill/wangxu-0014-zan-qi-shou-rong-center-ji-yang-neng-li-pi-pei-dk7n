"""Typed completed placement history and comparable feature vectors."""
from typing import Annotated

from pydantic import BaseModel, Field

from domain.intake import Species

Weight = Annotated[float, Field(gt=0, le=90, allow_inf_nan=False)]
QuietDays = Annotated[int, Field(ge=0, le=45)]


class Example(BaseModel):
    code: str = Field(pattern=r"^[A-Z0-9-]{3,28}$")
    species: Species
    weight_kg: Weight
    weight_limit: Weight
    quiet_needed: QuietDays
    quiet_offered: QuietDays
    isolation_required: bool
    isolation_offered: bool
    completed: bool


def append(conn, example):
    return conn.execute(
        "INSERT INTO placement_examples(code,species,weight_kg,weight_limit,quiet_needed,quiet_offered,"
        "isolation_required,isolation_offered,completed) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s) RETURNING *",
        (example.code, example.species, example.weight_kg, example.weight_limit,
         example.quiet_needed, example.quiet_offered, example.isolation_required,
         example.isolation_offered, example.completed),
    ).fetchone()


def features(weight, limit, quiet_needed, quiet_offered, isolation_required, isolation_offered):
    return [weight / limit, quiet_offered - quiet_needed, int(isolation_required), int(isolation_offered)]


def training(conn, species):
    return conn.execute(
        "SELECT * FROM placement_examples WHERE species=%s ORDER BY code",
        (species,),
    ).fetchall()


def from_example(row):
    return features(row["weight_kg"], row["weight_limit"], row["quiet_needed"],
                    row["quiet_offered"], row["isolation_required"], row["isolation_offered"])


def from_intake(animal, home):
    return features(animal["weight_kg"], home["max_weight_kg"], animal["quiet_days"],
                    home["quiet_days"], animal["needs_isolation"], home["isolation_room"])
