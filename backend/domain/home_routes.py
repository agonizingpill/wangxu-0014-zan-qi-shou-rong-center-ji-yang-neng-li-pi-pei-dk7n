"""Read available places and register foster homes."""
from fastapi import APIRouter, Depends

from core.access import allow
from core.db import transaction
from domain import homes

router = APIRouter(prefix="/homes", tags=["Foster households"])


@router.get("")
def roster(_actor=Depends(allow())):
    with transaction() as conn:
        return homes.roster(conn)


@router.post("", status_code=201)
def register(home: homes.Household, _actor=Depends(allow("admin"))):
    with transaction() as conn:
        return homes.register(conn, home)


@router.get("/{code}")
def detail(code: str, _actor=Depends(allow())):
    with transaction() as conn:
        return homes.find(conn, code)
