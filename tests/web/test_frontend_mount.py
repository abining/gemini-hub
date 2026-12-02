"""Tests for `hub/frontend.py`, CSP/security headers, asset allowlist, and SPA-API boundaries."""

from __future__ import annotations

import json
import re
from pathlib import Path

from hub.frontend import _ALLOWED_ASSETS, mount_frontend

REPO_ROOT = Path(__file__).resolve().parent.parent.parent
WEB_DIR = REPO_ROOT / "web"


def test_vendor_bundles_and_licenses_present():
    required = [
        WEB_DIR / "vendor" / "dompurify" / "purify.min.js",
        WEB_DIR / "vendor" / "dompurify" / "LICENSE",
        WEB_DIR / "vendor" / "dompurify" / "LICENSE-MPL",
        WEB_DIR / "vendor" / "marked" / "marked.umd.js",
        WEB_DIR / "vendor" / "marked" / "LICENSE",
    ]
    for path in required:
        assert path.is_file(), f"Missing vendored file: {path}"
        assert path.stat().st_size > 0, f"Empty vendored file: {path}"


def test_static_html_and_js_security_invariants():
    html = (WEB_DIR / "index.html").read_text(encoding="utf-8")

    # No external CDN URLs in src/href/action, no inline <style>, no inline <script> code, no style= or on*= handlers
    assert not re.search(r'\b(?:src|href|action)\s*=\s*["\']?\s*(?:https?:)?//', html, re.IGNORECASE)
    assert "<style" not in html.lower()
    assert not re.search(r"\bstyle\s*=", html, re.IGNORECASE)
    assert not re.search(r"\bon[a-z]+\s*=", html, re.IGNORECASE)

    # Every <script> tag must have src= and empty body
    for match in re.finditer(r"<script\b([^>]*)>(.*?)</script>", html, re.IGNORECASE | re.DOTALL):
        attrs, body = match.group(1), match.group(2)
        assert "src=" in attrs, f"Inline script without src found: {attrs}"
        assert body.strip() == "", f"Inline script body not allowed: {body}"

    # Verify every document.getElementById("...") in web/assets/*.js matches a real id in index.html
    html_ids = set(re.findall(r'\bid\s*=\s*"([^"]+)"', html))
    for js_file in (WEB_DIR / "assets").glob("*.js"):
        src = js_file.read_text(encoding="utf-8")
        code_only = re.sub(r"//.*?$|/\*.*?\*/", "", src, flags=re.MULTILINE | re.DOTALL)
        assert "localStorage" not in code_only, f"Forbidden localStorage in {js_file.name}"
        assert "sessionStorage" not in code_only, f"Forbidden sessionStorage in {js_file.name}"
        assert "eval(" not in code_only, f"Forbidden eval in {js_file.name}"
        assert "new Function(" not in code_only, f"Forbidden new Function in {js_file.name}"
        for dom_id in re.findall(r'getElementById\(\s*"([^"]+)"\s*\)', src):
            assert dom_id in html_ids, f"{js_file.name} references missing HTML id={dom_id!r}"

    # Verify mobile responsive media query exists in styles.css
    css = (WEB_DIR / "assets" / "styles.css").read_text(encoding="utf-8")
    assert "@media (max-width: 860px)" in css


def test_unauthenticated_shell_accessible_while_api_remains_protected(web_client):
    _app, client = web_client

    # Root serves Chinese HTML shell with security & CSP headers even before login
    res = client.get("/")
    assert res.status_code == 200
    assert "text/html" in res.headers["content-type"]
    assert "Gemini Hub" in res.text
    assert "Content-Security-Policy" in res.headers
    csp = res.headers["Content-Security-Policy"]
    assert "script-src 'self'" in csp
    assert "style-src 'self'" in csp
    assert "object-src 'none'" in csp
    assert "frame-ancestors 'none'" in csp
    assert res.headers.get("X-Content-Type-Options") == "nosniff"
    assert res.headers.get("X-Frame-Options") == "DENY"
    assert res.headers.get("Cache-Control") == "no-store"
    assert res.headers.get("CDN-Cache-Control") == "no-store"
    assert re.search(r'src="/assets/v/[0-9a-f]{12}/app\.js"', res.text)
    assert re.search(r'href="/assets/v/[0-9a-f]{12}/styles\.css"', res.text)

    # Public metadata endpoints work
    status_res = client.get("/api/auth/status")
    assert status_res.status_code == 200
    assert status_res.json() == {"initialized": False, "authenticated": False, "csrf_token": None}

    info_res = client.get("/api/info")
    assert info_res.status_code == 200
    caps = info_res.json()["capabilities"]
    assert caps["streaming"] is True
    assert caps["attachments"] is False
    assert caps["image_generation"] is False

    # Protected API endpoints MUST still return 401
    for protected in (
        "/api/chats",
        "/api/chats/models",
        "/api/admin/accounts",
        "/api/admin/extension/download",
        "/api/admin/extension/files",
        "/api/admin/extension/pairing-tokens",
        "/api/admin/keys",
        "/api/admin/dashboard",
        "/api/admin/logs",
        "/api/admin/settings",
    ):
        r = client.get(protected)
        assert r.status_code == 401, f"Expected 401 on {protected}, got {r.status_code}"

    assert client.post("/api/extension/import", json={}).status_code == 401
    assert 'href="/api/admin/extension/download"' in res.text


