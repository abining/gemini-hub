"""End-to-end OpenAI SSE, UI persistent conversation CRUD/cancel/export, and production safety tests (A04-A06, T013)."""

from __future__ import annotations

import importlib.metadata
import json
from pathlib import Path

from hub_helpers import admin_login, create_account, create_api_key, make_chunks
from fastapi.testclient import TestClient

from hub.config import HubSettings
from hub.main import create_hub_app
from hub.provider import RealProviderFactory


def test_production_app_locks_gemini_webapi_211_and_never_uses_fake_provider(tmp_path: Path):
    assert importlib.metadata.version("gemini-webapi") == "2.1.1"
    settings = HubSettings(
        data_dir=tmp_path / "data",
        master_key="prod-safety-check-master-key-1234",
        admin_password="ProdPassword#123",
    )
    app = create_hub_app(settings=settings)
    assert isinstance(app.state.provider_factory, RealProviderFactory)

    with TestClient(app, raise_server_exceptions=False) as client:
        headers = admin_login(client, "ProdPassword#123")
        raw_key, _ = create_api_key(client, headers)
        assert client.get("/health").status_code == 200
        assert client.get("/ready").status_code == 503
        chat_res = client.post(
            "/v1/chat/completions",
            headers={"Authorization": f"Bearer {raw_key}"},
            json={"model": "gemini-2.5-pro", "messages": [{"role": "user", "content": "hi"}]},
        )
        assert chat_res.status_code == 503


def test_openai_streaming_and_non_streaming_chat_completions(hub_bundle):
    _app, client, factory, _settings = hub_bundle
    headers = admin_login(client)
    raw_key, _ = create_api_key(client, headers)
    create_account(client, headers, account_id="acc_oa", label="OA")

    # Non-streaming with reasoning
    factory.script_for("acc_oa").replies.append(
        make_chunks("你好，", "世界！", thoughts="先思考一下")
    )
    res = client.post(
        "/v1/chat/completions",
        headers={"Authorization": f"Bearer {raw_key}"},
        json={
            "model": "gemini-2.5-pro",
            "messages": [{"role": "user", "content": "打个招呼"}],
            "stream": False,
        },
    )
    assert res.status_code == 200
    body = res.json()
    assert body["object"] == "chat.completion"
    assert body["choices"][0]["message"]["content"] == "你好，世界！"
    assert body["choices"][0]["message"]["reasoning_content"] == "先思考一下"
    assert body["usage"]["total_tokens"] > 0

    # Streaming SSE (with protocol tag suppression via StreamingOutputFilter)
    factory.script_for("acc_oa").replies.append(
        make_chunks("<|im_start|>assistant\n流式", "输出内容", "<|im_end|>")
    )
    with client.stream(
        "POST",
        "/v1/chat/completions",
        headers={"Authorization": f"Bearer {raw_key}"},
        json={
            "model": "gemini-2.5-pro",
            "messages": [{"role": "user", "content": "来一段流式"}],
            "stream": True,
        },
    ) as sresp:
        assert sresp.status_code == 200
        lines = [line for line in sresp.iter_lines() if line.startswith("data: ")]

    assert lines[-1] == "data: [DONE]"
    content_parts = []
    for line in lines[:-1]:
        chunk = json.loads(line.removeprefix("data: "))
        delta = chunk["choices"][0]["delta"]
        if "content" in delta and delta["content"]:
            content_parts.append(delta["content"])
    assert "".join(content_parts) == "流式输出内容"


