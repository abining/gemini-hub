"""Security, encryption, masking, auth boundaries, CSRF, rate limiting, and CRUD tests (A02, A05)."""

from __future__ import annotations

import sqlite3
from pathlib import Path

from hub_helpers import admin_login, create_account, create_api_key
from fastapi.testclient import TestClient

from hub.config import HubSettings
from hub.main import create_hub_app
from hub.provider import ErrorKind, map_account_status
from hub.redaction import configure_logging, redact_secrets


def test_empty_pool_health_ready_and_chat_503(hub_bundle):
    _app, client, _factory, _settings = hub_bundle
    headers = admin_login(client)
    raw_key, _ = create_api_key(client, headers)

    # Management health is 200 even when pool is empty; readiness is 503.
    health = client.get("/health")
    assert health.status_code == 200
    assert health.json()["status"] == "ok"
    assert health.json()["ready"] is False
    assert health.json()["pool"]["total"] == 0

    ready = client.get("/ready")
    assert ready.status_code == 503
    assert ready.json()["ready"] is False
    assert ready.json()["reason"] == "no_enabled_accounts"

    # OpenAI chat returns 503 (never guest or fake fallback).
    oa = client.post(
        "/v1/chat/completions",
        headers={"Authorization": f"Bearer {raw_key}"},
        json={"model": "gemini-2.5-pro", "messages": [{"role": "user", "content": "hi"}]},
    )
    assert oa.status_code == 503
    assert "error" in oa.json()

    # UI chat also returns 503.
    conv = client.post("/api/chats", headers=headers, json={"title": "空池测试"}).json()["conversation"]
    ui = client.post(
        f"/api/chats/{conv['id']}/messages",
        headers=headers,
        json={"content": "你好", "stream": False},
    )
    assert ui.status_code == 503


def test_initial_setup_hash_csrf_and_login_rate_limiting(tmp_path: Path):
    settings = HubSettings(
        data_dir=tmp_path / "data",
        master_key="master-key-for-auth-tests-12345",
        login_max_attempts=3,
        login_window_seconds=120,
        login_lockout_seconds=120,
    )
    app = create_hub_app(settings=settings)
    with TestClient(app, raise_server_exceptions=False) as client:
        assert client.get("/api/auth/status").json()["initialized"] is False
        assert client.get("/api/admin/accounts").status_code == 401

        # One-time setup works once and hashes password in SQLite.
        setup = client.post("/api/auth/setup", json={"password": "StrongPassword!123"})
        assert setup.status_code == 201
        csrf = setup.json()["csrf_token"]
        assert client.post("/api/auth/setup", json={"password": "AnotherPassword!123"}).status_code == 409

        conn = sqlite3.connect(str(settings.resolved_db_path))
        stored_hash = conn.execute(
            "SELECT value FROM admin_config WHERE key='admin_password_hash'"
        ).fetchone()[0]
        conn.close()
        assert stored_hash.startswith("scrypt$")
        assert "StrongPassword!123" not in stored_hash

        # CSRF required on state-changing admin routes.
        no_csrf = client.post("/api/chats", json={"title": "no csrf"})
        assert no_csrf.status_code == 403
        bad_csrf = client.post("/api/chats", headers={"X-CSRF-Token": "wrong"}, json={"title": "bad"})
        assert bad_csrf.status_code == 403

        # Logout clears session.
        assert client.post("/api/auth/logout", headers={"X-CSRF-Token": csrf}).status_code == 200
        assert client.get("/api/admin/accounts").status_code == 401

        # Rate-limiting locks out after 3 bad attempts, returning 429 + Retry-After.
        assert client.post("/api/auth/login", json={"password": "wrong"}).status_code == 401
        assert client.post("/api/auth/login", json={"password": "wrong"}).status_code == 401
        third = client.post("/api/auth/login", json={"password": "wrong"})
        assert third.status_code == 429
        assert "Retry-After" in third.headers

        # Even valid password is blocked during lockout.
        locked = client.post("/api/auth/login", json={"password": "StrongPassword!123"})
        assert locked.status_code == 429


def test_cookie_encryption_masking_and_secret_redaction(hub_bundle):
    app, client, _factory, settings = hub_bundle
    headers = admin_login(client)

    raw_psid = "g.a000SECRET_PSID_VALUE_999988887777"
    raw_ts = "ts_SECRET_PSIDTS_VALUE_11112222"
    proxy_secret = "http://proxyuser:proxypass@127.0.0.1:8888"

    acc = create_account(
        client,
        headers,
        account_id="acc_masked",
        label="主账号",
        psid=raw_psid,
        psidts=raw_ts,
        proxy=proxy_secret,
    )
    assert raw_psid not in str(acc)
    assert raw_ts not in str(acc)
    assert "proxypass" not in str(acc)
    assert acc["proxy_masked"] == "http://***:***@127.0.0.1:8888"
    assert "encrypted_cookies" not in acc

    # Verify SQLite stores ciphertext only.
    conn = sqlite3.connect(str(settings.resolved_db_path))
    row = conn.execute(
        "SELECT encrypted_cookies, cookie_preview FROM accounts WHERE id='acc_masked'"
    ).fetchone()
    conn.close()
    assert row[0].startswith("v1:")
    assert raw_psid not in row[0]
    assert raw_ts not in row[0]
    assert raw_psid not in row[1]

    # Missing __Secure-1PSID rejected without echoing invalid input.
    bad_val = "SID=bad_unauthenticated_cookie_secret_xyz"
    bad_resp = client.post(
        "/api/admin/accounts",
        headers=headers,
        json={"label": "bad", "cookies": bad_val},
    )
    assert bad_resp.status_code == 400
    assert "bad_unauthenticated_cookie_secret_xyz" not in bad_resp.text

    # Redaction helper scrubs cookies, keys, bearer, and proxy passwords.
    scrubbed = redact_secrets(
        f"Err __Secure-1PSID={raw_psid}; Bearer ghub_abcDEF123456; {proxy_secret}"
    )
    assert raw_psid not in scrubbed
    assert "ghub_abcDEF123456" not in scrubbed
    assert "proxypass" not in scrubbed