def test_asset_allowlist_traversal_and_api_404_not_swallowed(web_client):
    app, client = web_client

    home = client.get("/")
    ver_match = re.search(r'src="/assets/v/([0-9a-f]{12})/app\.js"', home.text)
    assert ver_match is not None
    asset_version = ver_match.group(1)

    # All allowlisted assets resolve 200 with security headers (both versioned and legacy unversioned)
    for asset_path, (_rel, expected_mime) in _ALLOWED_ASSETS.items():
        rv = client.get(f"/assets/v/{asset_version}/{asset_path}")
        assert rv.status_code == 200, f"Versioned asset failed: {asset_path}"
        assert expected_mime.split(";")[0] in rv.headers["content-type"]
        assert rv.headers.get("X-Content-Type-Options") == "nosniff"
        assert "Content-Security-Policy" in rv.headers
        assert "immutable" in rv.headers.get("Cache-Control", "")

        r = client.get(f"/assets/{asset_path}")
        assert r.status_code == 200, f"Allowlisted asset failed: {asset_path}"
        assert expected_mime.split(";")[0] in r.headers["content-type"]
        assert r.headers.get("X-Content-Type-Options") == "nosniff"
        assert "Content-Security-Policy" in r.headers
        assert r.headers.get("Cache-Control") == "no-store"
        assert r.headers.get("CDN-Cache-Control") == "no-store"

    # Traversal, stale/invalid version tags, and non-allowlisted paths MUST return 404
    for bad_path in (
        "/assets/../hub/db.py",
        "/assets/%2e%2e/hub/main.py",
        f"/assets/v/{asset_version}/../hub/db.py",
        f"/assets/v/{asset_version}/index.html",
        f"/assets/v/{asset_version}/does-not-exist.js",
        "/assets/v/000000000000/admin.js",
        "/assets/v/not-a-hash/admin.js",
        "/assets/index.html",
        "/assets/vendor/dompurify/LICENSE",
        "/assets/does-not-exist.js",
        "/index.html",
    ):
        r = client.get(bad_path)
        assert r.status_code == 404, f"Expected 404 on {bad_path}, got {r.status_code}"
        if bad_path.startswith("/assets/v/"):
            assert r.headers.get("Cache-Control") == "no-store"

    # Unknown API & OpenAI endpoints MUST NOT be swallowed by frontend
    for api_404 in ("/api/nonexistent", "/api/admin/nonexistent", "/v1/nonexistent"):
        r = client.get(api_404)
        assert r.status_code == 404
        body = r.json()
        assert "error" in body

    # Calling mount_frontend(app) a second time is idempotent
    mount_frontend(app)
    assert client.get("/").status_code == 200


