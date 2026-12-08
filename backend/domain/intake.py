"""Animal arrival records and status transitions."""
from datetime import date
from typing import Literal

from core.errors import DomainError
from pydantic import BaseModel, Field

Species = Literal["cat", "dog"]


class Arrival(BaseModel):
    code: str = Field(pattern=r"^[A-Z0-9-]{3,28}$")
    species: Species
    weight_kg: float = Field(gt=0, le=90, allow_inf_nan=False)
    quiet_days: int = Field(ge=0, le=45)
    needs_isolation: bool
    arrived_on: date


def find(conn, code, *, lock=False):
    sql = "SELECT * FROM animals WHERE code=%s"
    animal = conn.execute(sql + (" FOR UPDATE" if lock else ""), (code,)).fetchone()
    if animal is None:
        raise DomainError(404, "Animal intake not found")
    return animal


def admit(conn, entry):
    return conn.execute(
        "INSERT INTO animals(code,species,weight_kg,quiet_days,needs_isolation,arrived_on) "
        "VALUES (%s,%s,%s,%s,%s,%s) RETURNING *",
        (entry.code, entry.species, entry.weight_kg, entry.quiet_days,
         entry.needs_isolation, entry.arrived_on),
    ).fetchone()


def move(conn, code, status):
    conn.execute("UPDATE animals SET status=%s WHERE code=%s", (status, code))
