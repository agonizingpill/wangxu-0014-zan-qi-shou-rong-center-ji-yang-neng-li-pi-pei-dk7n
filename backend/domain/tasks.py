"""Worker entry point for reproducible foster suitability reviews."""
from core.errors import DomainError
from domain import handoff_store
from domain.reviews import evaluate


def run(conn, kind, payload):
    if kind == "rank_homes":
        return evaluate(conn, payload["animal"])
    if kind == "plan_handoff_batch":
        return handoff_store.run_job(conn, payload)
    raise DomainError(422, "Unknown foster matching job")
