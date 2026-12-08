"""Create placement offers and confirm or decline household responses."""
from typing import Literal

from pydantic import BaseModel, Field

from core.errors import DomainError
from domain import eligibility, homes, intake, reviews


class Offer(BaseModel):
    animal: str = Field(min_length=3, max_length=28)
    home: str = Field(min_length=3, max_length=28)
    review: int = Field(gt=0)


class Reply(BaseModel):
    decision: Literal["accepted", "declined"]
    witness: str = Field(pattern=r"^[A-Z0-9-]{3,36}$")


def find(conn, placement, *, lock=False):
    sql = "SELECT * FROM placements WHERE id=%s"
    row = conn.execute(sql + (" FOR UPDATE" if lock else ""), (placement,)).fetchone()
    if row is None:
        raise DomainError(404, "Placement not found")
    return row


def create(conn, offer, coordinator):
    animal = intake.find(conn, offer.animal, lock=True)
    if animal["status"] != "available":
        raise DomainError(409, "Animal already has a placement")
    home = homes.find(conn, offer.home)
    eligibility.require_eligible(animal, home)
    reviews.require_recommendation(conn, offer.review, offer.animal, offer.home)
    return conn.execute(
        "INSERT INTO placements(animal,home,review,offered_by) VALUES (%s,%s,%s,%s) RETURNING *",
        (offer.animal, offer.home, offer.review, coordinator),
    ).fetchone()


def reply(conn, placement_id, response):
    row = find(conn, placement_id, lock=True)
    if row["status"] != "offered":
        raise DomainError(409, "Placement offer already answered")
    if response.decision == "declined":
        return conn.execute(
            "UPDATE placements SET status='declined',home_confirmation=%s,ended_at=now() "
            "WHERE id=%s RETURNING *",
            (response.witness, placement_id),
        ).fetchone()
    animal = intake.find(conn, row["animal"], lock=True)
    home = homes.find(conn, row["home"], lock=True)
    eligibility.require_eligible(animal, home)
    intake.move(conn, row["animal"], "reserved")
    return conn.execute(
        "UPDATE placements SET status='accepted',home_confirmation=%s,accepted_at=now() "
        "WHERE id=%s RETURNING *",
        (response.witness, placement_id),
    ).fetchone()
