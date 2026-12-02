"""Shared test fakes and API helpers for Hub tests (test-only; never used in production)."""

from __future__ import annotations

import asyncio
import itertools
from collections import defaultdict
from dataclasses import dataclass, field
from typing import Any

from fastapi.testclient import TestClient
from gemini_webapi.types import Candidate, ModelOutput

from hub.provider import ErrorKind, ProbeResult


def make_chunks(*deltas: str, thoughts: str | None = None, cid: str = "c_1") -> list[ModelOutput]:
    """Build ModelOutput streaming chunks matching gemini-webapi 2.1.1 shape."""
    pieces = deltas or ("",)
    chunks: list[ModelOutput] = []
    acc = ""
    for idx, piece in enumerate(pieces):
        acc += piece
        cand = Candidate(
            rcid=f"rc_{idx + 1}",
            text=acc,
            text_delta=piece or None,
            thoughts=thoughts if idx == len(pieces) - 1 else None,
            thoughts_delta=thoughts if (thoughts and idx == 0) else None,
        )
        chunks.append(ModelOutput(metadata=[cid, f"r_{idx + 1}", cand.rcid], chosen=0, candidates=[cand]))
    return chunks


@dataclass
class AccountScript:
    models: list[str] = field(default_factory=lambda: ["gemini-2.5-pro", "gemini-2.5-flash"])
    replies: list[Any] = field(default_factory=list)
    probe_result: ProbeResult | None = None
    init_error: Exception | None = None
    init_delay: float = 0.0
    chunk_delay: float = 0.0
    start_delay: float = 0.0
    sent_calls: list[dict[str, Any]] = field(default_factory=list)
    probe_calls: int = 0
    delete_chat_calls: int = 0
    created_clients: list["FakeProviderClient"] = field(default_factory=list)
    turn_counter: Any = field(default_factory=lambda: itertools.count(1))


class FakeChatSession:
    def __init__(self, client: "FakeProviderClient", metadata: list[str | None] | None, model: str | None) -> None:
        self._client = client
        self.metadata = list(metadata or [None, None, None])
        self.model = model

    def _next_turn(self, prompt: str, temporary: bool) -> tuple[list[ModelOutput], str]:
        script = self._client.script
        script.sent_calls.append(
            {
                "account_id": self._client.account_id,
                "cookies": self._client.cookies,
                "prompt": prompt,
                "model": self.model,
                "metadata": list(self.metadata),
                "temporary": temporary,
            }
        )
        item = script.replies.pop(0) if script.replies else make_chunks(f"reply from {self._client.account_id}")
        if isinstance(item, Exception):
            raise item
        n = next(script.turn_counter)
        cid = self.metadata[0] or f"c_{self._client.account_id}_{n}"
        out_chunks: list[ModelOutput] = []
        for chunk in item:
            if isinstance(chunk, Exception):
                out_chunks.append(chunk)  # type: ignore[arg-type]
                continue
            copied = chunk.model_copy(deep=True)
            copied.metadata = [cid, f"r_{n}", f"rc_{n}"]
            out_chunks.append(copied)
        return out_chunks, cid

    async def send_message(
        self,
        prompt: str,
        files: list[Any] | None = None,
        temporary: bool = False,
        extended_thinking: bool = False,
        **kwargs: Any,
    ) -> ModelOutput:
        if self._client.script.start_delay > 0:
            await asyncio.sleep(self._client.script.start_delay)
        turns, _ = self._next_turn(prompt, temporary)
        last = turns[-1]
        if isinstance(last, Exception):
            raise last
        self.metadata = list(last.metadata)
        return last

    async def send_message_stream(
        self,
        prompt: str,
        files: list[Any] | None = None,
        temporary: bool = False,
        extended_thinking: bool = False,
        **kwargs: Any,
    ):
        if self._client.script.start_delay > 0:
            await asyncio.sleep(self._client.script.start_delay)
        turns, _ = self._next_turn(prompt, temporary)
        for chunk in turns:
            if isinstance(chunk, Exception):
                raise chunk
            yield chunk
            if self._client.script.chunk_delay > 0:
                await asyncio.sleep(self._client.script.chunk_delay)
        if turns and not isinstance(turns[-1], Exception):
            self.metadata = list(turns[-1].metadata)