def test_ui_conversation_crud_streaming_export_and_redacted_logs(hub_bundle):
    _app, client, factory, _settings = hub_bundle
    headers = admin_login(client)
    create_account(client, headers, account_id="acc_ui", label="UI账号")
    client.post("/api/admin/accounts/acc_ui/probe", headers=headers)

    # List models for UI
    models_res = client.get("/api/chats/models", headers=headers)
    assert models_res.status_code == 200
    assert models_res.json()["ready"] is True
    assert "gemini-2.5-pro" in models_res.json()["models"]

    # Create conversation
    created = client.post(
        "/api/chats",
        headers=headers,
        json={"title": "新对话", "model": "gemini-2.5-pro"},
    )
    assert created.status_code == 201
    cid = created.json()["conversation"]["id"]

    # Send streaming message
    factory.script_for("acc_ui").replies.append(
        make_chunks("第一段", "回答", thoughts="思考片段")
    )
    with client.stream(
        "POST",
        f"/api/chats/{cid}/messages",
        headers=headers,
        json={"content": "请总结一下", "stream": True},
    ) as stream_res:
        assert stream_res.status_code == 200
        raw_sse = "".join(stream_res.iter_text())

    assert "event: meta" in raw_sse
    assert "event: thought" in raw_sse
    assert "event: delta" in raw_sse
    assert "event: done" in raw_sse
    assert "第一段" in raw_sse and "回答" in raw_sse

    # Verify history persisted & auto-titled
    detail = client.get(f"/api/chats/{cid}", headers=headers)
    assert detail.status_code == 200
    assert detail.json()["conversation"]["title"] == "请总结一下"
    msgs = detail.json()["messages"]
    assert [m["role"] for m in msgs] == ["user", "assistant"]
    assert msgs[1]["content"] == "第一段回答"
    assert msgs[1]["thoughts"] == "思考片段"

    # Rename & pin
    patched = client.patch(
        f"/api/chats/{cid}",
        headers=headers,
        json={"title": "工作总结", "pinned": True},
    )
    assert patched.status_code == 200
    assert patched.json()["conversation"]["title"] == "工作总结"
    assert patched.json()["conversation"]["pinned"] is True

    # Export Markdown & JSON
    md_export = client.get(f"/api/chats/{cid}/export?format=md", headers=headers)
    assert md_export.status_code == 200
    assert "# 工作总结" in md_export.text and "第一段回答" in md_export.text
    json_export = client.get(f"/api/chats/{cid}/export?format=json", headers=headers)
    assert json_export.status_code == 200
    assert json_export.json()["conversation"]["title"] == "工作总结"

    # Dashboard & redacted logs check (no raw prompt text or cookies in logs)
    dash = client.get("/api/admin/dashboard", headers=headers)
    assert dash.status_code == 200
    assert dash.json()["metrics"]["ok"] >= 1

    logs = client.get("/api/admin/logs", headers=headers)
    assert logs.status_code == 200
    logs_str = json.dumps(logs.json(), ensure_ascii=False)
    assert "请总结一下" not in logs_str
    assert "g.a000TESTPSID1234567890" not in logs_str

    # Delete local conversation — MUST NEVER call Google history deletion!
    deleted = client.delete(f"/api/chats/{cid}", headers=headers)
    assert deleted.status_code == 200
    assert client.get(f"/api/chats/{cid}", headers=headers).status_code == 404
    assert factory.script_for("acc_ui").delete_chat_calls == 0


def test_ui_chat_cancel_endpoint_stops_stream_and_releases_lease(hub_bundle):
    import asyncio
    import socket
    import threading
    import httpx2
    import uvicorn

    app, client, factory, _settings = hub_bundle
    headers = admin_login(client)
    create_account(client, headers, account_id="acc_cancel_ui", label="CancelUI", max_concurrency=1)
    conv = client.post("/api/chats", headers=headers, json={"title": "取消测试"}).json()["conversation"]
    cid = conv["id"]

    factory.script_for("acc_cancel_ui").chunk_delay = 0.4
    factory.script_for("acc_cancel_ui").replies.append(
        make_chunks("第一", "第二", "第三", "第四", "第五")
    )

    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()

    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()

    async def _run_cancel():
        while not server.started:
            await asyncio.sleep(0.02)

        async with httpx2.AsyncClient(base_url=f"http://127.0.0.1:{port}", timeout=5.0) as ac:
            login_res = await ac.post("/api/auth/login", json={"password": "AdminPassword#123"})
            csrf_hdr = {"X-CSRF-Token": login_res.json()["csrf_token"]}
            received = []

            async with ac.stream(
                "POST",
                f"/api/chats/{cid}/messages",
                headers=csrf_hdr,
                json={"content": "长输出", "stream": True},
            ) as resp:
                assert resp.status_code == 200
                cancelled_sent = False
                async for line in resp.aiter_lines():
                    received.append(line)
                    if not cancelled_sent and "第一" in line:
                        cancel_res = await ac.post(f"/api/chats/{cid}/cancel", headers=csrf_hdr)
                        assert cancel_res.status_code == 200
                        assert cancel_res.json()["cancelled"] is True
                        cancelled_sent = True

            assert any("event: cancelled" in line for line in received)
            assert not any("第五" in line for line in received)

            accounts = (await ac.get("/api/admin/accounts", headers=csrf_hdr)).json()["accounts"]
            assert accounts[0]["inflight"] == 0
            assert accounts[0]["consecutive_failures"] == 0

            detail = (await ac.get(f"/api/chats/{cid}", headers=csrf_hdr)).json()
            assert detail["messages"][1]["status"] == "cancelled"
            assert "第一" in detail["messages"][1]["content"]

    try:
        asyncio.run(_run_cancel())
    finally:
        server.should_exit = True
        thread.join(timeout=3.0)


