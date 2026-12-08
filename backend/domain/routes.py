"""Animal intake, household roster, suitability reviews and placement desk."""
from fastapi import APIRouter

from domain import home_routes, intake_routes, placement_routes, review_routes

router = APIRouter()
for group in (intake_routes, home_routes, review_routes, placement_routes):
    router.include_router(group.router)
