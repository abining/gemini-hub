"""Security, atomicity, cookie whitelist, and multi-account scheduler tests for extension pairing."""

from __future__ import annotations

import sqlite3
import threading
from concurrent.futures import ThreadPoolExecutor

import pytest
from hub_helpers import admin_login, create_account, create_api_key

import hub.db as hub_db_mod
from hub.db import HubDatabase, PairingTokenError
from hub.redaction import redact_secrets
from hub.security import PAIRING_TOKEN_PREFIX, PAIRING_TOKEN_TTL_SECONDS


def test_pairing_token_auth_csrf_digest_storage_and_redaction(hub_bundle):
    _app, client, _factory, settings = hub_bundle

    # Unauthenticated requests fail closed
    assert client.get("/api/admin/extension/download").status_code == 401
    assert client.get("/api/admin/extension/files").status_code == 401
    assert client.get("/api/admin/extension/pairing-tokens").status_code == 401
    assert client.post("/api/admin/extension/pairing-tokens", json={}).status_code == 401
    assert client.delete("/api/admin/extension/pairing-tokens/pair_none").status_code == 401

    headers = admin_login(client)
    raw_api_key, _ = create_api_key(client, headers, name="non-pairing-key")

    # Ordinary API key MUST NOT access admin extension routes when not logged in
    client.post("/api/auth/logout", headers=headers)
    api_headers = {"Authorization": f"Bearer {raw_api_key}"}
    assert client.get("/api/admin/extension/download", headers=api_headers).status_code == 401
    assert client.post("/api/admin/extension/pairing-tokens", headers=api_headers, json={}).status_code == 401

    headers = admin_login(client)
    # CSRF required on state-changing pairing token endpoints
    assert client.post("/api/admin/extension/pairing-tokens", json={}).status_code == 403
    assert (
        client.post(
            "/api/admin/extension/pairing-tokens",
            headers={"X-CSRF-Token": "wrong-csrf"},
            json={},
        ).status_code
        == 403
    )

    # Binding nonexistent account fails with 404
    missing_acc = client.post(
        "/api/admin/extension/pairing-tokens",
        headers=headers,
        json={"account_id": "acc_does_not_exist"},
    )
    assert missing_acc.status_code == 404

    # Create a 5-minute pairing token for a new disabled account
    created = client.post(
        "/api/admin/extension/pairing-tokens",
        headers=headers,
        json={"label": "合成测试导入"},
    )
    assert created.status_code == 201
    body = created.json()
    raw_token = body["pairing_token"]
    tok_meta = body["token"]
    assert raw_token.startswith(PAIRING_TOKEN_PREFIX)
    assert body["ttl_seconds"] == PAIRING_TOKEN_TTL_SECONDS == 300
    assert tok_meta["mode"] == "create_disabled"
    assert tok_meta["account_id"] is None
    assert tok_meta["label"] == "合成测试导入"
    assert abs((tok_meta["expires_at"] - tok_meta["created_at"]) - 300.0) < 1e-6

    # SQLite stores ONLY SHA-256 digest, never raw token
    conn = sqlite3.connect(str(settings.resolved_db_path))
    row = conn.execute(
        "SELECT token_hash FROM extension_pairing_tokens WHERE id = ?",
        (tok_meta["id"],),
    ).fetchone()
    conn.close()
    assert row is not None
    assert len(row[0]) == 64
    assert raw_token not in row[0]

    # Active token list exposes metadata only, never token_hash or raw pairing token
    listed = client.get("/api/admin/extension/pairing-tokens")
    assert listed.status_code == 200
    assert len(listed.json()["tokens"]) == 1
    assert raw_token not in listed.text
    assert row[0] not in listed.text

    # Redaction scrubs pairing tokens
    scrubbed = redact_secrets(f"Authorization: Bearer {raw_token} leaked={raw_token}")
    assert raw_token not in scrubbed

    # CSRF required on delete, and valid revoke removes active token
    assert client.delete(f"/api/admin/extension/pairing-tokens/{tok_meta['id']}").status_code == 403
    rev = client.delete(f"/api/admin/extension/pairing-tokens/{tok_meta['id']}", headers=headers)
    assert rev.status_code == 200
    assert client.get("/api/admin/extension/pairing-tokens").json()["tokens"] == []

    # Revoked token cannot import
    imp = client.post(
        "/api/extension/import",
        headers={"Authorization": f"Bearer {raw_token}"},
        json={"cookies": {"__Secure-1PSID": "SYNTHETIC_PSID_AFTER_REVOKE"}},
    )
    assert imp.status_code == 401