def _start_uvicorn(app):
    import socket
    import threading
    import uvicorn

    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    return server, thread, port


def test_ui_chat_concurrent_second_request_returns_409_during_slow_init_and_first_token(hub_bundle):
    import asyncio
    import httpx2

    app, client, factory, _settings = hub_bundle
    headers = admin_login(client)
    create_account(client, headers, account_id="acc_1", label="Primary", weight=10, max_concurrency=2)
    create_account(client, headers, account_id="acc_2", label="Secondary", weight=1, max_concurrency=2)
    conv = client.post("/api/chats", headers=headers, json={"title": "并发占位测试"}).json()["conversation"]
    cid = conv["id"]

    # Turn 1 binds conversation to acc_1 with metadata.
    factory.script_for("acc_1").replies.append(make_chunks("首轮回复"))
    first_turn = client.post(
        f"/api/chats/{cid}/messages",
        headers=headers,
        json={"content": "绑定账号", "stream": False},
    )
    assert first_turn.status_code == 200
    assert first_turn.json()["assistant_message"]["account_id"] == "acc_1"

    # Slow first token / non-stream delay on acc_1 -> 2nd concurrent request MUST get 409, and metadata stays strictly on acc_1.
    factory.script_for("acc_1").start_delay = 0.35
    factory.script_for("acc_1").replies.append(make_chunks("慢非流回复"))

    server, thread, port = _start_uvicorn(app)

    async def _run_race():
        while not server.started:
            await asyncio.sleep(0.02)
        async with httpx2.AsyncClient(base_url=f"http://127.0.0.1:{port}", timeout=5.0) as ac:
            login_res = await ac.post("/api/auth/login", json={"password": "AdminPassword#123"})
            csrf_hdr = {"X-CSRF-Token": login_res.json()["csrf_token"]}

            # 1) Non-streaming slow first turn vs concurrent 2nd request -> 409
            req1 = asyncio.create_task(
                ac.post(
                    f"/api/chats/{cid}/messages",
                    headers=csrf_hdr,
                    json={"content": "慢请求", "stream": False},
                )
            )
            await asyncio.sleep(0.06)
            req2 = await ac.post(
                f"/api/chats/{cid}/messages",
                headers=csrf_hdr,
                json={"content": "并发冲突请求", "stream": False},
            )
            assert req2.status_code == 409
            res1 = await req1
            assert res1.status_code == 200
            assert res1.json()["assistant_message"]["account_id"] == "acc_1"

            # 2) Slow init before first chunk on streaming turn vs concurrent 2nd request -> 409
            await ac.patch(
                "/api/admin/accounts/acc_1",
                headers=csrf_hdr,
                json={"secure_1psid": "g.a000REFRESHED_PSID_123456"},
            )
            factory.script_for("acc_1").start_delay = 0.0
            factory.script_for("acc_1").init_delay = 0.35
            factory.script_for("acc_1").replies.append(make_chunks("慢初始化流"))

            async def _read_stream():
                async with ac.stream(
                    "POST",
                    f"/api/chats/{cid}/messages",
                    headers=csrf_hdr,
                    json={"content": "慢初始化", "stream": True},
                ) as sresp:
                    assert sresp.status_code == 200
                    return "".join([line async for line in sresp.aiter_lines()])

            stream_task = asyncio.create_task(_read_stream())
            await asyncio.sleep(0.06)
            conflict = await ac.post(
                f"/api/chats/{cid}/messages",
                headers=csrf_hdr,
                json={"content": "再次冲突", "stream": True},
            )
            assert conflict.status_code == 409
            sse_body = await stream_task
            assert "慢初始化流" in sse_body

            # Slot and lease released after completion -> next turn succeeds and acc_2 never received metadata.
            factory.script_for("acc_1").init_delay = 0.0
            factory.script_for("acc_1").replies.append(make_chunks("后续正常"))
            after = await ac.post(
                f"/api/chats/{cid}/messages",
                headers=csrf_hdr,
                json={"content": "后续正常", "stream": False},
            )
            assert after.status_code == 200
            assert len(factory.script_for("acc_2").sent_calls) == 0

    try:
        asyncio.run(_run_race())
    finally:
        server.should_exit = True
        thread.join(timeout=3.0)


