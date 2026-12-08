"""Submit asynchronous recommendations and inspect model inputs."""
from fastapi import APIRouter, Depends

from core.access import allow
from core.db import transaction
from core.errors import DomainError
from core.jobs import enqueue
from domain import history, intake, reviews
from domain.intake import Species

router = APIRouter(tags=["Foster suitability"])


@router.post("/animals/{code}/matching-reviews", status_code=202)
def request_review(code: str, _actor=Depends(allow("operator", "admin"))):
    with transaction() as conn:
        animal = intake.find(conn, code)
        if animal["status"] != "available":
            raise DomainError(409, "Matching requires an available intake")
        return enqueue(conn, "rank_homes", {"animal": code})


@router.get("/matching-reviews/{review_id}")
def review(review_id: int, _actor=Depends(allow())):
    with transaction() as conn:
        return reviews.find(conn, review_id)


@router.get("/matching-history/{species}")
def coverage(species: Species, _actor=Depends(allow())):
    with transaction() as conn:
        sample = history.training(conn, species)
        return {"observed": len(sample), "completed": sum(row["completed"] for row in sample)}


@router.post("/matching-history", status_code=201)
def append(example: history.Example, _actor=Depends(allow("admin"))):
    with transaction() as conn:
        return history.append(conn, example)
