"""Shift-handoff batch manifest API.

Create a deterministic batch from the current intake cards and household roster,
fetch the per-animal list (JSON or CSV), resume an interrupted batch, and record
recovered outcomes against the forecast guard.
"""
from typing import Any

from fastapi import APIRouter, Depends, Request, Response
from pydantic import BaseModel, Field
from starlette.concurrency import run_in_threadpool

from core.access import allow
from domain import handoff_store

router = APIRouter(prefix="/handoff-batches", tags=["Shift handoff batch"])


class BatchRequest(BaseModel):
    batch_id: str | None = Field(default=None, min_length=3, max_length=64,
                                 pattern=r"^[A-Za-z0-9][A-Za-z0-9_-]{2,63}$")
    params: dict[str, Any] | None = None
    crash_after: int | None = Field(default=None, ge=1, le=100000)
    force: bool = False


@router.post("", status_code=201)
def create_batch(body: BatchRequest, actor=Depends(allow("admin", "operator"))):
    return handoff_store.create_and_run(
        batch_id=body.batch_id, params=body.params, crash_after=body.crash_after,
        actor=actor["username"], force=body.force,
    )


@router.get("")
def list_batches(limit: int = 50, _actor=Depends(allow())):
    return handoff_store.list_batches(limit)


@router.get("/{batch_id}")
def get_batch(batch_id: str, _actor=Depends(allow())):
    return handoff_store.get_batch(batch_id)


@router.get("/{batch_id}/manifest")
def get_manifest(batch_id: str, _actor=Depends(allow())):
    batch = handoff_store.get_batch(batch_id)
    if not batch.get("manifest"):
        from core.errors import DomainError
        raise DomainError(409, "Batch has no completed manifest yet")
    return batch["manifest"]


@router.get("/{batch_id}/manifest.csv")
def get_manifest_csv(batch_id: str, _actor=Depends(allow())):
    batch = handoff_store.get_batch(batch_id)
    manifest = batch.get("manifest")
    if not manifest:
        from core.errors import DomainError
        raise DomainError(409, "Batch has no completed manifest yet")
    csv_text = handoff_store.hb.manifest_to_csv(manifest)
    return Response(
        content=csv_text,
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="manifest-{batch_id}.csv"'},
    )


@router.post("/{batch_id}/resume", status_code=200)
def resume_batch(batch_id: str, body: BatchRequest | None = None,
                 _actor=Depends(allow("admin", "operator"))):
    body = body or BatchRequest()
    return handoff_store.resume(batch_id, params=body.params, crash_after=body.crash_after)


@router.post("/{batch_id}/reconcile", status_code=201)
async def reconcile_batch(batch_id: str, request: Request,
                          actor=Depends(allow("admin", "operator"))):
    """Record recovered outcomes.

    Accepts either the wrapped form ``{"outcomes": [...], "tolerance": 0.05}``
    or a bare JSON list of ``{"animal_code", "completed"}`` rows / a mapping of
    animal code to completion flag.
    """
    body = await request.json()
    tolerance = None
    if isinstance(body, dict) and "outcomes" in body:
        outcomes = body["outcomes"]
        tolerance = body.get("tolerance")
    else:
        outcomes = body
    return await run_in_threadpool(
        handoff_store.reconcile, batch_id, outcomes, actor["username"], tolerance,
    )


@router.get("/{batch_id}/reconciliations")
def list_reconciliations(batch_id: str, _actor=Depends(allow())):
    return handoff_store.list_reconciliations(batch_id)
