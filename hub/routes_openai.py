"""API-key authenticated OpenAI-compatible endpoints (/v1/models, /v1/chat/completions)."""

from __future__ import annotations

import time

from fastapi import APIRouter, Depends, HTTPException, Request, status

from app.models import ChatCompletionRequest, ModelData, ModelListResponse

from .db import ApiKeyRecord
from .security import extract_bearer_token

router = APIRouter(prefix="/v1", tags=["OpenAI"])


def require_v1_api_key(request: Request) -> ApiKeyRecord:
    """Authenticate OpenAI endpoints with hashed, non-revoked API keys."""
    token = extract_bearer_token(request)
    if not token:
        raise HTTPException(
            status.HTTP_401_UNAUTHORIZED,
            detail="Missing Authorization: Bearer <api_key> header.",
        )
    record = request.app.state.db.verify_api_key(token)
    if record is None:
        raise HTTPException(
            status.HTTP_401_UNAUTHORIZED,
            detail="Invalid or revoked API key.",
        )
    return record


@router.get("/models", response_model=ModelListResponse)
async def list_openai_models(
    request: Request,
    key_record: ApiKeyRecord = Depends(require_v1_api_key),
):
    if "models" not in key_record.scopes and "chat" not in key_record.scopes:
        raise HTTPException(status.HTTP_403_FORBIDDEN, detail="API key lacks models scope.")
    now = int(time.time())
    model_names = request.app.state.scheduler.available_models()
    return ModelListResponse(data=[ModelData(id=name, created=now) for name in model_names])


@router.post("/chat/completions")
async def create_openai_chat_completion(
    payload: ChatCompletionRequest,
    request: Request,
    key_record: ApiKeyRecord = Depends(require_v1_api_key),
):
    if "chat" not in key_record.scopes:
        raise HTTPException(status.HTTP_403_FORBIDDEN, detail="API key lacks chat scope.")
    return await request.app.state.chat_service.handle_openai_chat(
        payload,
        api_key_id=key_record.id,
    )
