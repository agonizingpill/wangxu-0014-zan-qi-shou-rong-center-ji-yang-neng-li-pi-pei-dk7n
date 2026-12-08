"""Front desk intake and placement status queries."""
from fastapi import APIRouter, Depends

from core.access import allow
from core.db import transaction
from domain import intake

router = APIRouter(prefix="/animals", tags=["Animal intake"])


@router.get("")
def animals(_actor=Depends(allow())):
    with transaction() as conn:
        return conn.execute("SELECT * FROM animals ORDER BY arrived_on DESC, code").fetchall()


@router.post("", status_code=201)
def arrive(entry: intake.Arrival, _actor=Depends(allow("admin", "operator"))):
    with transaction() as conn:
        return intake.admit(conn, entry)


@router.get("/{code}")
def detail(code: str, _actor=Depends(allow())):
    with transaction() as conn:
        return intake.find(conn, code)
