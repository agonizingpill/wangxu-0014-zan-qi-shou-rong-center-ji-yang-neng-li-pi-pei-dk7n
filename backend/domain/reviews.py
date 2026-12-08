"""Persist immutable matching reviews and the exclusion rationale."""
from psycopg.types.json import Jsonb

from core.errors import DomainError
from domain import eligibility, history, homes, intake, ranker


def evaluate(conn, animal_code):
    animal = intake.find(conn, animal_code, lock=True)
    if animal["status"] != "available":
        raise DomainError(409, "Matching requires an available intake")
    candidates, excluded = [], []
    for home in homes.roster(conn):
        reasons = eligibility.incompatibilities(animal, home)
        if reasons:
            excluded.append({"home": home["code"], "reasons": reasons})
        else:
            candidates.append(home)
    examples = history.training(conn, animal["species"])
    ranked, depth = ranker.rank(animal, candidates, examples)
    return conn.execute(
        "INSERT INTO match_reviews(animal,recommendations,training_rows,model_depth) "
        "VALUES (%s,%s,%s,%s) RETURNING id,animal,recommendations,training_rows,model_depth",
        (animal_code, Jsonb({"ranked": ranked, "excluded": excluded}), len(examples), depth),
    ).fetchone()


def find(conn, review_id):
    review = conn.execute("SELECT * FROM match_reviews WHERE id=%s", (review_id,)).fetchone()
    if review is None:
        raise DomainError(404, "Matching review not found")
    return review


def require_recommendation(conn, review_id, animal, home):
    review = find(conn, review_id)
    if review["animal"] != animal or not any(
        row["home"] == home for row in review["recommendations"]["ranked"]
    ):
        raise DomainError(409, "Household is absent from this intake review")