def test_import_endpoint_auth_isolation_and_strict_cors(hub_bundle):
    _app, client, _factory, _settings = hub_bundle
    headers = admin_login(client)
    raw_api_key, _ = create_api_key(client, headers, name="openai-key")

    payload = {"cookies": {"__Secure-1PSID": "SYNTHETIC_PSID_AUTH_ISOLATION"}}

    # 1. Missing auth -> 401
    assert client.post("/api/extension/import", json=payload).status_code == 401

    # 2. Admin session cookie + CSRF header WITHOUT pairing bearer -> 401
    assert client.post("/api/extension/import", headers=headers, json=payload).status_code == 401

    # 3. Ordinary OpenAI API key -> 401 (even if admin cookie is also present)
    assert (
        client.post(
            "/api/extension/import",
            headers={"Authorization": f"Bearer {raw_api_key}", **headers},
            json=payload,
        ).status_code
        == 401
    )

    # 4. Unauthenticated malformed/disallowed body -> 401 (never 400 oracle)
    assert (
        client.post(
            "/api/extension/import",
            headers={"Content-Type": "application/json"},
            content=b"{malformed_json",
        ).status_code
        == 401
    )

    # 5. Strict CORS: untrusted web origins rejected on OPTIONS & never granted ACAO on POST or admin
    bad_opt = client.options(
        "/api/extension/import",
        headers={"Origin": "https://evil.example.com"},
    )
    assert bad_opt.status_code == 403
    assert "access-control-allow-origin" not in bad_opt.headers

    bad_post = client.post(
        "/api/extension/import",
        headers={"Origin": "https://evil.example.com", "Authorization": "Bearer bogus"},
        json=payload,
    )
    assert bad_post.status_code == 401
    assert "access-control-allow-origin" not in bad_post.headers

    ext_origin = "chrome-extension://" + ("a" * 32)
    ok_opt = client.options("/api/extension/import", headers={"Origin": ext_origin})
    assert ok_opt.status_code == 204
    assert ok_opt.headers.get("access-control-allow-origin") == ext_origin
    assert "access-control-allow-credentials" not in ok_opt.headers

    # Admin routes NEVER emit CORS headers even for extension origins
    admin_get = client.get("/api/admin/accounts", headers={"Origin": ext_origin})
    assert admin_get.status_code == 200
    assert "access-control-allow-origin" not in admin_get.headers


