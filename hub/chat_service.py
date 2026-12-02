"""Chat orchestration reusing app/ adapters, LMDB conversation affinity, and HubScheduler."""

from __future__ import annotations

import asyncio
import contextlib
import tempfile
import time
import uuid
from collections.abc import AsyncGenerator, Awaitable, Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import orjson
from fastapi import HTTPException, Request, status
from fastapi.responses import JSONResponse, StreamingResponse
from starlette.types import Receive, Scope, Send
from gemini_webapi.exceptions import ModelInvalidError
from gemini_webapi.types import ModelOutput
from loguru import logger

from app.models import (
    AppMessage,
    ChatCompletionChoice,
    ChatCompletionMessageToolCall,
    ChatCompletionRequest,
    ChatCompletionResponse,
    ChatCompletionResponseMessage,
    CompletionUsage,
    FunctionCall,
)
from app.server.chat import (
    StreamingOutputFilter,
    _build_structured_requirement,
    _prepare_messages_for_model,
    _sse_error,
    _tool_choice_declaration_error,
    _tool_choice_failure,
    _unsent_tail,
)
from app.services.client import process_conversation
from app.services.lmdb import LMDBConversationStore, _hash_conversation
from app.utils.helper import (
    StructuredOutputValidationError,
    ToolCallValidationError,
    calculate_usage,
    convert_to_app_messages,
    dump_model,
    process_llm_output,
)

from .config import HubSettings
from .db import ConversationRecord, HubDatabase
from .provider import ErrorKind, ProviderChatSession, classify_exception
from .redaction import redact_secrets
from .scheduler import AccountLease, AccountPoolScheduler, PoolUnavailableError


def find_lmdb_match(
    store: LMDBConversationStore,
    account_ids: list[str],
    model: str,
    prepared: list[AppMessage],
) -> tuple[Any, list[AppMessage]] | None:
    """Find the longest matching stored conversation prefix across known Hub account IDs."""
    search_end = len(prepared)
    while search_end >= 2:
        prefix = prepared[:search_end]
        if prefix[-1].role in {"assistant", "system", "tool"}:
            for aid in account_ids:
                if conv := store.get(_hash_conversation(aid, model, prefix)):
                    return conv, prepared[search_end:]
            for aid in account_ids:
                fuzzy_hash = _hash_conversation(aid, model, prefix, fuzzy=True)
                with store._env.begin() as txn:
                    listed = txn.get(f"{store.FUZZY_LOOKUP_PREFIX}{fuzzy_hash}".encode())
                for key in reversed(orjson.loads(listed) if listed else []):
                    if conv := store.get(key):
                        return conv, prepared[search_end:]
        search_end -= 1
    return None


@dataclass(slots=True)
class _AttemptResult:
    session: ProviderChatSession
    output: ModelOutput | None = None
    first_chunk: ModelOutput | None = None
    stream_gen: AsyncGenerator[ModelOutput, None] | None = None


@dataclass(slots=True)
class ActiveChatSlot:
    cancel_event: asyncio.Event


class ActiveChatRegistry:
    """Tracks in-flight UI conversation slots (from entry before first await through completion)."""

    def __init__(self) -> None:
        self._slots: dict[str, ActiveChatSlot] = {}

    def is_active(self, conversation_id: str) -> bool:
        return conversation_id in self._slots

    def try_reserve(self, conversation_id: str) -> ActiveChatSlot | None:
        """Atomically reserve exclusive execution for `conversation_id` before any await."""
        if conversation_id in self._slots:
            return None
        slot = ActiveChatSlot(cancel_event=asyncio.Event())
        self._slots[conversation_id] = slot
        return slot

    def release(self, conversation_id: str, slot: ActiveChatSlot) -> None:
        if self._slots.get(conversation_id) is slot:
            self._slots.pop(conversation_id, None)

    def cancel(self, conversation_id: str) -> bool:
        slot = self._slots.get(conversation_id)
        if slot is None:
            return False
        slot.cancel_event.set()
        return True

    def was_cancelled(self, conversation_id: str) -> bool:
        slot = self._slots.get(conversation_id)
        return slot.cancel_event.is_set() if slot is not None else False


async def _start_provider_turn(
    lease: AccountLease,
    *,
    prompt: str,
    files: list[Any],
    model: str | None,
    metadata: list[str | None] | None,
    stream: bool,
    timeout_s: float,
) -> _AttemptResult:
    session = lease.client.start_chat(metadata=metadata, model=model)
    if not stream:
        async with asyncio.timeout(timeout_s):
            output = await session.send_message(
                prompt,
                files=files or None,
                temporary=False,
                extended_thinking=False,
            )
        return _AttemptResult(session=session, output=output)

    gen = session.send_message_stream(
        prompt,
        files=files or None,
        temporary=False,
        extended_thinking=False,
    )
    try:
        async with asyncio.timeout(timeout_s):
            first = await anext(gen)
    except StopAsyncIteration:
        return _AttemptResult(session=session, first_chunk=None, stream_gen=gen)
    except BaseException:
        with contextlib.suppress(Exception):
            await gen.aclose()
        raise
    return _AttemptResult(session=session, first_chunk=first, stream_gen=gen)


