from __future__ import annotations

from typing import Optional

from fastapi import APIRouter, Header, HTTPException, Request
from pydantic import BaseModel

from _ops.silence import SecretRateLimited, SecretRejected

router = APIRouter()


class SilenceCreateRequest(BaseModel):
    reason: str
    minutes: Optional[float] = None


def _confirm(request: Request, supplied: Optional[str]) -> str:
    account = request.state.session.account
    try:
        request.app.state.silence_store.verify_secret(account["name"], supplied, account["account_secret"])
    except SecretRateLimited as exc:
        raise HTTPException(status_code=429, detail=str(exc)) from exc
    except SecretRejected as exc:
        raise HTTPException(status_code=401, detail=str(exc)) from exc
    return account["name"]


@router.post("/ops/silence")
async def create_silence(
    body: SilenceCreateRequest,
    request: Request,
    x_account_secret: Optional[str] = Header(None),
    account_secret: Optional[str] = None,
) -> dict:
    config = request.app.state.config_store.get()
    store = request.app.state.silence_store
    client_id = _confirm(request, x_account_secret or account_secret)

    minutes = body.minutes if body.minutes is not None else config.settings.device_silence_minutes
    silence = store.create(reason=body.reason, minutes=minutes, created_by=client_id)
    return silence.as_dict()


@router.get("/ops/silences")
async def list_silences(request: Request) -> list[dict]:
    store = request.app.state.silence_store
    return [s.as_dict() for s in store.list_active()]


@router.delete("/ops/silence/{silence_id}")
async def delete_silence(
    silence_id: int,
    request: Request,
    x_account_secret: Optional[str] = Header(None),
    account_secret: Optional[str] = None,
) -> dict:
    store = request.app.state.silence_store
    client_id = _confirm(request, x_account_secret or account_secret)

    found = store.delete(silence_id, deleted_by=client_id)
    if not found:
        raise HTTPException(status_code=404, detail=f"unknown silence id {silence_id}")
    return {"deleted": True, "id": silence_id}