def test_pairing_token_expiry_single_use_and_atomic_concurrency(hub_bundle, monkeypatch):
    app, client, _factory, settings = hub_bundle
    headers = admin_login(client)

    # 1. Expired pairing token fails closed
    base_now = 1_700_000_000.0
    monkeypatch.setattr(hub_db_mod.time, "time", lambda: base_now)
    exp_tok = client.post(
        "/api/admin/extension/pairing-tokens",
        headers=headers,
        json={"label": "expired-test"},
    ).json()["pairing_token"]

    monkeypatch.setattr(hub_db_mod.time, "time", lambda: base_now + PAIRING_TOKEN_TTL_SECONDS + 1.0)
    expired_res = client.post(
        "/api/extension/import",
        headers={"Authorization": f"Bearer {exp_tok}"},
        json={"cookies": {"__Secure-1PSID": "SYNTHETIC_PSID_EXPIRED"}},
    )
    assert expired_res.status_code == 401
    assert client.get("/api/admin/accounts").json()["accounts"] == []

    # 2. Concurrent replay against a single valid pairing token allows strictly ONE winner
    monkeypatch.setattr(hub_db_mod.time, "time", lambda: base_now)
    race_tok = client.post(
        "/api/admin/extension/pairing-tokens",
        headers=headers,
        json={"label": "并发测试"},
    ).json()["pairing_token"]

    def _attempt(idx: int) -> int:
        r = client.post(
            "/api/extension/import",
            headers={"Authorization": f"Bearer {race_tok}"},
            json={
                "cookies": {
                    "__Secure-1PSID": f"SYNTHETIC_PSID_RACE_{idx}====",
                    "__Secure-1PSIDTS": f"SYNTHETIC_TS_{idx}",
                }
            },
        )
        return r.status_code

    with ThreadPoolExecutor(max_workers=8) as pool:
        statuses = list(pool.map(_attempt, range(8)))

    assert statuses.count(200) == 1
    assert statuses.count(401) == 7
    accounts = client.get("/api/admin/accounts").json()["accounts"]
    assert len(accounts) == 1
    assert accounts[0]["enabled"] is False
    assert accounts[0]["status"] == "disabled"

    # 3. Direct DB transaction rollback check when encryption fails mid-redemption
    tok2 = client.post(
        "/api/admin/extension/pairing-tokens",
        headers=headers,
        json={"label": "rollback-test"},
    ).json()["pairing_token"]

    class _FailingCrypto:
        def encrypt(self, _plaintext: str, aad: str) -> str:
            raise RuntimeError("simulated encryption failure")

    with pytest.raises(RuntimeError, match="simulated encryption failure"):
        app.state.db.redeem_pairing_token_and_upsert_account(
            raw_token=tok2,
            cookie_header="__Secure-1PSID=SYNTHETIC_ROLLBACK",
            psid="SYNTHETIC_ROLLBACK",
            has_psidts=False,
            fingerprint="deadbeef12345678",
            crypto=_FailingCrypto(),
            now=base_now,
        )

    # Token must remain unused and account count unchanged
    assert app.state.db.verify_pairing_token_active(tok2, now=base_now) is not None
    assert len(client.get("/api/admin/accounts").json()["accounts"]) == 1

    # Consume tok2 cleanly afterwards to verify no stuck lock
    ok_after = client.post(
        "/api/extension/import",
        headers={"Authorization": f"Bearer {tok2}"},
        json={"cookies": {"__Secure-1PSID": "SYNTHETIC_AFTER_ROLLBACK"}},
    )
    assert ok_after.status_code == 200
    assert len(client.get("/api/admin/accounts").json()["accounts"]) == 2


def test_pairing_token_multi_connection_sqlite_concurrency_atomicity(hub_bundle):
    app, client, _factory, settings = hub_bundle
    headers = admin_login(client)
    tok = client.post(
        "/api/admin/extension/pairing-tokens",
        headers=headers,
        json={"label": "多连接并发测试"},
    ).json()["pairing_token"]

    worker_count = 8
    barrier = threading.Barrier(worker_count)

    def _separate_conn_attempt(idx: int) -> str:
        conn_db = HubDatabase(settings.resolved_db_path)
        try:
            barrier.wait(timeout=5.0)
            acc, _mode = conn_db.redeem_pairing_token_and_upsert_account(
                raw_token=tok,
                cookie_header=f"__Secure-1PSID=SYNTHETIC_CONN_RACE_{idx}",
                psid=f"SYNTHETIC_CONN_RACE_{idx}",
                has_psidts=False,
                fingerprint=f"fp_{idx:013d}",
                crypto=app.state.crypto,
            )
            return acc.id
        except PairingTokenError:
            return "rejected"
        finally:
            conn_db.close()

    with ThreadPoolExecutor(max_workers=worker_count) as pool:
        results = list(pool.map(_separate_conn_attempt, range(worker_count)))

    winners = [r for r in results if r != "rejected"]
    assert len(winners) == 1
    assert results.count("rejected") == worker_count - 1
    accounts = client.get("/api/admin/accounts").json()["accounts"]
    assert len(accounts) == 1
    assert accounts[0]["id"] == winners[0]
    assert accounts[0]["enabled"] is False
    assert accounts[0]["status"] == "disabled"


