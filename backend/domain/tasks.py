"""Worker entry point for reproducible foster suitability reviews."""
from core.errors import DomainError
from domain.reviews import evaluate


def run(conn, kind, payload):
    if kind == "rank_homes":
        return evaluate(conn, payload["animal"])
    raise DomainError(422, "Unknown foster matching job")