class FakeProviderClient:
    def __init__(
        self,
        *,
        account_id: str,
        cookies: str,
        proxy: str | None,
        impersonate: str | None,
        script: AccountScript,
    ) -> None:
        self.account_id = account_id
        self.cookies = cookies
        self.proxy = proxy
        self.impersonate = impersonate
        self.script = script
        self.running = False
        self.closed = False
        self.init_calls = 0

    async def init(self) -> None:
        self.init_calls += 1
        if self.script.init_delay > 0:
            await asyncio.sleep(self.script.init_delay)
        if self.script.init_error is not None:
            raise self.script.init_error
        self.running = True

    async def close(self) -> None:
        self.running = False
        self.closed = True

    def is_running(self) -> bool:
        return self.running and not self.closed

    def list_models(self) -> list[str]:
        return list(self.script.models)

    def supports_model(self, model: str) -> bool:
        return not self.script.models or model in self.script.models

    def account_status_code(self) -> int | None:
        return 1000 if self.running else None

    def usage_info(self) -> dict[str, Any]:
        return {"tier": "pro"}

    async def probe(self) -> ProbeResult:
        self.script.probe_calls += 1
        if self.script.probe_result is not None:
            return self.script.probe_result
        if self.script.init_error is not None:
            return ProbeResult(
                healthy=False,
                status_label="auth_error",
                account_status_code=1016,
                error_kind=ErrorKind.AUTH,
                error_message=str(self.script.init_error),
            )
        return ProbeResult(
            healthy=True,
            status_label="healthy",
            account_status_code=1000,
            models=list(self.script.models),
            usage_info={"tier": "pro"},
        )

    def start_chat(
        self,
        metadata: list[str | None] | None = None,
        model: str | None = None,
    ) -> FakeChatSession:
        return FakeChatSession(self, metadata, model)


class FakeProviderFactory:
    def __init__(self) -> None:
        self.scripts: dict[str, AccountScript] = defaultdict(AccountScript)

    def script_for(self, account_id: str) -> AccountScript:
        return self.scripts[account_id]

    def create(
        self,
        *,
        account_id: str,
        cookies: str,
        proxy: str | None,
        impersonate: str | None,
    ) -> FakeProviderClient:
        script = self.scripts[account_id]
        client = FakeProviderClient(
            account_id=account_id,
            cookies=cookies,
            proxy=proxy,
            impersonate=impersonate,
            script=script,
        )
        script.created_clients.append(client)
        return client


def admin_login(client: TestClient, password: str = "AdminPassword#123") -> dict[str, str]:
    resp = client.post("/api/auth/login", json={"password": password})
    assert resp.status_code == 200, resp.text
    csrf = resp.json()["csrf_token"]
    return {"X-CSRF-Token": csrf}


def create_account(
    client: TestClient,
    headers: dict[str, str],
    *,
    account_id: str,
    label: str = "Account",
    psid: str = "g.a000TESTPSID1234567890",
    psidts: str = "ts_TEST1234567890",
    weight: int = 1,
    max_concurrency: int = 2,
    enabled: bool = True,
    proxy: str | None = None,
) -> dict[str, Any]:
    resp = client.post(
        "/api/admin/accounts",
        headers=headers,
        json={
            "id": account_id,
            "label": label,
            "secure_1psid": psid,
            "secure_1psidts": psidts,
            "weight": weight,
            "max_concurrency": max_concurrency,
            "enabled": enabled,
            "proxy": proxy,
        },
    )
    assert resp.status_code == 201, resp.text
    return resp.json()["account"]


def create_api_key(
    client: TestClient, headers: dict[str, str], name: str = "test-key"
) -> tuple[str, dict[str, Any]]:
    resp = client.post("/api/admin/keys", headers=headers, json={"name": name})
    assert resp.status_code == 201, resp.text
    data = resp.json()
    return data["key"], data["record"]