def test_extension_import_cookie_whitelist_and_no_secret_echoes(hub_bundle):
    _app, client, _factory, _settings = hub_bundle
    headers = admin_login(client)
    tok = client.post("/api/admin/extension/pairing-tokens", headers=headers, json={}).json()["pairing_token"]

    # Reject disallowed cookie names without echoing secret cookie name/value
    disallowed_secret = "SYNTHETIC_SID_SECRET_DO_NOT_ECHO_999"
    bad_extra = client.post(
        "/api/extension/import",
        headers={"Authorization": f"Bearer {tok}"},
        json={
            "cookies": {
                "__Secure-1PSID": "SYNTHETIC_VALID_1PSID",
                "SID": disallowed_secret,
            }
        },
    )
    assert bad_extra.status_code == 400
    assert disallowed_secret not in bad_extra.text
    assert tok not in bad_extra.text

    # Reject missing __Secure-1PSID without echoing __Secure-1PSIDTS secret
    ts_only_secret = "SYNTHETIC_1PSIDTS_SECRET_DO_NOT_ECHO"
    missing_psid = client.post(
        "/api/extension/import",
        headers={"Authorization": f"Bearer {tok}"},
        json={"cookies": {"__Secure-1PSIDTS": ts_only_secret}},
    )
    assert missing_psid.status_code == 400
    assert ts_only_secret not in missing_psid.text

    # Reject unexpected top-level payload keys (e.g. enabled=true injection)
    bad_keys = client.post(
        "/api/extension/import",
        headers={"Authorization": f"Bearer {tok}"},
        json={"cookies": {"__Secure-1PSID": "SYNTHETIC_PSID_NO_INJECT"}, "enabled": True},
    )
    assert bad_keys.status_code == 400
    assert "SYNTHETIC_PSID_NO_INJECT" not in bad_keys.text

    # Reject semicolon/newline injection inside cookie value without echoing secret
    bad_val = "SYNTHETIC_INJECTED_SECRET;evil=1"
    bad_syntax = client.post(
        "/api/extension/import",
        headers={"Authorization": f"Bearer {tok}"},
        json={"cookies": {"__Secure-1PSID": bad_val}},
    )
    assert bad_syntax.status_code == 400
    assert "SYNTHETIC_INJECTED_SECRET" not in bad_syntax.text

    # Reject malformed JSON without echoing secret
    malformed = client.post(
        "/api/extension/import",
        headers={"Authorization": f"Bearer {tok}", "Content-Type": "application/json"},
        content=b'{"cookies":{"__Secure-1PSID":"SYNTHETIC_MALFORMED_SECRET"',
    )
    assert malformed.status_code == 400
    assert "SYNTHETIC_MALFORMED_SECRET" not in malformed.text

    # Valid import with '=' padding in cookie value succeeds (token was not burned by rejected inputs)
    good_psid = "SYNTHETIC_VALID_BASE64_COOKIE=="
    ok = client.post(
        "/api/extension/import",
        headers={"Authorization": f"Bearer {tok}"},
        json={"cookies": {"__Secure-1PSID": good_psid}},
    )
    assert ok.status_code == 200
    assert good_psid not in ok.text
    assert good_psid[:4] not in ok.text
    assert good_psid[-4:] not in ok.text
    assert tok not in ok.text
    ok_json = ok.json()
    assert set(ok_json["account"].keys()) == {"id", "label", "enabled", "status"}
    assert {
        "cookie_preview",
        "cookie_fingerprint",
        "proxy_masked",
        "usage_info",
        "available_models",
        "encrypted_cookies",
        "last_error",
        "weight",
        "max_concurrency",
    }.isdisjoint(ok_json["account"].keys())
    assert ok_json["account"]["enabled"] is False
    assert ok_json["account"]["status"] == "disabled"


