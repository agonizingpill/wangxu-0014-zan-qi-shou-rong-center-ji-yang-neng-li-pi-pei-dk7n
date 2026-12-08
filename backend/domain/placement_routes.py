"""Placement desk offers, confirmations, and custody receipts."""
from fastapi import APIRouter, Depends

from core.access import allow
from core.db import transaction
from domain import custody, offers

router = APIRouter(prefix="/placements", tags=["Placement desk"])


@router.post("", status_code=201)
def offer(body: offers.Offer, actor=Depends(allow("admin", "operator"))):
    with transaction() as conn:
        return offers.create(conn, body, actor["username"])


@router.post("/{placement}/reply")
def reply(placement: int, body: offers.Reply, _actor=Depends(allow("admin", "operator"))):
    with transaction() as conn:
        return offers.reply(conn, placement, body)


@router.post("/{placement}/handoff", status_code=201)
def handoff(placement: int, body: custody.Handoff, _actor=Depends(allow("admin", "operator"))):
    with transaction() as conn:
        return custody.hand_over(conn, placement, body)


@router.post("/{placement}/return", status_code=201)
def returned(placement: int, body: custody.FosterReturn, actor=Depends(allow("admin"))):
    with transaction() as conn:
        return custody.receive_back(conn, placement, body, actor["username"])


@router.get("/{placement}")
def timeline(placement: int, _actor=Depends(allow())):
    with transaction() as conn:
        return custody.timeline(conn, placement)