def test_ui_chat_cancel_and_disconnect_before_first_token_release_slot_and_lease(hub_bundle):
    import asyncio
    import httpx2

    app, client, factory, _settings = hub_bundle
    headers = admin_login(client)
    create_account(client, headers, account_id="acc_pre", label="PreToken", max_concurrency=1)
    conv = client.post("/api/chats", headers=headers, json={"title": "首块前取消测试"}).json()["conversation"]
    cid = conv["id"]

    server, thread, port = _start_uvicorn(app)

    async def _run_pre_cancel():
        while not server.started:
            await asyncio.sleep(0.02)
        async with httpx2.AsyncClient(base_url=f"http://127.0.0.1:{port}", timeout=5.0) as ac:
            login_res = await ac.post("/api/auth/login", json={"password": "AdminPassword#123"})
            csrf_hdr = {"X-CSRF-Token": login_res.json()["csrf_token"]}

            # 1) Explicit POST /cancel during slow init (before first token arrives)
            factory.script_for("acc_pre").init_delay = 0.5
            factory.script_for("acc_pre").replies.append(make_chunks("不应到达"))

            async def _send_slow_stream():
                async with ac.stream(
                    "POST",
                    f"/api/chats/{cid}/messages",
                    headers=csrf_hdr,
                    json={"content": "慢初始化请求", "stream": True},
                ) as sresp:
                    assert sresp.status_code == 200
                    return "".join([line async for line in sresp.aiter_lines()])

            req_task = asyncio.create_task(_send_slow_stream())
            await asyncio.sleep(0.06)
            cancel_res = await ac.post(f"/api/chats/{cid}/cancel", headers=csrf_hdr)
            assert cancel_res.status_code == 200
            assert cancel_res.json()["cancelled"] is True
            sse_out = await req_task
            assert "event: cancelled" in sse_out
            assert "不应到达" not in sse_out

            accounts = (await ac.get("/api/admin/accounts", headers=csrf_hdr)).json()["accounts"]
            assert accounts[0]["inflight"] == 0
            assert accounts[0]["consecutive_failures"] == 0

            # 2) Abrupt client disconnect during slow first-token wait -> releases slot & lease
            factory.script_for("acc_pre").init_delay = 0.0
            factory.script_for("acc_pre").start_delay = 0.5
            factory.script_for("acc_pre").replies.append(make_chunks("断连后不消费"))
            try:
                async with httpx2.AsyncClient(base_url=f"http://127.0.0.1:{port}", timeout=0.1) as short_ac:
                    await short_ac.post(
                        f"/api/chats/{cid}/messages",
                        headers={**csrf_hdr, "Cookie": f"ghub_session={login_res.cookies.get('ghub_session')}"},
                        json={"content": "超时断连", "stream": False},
                    )
            except Exception:
                pass

            await asyncio.sleep(0.15)
            accounts2 = (await ac.get("/api/admin/accounts", headers=csrf_hdr)).json()["accounts"]
            assert accounts2[0]["inflight"] == 0
            assert len(factory.script_for("acc_pre").sent_calls) == 0

            # Conversation slot and single-concurrency account are both free for next turn.
            factory.script_for("acc_pre").replies.clear()
            factory.script_for("acc_pre").start_delay = 0.0
            factory.script_for("acc_pre").replies.append(make_chunks("恢复成功"))
            ok_res = await ac.post(
                f"/api/chats/{cid}/messages",
                headers=csrf_hdr,
                json={"content": "恢复测试", "stream": False},
            )
            assert ok_res.status_code == 200
            assert ok_res.json()["assistant_message"]["content"] == "恢复成功"

    try:
        asyncio.run(_run_pre_cancel())
    finally:
        server.should_exit = True
        thread.join(timeout=3.0)