def test_new_disabled_accounts_probe_enable_and_multi_account_scheduling(hub_bundle):
    _app, client, factory, settings = hub_bundle
    headers = admin_login(client)
    raw_api_key, _ = create_api_key(client, headers)

    # Import two accounts via pairing tokens
    imported_ids: list[str] = []
    for idx in (1, 2):
        tok = client.post(
            "/api/admin/extension/pairing-tokens",
            headers=headers,
            json={"label": f"扩展账号-{idx}"},
        ).json()["pairing_token"]
        psid = f"SYNTHETIC_MULTI_PSID_{idx}_SECRET"
        res = client.post(
            "/api/extension/import",
            headers={"Authorization": f"Bearer {tok}"},
            json={"cookies": {"__Secure-1PSID": psid, "__Secure-1PSIDTS": f"SYNTHETIC_TS_{idx}"}},
        )
        assert res.status_code == 200
        data = res.json()
        assert data["mode"] == "created_disabled"
        assert data["account"]["enabled"] is False
        assert data["account"]["status"] == "disabled"
        assert psid not in res.text
        imported_ids.append(data["account"]["id"])

    # While disabled, readiness MUST stay 503 and chat must not use them
    assert client.get("/ready").status_code == 503

    # Verify cookies encrypted in SQLite
    conn = sqlite3.connect(str(settings.resolved_db_path))
    for aid in imported_ids:
        enc = conn.execute("SELECT encrypted_cookies FROM accounts WHERE id = ?", (aid,)).fetchone()[0]
        assert enc.startswith("v1:")
        assert "SYNTHETIC_MULTI_PSID" not in enc
    conn.close()

    # Admin enables and probes both accounts -> multi-account scheduler distributes across both
    for aid in imported_ids:
        factory.script_for(aid).models = ["gemini-2.5-pro"]
        en = client.patch(f"/api/admin/accounts/{aid}", headers=headers, json={"enabled": True})
        assert en.status_code == 200
        pr = client.post(f"/api/admin/accounts/{aid}/probe", headers=headers)
        assert pr.status_code == 200
        assert pr.json()["probe"]["healthy"] is True

    assert client.get("/ready").status_code == 200

    for prompt in ("q1", "q2"):
        r = client.post(
            "/v1/chat/completions",
            headers={"Authorization": f"Bearer {raw_api_key}"},
            json={"model": "gemini-2.5-pro", "messages": [{"role": "user", "content": prompt}], "stream": False},
        )
        assert r.status_code == 200

    used_counts = [len(factory.script_for(aid).sent_calls) for aid in imported_ids]
    assert used_counts == [1, 1]


