"""Isolated fixtures for frontend & web tests (`tests/web/`)."""

from __future__ import annotations

import atexit
import os
import shutil
import tempfile
from collections.abc import AsyncGenerator
from pathlib import Path
from typing import Any

_TEST_SESSION_TMP = tempfile.mkdtemp(prefix="gemini_hub_web_pytest_")
atexit.register(shutil.rmtree, _TEST_SESSION_TMP, ignore_errors=True)
os.environ.setdefault("CONFIG_STORAGE__MEDIA_PATH", str(Path(_TEST_SESSION_TMP) / "media"))
os.environ.setdefault("CONFIG_STORAGE__PATH", str(Path(_TEST_SESSION_TMP) / "lmdb"))

import pytest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402
from gemini_webapi.types import Candidate, ModelOutput  # noqa: E402

from hub.config import HubSettings  # noqa: E402
from hub.frontend import mount_frontend  # noqa: E402
from hub.main import create_hub_app  # noqa: E402
from hub.provider import ProbeResult  # noqa: E402


class _FakeChatSession:
    def __init__(self, account_id: str, model: str | None) -> None:
        self.metadata: list[str | None] = [f"cid_{account_id}", "rid_1", "rcid_1"]
        self._model = model or "gemini-2.5-pro"

    async def send_message(self, prompt: str, **_kwargs: Any) -> ModelOutput:
        cand = Candidate(
            rcid="rc_1",
            text=f"Echo({self._model}): {prompt}",
            thoughts="Fake thought summary",
        )
        return ModelOutput(metadata=self.metadata, chosen=0, candidates=[cand])

    async def send_message_stream(self, prompt: str, **_kwargs: Any) -> AsyncGenerator[ModelOutput, None]:
        cand1 = Candidate(
            rcid="rc_1",
            text="你好",
            text_delta="你好",
            thoughts="思考中",
            thoughts_delta="思考中",
        )
        yield ModelOutput(metadata=self.metadata, chosen=0, candidates=[cand1])
        cand2 = Candidate(
            rcid="rc_2",
            text="你好，世界",
            text_delta="，世界",
            thoughts="思考中",
        )
        yield ModelOutput(metadata=self.metadata, chosen=0, candidates=[cand2])


class _FakeProviderClient:
    def __init__(self, account_id: str) -> None:
        self.account_id = account_id
        self._running = False

    async def init(self) -> None:
        self._running = True

    async def close(self) -> None:
        self._running = False

    def is_running(self) -> bool:
        return self._running

    def list_models(self) -> list[str]:
        return ["gemini-2.5-pro", "gemini-2.5-flash"]

    def supports_model(self, model: str) -> bool:
        return model in self.list_models()

    def account_status_code(self) -> int | None:
        return 0

    def usage_info(self) -> dict[str, Any]:
        return {}

    async def probe(self) -> ProbeResult:
        return ProbeResult(
            healthy=True,
            status_label="healthy",
            account_status_code=0,
            models=self.list_models(),
        )

    def start_chat(self, metadata: list[str | None] | None = None, model: str | None = None):
        return _FakeChatSession(self.account_id, model)


class _FakeProviderFactory:
    def create(
        self,
        *,
        account_id: str,
        cookies: str,
        proxy: str | None,
        impersonate: str | None,
    ) -> _FakeProviderClient:
        return _FakeProviderClient(account_id)


@pytest.fixture
def web_client(tmp_path: Path):
    """Create an isolated Hub FastAPI app with `mount_frontend(app)` enabled."""
    settings = HubSettings(
        data_dir=tmp_path / "data",
        master_key="test-master-key-for-web-frontend-tests",
        admin_password=None,
        login_max_attempts=5,
        login_window_seconds=60,
        login_lockout_seconds=60,
        account_timeout_seconds=2.0,
        stream_timeout_seconds=10.0,
    )
    app = create_hub_app(settings=settings, provider_factory=_FakeProviderFactory())
    mount_frontend(app)
    with TestClient(app, raise_server_exceptions=False) as client:
        yield app, client