def test_account_crud_probe_and_api_key_auth_isolation(hub_bundle):
    _app, client, factory, settings = hub_bundle
    headers = admin_login(client)

    # Create + probe
    create_account(client, headers, account_id="acc_1", label="一号", weight=2, max_concurrency=3)
    factory.script_for("acc_1").models = ["gemini-2.5-pro", "gemini-2.5-flash"]

    probe = client.post("/api/admin/accounts/acc_1/probe", headers=headers)
    assert probe.status_code == 200
    assert probe.json()["probe"]["healthy"] is True
    assert probe.json()["account"]["status"] == "healthy"
    assert probe.json()["account"]["available_models"] == ["gemini-2.5-pro", "gemini-2.5-flash"]
    assert client.get("/ready").status_code == 200

    # API key creation + hash storage + revocation + auth separation
    raw_key, key_rec = create_api_key(client, headers, name="cli-key")
    assert raw_key.startswith("ghub_")

    conn = sqlite3.connect(str(settings.resolved_db_path))
    stored_key_hash = conn.execute(
        "SELECT key_hash FROM api_keys WHERE id = ?", (key_rec["id"],)
    ).fetchone()[0]
    conn.close()
    assert raw_key not in stored_key_hash and len(stored_key_hash) == 64

    # /v1/models requires API key (session cookie alone is NOT accepted; API key cannot hit /api/admin)
    assert client.get("/v1/models").status_code == 401
    assert client.get("/v1/models", headers={"Authorization": "Bearer wrong"}).status_code == 401

    models_ok = client.get("/v1/models", headers={"Authorization": f"Bearer {raw_key}"})
    assert models_ok.status_code == 200
    assert [m["id"] for m in models_ok.json()["data"]] == ["gemini-2.5-pro", "gemini-2.5-flash"]

    # Revoking API key immediately blocks /v1/*
    rev = client.post(f"/api/admin/keys/{key_rec['id']}/revoke", headers=headers)
    assert rev.status_code == 200
    assert rev.json()["record"]["active"] is False
    assert client.get("/v1/models", headers={"Authorization": f"Bearer {raw_key}"}).status_code == 401

    # API key cannot access admin endpoints even without session cookie
    client.post("/api/auth/logout", headers=headers)
    assert client.get("/api/admin/accounts", headers={"Authorization": f"Bearer {raw_key}"}).status_code == 401


def test_tos_pending_is_blocked_as_auth_error_and_loguru_redacts(capfd):
    import sys
    from gemini_webapi.constants import AccountStatus
    from loguru import logger

    for st in (AccountStatus.TOS_PENDING, AccountStatus.TOS_OUT_OF_DATE, AccountStatus.UNAUTHENTICATED):
        healthy, label, kind = map_account_status(st)
        assert not healthy
        assert label == "auth_error"
        assert kind == ErrorKind.AUTH

    configure_logging("INFO")
    try:
        logger.info("Leaky cookie __Secure-1PSID=very_secret_cookie_val and token ghub_abc123456789")
    finally:
        logger.remove()
        logger.add(sys.stderr)

    err = capfd.readouterr().err
    assert "very_secret_cookie_val" not in err
    assert "ghub_abc123456789" not in err
    assert "[REDACTED]" in err


def test_validation_error_never_echoes_raw_input_or_malformed_body(hub_bundle):
    _app, client, _factory, _settings = hub_bundle
    headers = admin_login(client)
    raw_key, _ = create_api_key(client, headers)

    # 1) Typed list instead of string for secure_1psid
    bad_cred = client.post(
        "/api/admin/accounts",
        headers=headers,
        json={"label": "validation", "secure_1psid": ["SYNTHETIC_CREDENTIAL_MUST_NOT_ECHO"]},
    )
    assert bad_cred.status_code == 400
    assert "SYNTHETIC_CREDENTIAL_MUST_NOT_ECHO" not in bad_cred.text
    assert "body.secure_1psid" in bad_cred.text

    # 2) Malformed JSON body carrying cookie secret
    malformed = client.post(
        "/api/admin/accounts",
        headers={**headers, "Content-Type": "application/json"},
        content=b'{"label":"x","cookies":"__Secure-1PSID=MALFORMED_COOKIE_MUST_NOT_ECHO"',
    )
    assert malformed.status_code == 400
    assert "MALFORMED_COOKIE_MUST_NOT_ECHO" not in malformed.text

    # 3) Login validation with raw password input
    bad_login = client.post("/api/auth/login", json={"password": ["RAW_PASS_MUST_NOT_ECHO"]})
    assert bad_login.status_code == 400
    assert "RAW_PASS_MUST_NOT_ECHO" not in bad_login.text

    # 4) OpenAI endpoint validation error uses OpenAI envelope without echoing message input
    bad_oa = client.post(
        "/v1/chat/completions",
        headers={"Authorization": f"Bearer {raw_key}"},
        json={"model": 123, "messages": [{"role": "user", "content": "RAW_PROMPT_MUST_NOT_ECHO"}]},
    )
    assert bad_oa.status_code == 400
    assert "RAW_PROMPT_MUST_NOT_ECHO" not in bad_oa.text
    assert "error" in bad_oa.json()