def _format_sse_event(event: str, payload: dict[str, Any]) -> str:
    return f"event: {event}\ndata: {orjson.dumps(payload).decode('utf-8')}\n\n"


class CleanupStreamingResponse(StreamingResponse):
    """StreamingResponse that passes ASGI termination outcome to `on_cleanup(exc)`."""

    def __init__(
        self,
        content: Any,
        *,
        on_cleanup: Callable[[BaseException | None], Awaitable[None]],
        status_code: int = 200,
        headers: Mapping[str, str] | None = None,
        media_type: str | None = None,
    ) -> None:
        super().__init__(
            content,
            status_code=status_code,
            headers=headers,
            media_type=media_type,
        )
        self._on_cleanup = on_cleanup
        self._cleaned = False

    async def _run_cleanup(self, exc: BaseException | None) -> None:
        if self._cleaned:
            return
        self._cleaned = True
        task = asyncio.create_task(self._on_cleanup(exc))
        try:
            await asyncio.shield(task)
        except BaseException:
            pass

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        term_exc: BaseException | None = None
        try:
            await super().__call__(scope, receive, send)
        except BaseException as exc:
            term_exc = exc
            raise
        finally:
            await self._run_cleanup(term_exc)
            aclose = getattr(self.body_iterator, "aclose", None)
            if callable(aclose):
                with contextlib.suppress(BaseException):
                    await aclose()


def _classify_stream_termination(exc: BaseException | None) -> tuple[str, str, int, str]:
    """Map an ASGI/stream termination exception to (outcome, error_code, http_status, summary)."""
    if exc is None:
        return "cancelled", "client_disconnect", 499, "Client disconnected before stream completed."
    if isinstance(exc, asyncio.CancelledError):
        return "cancelled", "cancelled", 499, "Stream cancelled."
    if exc.__class__.__name__ == "ClientDisconnect" or isinstance(exc, OSError):
        return "cancelled", "client_disconnect", 499, "Client disconnected during streaming."
    kind, msg = classify_exception(exc)
    return "error", kind.value, 502, msg