def test_streaming_response_start_disconnect_and_pre_iteration_cancel_cleanup(hub_bundle):
    import asyncio
    from starlette.requests import ClientDisconnect
    from app.models import ChatCompletionRequest

    app, client, factory, _settings = hub_bundle
    headers = admin_login(client)
    raw_key, key_rec = create_api_key(client, headers)
    create_account(client, headers, account_id="acc_sse_dc", label="SSEDC", max_concurrency=1)
    conv = client.post("/api/chats", headers=headers, json={"title": "SSE断连测试"}).json()["conversation"]
    cid = conv["id"]

    async def _run_asgi_disconnects():
        scope = {"type": "http", "asgi": {"spec_version": "2.4"}, "method": "POST", "path": "/"}

        async def _receive():
            return {"type": "http.disconnect"}

        async def _send_fail(_msg):
            raise OSError("synthetic disconnected transport")

        # 1) OpenAI streaming: error during http.response.start must release lease and log cancellation.
        factory.script_for("acc_sse_dc").replies.append(make_chunks("oa chunk"))
        oa_resp = await app.state.chat_service.handle_openai_chat(
            ChatCompletionRequest(
                model="gemini-2.5-pro",
                messages=[{"role": "user", "content": "disconnect oa"}],
                stream=True,
            ),
            api_key_id=key_rec["id"],
        )
        try:
            await oa_resp(scope, _receive, _send_fail)
            raise AssertionError("Expected ClientDisconnect")
        except ClientDisconnect:
            pass

        assert app.state.scheduler._slots["acc_sse_dc"].inflight == 0
        logs = app.state.db.list_request_logs(limit=5)
        assert len(logs) == 1 and logs[0]["outcome"] == "cancelled"

        # 2) OpenAI streaming: task cancelled before first chunk yields from body_iterator.
        factory.script_for("acc_sse_dc").replies.append(make_chunks("oa cancel pre iter"))
        oa_resp2 = await app.state.chat_service.handle_openai_chat(
            ChatCompletionRequest(
                model="gemini-2.5-pro",
                messages=[{"role": "user", "content": "cancel pre iter"}],
                stream=True,
            ),
            api_key_id=key_rec["id"],
        )
        send_started = asyncio.Event()
        gate = asyncio.Event()

        async def _send_block(_msg):
            send_started.set()
            await gate.wait()

        t_oa = asyncio.create_task(oa_resp2(scope, _receive, _send_block))
        await send_started.wait()
        t_oa.cancel()
        try:
            await t_oa
        except asyncio.CancelledError:
            pass
        assert app.state.scheduler._slots["acc_sse_dc"].inflight == 0

        # 3) UI streaming: error during http.response.start must release lease, chat slot, and mark message cancelled.
        factory.script_for("acc_sse_dc").replies.append(make_chunks("ui chunk"))
        ui_resp = await app.state.chat_service.handle_ui_chat_message(
            conversation=app.state.db.get_conversation(cid),
            content="disconnect ui",
            stream=True,
        )
        try:
            await ui_resp(scope, _receive, _send_fail)
            raise AssertionError("Expected ClientDisconnect")
        except ClientDisconnect:
            pass

        assert app.state.scheduler._slots["acc_sse_dc"].inflight == 0
        assert not app.state.chat_service.active_ui_chats.is_active(cid)
        msgs = app.state.db.list_messages(cid)
        assert msgs[-1].status == "cancelled"

        # 4) UI streaming: task cancelled during response.start before first iteration.
        factory.script_for("acc_sse_dc").replies.append(make_chunks("ui cancel pre iter"))
        ui_resp2 = await app.state.chat_service.handle_ui_chat_message(
            conversation=app.state.db.get_conversation(cid),
            content="cancel ui pre iter",
            stream=True,
        )
        send_started2 = asyncio.Event()

        async def _send_block2(_msg):
            send_started2.set()
            await gate.wait()

        t_ui = asyncio.create_task(ui_resp2(scope, _receive, _send_block2))
        await send_started2.wait()
        t_ui.cancel()
        try:
            await t_ui
        except asyncio.CancelledError:
            pass
        assert app.state.scheduler._slots["acc_sse_dc"].inflight == 0
        assert not app.state.chat_service.active_ui_chats.is_active(cid)

    asyncio.run(_run_asgi_disconnects())

    # Account (max_concurrency=1) and conversation remain completely usable afterward.
    factory.script_for("acc_sse_dc").replies.append(make_chunks("后续可用"))
    ok = client.post(
        "/v1/chat/completions",
        headers={"Authorization": f"Bearer {raw_key}"},
        json={"model": "gemini-2.5-pro", "messages": [{"role": "user", "content": "after"}], "stream": False},
    )
    assert ok.status_code == 200
    assert ok.json()["choices"][0]["message"]["content"] == "后续可用"