def test_end_to_end_setup_admin_chat_sse_and_logout_with_frontend_mounted(web_client):
    _app, client = web_client

    # 1. One-time setup
    setup = client.post("/api/auth/setup", json={"password": "StrongPassword#123"})
    assert setup.status_code == 201
    csrf = setup.json()["csrf_token"]
    headers = {"X-CSRF-Token": csrf}

    # 2. Empty pool guidance check
    models_empty = client.get("/api/chats/models")
    assert models_empty.status_code == 200
    assert models_empty.json()["ready"] is False
    assert models_empty.json()["models"] == []

    # 3. Create and probe account
    acc_res = client.post(
        "/api/admin/accounts",
        headers=headers,
        json={"id": "acc_demo", "label": "演示账号", "secure_1psid": "SYNTHETIC_PSID_VALUE_123456"},
    )
    assert acc_res.status_code == 201
    assert "SYNTHETIC_PSID_VALUE_123456" not in acc_res.text

    probe_res = client.post("/api/admin/accounts/acc_demo/probe", headers=headers)
    assert probe_res.status_code == 200
    assert probe_res.json()["probe"]["healthy"] is True

    # 4. API key one-time return & revoke
    key_res = client.post(
        "/api/admin/keys",
        headers=headers,
        json={"name": "测试Key", "scopes": ["chat", "models"]},
    )
    assert key_res.status_code == 201
    raw_key = key_res.json()["key"]
    key_id = key_res.json()["record"]["id"]
    assert raw_key.startswith("ghub_")

    listed_keys = client.get("/api/admin/keys")
    assert listed_keys.status_code == 200
    assert raw_key not in listed_keys.text

    rev_res = client.post(f"/api/admin/keys/{key_id}/revoke", headers=headers)
    assert rev_res.status_code == 200
    assert rev_res.json()["record"]["active"] is False

    # 5. Create conversation, stream SSE reply, verify events
    conv_res = client.post("/api/chats", headers=headers, json={"title": "新对话", "model": "gemini-2.5-pro"})
    assert conv_res.status_code == 201
    cid = conv_res.json()["conversation"]["id"]

    with client.stream(
        "POST",
        f"/api/chats/{cid}/messages",
        headers=headers,
        json={"content": "你好", "stream": True},
    ) as stream_res:
        assert stream_res.status_code == 200
        raw_sse = "".join(stream_res.iter_text())

    assert "event: meta" in raw_sse
    assert "event: thought" in raw_sse
    assert "event: delta" in raw_sse
    assert "event: done" in raw_sse

    # 6. Export MD & JSON
    md_res = client.get(f"/api/chats/{cid}/export?format=md")
    assert md_res.status_code == 200
    assert "你好，世界" in md_res.text

    json_res = client.get(f"/api/chats/{cid}/export?format=json")
    assert json_res.status_code == 200
    parsed = json.loads(json_res.text)
    assert parsed["conversation"]["id"] == cid

    # 7. Dashboard & Logs & Runtime Settings & Password Change
    dash = client.get("/api/admin/dashboard")
    assert dash.status_code == 200
    assert dash.json()["pool"]["ready"] is True

    logs = client.get("/api/admin/logs?limit=10&offset=0")
    assert logs.status_code == 200
    assert len(logs.json()["logs"]) >= 1

    patch_settings = client.patch(
        "/api/admin/settings",
        headers=headers,
        json={"default_model": "gemini-2.5-pro", "strict_affinity": True},
    )
    assert patch_settings.status_code == 200
    assert patch_settings.json()["settings"]["default_model"] == "gemini-2.5-pro"

    # Rename, pin, reset_session message, and delete conversation
    patched_chat = client.patch(
        f"/api/chats/{cid}",
        headers=headers,
        json={"title": "置顶后的对话", "pinned": True},
    )
    assert patched_chat.status_code == 200
    assert patched_chat.json()["conversation"]["pinned"] is True

    reset_turn = client.post(
        f"/api/chats/{cid}/messages",
        headers=headers,
        json={"content": "重置会话测试", "stream": False, "reset_session": True},
    )
    assert reset_turn.status_code == 200
    assert "Echo" in reset_turn.json()["assistant_message"]["content"]

    del_chat = client.delete(f"/api/chats/{cid}", headers=headers)
    assert del_chat.status_code == 200

    pw_change = client.post(
        "/api/auth/password",
        headers=headers,
        json={"current_password": "StrongPassword#123", "new_password": "NewStrongPassword#456"},
    )
    assert pw_change.status_code == 200

    # 8. Logout invalidates session and new password works
    logout_res = client.post("/api/auth/logout", headers=headers)
    assert logout_res.status_code == 200
    assert client.get("/api/chats").status_code == 401

    relogin = client.post("/api/auth/login", json={"password": "NewStrongPassword#456"})
    assert relogin.status_code == 200
    assert relogin.json()["authenticated"] is True


def test_missing_web_dir_returns_404_cleanly(tmp_path: Path):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    dummy = FastAPI()
    mount_frontend(dummy, web_dir=tmp_path / "missing_web")
    with TestClient(dummy) as client:
        assert client.get("/").status_code == 404
        assert client.get("/assets/app.js").status_code == 404
        assert client.get("/assets/v/000000000000/app.js").status_code == 404


def test_asset_version_rotates_on_js_change_and_rejects_stale_hash(tmp_path: Path):
    import shutil
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    web_copy = tmp_path / "web"
    shutil.copytree(WEB_DIR, web_copy)
    app = FastAPI()
    mount_frontend(app, web_dir=web_copy)

    with TestClient(app) as client:
        res1 = client.get("/")
        assert res1.status_code == 200
        m1 = re.search(r'src="/assets/v/([0-9a-f]{12})/app\.js"', res1.text)
        assert m1 is not None
        ver1 = m1.group(1)
        assert client.get(f"/assets/v/{ver1}/admin.js").status_code == 200

        # Simulate deployment modifying admin.js only
        admin_js = web_copy / "assets" / "admin.js"
        admin_js.write_text(admin_js.read_text(encoding="utf-8") + "\n// updated-build\n", encoding="utf-8")

        res2 = client.get("/")
        assert res2.status_code == 200
        m2 = re.search(r'src="/assets/v/([0-9a-f]{12})/app\.js"', res2.text)
        assert m2 is not None
        ver2 = m2.group(1)
        assert ver2 != ver1
        assert client.get(f"/assets/v/{ver2}/admin.js").status_code == 200
        # Old version hash MUST fail-closed with 404 so stale/mismatched assets cannot mix
        stale = client.get(f"/assets/v/{ver1}/admin.js")
        assert stale.status_code == 404
        assert stale.headers.get("Cache-Control") == "no-store"
