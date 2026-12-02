"""Pytest fixtures for Hub tests."""

from __future__ import annotations

import atexit
import os
import shutil
import sys
import tempfile
from pathlib import Path

_TEST_SESSION_TMP = tempfile.mkdtemp(prefix="gemini_hub_pytest_")
atexit.register(shutil.rmtree, _TEST_SESSION_TMP, ignore_errors=True)
os.environ.setdefault("CONFIG_STORAGE__MEDIA_PATH", str(Path(_TEST_SESSION_TMP) / "media"))
os.environ.setdefault("CONFIG_STORAGE__PATH", str(Path(_TEST_SESSION_TMP) / "lmdb"))

_HUB_TESTS_DIR = str(Path(__file__).resolve().parent)
if _HUB_TESTS_DIR not in sys.path:
    sys.path.insert(0, _HUB_TESTS_DIR)

import pytest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402
from hub_helpers import FakeProviderFactory  # noqa: E402

from hub.config import HubSettings  # noqa: E402
from hub.main import create_hub_app  # noqa: E402


@pytest.fixture
def hub_bundle(tmp_path: Path):
    """Build an isolated Hub app + TestClient + FakeProviderFactory."""
    factory = FakeProviderFactory()
    settings = HubSettings(
        data_dir=tmp_path / "data",
        master_key="test-master-key-material-for-aes-gcm-256",
        admin_password="AdminPassword#123",
        login_max_attempts=3,
        login_window_seconds=60,
        login_lockout_seconds=60,
        account_timeout_seconds=2.0,
        stream_timeout_seconds=10.0,
        cooldown_base_seconds=10.0,
        cooldown_max_seconds=60.0,
        cooldown_auth_seconds=120.0,
        cooldown_quota_seconds=90.0,
        degrade_after=2,
        max_failover_attempts=3,
    )
    app = create_hub_app(settings=settings, provider_factory=factory)
    with TestClient(app, raise_server_exceptions=False) as client:
        yield app, client, factory, settings