def test_refresh_existing_account_preserves_settings_and_cascades_delete(hub_bundle):
    app, client, factory, _settings = hub_bundle
    headers = admin_login(client)

    # Create enabled account with custom settings and simulate prior auth failure/cooldown
    create_account(
        client,
        headers,
        account_id="acc_refresh_target",
        label="原始保留名称",
        psid="SYNTHETIC_OLD_PSID_111",
        psidts="SYNTHETIC_OLD_TS_111",
        weight=5,
        max_concurrency=4,
        enabled=True,
        proxy="http://puser:ppass@127.0.0.1:8888",
    )
    client.patch(
        "/api/admin/accounts/acc_refresh_target",
        headers=headers,
        json={"impersonate": "chrome120"},
    )
    app.state.db.record_account_failure(
        "acc_refresh_target",
        status_label="auth_error",
        last_error="stale auth error",
        cooldown_until=9999999999.0,
        consecutive_failures=3,
    )

    # Create disabled account to also test preserving disabled state on refresh
    create_account(
        client,
        headers,
        account_id="acc_disabled_target",
        label="保持禁用账号",
        psid="SYNTHETIC_DISABLED_OLD",
        weight=3,
        max_concurrency=2,
        enabled=False,
    )

    # Bind pairing token to acc_refresh_target
    tok_res = client.post(
        "/api/admin/extension/pairing-tokens",
        headers=headers,
        json={"account_id": "acc_refresh_target", "label": "应被忽略的标签"},
    )
    assert tok_res.status_code == 201
    assert tok_res.json()["token"]["mode"] == "refresh_existing"
    refresh_tok = tok_res.json()["pairing_token"]

    imp = client.post(
        "/api/extension/import",
        headers={"Authorization": f"Bearer {refresh_tok}"},
        json={
            "label": "客户端企图覆盖的标签",
            "cookies": {
                "__Secure-1PSID": "SYNTHETIC_NEW_PSID_222",
                "__Secure-1PSIDTS": "SYNTHETIC_NEW_TS_222",
            },
        },
    )
    assert imp.status_code == 200
    body = imp.json()
    assert body["mode"] == "refreshed"
    assert set(body["account"].keys()) == {"id", "label", "enabled", "status"}
    assert body["account"]["id"] == "acc_refresh_target"
    assert body["account"]["label"] == "原始保留名称"
    assert body["account"]["enabled"] is True
    assert body["account"]["status"] == "unknown"

    # Verify full existing settings preserved via authenticated admin endpoint
    acc = client.get("/api/admin/accounts/acc_refresh_target").json()["account"]
    assert acc["id"] == "acc_refresh_target"
    assert acc["label"] == "原始保留名称"
    assert acc["enabled"] is True
    assert acc["weight"] == 5
    assert acc["max_concurrency"] == 4
    assert acc["proxy_masked"] == "http://***:***@127.0.0.1:8888"
    assert acc["impersonate"] == "chrome120"
    assert acc["status"] == "unknown"
    assert acc["cooldown_until"] == 0.0
    assert acc["consecutive_failures"] == 0
    assert acc["last_error"] is None

    # Verify new decrypted cookies are actually stored & used by scheduler
    rec = app.state.db.get_account("acc_refresh_target")
    assert rec is not None
    decrypted = app.state.db.decrypt_account_cookies(rec, app.state.crypto)
    assert decrypted == "__Secure-1PSID=SYNTHETIC_NEW_PSID_222; __Secure-1PSIDTS=SYNTHETIC_NEW_TS_222"

    probe = client.post("/api/admin/accounts/acc_refresh_target/probe", headers=headers)
    assert probe.status_code == 200
    assert factory.script_for("acc_refresh_target").created_clients[-1].cookies == decrypted

    # Refresh disabled account -> stays disabled with original weight/concurrency
    tok_dis = client.post(
        "/api/admin/extension/pairing-tokens",
        headers=headers,
        json={"account_id": "acc_disabled_target"},
    ).json()["pairing_token"]
    imp_dis = client.post(
        "/api/extension/import",
        headers={"Authorization": f"Bearer {tok_dis}"},
        json={"cookies": {"__Secure-1PSID": "SYNTHETIC_DISABLED_NEW"}},
    )
    assert imp_dis.status_code == 200
    assert set(imp_dis.json()["account"].keys()) == {"id", "label", "enabled", "status"}
    assert imp_dis.json()["account"]["enabled"] is False
    assert imp_dis.json()["account"]["status"] == "disabled"
    acc_dis = client.get("/api/admin/accounts/acc_disabled_target").json()["account"]
    assert acc_dis["enabled"] is False
    assert acc_dis["status"] == "disabled"
    assert acc_dis["weight"] == 3
    assert acc_dis["max_concurrency"] == 2

    # Deleting bound account cascades to delete pending pairing token (never creates orphan account)
    tok_orphan = client.post(
        "/api/admin/extension/pairing-tokens",
        headers=headers,
        json={"account_id": "acc_disabled_target"},
    ).json()["pairing_token"]
    assert client.delete("/api/admin/accounts/acc_disabled_target", headers=headers).status_code == 200
    orphan_res = client.post(
        "/api/extension/import",
        headers={"Authorization": f"Bearer {tok_orphan}"},
        json={"cookies": {"__Secure-1PSID": "SYNTHETIC_SHOULD_FAIL"}},
    )
    assert orphan_res.status_code == 401
    assert [a["id"] for a in client.get("/api/admin/accounts").json()["accounts"]] == ["acc_refresh_target"]