def test_streaming_mid_stream_asgi_disconnect_preserves_ui_partial_and_logs_cancellation(hub_bundle):
    import asyncio
    from starlette.requests import ClientDisconnect
    from app.models import ChatCompletionRequest

    app, client, factory, _settings = hub_bundle
    headers = admin_login(client)
    raw_key, key_rec = create_api_key(client, headers)
    create_account(client, headers, account_id="acc_mid_dc", label="MidDC", max_concurrency=1)
    conv = client.post("/api/chats", headers=headers, json={"title": "中途断连测试"}).json()["conversation"]
    cid = conv["id"]

    async def _run_mid_stream_cases():
        scope_24 = {"type": "http", "asgi": {"spec_version": "2.4"}, "method": "POST", "path": "/"}
        scope_23 = {"type": "http", "asgi": {"spec_version": "2.3"}, "method": "POST", "path": "/"}

        async def _receive_disconnected():
            return {"type": "http.disconnect"}

        # 1) UI stream (ASGI 2.4): meta + thought + first delta sent cleanly; fail on next body send.
        factory.script_for("acc_mid_dc").replies.append(
            make_chunks("第一部分 ", "第二部分 ", "第三部分", thoughts="思路片段")
        )
        ui_resp = await app.state.chat_service.handle_ui_chat_message(
            conversation=app.state.db.get_conversation(cid),
            content="请长输出",
            stream=True,
        )
        ui_sent_deltas = 0

        async def _send_fail_after_first_ui_delta(msg):
            nonlocal ui_sent_deltas
            if msg["type"] != "http.response.body":
                return
            payload = msg.get("body", b"").decode("utf-8", errors="replace")
            if ui_sent_deltas >= 1:
                raise OSError("synthetic mid-stream ui disconnect")
            if "event: delta" in payload:
                ui_sent_deltas += 1

        try:
            await ui_resp(scope_24, _receive_disconnected, _send_fail_after_first_ui_delta)
            raise AssertionError("Expected ClientDisconnect")
        except ClientDisconnect:
            pass

        assert ui_sent_deltas == 1
        assert app.state.scheduler._slots["acc_mid_dc"].inflight == 0
        assert not app.state.chat_service.active_ui_chats.is_active(cid)
        msgs = app.state.db.list_messages(cid)
        assert msgs[-1].status == "cancelled"
        assert msgs[-1].content.startswith("第一部分 ")
        assert "第三部分" not in msgs[-1].content
        assert msgs[-1].thoughts == "思路片段"
        ui_logs = [row for row in app.state.db.list_request_logs(limit=10) if row["surface"] == "ui_chat"]
        assert ui_logs[0]["outcome"] == "cancelled"
        assert ui_logs[0]["error_code"] == "client_disconnect"
        assert ui_logs[0]["status_code"] == 499

        # 2) OpenAI stream (ASGI 2.4): role + first delta sent cleanly; fail on next body send.
        factory.script_for("acc_mid_dc").replies.append(make_chunks("oa首段 ", "oa中段 ", "oa尾段"))
        oa_resp = await app.state.chat_service.handle_openai_chat(
            ChatCompletionRequest(
                model="gemini-2.5-pro",
                messages=[{"role": "user", "content": "mid disconnect oa"}],
                stream=True,
            ),
            api_key_id=key_rec["id"],
        )
        oa_sent_deltas = 0

        async def _send_fail_after_first_oa_delta(msg):
            nonlocal oa_sent_deltas
            if msg["type"] != "http.response.body":
                return
            payload = msg.get("body", b"").decode("utf-8", errors="replace")
            if oa_sent_deltas >= 1:
                raise OSError("synthetic mid-stream oa disconnect")
            if "oa首段 " in payload:
                oa_sent_deltas += 1

        try:
            await oa_resp(scope_24, _receive_disconnected, _send_fail_after_first_oa_delta)
            raise AssertionError("Expected ClientDisconnect")
        except ClientDisconnect:
            pass

        assert oa_sent_deltas == 1
        assert app.state.scheduler._slots["acc_mid_dc"].inflight == 0
        oa_logs = [row for row in app.state.db.list_request_logs(limit=10) if row["surface"] == "openai_chat"]
        assert oa_logs[0]["outcome"] == "cancelled"
        assert oa_logs[0]["error_code"] == "client_disconnect"
        assert oa_logs[0]["status_code"] == 499

        # 3) ASGI < 2.4 silent cancellation via listen_for_disconnect while send is blocked mid-stream.
        factory.script_for("acc_mid_dc").replies.append(
            make_chunks("半截UI ", "中段UI ", "永不到达")
        )
        ui_resp_23 = await app.state.chat_service.handle_ui_chat_message(
            conversation=app.state.db.get_conversation(cid),
            content="asgi23 断连",
            stream=True,
        )
        ui23_send_blocked = asyncio.Event()
        ui23_never = asyncio.Event()
        ui23_deltas = 0

        async def _receive_23_ui():
            await ui23_send_blocked.wait()
            return {"type": "http.disconnect"}

        async def _send_23_ui(msg):
            nonlocal ui23_deltas
            if msg["type"] != "http.response.body":
                return
            payload = msg.get("body", b"").decode("utf-8", errors="replace")
            if ui23_deltas >= 1:
                ui23_send_blocked.set()
                await ui23_never.wait()
            elif "event: delta" in payload:
                ui23_deltas += 1

        await ui_resp_23(scope_23, _receive_23_ui, _send_23_ui)
        assert app.state.scheduler._slots["acc_mid_dc"].inflight == 0
        assert not app.state.chat_service.active_ui_chats.is_active(cid)
        msgs_23 = app.state.db.list_messages(cid)
        assert msgs_23[-1].status == "cancelled"
        assert msgs_23[-1].content.startswith("半截UI ")
        assert "永不到达" not in msgs_23[-1].content
        ui_logs_23 = [row for row in app.state.db.list_request_logs(limit=10) if row["surface"] == "ui_chat"]
        assert len(ui_logs_23) == 2
        assert ui_logs_23[0]["outcome"] == "cancelled"
        assert ui_logs_23[0]["error_code"] == "client_disconnect"
        assert ui_logs_23[0]["status_code"] == 499

        # 4) ASGI < 2.4 silent cancellation via listen_for_disconnect while OpenAI send is blocked mid-stream.
        factory.script_for("acc_mid_dc").replies.append(make_chunks("半截OA ", "中段OA ", "永不到达"))
        oa_resp_23 = await app.state.chat_service.handle_openai_chat(
            ChatCompletionRequest(
                model="gemini-2.5-pro",
                messages=[{"role": "user", "content": "asgi23 oa"}],
                stream=True,
            ),
            api_key_id=key_rec["id"],
        )
        oa23_send_blocked = asyncio.Event()
        oa23_never = asyncio.Event()
        oa23_deltas = 0

        async def _receive_23_oa():
            await oa23_send_blocked.wait()
            return {"type": "http.disconnect"}

        async def _send_23_oa(msg):
            nonlocal oa23_deltas
            if msg["type"] != "http.response.body":
                return
            payload = msg.get("body", b"").decode("utf-8", errors="replace")
            if oa23_deltas >= 1:
                oa23_send_blocked.set()
                await oa23_never.wait()
            elif "半截OA " in payload:
                oa23_deltas += 1

        await oa_resp_23(scope_23, _receive_23_oa, _send_23_oa)
        assert app.state.scheduler._slots["acc_mid_dc"].inflight == 0
        oa_logs_23 = [row for row in app.state.db.list_request_logs(limit=10) if row["surface"] == "openai_chat"]
        assert len(oa_logs_23) == 2
        assert oa_logs_23[0]["outcome"] == "cancelled"
        assert oa_logs_23[0]["error_code"] == "client_disconnect"
        assert oa_logs_23[0]["status_code"] == 499

    asyncio.run(_run_mid_stream_cases())

    # Account and conversation remain completely usable afterward.
    factory.script_for("acc_mid_dc").replies.append(make_chunks("断连后正常恢复"))
    ok = client.post(
        f"/api/chats/{cid}/messages",
        headers=headers,
        json={"content": "恢复检查", "stream": False},
    )
    assert ok.status_code == 200
    assert ok.json()["assistant_message"]["content"] == "断连后正常恢复"
