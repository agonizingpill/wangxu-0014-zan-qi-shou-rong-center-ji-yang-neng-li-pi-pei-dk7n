"""Record physical transfer and release occupied household capacity on return."""
from pydantic import BaseModel, Field

from core.errors import DomainError
from domain import intake, offers


class Handoff(BaseModel):
    crate_seal: str = Field(pattern=r"^[A-Z0-9-]{3,36}$")
    center_witness: str = Field(pattern=r"^[A-Z0-9-]{3,36}$")
    home_witness: str = Field(pattern=r"^[A-Z0-9-]{3,36}$")


class FosterReturn(BaseModel):
    condition_note: str = Field(min_length=8, max_length=350)


def hand_over(conn, placement, transfer):
    row = offers.find(conn, placement, lock=True)
    if row["status"] != "accepted":
        raise DomainError(409, "Accepted household confirmation required")
    if transfer.home_witness != row["home_confirmation"] or transfer.home_witness == transfer.center_witness:
        raise DomainError(409, "Two distinct witnesses and the confirmed household are required")
    receipt = conn.execute(
        "INSERT INTO handoff_receipts(placement,crate_seal,center_witness,home_witness) "
        "VALUES (%s,%s,%s,%s) RETURNING *",
        (placement, transfer.crate_seal, transfer.center_witness, transfer.home_witness),
    ).fetchone()
    conn.execute("UPDATE placements SET status='handed_over' WHERE id=%s", (placement,))
    intake.move(conn, row["animal"], "fostered")
    return dict(receipt, status="handed_over")


def receive_back(conn, placement, note, receiver):
    row = offers.find(conn, placement, lock=True)
    if row["status"] != "handed_over":
        raise DomainError(409, "Return requires an existing handoff receipt")
    receipt = conn.execute(
        "INSERT INTO foster_returns(placement,condition_note,received_by) VALUES (%s,%s,%s) RETURNING *",
        (placement, note.condition_note, receiver),
    ).fetchone()
    conn.execute("UPDATE placements SET status='returned',ended_at=now() WHERE id=%s", (placement,))
    intake.move(conn, row["animal"], "available")
    return dict(receipt, status="returned")


def timeline(conn, placement):
    row = offers.find(conn, placement)
    handoff = conn.execute("SELECT * FROM handoff_receipts WHERE placement=%s", (placement,)).fetchone()
    returned = conn.execute("SELECT * FROM foster_returns WHERE placement=%s", (placement,)).fetchone()
    return {"placement": row, "handoff": handoff, "return_receipt": returned}
