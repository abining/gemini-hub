"""Persistent Chinese UI conversation CRUD, export, cancel, and message streaming endpoints."""

from __future__ import annotations

import json
import re
from datetime import UTC, datetime
from urllib.parse import quote

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response, status
from pydantic import BaseModel, Field

from .security import AdminSession, require_admin_session, require_csrf

router = APIRouter(prefix="/api/chats", tags=["Chats"])


class CreateChatPayload(BaseModel):
    title: str = Field(default="新对话", max_length=120)
    model: str | None = Field(default=None, max_length=120)


class UpdateChatPayload(BaseModel):
    title: str | None = Field(default=None, min_length=1, max_length=120)
    model: str | None = Field(default=None, max_length=120)
    pinned: bool | None = Field(default=None)


class SendMessagePayload(BaseModel):
    content: str = Field(..., min_length=1, max_length=500_000)
    model: str | None = Field(default=None, max_length=120)
    stream: bool = Field(default=True)
    reset_session: bool = Field(default=False)


def _safe_filename(title: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9_\-\u4e00-\u9fff]+", "_", title).strip("_")
    return (cleaned or "conversation")[:48]


@router.get("/models")
async def list_chat_models(
    request: Request,
    _: AdminSession = Depends(require_admin_session),
):
    scheduler = request.app.state.scheduler
    summary = scheduler.summary()
    return {
        "models": scheduler.available_models(),
        "ready": summary["ready"],
        "reason": summary["reason"],
    }


@router.get("")
async def list_conversations(
    request: Request,
    _: AdminSession = Depends(require_admin_session),
):
    convs = [c.to_dict() for c in request.app.state.db.list_conversations()]
    return {"conversations": convs}


@router.post("", status_code=status.HTTP_201_CREATED)
async def create_conversation(
    payload: CreateChatPayload,
    request: Request,
    _: AdminSession = Depends(require_csrf),
):
    conv = request.app.state.db.create_conversation(
        title=payload.title,
        model=payload.model,
    )
    return {"conversation": conv.to_dict()}


@router.get("/{chat_id}")
async def get_conversation(
    chat_id: str,
    request: Request,
    _: AdminSession = Depends(require_admin_session),
):
    db = request.app.state.db
    conv = db.get_conversation(chat_id)
    if conv is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail="Conversation not found.")
    messages = [m.to_dict() for m in db.list_messages(chat_id)]
    return {"conversation": conv.to_dict(), "messages": messages}


@router.patch("/{chat_id}")
async def update_conversation(
    chat_id: str,
    payload: UpdateChatPayload,
    request: Request,
    _: AdminSession = Depends(require_csrf),
):
    fields = payload.model_fields_set
    conv = request.app.state.db.update_conversation(
        chat_id,
        title=payload.title if "title" in fields else None,
        model=(True, payload.model) if "model" in fields else None,
        pinned=payload.pinned if "pinned" in fields else None,
    )
    if conv is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail="Conversation not found.")
    return {"conversation": conv.to_dict()}


@router.delete("/{chat_id}")
async def delete_conversation(
    chat_id: str,
    request: Request,
    _: AdminSession = Depends(require_csrf),
):
    # Only deletes local Hub conversation records; never deletes Google account history.
    request.app.state.chat_service.active_ui_chats.cancel(chat_id)
    deleted = request.app.state.db.delete_conversation(chat_id)
    if not deleted:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail="Conversation not found.")
    return {"deleted": True, "id": chat_id}


@router.get("/{chat_id}/export")
async def export_conversation(
    chat_id: str,
    request: Request,
    format: str = Query(default="md", pattern="^(md|json)$"),
    _: AdminSession = Depends(require_admin_session),
):
    db = request.app.state.db
    conv = db.get_conversation(chat_id)
    if conv is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail="Conversation not found.")
    messages = db.list_messages(chat_id)
    fname = _safe_filename(conv.title)
    encoded_json = quote(f"{fname}.json")
    encoded_md = quote(f"{fname}.md")

    if format == "json":
        body = json.dumps(
            {
                "conversation": conv.to_dict(),
                "messages": [m.to_dict() for m in messages],
            },
            ensure_ascii=False,
            indent=2,
        )
        return Response(
            content=body,
            media_type="application/json; charset=utf-8",
            headers={
                "Content-Disposition": f'attachment; filename="conversation.json"; filename*=UTF-8\'\'{encoded_json}'
            },
        )

    lines = [
        f"# {conv.title}",
        "",
        f"- ID: `{conv.id}`",
        f"- Model: `{conv.model or 'default'}`",
        f"- Exported: {datetime.now(tz=UTC).isoformat()}",
        "",
    ]
    for msg in messages:
        role_label = "用户" if msg.role == "user" else ("助手" if msg.role == "assistant" else msg.role)
        lines.append(f"## {role_label}")
        lines.append("")
        if msg.thoughts:
            lines.append("<details><summary>思考过程</summary>")
            lines.append("")
            lines.append(msg.thoughts)
            lines.append("")
            lines.append("</details>")
            lines.append("")
        lines.append(msg.content or "")
        lines.append("")
    return Response(
        content="\n".join(lines),
        media_type="text/markdown; charset=utf-8",
        headers={
            "Content-Disposition": f'attachment; filename="conversation.md"; filename*=UTF-8\'\'{encoded_md}'
        },
    )


@router.post("/{chat_id}/messages")
async def send_chat_message(
    chat_id: str,
    payload: SendMessagePayload,
    request: Request,
    _: AdminSession = Depends(require_csrf),
):
    db = request.app.state.db
    conv = db.get_conversation(chat_id)
    if conv is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail="Conversation not found.")
    return await request.app.state.chat_service.handle_ui_chat_message(
        conversation=conv,
        content=payload.content,
        model=payload.model,
        stream=payload.stream,
        reset_session=payload.reset_session,
        raw_request=request,
    )


@router.post("/{chat_id}/cancel")
async def cancel_chat_generation(
    chat_id: str,
    request: Request,
    _: AdminSession = Depends(require_csrf),
):
    db = request.app.state.db
    if db.get_conversation(chat_id) is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail="Conversation not found.")
    cancelled = request.app.state.chat_service.active_ui_chats.cancel(chat_id)
    return {"cancelled": cancelled, "conversation_id": chat_id}