class ChatService:
    """Executes OpenAI and UI chat turns through AccountPoolScheduler and LMDB/SQLite."""

    def __init__(
        self,
        *,
        db: HubDatabase,
        scheduler: AccountPoolScheduler,
        lmdb_store: LMDBConversationStore,
        settings: HubSettings,
    ) -> None:
        self._db = db
        self._scheduler = scheduler
        self._lmdb = lmdb_store
        self._settings = settings
        self.active_ui_chats = ActiveChatRegistry()

    def _account_timeout(self) -> float:
        overrides = self._db.get_runtime_settings()
        return float(overrides.get("account_timeout_s", self._settings.account_timeout_seconds))

    def _store_lmdb_turn(
        self,
        *,
        account_id: str,
        model: str,
        prepared: list[AppMessage],
        assistant_text: str,
        tool_calls: list[Any],
        metadata: list[str | None],
    ) -> None:
        try:
            stored = [
                *prepared,
                AppMessage(
                    role="assistant",
                    content=assistant_text,
                    tool_calls=tool_calls or None,
                ),
            ]
            self._lmdb.store(
                client_id=account_id,
                model=model,
                messages=stored,
                metadata=list(metadata),
                chat_scope=None,
                chat_mode="normal",
            )
        except Exception as exc:
            logger.warning(f"Failed to persist conversation in LMDB: {redact_secrets(str(exc))}")

    async def handle_openai_chat(
        self,
        request: ChatCompletionRequest,
        *,
        api_key_id: str,
    ) -> ChatCompletionResponse | StreamingResponse:
        if not request.messages:
            raise HTTPException(status.HTTP_400_BAD_REQUEST, detail="Messages required.")

        function_names = {tool.function.name for tool in request.tools or []}
        if choice_error := _tool_choice_declaration_error(function_names, False, request.tool_choice):
            raise HTTPException(status.HTTP_400_BAD_REQUEST, detail=choice_error)

        try:
            structured_req = _build_structured_requirement(request.response_format)
        except ValueError as exc:
            raise HTTPException(status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
        extra_instr = [structured_req.instruction] if structured_req else None

        app_messages = convert_to_app_messages(request.messages)
        prepared = _prepare_messages_for_model(
            app_messages,
            request.tools,
            request.tool_choice,
            extra_instr,
        )

        request_id = f"req_{uuid.uuid4().hex[:16]}"
        start_ts = time.monotonic()
        stream = bool(request.stream)
        model_name = request.model
        prompt_chars = sum(len(m.content) for m in prepared if isinstance(m.content, str))

        temp_dir_obj = tempfile.TemporaryDirectory()
        temp_dir = Path(temp_dir_obj.name)
        lease: AccountLease | None = None
        attempt_res: _AttemptResult | None = None

        try:
            account_ids = [a.id for a in self._db.list_accounts()]
            matched = find_lmdb_match(self._lmdb, account_ids, model_name, prepared)
            pinned_account_id: str | None = None
            pinned_metadata: list[str | None] | None = None
            to_send = prepared
            stored_conv = None

            if matched is not None:
                stored_conv, remaining = matched
                if not remaining:
                    raise HTTPException(status.HTTP_400_BAD_REQUEST, detail="No new messages.")
                pinned_account_id = stored_conv.client_id
                pinned_metadata = stored_conv.metadata
                to_send = _prepare_messages_for_model(
                    remaining, request.tools, request.tool_choice, extra_instr, False
                )

            try:
                prompt_text, files = await process_conversation(to_send, temp_dir)
            except ValueError as exc:
                raise HTTPException(status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc

            timeout_s = self._account_timeout()

            async def _attempt(cur_lease: AccountLease) -> _AttemptResult:
                return await _start_provider_turn(
                    cur_lease,
                    prompt=prompt_text,
                    files=files,
                    model=model_name,
                    metadata=pinned_metadata,
                    stream=stream,
                    timeout_s=timeout_s,
                )

            try:
                lease, attempt_res = await self._scheduler.run_with_failover(
                    model=model_name,
                    pinned_account_id=pinned_account_id,
                    strict_affinity=True if pinned_account_id else False,
                    attempt_fn=_attempt,
                )
            except ModelInvalidError:
                if stored_conv is None:
                    raise HTTPException(
                        status.HTTP_400_BAD_REQUEST,
                        detail=f"Model '{model_name}' is invalid for the selected account.",
                    ) from None
                self._lmdb.evict(stored_conv)
                prompt_text, files = await process_conversation(prepared, temp_dir)

                async def _replay_attempt(cur_lease: AccountLease) -> _AttemptResult:
                    return await _start_provider_turn(
                        cur_lease,
                        prompt=prompt_text,
                        files=files,
                        model=model_name,
                        metadata=None,
                        stream=stream,
                        timeout_s=timeout_s,
                    )

                lease, attempt_res = await self._scheduler.run_with_failover(
                    model=model_name,
                    pinned_account_id=None,
                    strict_affinity=False,
                    attempt_fn=_replay_attempt,
                )
        except PoolUnavailableError as exc:
            temp_dir_obj.cleanup()
            latency_ms = int((time.monotonic() - start_ts) * 1000)
            self._db.add_request_log(
                request_id=request_id,
                surface="openai_chat",
                api_key_id=api_key_id,
                model=model_name,
                stream=stream,
                status_code=exc.http_status,
                outcome="exhausted",
                error_code=exc.code,
                error_summary=str(exc),
                prompt_chars=prompt_chars,
                latency_ms=latency_ms,
            )
            headers = {"Retry-After": str(exc.retry_after_s)} if exc.retry_after_s else None
            raise HTTPException(exc.http_status, detail=str(exc), headers=headers) from exc
        except HTTPException as exc:
            temp_dir_obj.cleanup()
            latency_ms = int((time.monotonic() - start_ts) * 1000)
            self._db.add_request_log(
                request_id=request_id,
                surface="openai_chat",
                api_key_id=api_key_id,
                model=model_name,
                stream=stream,
                status_code=exc.status_code,
                outcome="error",
                error_code="invalid_request",
                error_summary=str(exc.detail),
                prompt_chars=prompt_chars,
                latency_ms=latency_ms,
            )
            raise
        except Exception as exc:
            temp_dir_obj.cleanup()
            kind, msg = classify_exception(exc)
            http_code = {
                ErrorKind.AUTH: 503,
                ErrorKind.QUOTA_EXHAUSTED: 429,
                ErrorKind.RATE_LIMITED: 429,
                ErrorKind.MODEL_INVALID: 400,
            }.get(kind, 502)
            latency_ms = int((time.monotonic() - start_ts) * 1000)
            self._db.add_request_log(
                request_id=request_id,
                surface="openai_chat",
                api_key_id=api_key_id,
                model=model_name,
                stream=stream,
                status_code=http_code,
                outcome="error",
                error_code=kind.value,
                error_summary=msg,
                prompt_chars=prompt_chars,
                latency_ms=latency_ms,
            )
            raise HTTPException(http_code, detail=msg) from exc

        assert lease is not None and attempt_res is not None
        completion_id = f"chatcmpl-{uuid.uuid4().hex[:24]}"
        created_time = int(time.time())

        if not stream:
            try:
                assert attempt_res.output is not None
                raw_out = attempt_res.output
                try:
                    thoughts, visible_output, tool_calls = process_llm_output(
                        raw_out.thoughts,
                        raw_out.text,
                        structured_req,
                        request.tools or (),
                        request.tool_choice,
                    )
                except (StructuredOutputValidationError, ToolCallValidationError) as exc:
                    lease.mark_success()
                    raise HTTPException(status.HTTP_502_BAD_GATEWAY, detail=str(exc)) from exc

                if choice_error := _tool_choice_failure(request.tool_choice, tool_calls):
                    lease.mark_success()
                    raise HTTPException(status.HTTP_502_BAD_GATEWAY, detail=choice_error)

                lease.mark_success()
                meta = raw_out.metadata or attempt_res.session.metadata
                self._store_lmdb_turn(
                    account_id=lease.account_id,
                    model=model_name,
                    prepared=prepared,
                    assistant_text=visible_output,
                    tool_calls=tool_calls,
                    metadata=meta,
                )
                p_tok, c_tok, t_tok, r_tok = calculate_usage(
                    prepared, visible_output, tool_calls, thoughts
                )
                payload = ChatCompletionResponse(
                    id=completion_id,
                    created=created_time,
                    model=model_name,
                    choices=[
                        ChatCompletionChoice(
                            index=0,
                            message=ChatCompletionResponseMessage(
                                content=visible_output or None,
                                tool_calls=[
                                    ChatCompletionMessageToolCall(
                                        id=call.id,
                                        type="function",
                                        function=FunctionCall(
                                            name=call.function.name, arguments=call.function.arguments
                                        ),
                                    )
                                    for call in tool_calls
                                ]
                                or None,
                                reasoning_content=thoughts or None,
                            ),
                            finish_reason="tool_calls" if tool_calls else "stop",
                        )
                    ],
                    usage=CompletionUsage(
                        prompt_tokens=p_tok,
                        completion_tokens=c_tok,
                        total_tokens=t_tok,
                        completion_tokens_details={"reasoning_tokens": r_tok},
                    ),
                )
                self._db.add_request_log(
                    request_id=request_id,
                    surface="openai_chat",
                    api_key_id=api_key_id,
                    account_id=lease.account_id,
                    model=model_name,
                    stream=False,
                    status_code=200,
                    outcome="ok",
                    prompt_chars=prompt_chars,
                    response_chars=len(visible_output or ""),
                    latency_ms=int((time.monotonic() - start_ts) * 1000),
                )
                return payload
            finally:
                await lease.release()
                temp_dir_obj.cleanup()

        # Streaming SSE response (lease is held until ASGI call/stream finishes, errors, or disconnects)
        cleanup_done = False
        logged = False
        stream_completed = False
        outcome: str | None = None
        err_code: str | None = None
        err_summary: str | None = None
        visible_len = 0
        http_status = 499

        async def _cleanup_openai_stream(term_exc: BaseException | None = None) -> None:
            nonlocal cleanup_done, logged, outcome, err_code, err_summary, http_status
            if cleanup_done:
                return
            cleanup_done = True
            if not stream_completed and outcome is None:
                outcome, err_code, http_status, err_summary = _classify_stream_termination(term_exc)
            try:
                if attempt_res.stream_gen is not None:
                    with contextlib.suppress(BaseException):
                        await attempt_res.stream_gen.aclose()
                with contextlib.suppress(BaseException):
                    await asyncio.shield(lease.release())
            finally:
                temp_dir_obj.cleanup()
                if not logged:
                    logged = True
                    self._db.add_request_log(
                        request_id=request_id,
                        surface="openai_chat",
                        api_key_id=api_key_id,
                        account_id=lease.account_id,
                        model=model_name,
                        stream=True,
                        status_code=http_status,
                        outcome=outcome or "cancelled",
                        error_code=err_code,
                        error_summary=err_summary,
                        prompt_chars=prompt_chars,
                        response_chars=visible_len,
                        latency_ms=int((time.monotonic() - start_ts) * 1000),
                    )

        async def _sse_generator() -> AsyncGenerator[str, None]:
            nonlocal stream_completed, outcome, err_code, err_summary, visible_len, http_status
            suppressor = StreamingOutputFilter()
            raw_text = ""
            raw_thoughts = ""
            last_chunk: ModelOutput | None = attempt_res.first_chunk
            gen = attempt_res.stream_gen
            http_status = 200

            def _make_chunk(delta: dict[str, Any], finish_reason: str | None = None, **extra: Any) -> str:
                data = {
                    "id": completion_id,
                    "object": "chat.completion.chunk",
                    "created": created_time,
                    "model": model_name,
                    "choices": [{"index": 0, "delta": delta, "finish_reason": finish_reason}],
                    **extra,
                }
                return f"data: {orjson.dumps(data).decode('utf-8')}\n\n"

            try:
                yield _make_chunk({"role": "assistant", "content": ""})

                async def _emit_chunk(chunk: ModelOutput) -> list[str]:
                    nonlocal raw_text, raw_thoughts, visible_len
                    frames: list[str] = []
                    if td := chunk.thoughts_delta:
                        raw_thoughts += td
                        frames.append(_make_chunk({"reasoning_content": td}))
                    if delta := chunk.text_delta:
                        raw_text += delta
                        if not structured_req and (vis := suppressor.process(delta)):
                            visible_len += len(vis)
                            frames.append(_make_chunk({"content": vis}))
                    return frames

                if attempt_res.first_chunk is not None:
                    for frame in await _emit_chunk(attempt_res.first_chunk):
                        yield frame

                if gen is not None:
                    async with asyncio.timeout(self._settings.stream_timeout_seconds):
                        async for chunk in gen:
                            last_chunk = chunk
                            for frame in await _emit_chunk(chunk):
                                yield frame

                if last_chunk is not None:
                    if tail := _unsent_tail(last_chunk.thoughts, raw_thoughts):
                        raw_thoughts += tail
                        yield _make_chunk({"reasoning_content": tail})
                    if tail := _unsent_tail(last_chunk.text, raw_text):
                        raw_text += tail
                        if not structured_req and (vis := suppressor.process(tail)):
                            visible_len += len(vis)
                            yield _make_chunk({"content": vis})

                if not structured_req and (held := suppressor.flush()):
                    visible_len += len(held)
                    yield _make_chunk({"content": held})

                try:
                    _, visible_output, tool_calls = process_llm_output(
                        raw_thoughts,
                        raw_text,
                        structured_req,
                        request.tools or (),
                        request.tool_choice,
                    )
                except StructuredOutputValidationError as exc:
                    outcome = "error"
                    err_code = "schema_validation_failed"
                    err_summary = str(exc)
                    lease.mark_success()
                    yield _sse_error(str(exc), "invalid_model_output", "response_format", err_code)
                    stream_completed = True
                    return
                except ToolCallValidationError as exc:
                    outcome = "error"
                    err_code = "invalid_tool_call"
                    err_summary = str(exc)
                    lease.mark_success()
                    yield _sse_error(str(exc), "invalid_model_output", "tools", err_code)
                    stream_completed = True
                    return

                if choice_error := _tool_choice_failure(request.tool_choice, tool_calls):
                    outcome = "error"
                    err_code = "required_tool_missing"
                    err_summary = choice_error
                    lease.mark_success()
                    yield _sse_error(choice_error, "invalid_model_output", "tool_choice", err_code)
                    stream_completed = True
                    return

                if structured_req and visible_output:
                    visible_len += len(visible_output)
                    yield _make_chunk({"content": visible_output})

                for idx, call in enumerate(tool_calls):
                    yield _make_chunk(
                        {
                            "tool_calls": [
                                {
                                    "index": idx,
                                    "id": call.id,
                                    "type": "function",
                                    "function": {
                                        "name": call.function.name,
                                        "arguments": call.function.arguments,
                                    },
                                }
                            ]
                        }
                    )

                lease.mark_success()
                meta = (
                    (last_chunk.metadata if last_chunk else None)
                    or attempt_res.session.metadata
                )
                self._store_lmdb_turn(
                    account_id=lease.account_id,
                    model=model_name,
                    prepared=prepared,
                    assistant_text=visible_output,
                    tool_calls=tool_calls,
                    metadata=meta,
                )
                p_tok, c_tok, t_tok, r_tok = calculate_usage(
                    prepared, visible_output, tool_calls, raw_thoughts
                )
                usage = CompletionUsage(
                    prompt_tokens=p_tok,
                    completion_tokens=c_tok,
                    total_tokens=t_tok,
                    completion_tokens_details={"reasoning_tokens": r_tok},
                )
                yield _make_chunk(
                    {}, "tool_calls" if tool_calls else "stop", usage=dump_model(usage)
                )
                yield "data: [DONE]\n\n"
                outcome = "ok"
                err_code = None
                err_summary = None
                stream_completed = True
            except asyncio.CancelledError:
                outcome = "cancelled"
                err_code = "cancelled"
                err_summary = "Stream cancelled."
                http_status = 499
                raise
            except Exception as exc:
                kind, msg = classify_exception(exc)
                lease.mark_failure(kind, msg)
                outcome = "error"
                err_code = kind.value
                err_summary = msg
                yield _sse_error(msg, "server_error", code=kind.value)
                stream_completed = True
            finally:
                if stream_completed or outcome is not None:
                    await _cleanup_openai_stream(None)

        return CleanupStreamingResponse(
            _sse_generator(),
            on_cleanup=_cleanup_openai_stream,
            media_type="text/event-stream",
        )

    async def handle_ui_chat_message(
        self,
        *,
        conversation: ConversationRecord,
        content: str,
        model: str | None = None,
        stream: bool = True,
        reset_session: bool = False,
        raw_request: Request | None = None,
    ) -> dict[str, Any] | StreamingResponse | JSONResponse:
        text = content.strip()
        if not text:
            raise HTTPException(status.HTTP_400_BAD_REQUEST, detail="Message content cannot be empty.")

        # Reserve exclusive per-conversation slot synchronously BEFORE any await.
        slot = self.active_ui_chats.try_reserve(conversation.id)
        if slot is None:
            raise HTTPException(
                status.HTTP_409_CONFLICT,
                detail="Conversation already has an active generation in progress.",
            )

        requested_model = model or conversation.model
        request_id = f"ui_{uuid.uuid4().hex[:16]}"
        start_ts = time.monotonic()

        handed_off_to_stream = False
        lease: AccountLease | None = None
        attempt_res: _AttemptResult | None = None

        try:
            prior_messages = self._db.list_messages(conversation.id)
            pinned_account_id: str | None = conversation.account_id
            pinned_metadata: list[str | None] | None = conversation.gemini_metadata

            if reset_session:
                pinned_account_id = None
                pinned_metadata = None
                conversation = self._db.update_conversation(
                    conversation.id,
                    account_id=(True, None),
                    gemini_metadata=(True, None),
                ) or conversation

            # Determine prompt sent to Gemini: single turn if continuing pinned Google session, else history replay.
            if pinned_account_id and pinned_metadata:
                prompt_to_send = text
                strict_affinity = True
            else:
                replay_msgs = [
                    AppMessage(
                        role="assistant" if m.role == "assistant" else ("system" if m.role == "system" else "user"),
                        content=m.content,
                    )
                    for m in prior_messages
                    if m.status == "completed" and m.content
                ]
                if replay_msgs:
                    replay_msgs.append(AppMessage(role="user", content=text))
                    prompt_to_send, _ = await process_conversation(replay_msgs, None)
                else:
                    prompt_to_send = text
                pinned_account_id = None
                pinned_metadata = None
                strict_affinity = False

            timeout_s = self._account_timeout()

            async def _attempt(cur_lease: AccountLease) -> _AttemptResult:
                return await _start_provider_turn(
                    cur_lease,
                    prompt=prompt_to_send,
                    files=[],
                    model=requested_model,
                    metadata=pinned_metadata,
                    stream=stream,
                    timeout_s=timeout_s,
                )

            async def _watch_disconnect() -> None:
                if raw_request is None:
                    return
                with contextlib.suppress(BaseException):
                    while not slot.cancel_event.is_set():
                        msg = await raw_request.receive()
                        if msg.get("type") == "http.disconnect":
                            slot.cancel_event.set()
                            return

            async def _run_failover_with_cancel() -> tuple[AccountLease | None, _AttemptResult | None, bool]:
                work_task = asyncio.create_task(
                    self._scheduler.run_with_failover(
                        model=requested_model,
                        pinned_account_id=pinned_account_id,
                        strict_affinity=strict_affinity,
                        attempt_fn=_attempt,
                    )
                )
                cancel_task = asyncio.create_task(slot.cancel_event.wait())
                disconnect_task = asyncio.create_task(_watch_disconnect()) if raw_request is not None else None
                try:
                    done, _ = await asyncio.wait(
                        {work_task, cancel_task},
                        return_when=asyncio.FIRST_COMPLETED,
                    )
                    if cancel_task in done and slot.cancel_event.is_set() and not work_task.done():
                        work_task.cancel()
                        try:
                            got_lease, got_res = await work_task
                            return got_lease, got_res, True
                        except asyncio.CancelledError:
                            return None, None, True

                    cancel_task.cancel()
                    with contextlib.suppress(BaseException):
                        await cancel_task
                    got_lease, got_res = await work_task
                    return got_lease, got_res, slot.cancel_event.is_set()
                except BaseException:
                    for pending in (work_task, cancel_task):
                        if not pending.done():
                            pending.cancel()
                            with contextlib.suppress(BaseException):
                                await pending
                    raise
                finally:
                    if disconnect_task is not None and not disconnect_task.done():
                        disconnect_task.cancel()
                        with contextlib.suppress(BaseException):
                            await disconnect_task

            try:
                lease, attempt_res, cancelled_early = await _run_failover_with_cancel()
            except PoolUnavailableError as exc:
                self._db.add_request_log(
                    request_id=request_id,
                    surface="ui_chat",
                    conversation_id=conversation.id,
                    model=requested_model,
                    stream=stream,
                    status_code=exc.http_status,
                    outcome="exhausted",
                    error_code=exc.code,
                    error_summary=str(exc),
                    prompt_chars=len(text),
                    latency_ms=int((time.monotonic() - start_ts) * 1000),
                )
                headers = {"Retry-After": str(exc.retry_after_s)} if exc.retry_after_s else None
                raise HTTPException(exc.http_status, detail=str(exc), headers=headers) from exc
            except ModelInvalidError as exc:
                raise HTTPException(
                    status.HTTP_400_BAD_REQUEST,
                    detail=f"Model or session invalid: {redact_secrets(str(exc))}",
                ) from exc
            except asyncio.CancelledError:
                self._db.add_request_log(
                    request_id=request_id,
                    surface="ui_chat",
                    conversation_id=conversation.id,
                    model=requested_model,
                    stream=stream,
                    status_code=499,
                    outcome="cancelled",
                    error_code="cancelled",
                    prompt_chars=len(text),
                    latency_ms=int((time.monotonic() - start_ts) * 1000),
                )
                raise
            except Exception as exc:
                kind, msg = classify_exception(exc)
                http_code = {
                    ErrorKind.AUTH: 503,
                    ErrorKind.QUOTA_EXHAUSTED: 429,
                    ErrorKind.RATE_LIMITED: 429,
                }.get(kind, 502)
                self._db.add_request_log(
                    request_id=request_id,
                    surface="ui_chat",
                    conversation_id=conversation.id,
                    model=requested_model,
                    stream=stream,
                    status_code=http_code,
                    outcome="error",
                    error_code=kind.value,
                    error_summary=msg,
                    prompt_chars=len(text),
                    latency_ms=int((time.monotonic() - start_ts) * 1000),
                )
                raise HTTPException(http_code, detail=msg) from exc

            if cancelled_early:
                self._db.add_request_log(
                    request_id=request_id,
                    surface="ui_chat",
                    conversation_id=conversation.id,
                    account_id=lease.account_id if lease else None,
                    model=requested_model,
                    stream=stream,
                    status_code=200,
                    outcome="cancelled",
                    error_code="cancelled",
                    prompt_chars=len(text),
                    latency_ms=int((time.monotonic() - start_ts) * 1000),
                )
                if stream:
                    frame = _format_sse_event(
                        "cancelled",
                        {
                            "conversation_id": conversation.id,
                            "message_id": None,
                            "partial_content": "",
                        },
                    )

                    async def _early_cancelled_stream() -> AsyncGenerator[str, None]:
                        yield frame

                    return StreamingResponse(_early_cancelled_stream(), media_type="text/event-stream")
                return {
                    "conversation_id": conversation.id,
                    "status": "cancelled",
                    "cancelled": True,
                }

            assert lease is not None and attempt_res is not None
            user_msg = self._db.add_message(
                conversation.id,
                role="user",
                content=text,
                model=requested_model,
                account_id=lease.account_id,
                status="completed",
            )
            if conversation.title == "新对话" and not prior_messages:
                auto_title = text.splitlines()[0][:40]
                self._db.update_conversation(conversation.id, title=auto_title)

            assistant_msg = self._db.add_message(
                conversation.id,
                role="assistant",
                content="",
                model=requested_model,
                account_id=lease.account_id,
                status="streaming" if stream else "completed",
            )

            if not stream:
                assert attempt_res.output is not None
                out = attempt_res.output
                final_text = out.text or ""
                final_thoughts = out.thoughts or None
                lease.mark_success()
                meta = out.metadata or attempt_res.session.metadata
                self._db.update_conversation(
                    conversation.id,
                    model=(True, requested_model) if requested_model else None,
                    account_id=(True, lease.account_id),
                    gemini_metadata=(True, list(meta)) if meta else None,
                )
                saved = self._db.update_message(
                    assistant_msg.id,
                    content=final_text,
                    thoughts=final_thoughts,
                    status="completed",
                )
                assert saved is not None
                self._db.add_request_log(
                    request_id=request_id,
                    surface="ui_chat",
                    conversation_id=conversation.id,
                    account_id=lease.account_id,
                    model=requested_model,
                    stream=False,
                    status_code=200,
                    outcome="ok",
                    prompt_chars=len(text),
                    response_chars=len(final_text),
                    latency_ms=int((time.monotonic() - start_ts) * 1000),
                )
                return {
                    "conversation_id": conversation.id,
                    "user_message": user_msg.to_dict(),
                    "assistant_message": saved.to_dict(),
                }

            cleanup_done = False
            ui_logged = False
            ui_stream_completed = False
            ui_message_finalized = False
            ui_outcome: str | None = None
            ui_err_code: str | None = None
            ui_err_summary: str | None = None
            ui_acc_text = ""
            ui_acc_thoughts = ""
            ui_acc_len = 0
            ui_http_status = 499

            async def _cleanup_stream(term_exc: BaseException | None = None) -> None:
                nonlocal cleanup_done, ui_logged, ui_message_finalized
                nonlocal ui_outcome, ui_err_code, ui_err_summary, ui_http_status
                if cleanup_done:
                    return
                cleanup_done = True
                if not ui_stream_completed and ui_outcome is None:
                    ui_outcome, ui_err_code, ui_http_status, ui_err_summary = (
                        _classify_stream_termination(term_exc)
                    )
                try:
                    if attempt_res.stream_gen is not None:
                        with contextlib.suppress(BaseException):
                            await attempt_res.stream_gen.aclose()
                    with contextlib.suppress(BaseException):
                        await asyncio.shield(lease.release())
                finally:
                    self.active_ui_chats.release(conversation.id, slot)
                    if not ui_message_finalized:
                        ui_message_finalized = True
                        final_status = "error" if ui_outcome == "error" else "cancelled"
                        self._db.update_message(
                            assistant_msg.id,
                            content=ui_acc_text,
                            thoughts=ui_acc_thoughts or None,
                            status=final_status,
                            error_message=ui_err_summary or "Client disconnected during streaming.",
                        )
                    if not ui_logged:
                        ui_logged = True
                        self._db.add_request_log(
                            request_id=request_id,
                            surface="ui_chat",
                            conversation_id=conversation.id,
                            account_id=lease.account_id,
                            model=requested_model,
                            stream=True,
                            status_code=ui_http_status,
                            outcome=ui_outcome or "cancelled",
                            error_code=ui_err_code,
                            error_summary=ui_err_summary,
                            prompt_chars=len(text),
                            response_chars=ui_acc_len,
                            latency_ms=int((time.monotonic() - start_ts) * 1000),
                        )

            async def _ui_stream() -> AsyncGenerator[str, None]:
                nonlocal ui_stream_completed, ui_message_finalized
                nonlocal ui_outcome, ui_err_code, ui_err_summary
                nonlocal ui_acc_text, ui_acc_thoughts, ui_acc_len, ui_http_status
                gen = attempt_res.stream_gen
                last_chunk: ModelOutput | None = attempt_res.first_chunk
                ui_http_status = 200
                cancel_event = slot.cancel_event

                async def _next_or_cancelled() -> tuple[bool, ModelOutput | None]:
                    """Return (cancelled, next_chunk_or_none_on_eof)."""
                    assert gen is not None
                    if cancel_event.is_set():
                        return True, None
                    next_task = asyncio.create_task(anext(gen))
                    cancel_task = asyncio.create_task(cancel_event.wait())
                    try:
                        done, _ = await asyncio.wait(
                            {next_task, cancel_task},
                            return_when=asyncio.FIRST_COMPLETED,
                        )
                        if cancel_task in done and cancel_event.is_set():
                            next_task.cancel()
                            with contextlib.suppress(BaseException):
                                await next_task
                            return True, None
                        cancel_task.cancel()
                        with contextlib.suppress(BaseException):
                            await cancel_task
                        try:
                            return False, next_task.result()
                        except StopAsyncIteration:
                            return False, None
                    except BaseException:
                        for pending in (next_task, cancel_task):
                            if not pending.done():
                                pending.cancel()
                                with contextlib.suppress(BaseException):
                                    await pending
                        raise

                try:
                    yield _format_sse_event(
                        "meta",
                        {
                            "conversation_id": conversation.id,
                            "user_message_id": user_msg.id,
                            "assistant_message_id": assistant_msg.id,
                            "account_id": lease.account_id,
                            "model": requested_model,
                        },
                    )

                    async def _emit_ui_chunk(chunk: ModelOutput) -> list[str]:
                        nonlocal ui_acc_text, ui_acc_thoughts, ui_acc_len
                        frames: list[str] = []
                        if td := chunk.thoughts_delta:
                            ui_acc_thoughts += td
                            frames.append(_format_sse_event("thought", {"delta": td}))
                        if delta := chunk.text_delta:
                            ui_acc_text += delta
                            ui_acc_len = len(ui_acc_text)
                            frames.append(_format_sse_event("delta", {"delta": delta}))
                        return frames

                    if attempt_res.first_chunk is not None:
                        for frame in await _emit_ui_chunk(attempt_res.first_chunk):
                            yield frame

                    cancelled = cancel_event.is_set()
                    if not cancelled and gen is not None:
                        async with asyncio.timeout(self._settings.stream_timeout_seconds):
                            while True:
                                is_cancelled, chunk = await _next_or_cancelled()
                                if is_cancelled:
                                    cancelled = True
                                    break
                                if chunk is None:
                                    break
                                last_chunk = chunk
                                for frame in await _emit_ui_chunk(chunk):
                                    yield frame

                    if cancelled:
                        ui_outcome = "cancelled"
                        ui_err_code = "cancelled"
                        ui_err_summary = "Generation cancelled."
                        ui_message_finalized = True
                        self._db.update_message(
                            assistant_msg.id,
                            content=ui_acc_text,
                            thoughts=ui_acc_thoughts or None,
                            status="cancelled",
                            error_message=ui_err_summary,
                        )
                        yield _format_sse_event(
                            "cancelled",
                            {
                                "conversation_id": conversation.id,
                                "message_id": assistant_msg.id,
                                "partial_content": ui_acc_text,
                            },
                        )
                        ui_stream_completed = True
                        return

                    if last_chunk is not None:
                        if tail := _unsent_tail(last_chunk.thoughts, ui_acc_thoughts):
                            ui_acc_thoughts += tail
                            yield _format_sse_event("thought", {"delta": tail})
                        if tail := _unsent_tail(last_chunk.text, ui_acc_text):
                            ui_acc_text += tail
                            ui_acc_len = len(ui_acc_text)
                            yield _format_sse_event("delta", {"delta": tail})

                    lease.mark_success()
                    meta = (
                        (last_chunk.metadata if last_chunk else None)
                        or attempt_res.session.metadata
                    )
                    self._db.update_conversation(
                        conversation.id,
                        model=(True, requested_model) if requested_model else None,
                        account_id=(True, lease.account_id),
                        gemini_metadata=(True, list(meta)) if meta else None,
                    )
                    ui_message_finalized = True
                    saved = self._db.update_message(
                        assistant_msg.id,
                        content=ui_acc_text,
                        thoughts=ui_acc_thoughts or None,
                        status="completed",
                    )
                    yield _format_sse_event(
                        "done",
                        {
                            "conversation_id": conversation.id,
                            "message": saved.to_dict() if saved else None,
                            "account_id": lease.account_id,
                        },
                    )
                    ui_outcome = "ok"
                    ui_err_code = None
                    ui_err_summary = None
                    ui_stream_completed = True
                except asyncio.CancelledError as exc:
                    ui_outcome = "cancelled"
                    ui_err_code = "cancelled"
                    ui_err_summary = "Generation cancelled."
                    ui_http_status = 499
                    ui_message_finalized = True
                    self._db.update_message(
                        assistant_msg.id,
                        content=ui_acc_text,
                        thoughts=ui_acc_thoughts or None,
                        status="cancelled",
                        error_message=ui_err_summary,
                    )
                    raise
                except Exception as exc:
                    kind, msg = classify_exception(exc)
                    lease.mark_failure(kind, msg)
                    ui_outcome = "error"
                    ui_err_code = kind.value
                    ui_err_summary = msg
                    ui_message_finalized = True
                    self._db.update_message(
                        assistant_msg.id,
                        content=ui_acc_text,
                        thoughts=ui_acc_thoughts or None,
                        status="error",
                        error_message=msg,
                    )
                    yield _format_sse_event(
                        "error",
                        {"code": kind.value, "message": msg},
                    )
                    ui_stream_completed = True
                finally:
                    if ui_stream_completed or ui_outcome is not None:
                        await _cleanup_stream(None)

            handed_off_to_stream = True
            return CleanupStreamingResponse(
                _ui_stream(),
                on_cleanup=_cleanup_stream,
                media_type="text/event-stream",
            )
        finally:
            if not handed_off_to_stream:
                try:
                    if attempt_res is not None and attempt_res.stream_gen is not None:
                        with contextlib.suppress(BaseException):
                            await attempt_res.stream_gen.aclose()
                    if lease is not None:
                        with contextlib.suppress(BaseException):
                            await asyncio.shield(lease.release())
                finally:
                    self.active_ui_chats.release(conversation.id, slot)
