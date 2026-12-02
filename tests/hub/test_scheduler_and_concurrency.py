"""Deterministic scheduling, concurrency caps, draining, cooldowns, failover, affinity, and cancellation tests (A03)."""

from __future__ import annotations

import asyncio
from pathlib import Path

from hub_helpers import FakeProviderFactory, admin_login, create_account, create_api_key, make_chunks
from fastapi.testclient import TestClient
from gemini_webapi.exceptions import (
    APIError,
    AuthError,
    ModelInvalidError,
    TemporarilyBlockedError,
    UsageLimitExceededError,
)

from hub.config import HubSettings
from hub.crypto import MasterKeyManager
from hub.db import HubDatabase
from hub.provider import ErrorKind
from hub.scheduler import AccountPoolScheduler, PoolUnavailableError


def test_weighted_scheduling_and_per_account_concurrency_cap(tmp_path: Path):
    async def _run():
        settings = HubSettings(
            data_dir=tmp_path / "data",
            master_key="scheduler-test-master-key-123456",
            max_failover_attempts=3,
        )
        settings.prepare_directories()
        db = HubDatabase(settings.resolved_db_path)
        crypto = MasterKeyManager.from_settings(settings)
        factory = FakeProviderFactory()

        db.create_account(
            account_id="acc_heavy",
            label="Heavy",
            cookie_header="__Secure-1PSID=psid_heavy_1234567890",
            psid="psid_heavy_1234567890",
            has_psidts=False,
            fingerprint="fp1",
            crypto=crypto,
            weight=3,
            max_concurrency=2,
        )
        db.create_account(
            account_id="acc_light",
            label="Light",
            cookie_header="__Secure-1PSID=psid_light_1234567890",
            psid="psid_light_1234567890",
            has_psidts=False,
            fingerprint="fp2",
            crypto=crypto,
            weight=1,
            max_concurrency=1,
        )
        scheduler = AccountPoolScheduler(
            db=db, crypto=crypto, settings=settings, provider_factory=factory
        )

        # Sequential weighted distribution over 8 turns -> 6 vs 2 (3:1)
        counts = {"acc_heavy": 0, "acc_light": 0}
        for _ in range(8):
            lease = await scheduler.acquire()
            counts[lease.account_id] += 1
            lease.mark_success()
            await lease.release()
        assert counts == {"acc_heavy": 6, "acc_light": 2}

        # Concurrent cap enforcement: max total capacity = 2 + 1 = 3.
        leases = [await scheduler.acquire() for _ in range(3)]
        assert sorted(l.account_id for l in leases) == ["acc_heavy", "acc_heavy", "acc_light"]
        try:
            await scheduler.acquire()
            raise AssertionError("Expected capacity rejection")
        except PoolUnavailableError as exc:
            assert exc.code == "pool_at_capacity"
            assert exc.http_status == 503

        for lease in leases:
            await lease.release()
        await scheduler.close()
        db.close()

    asyncio.run(_run())


def test_draining_credential_update_and_disable_wait_for_inflight_lease(tmp_path: Path):
    async def _run():
        settings = HubSettings(
            data_dir=tmp_path / "data",
            master_key="draining-test-master-key-123456",
        )
        settings.prepare_directories()
        db = HubDatabase(settings.resolved_db_path)
        crypto = MasterKeyManager.from_settings(settings)
        factory = FakeProviderFactory()

        db.create_account(
            account_id="acc_1",
            label="One",
            cookie_header="__Secure-1PSID=old_psid_1234567890",
            psid="old_psid_1234567890",
            has_psidts=False,
            fingerprint="fp_old",
            crypto=crypto,
            max_concurrency=3,
        )
        scheduler = AccountPoolScheduler(
            db=db, crypto=crypto, settings=settings, provider_factory=factory
        )

        lease1 = await scheduler.acquire()
        client_v1 = factory.script_for("acc_1").created_clients[0]
        assert "old_psid_1234567890" in client_v1.cookies
        assert not client_v1.closed

        # Hot-update cookies while lease1 is active -> client_v1 drains, NOT closed mid-flight!
        db.update_account(
            "acc_1",
            cookie_payload=("__Secure-1PSID=new_psid_9876543210", "new_psid_9876543210", False, "fp_new"),
            crypto=crypto,
        )
        await scheduler.sync_account("acc_1", credentials_changed=True)
        assert not client_v1.closed

        # New request gets a new client with the updated cookies.
        lease2 = await scheduler.acquire()
        client_v2 = factory.script_for("acc_1").created_clients[1]
        assert "new_psid_9876543210" in client_v2.cookies
        assert not client_v1.closed

        # Releasing lease1 closes client_v1 while client_v2 stays alive.
        await lease1.release()
        assert client_v1.closed
        assert not client_v2.closed

        # Disabling while lease2 is active blocks new leases and closes client_v2 upon release.
        db.update_account("acc_1", enabled=False)
        await scheduler.sync_account("acc_1", credentials_changed=False)
        try:
            await scheduler.acquire()
            raise AssertionError("Expected disabled error")
        except PoolUnavailableError as exc:
            assert exc.code == "all_accounts_disabled"
        assert not client_v2.closed

        await lease2.release()
        assert client_v2.closed

        # Draining delete: acquire lease3, delete account while active -> closed only on release.
        db.update_account("acc_1", enabled=True)
        await scheduler.sync_account("acc_1", credentials_changed=False)
        lease3 = await scheduler.acquire()
        client_v3 = factory.script_for("acc_1").created_clients[2]
        db.delete_account("acc_1")
        await scheduler.remove_account("acc_1")
        assert not client_v3.closed
        await lease3.release()
        assert client_v3.closed

        await scheduler.close()
        db.close()

    asyncio.run(_run())


def test_bounded_failover_before_first_chunk_and_midstream_non_retry(hub_bundle):
    _app, client, factory, _settings = hub_bundle
    headers = admin_login(client)
    raw_key, _ = create_api_key(client, headers)

    create_account(client, headers, account_id="acc_a", label="A", weight=5)
    create_account(client, headers, account_id="acc_b", label="B", weight=1)
    create_account(client, headers, account_id="acc_c", label="C", weight=1)

    # acc_a fails before first chunk with quota error -> bounded failover picks acc_b!
    factory.script_for("acc_a").replies.append(UsageLimitExceededError("quota hit"))
    factory.script_for("acc_b").replies.append(make_chunks("Hello ", "from B"))

    resp = client.post(
        "/v1/chat/completions",
        headers={"Authorization": f"Bearer {raw_key}"},
        json={"model": "gemini-2.5-pro", "messages": [{"role": "user", "content": "hi"}], "stream": True},
    )
    assert resp.status_code == 200
    body = resp.text
    assert "Hello " in body and "from B" in body and "[DONE]" in body

    # acc_a is now in quota_exhausted cooldown.
    accounts = {a["id"]: a for a in client.get("/api/admin/accounts", headers=headers).json()["accounts"]}
    assert accounts["acc_a"]["status"] == "quota_exhausted"
    assert accounts["acc_a"]["cooldown_remaining_s"] > 0
    assert accounts["acc_b"]["inflight"] == 0

    # Mid-stream error AFTER first chunk: acc_c (fresh vruntime=0) is chosen next, fails mid-stream,
    # MUST NOT switch back to acc_b mid-stream; emits SSE error + [DONE] and releases lease!
    factory.script_for("acc_c").replies.append(
        [*make_chunks("partial "), APIError("upstream dropped midstream")]
    )
    mid = client.post(
        "/v1/chat/completions",
        headers={"Authorization": f"Bearer {raw_key}"},
        json={"model": "gemini-2.5-pro", "messages": [{"role": "user", "content": "midstream"}], "stream": True},
    )
    assert mid.status_code == 200
    assert "partial " in mid.text
    assert '"error"' in mid.text and "[DONE]" in mid.text
    accounts_after = {a["id"]: a for a in client.get("/api/admin/accounts", headers=headers).json()["accounts"]}
    assert accounts_after["acc_c"]["inflight"] == 0
    assert accounts_after["acc_b"]["success_count"] == 1  # never switched mid-stream!


def test_quota_exhaustion_returns_429_and_bounded_failover_budget(hub_bundle):
    _app, client, factory, _settings = hub_bundle
    headers = admin_login(client)
    raw_key, _ = create_api_key(client, headers)

    # Create 4 accounts while max_failover_attempts == 3.
    for aid in ("acc_1", "acc_2", "acc_3", "acc_4"):
        create_account(client, headers, account_id=aid, label=aid)
        factory.script_for(aid).replies.append(UsageLimitExceededError("1037 limit"))

    res = client.post(
        "/v1/chat/completions",
        headers={"Authorization": f"Bearer {raw_key}"},
        json={"model": "gemini-2.5-pro", "messages": [{"role": "user", "content": "go"}]},
    )
    assert res.status_code == 502 or res.status_code == 429
    tried = sum(len(factory.script_for(aid).sent_calls) for aid in ("acc_1", "acc_2", "acc_3", "acc_4"))
    assert tried == 3  # strictly bounded by max_failover_attempts=3

    # On next request, 4th account hits quota too -> now all 4 are quota_exhausted -> 429!
    res2 = client.post(
        "/v1/chat/completions",
        headers={"Authorization": f"Bearer {raw_key}"},
        json={"model": "gemini-2.5-pro", "messages": [{"role": "user", "content": "go2"}]},
    )
    res3 = client.post(
        "/v1/chat/completions",
        headers={"Authorization": f"Bearer {raw_key}"},
        json={"model": "gemini-2.5-pro", "messages": [{"role": "user", "content": "go3"}]},
    )
    assert res3.status_code == 429
    assert "Retry-After" in res3.headers


def test_conversation_affinity_for_ui_and_openai_lmdb(hub_bundle):
    _app, client, factory, _settings = hub_bundle
    headers = admin_login(client)
    raw_key, _ = create_api_key(client, headers)

    create_account(client, headers, account_id="acc_a", label="A", weight=1)
    create_account(client, headers, account_id="acc_b", label="B", weight=10)

    # 1) UI chat affinity: turn 1 binds to acc_b (higher weight), disable acc_b -> turn 2 MUST fail instead of leaking metadata to acc_a.
    conv = client.post("/api/chats", headers=headers, json={"title": "亲和测试"}).json()["conversation"]
    r1 = client.post(
        f"/api/chats/{conv['id']}/messages",
        headers=headers,
        json={"content": "第一轮", "stream": False},
    )
    assert r1.status_code == 200
    owner = r1.json()["assistant_message"]["account_id"]
    assert owner == "acc_b"

    # Disable owner account -> follow-up MUST error and NOT hand metadata to acc_a.
    client.patch(f"/api/admin/accounts/{owner}", headers=headers, json={"enabled": False})
    r2_blocked = client.post(
        f"/api/chats/{conv['id']}/messages",
        headers=headers,
        json={"content": "第二轮", "stream": False},
    )
    assert r2_blocked.status_code == 503
    assert len(factory.script_for("acc_a").sent_calls) == 0

    # Re-enable owner -> turn 2 goes to owner with previous metadata!
    client.patch(f"/api/admin/accounts/{owner}", headers=headers, json={"enabled": True})
    r2_ok = client.post(
        f"/api/chats/{conv['id']}/messages",
        headers=headers,
        json={"content": "第二轮", "stream": False},
    )
    assert r2_ok.status_code == 200
    assert r2_ok.json()["assistant_message"]["account_id"] == owner
    last_call = factory.script_for(owner).sent_calls[-1]
    assert last_call["metadata"][0] is not None

    # 2) OpenAI LMDB affinity & stale metadata eviction replay (pin acc_a disabled so acc_b owns oa1 too, or verify owner dynamically)
    factory.script_for("acc_a").replies.append(make_chunks("answer1"))
    oa1 = client.post(
        "/v1/chat/completions",
        headers={"Authorization": f"Bearer {raw_key}"},
        json={"model": "gemini-2.5-pro", "messages": [{"role": "user", "content": "q1"}]},
    )
    assert oa1.status_code == 200
    assert oa1.json()["choices"][0]["message"]["content"] == "answer1"

    # Turn 2 extends prefix -> continues on acc_a with metadata. If Google raises ModelInvalidError (evicted),
    # Hub evicts LMDB and replays full history in a fresh session (metadata=None) without leaking old metadata.
    factory.script_for("acc_a").replies.append(ModelInvalidError("stale cid"))
    factory.script_for("acc_b").replies.append(make_chunks("replayed answer"))
    oa2 = client.post(
        "/v1/chat/completions",
        headers={"Authorization": f"Bearer {raw_key}"},
        json={
            "model": "gemini-2.5-pro",
            "messages": [
                {"role": "user", "content": "q1"},
                {"role": "assistant", "content": "answer1"},
                {"role": "user", "content": "q2"},
            ],
        },
    )
    assert oa2.status_code == 200
    assert oa2.json()["choices"][0]["message"]["content"] == "replayed answer"
    assert factory.script_for("acc_a").sent_calls[-1]["metadata"][0] is not None
    assert factory.script_for("acc_b").sent_calls[-1]["metadata"] == [None, None, None]


def test_cancellation_releases_lease_without_penalizing_account(tmp_path: Path):
    async def _run():
        settings = HubSettings(
            data_dir=tmp_path / "data",
            master_key="cancel-test-master-key-12345678",
        )
        settings.prepare_directories()
        db = HubDatabase(settings.resolved_db_path)
        crypto = MasterKeyManager.from_settings(settings)
        factory = FakeProviderFactory()

        db.create_account(
            account_id="acc_cancel",
            label="Cancel",
            cookie_header="__Secure-1PSID=psid_cancel_1234567890",
            psid="psid_cancel_1234567890",
            has_psidts=False,
            fingerprint="fpc",
            crypto=crypto,
            max_concurrency=1,
        )
        factory.script_for("acc_cancel").chunk_delay = 0.2
        factory.script_for("acc_cancel").replies.append(
            make_chunks("c1 ", "c2 ", "c3 ", "c4 ", "c5 ")
        )
        scheduler = AccountPoolScheduler(
            db=db, crypto=crypto, settings=settings, provider_factory=factory
        )

        lease = await scheduler.acquire()
        session = lease.client.start_chat(model="gemini-2.5-pro")
        gen = session.send_message_stream("slow prompt")

        async def _consume():
            try:
                async for _chunk in gen:
                    pass
            finally:
                await gen.aclose()
                await lease.release()

        task = asyncio.create_task(_consume())
        await asyncio.sleep(0.05)
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass

        acc = db.get_account("acc_cancel")
        assert acc is not None
        assert acc.consecutive_failures == 0
        assert acc.cooldown_until == 0.0
        # Lease was released immediately so another acquire succeeds.
        lease2 = await scheduler.acquire()
        await lease2.release()
        await scheduler.close()
        db.close()

    asyncio.run(_run())


def test_acquire_cancellation_during_slow_init_releases_inflight_and_closes_client(tmp_path: Path):
    async def _run():
        settings = HubSettings(
            data_dir=tmp_path / "data",
            master_key="cancel-init-test-master-key-123456",
            account_timeout_seconds=5.0,
        )
        settings.prepare_directories()
        db = HubDatabase(settings.resolved_db_path)
        crypto = MasterKeyManager.from_settings(settings)
        factory = FakeProviderFactory()

        db.create_account(
            account_id="acc_slow_init",
            label="SlowInit",
            cookie_header="__Secure-1PSID=psid_slow_init_1234567890",
            psid="psid_slow_init_1234567890",
            has_psidts=False,
            fingerprint="fpsi",
            crypto=crypto,
            max_concurrency=1,
        )
        factory.script_for("acc_slow_init").init_delay = 0.5
        scheduler = AccountPoolScheduler(
            db=db, crypto=crypto, settings=settings, provider_factory=factory
        )

        task = asyncio.create_task(scheduler.acquire())
        await asyncio.sleep(0.05)
        assert scheduler.list_public_accounts()[0]["inflight"] == 1

        task.cancel()
        try:
            await task
            raise AssertionError("Expected CancelledError")
        except asyncio.CancelledError:
            pass

        # Partial init client closed, inflight released, and account health unpenalized.
        created = factory.script_for("acc_slow_init").created_clients
        assert len(created) == 1
        assert created[0].closed
        pub = scheduler.list_public_accounts()[0]
        assert pub["inflight"] == 0
        assert pub["consecutive_failures"] == 0
        assert pub["cooldown_remaining_s"] == 0.0

        # Subsequent acquire on the same max_concurrency=1 account succeeds.
        factory.script_for("acc_slow_init").init_delay = 0.0
        lease = await scheduler.acquire()
        await lease.release()
        await scheduler.close()
        db.close()

    asyncio.run(_run())


def test_init_failure_triggers_failover_and_respects_strict_affinity_and_single_record(hub_bundle):
    _app, client, factory, _settings = hub_bundle
    headers = admin_login(client)
    raw_key, _ = create_api_key(client, headers)

    create_account(client, headers, account_id="bad", label="Bad", weight=10)
    create_account(client, headers, account_id="good", label="Good", weight=1)

    factory.script_for("bad").init_error = AuthError("synthetic expired cookie")
    factory.script_for("good").replies.append(make_chunks("ok from good"))

    resp = client.post(
        "/v1/chat/completions",
        headers={"Authorization": f"Bearer {raw_key}"},
        json={"model": "gemini-2.5-pro", "messages": [{"role": "user", "content": "hi"}], "stream": False},
    )
    assert resp.status_code == 200
    assert resp.json()["choices"][0]["message"]["content"] == "ok from good"

    accounts = {a["id"]: a for a in client.get("/api/admin/accounts", headers=headers).json()["accounts"]}
    assert accounts["bad"]["status"] == "auth_error"
    assert accounts["bad"]["failure_count"] == 1
    assert accounts["bad"]["inflight"] == 0
    assert accounts["good"]["success_count"] == 1
    assert accounts["good"]["inflight"] == 0
    assert len(factory.script_for("bad").created_clients) == 1
    assert factory.script_for("bad").created_clients[0].closed

    # Strict affinity pinned UI conversation: init error on pinned account must NOT failover to good.
    conv = client.post("/api/chats", headers=headers, json={"title": "Init亲和"}).json()["conversation"]
    cid = conv["id"]
    factory.script_for("good").replies.append(make_chunks("turn1 good"))
    t1 = client.post(f"/api/chats/{cid}/messages", headers=headers, json={"content": "first", "stream": False})
    assert t1.status_code == 200
    assert t1.json()["assistant_message"]["account_id"] == "good"

    # Trigger credential reload on good with failing init; keep bad healthy so good would only stay isolated via strict affinity.
    client.post("/api/admin/accounts/bad/cooldown/clear", headers=headers)
    factory.script_for("bad").init_error = None
    client.patch("/api/admin/accounts/good", headers=headers, json={"secure_1psid": "g.a000NEW_BAD_PSID_12345"})
    factory.script_for("good").init_error = AuthError("good cookie died")

    t2 = client.post(f"/api/chats/{cid}/messages", headers=headers, json={"content": "second", "stream": False})
    assert t2.status_code == 503
    assert len(factory.script_for("bad").sent_calls) == 0


def test_stale_generation_outcomes_do_not_corrupt_newer_credential_health(tmp_path: Path):
    async def _run():
        settings = HubSettings(
            data_dir=tmp_path / "data",
            master_key="gen-health-isolation-master-key-1234",
        )
        settings.prepare_directories()
        db = HubDatabase(settings.resolved_db_path)
        crypto = MasterKeyManager.from_settings(settings)
        factory = FakeProviderFactory()

        db.create_account(
            account_id="acc_gen",
            label="Gen",
            cookie_header="__Secure-1PSID=psid_gen1_1234567890",
            psid="psid_gen1_1234567890",
            has_psidts=False,
            fingerprint="fpg1",
            crypto=crypto,
            max_concurrency=3,
        )
        scheduler = AccountPoolScheduler(
            db=db, crypto=crypto, settings=settings, provider_factory=factory
        )

        # Case 1: old gen1 fails after new gen2 succeeded -> gen2 stays healthy, no cooldown.
        old = await scheduler.acquire()
        assert old.generation == 1
        db.update_account(
            "acc_gen",
            cookie_payload=("__Secure-1PSID=psid_gen2_1234567890", "psid_gen2_1234567890", False, "fpg2"),
            crypto=crypto,
        )
        await scheduler.sync_account("acc_gen", credentials_changed=True)
        new = await scheduler.acquire()
        assert new.generation == 2

        new.mark_success()
        old.mark_failure(ErrorKind.AUTH, "synthetic stale credential failure")

        acc = db.get_account("acc_gen")
        assert acc is not None
        assert acc.status == "healthy"
        assert acc.cooldown_until == 0.0
        assert acc.consecutive_failures == 0
        assert acc.failure_count == 0
        assert acc.success_count == 1

        await new.release()
        await old.release()
        assert factory.script_for("acc_gen").created_clients[0].closed
        assert scheduler.list_public_accounts()[0]["inflight"] == 0

        # Case 2: old gen2 succeeds after gen3 failed -> gen3 stays auth_error.
        old2 = await scheduler.acquire()
        assert old2.generation == 2
        db.update_account(
            "acc_gen",
            cookie_payload=("__Secure-1PSID=psid_gen3_1234567890", "psid_gen3_1234567890", False, "fpg3"),
            crypto=crypto,
        )
        await scheduler.sync_account("acc_gen", credentials_changed=True)
        new3 = await scheduler.acquire()
        assert new3.generation == 3

        new3.mark_failure(ErrorKind.AUTH, "gen3 auth failed")
        old2.mark_success()
        acc_after = db.get_account("acc_gen")
        assert acc_after is not None
        assert acc_after.status == "auth_error"
        assert acc_after.cooldown_until > 0.0

        await new3.release()
        await old2.release()
        await scheduler.close()
        db.close()

    asyncio.run(_run())


def test_overlapping_retired_generations_close_every_client_on_release(tmp_path: Path):
    async def _run():
        settings = HubSettings(
            data_dir=tmp_path / "data",
            master_key="overlapping-retired-gens-master-key-123",
        )
        settings.prepare_directories()
        db = HubDatabase(settings.resolved_db_path)
        crypto = MasterKeyManager.from_settings(settings)
        factory = FakeProviderFactory()

        db.create_account(
            account_id="acc_overlap",
            label="Overlap",
            cookie_header="__Secure-1PSID=psid_v1_1234567890",
            psid="psid_v1_1234567890",
            has_psidts=False,
            fingerprint="fpv1",
            crypto=crypto,
            max_concurrency=3,
        )
        scheduler = AccountPoolScheduler(
            db=db, crypto=crypto, settings=settings, provider_factory=factory
        )

        g1 = await scheduler.acquire()
        db.update_account(
            "acc_overlap",
            cookie_payload=("__Secure-1PSID=psid_v2_1234567890", "psid_v2_1234567890", False, "fpv2"),
            crypto=crypto,
        )
        await scheduler.sync_account("acc_overlap", credentials_changed=True)
        g2 = await scheduler.acquire()
        db.update_account(
            "acc_overlap",
            cookie_payload=("__Secure-1PSID=psid_v3_1234567890", "psid_v3_1234567890", False, "fpv3"),
            crypto=crypto,
        )
        await scheduler.sync_account("acc_overlap", credentials_changed=True)
        g3 = await scheduler.acquire()

        clients = factory.script_for("acc_overlap").created_clients
        assert len(clients) == 3
        slot = scheduler._slots["acc_overlap"]
        assert slot.inflight == 3
        assert slot.gen_inflight == {1: 1, 2: 1, 3: 1}

        await g1.release()
        assert clients[0].closed
        assert not clients[1].closed
        assert not clients[2].closed

        await g2.release()
        assert clients[1].closed
        assert not clients[2].closed
        assert slot.retired == {}

        await g3.release()
        assert slot.inflight == 0
        await scheduler.close()
        assert clients[2].closed
        db.close()

    asyncio.run(_run())


class _ProbeWrappedClient:
    def __init__(self, inner, cookies: str, probe_hook):
        self._inner = inner
        self._cookies = cookies
        self._probe_hook = probe_hook

    def __getattr__(self, name: str):
        return getattr(self._inner, name)

    async def probe(self):
        return await self._probe_hook(self._cookies, self._inner)


class _ProbeHookFactory:
    def __init__(self, inner: FakeProviderFactory, probe_hook):
        self._inner = inner
        self._probe_hook = probe_hook

    def create(
        self,
        *,
        account_id: str,
        cookies: str,
        proxy: str | None,
        impersonate: str | None,
    ):
        client = self._inner.create(
            account_id=account_id,
            cookies=cookies,
            proxy=proxy,
            impersonate=impersonate,
        )
        return _ProbeWrappedClient(client, cookies, self._probe_hook)


def test_stale_probe_does_not_overwrite_newer_credentials_status_or_cooldown(tmp_path: Path):
    from hub.provider import ProbeResult

    async def _run():
        settings = HubSettings(
            data_dir=tmp_path / "data",
            master_key="probe-gen-isolation-master-key-123",
        )
        settings.prepare_directories()
        db = HubDatabase(settings.resolved_db_path)
        crypto = MasterKeyManager.from_settings(settings)
        inner_factory = FakeProviderFactory()

        v1_started = asyncio.Event()
        v1_release = asyncio.Event()

        async def _probe_hook(cookies: str, _client):
            if "psid_probe_v1_1234567890" in cookies:
                v1_started.set()
                await v1_release.wait()
                return ProbeResult(
                    healthy=False,
                    status_label="auth_error",
                    account_status_code=1001,
                    models=[],
                    error_kind=ErrorKind.AUTH,
                    error_message="stale v1 auth expired",
                )
            return ProbeResult(
                healthy=True,
                status_label="healthy",
                account_status_code=0,
                models=["gemini-2.5-pro", "gemini-2.5-flash"],
            )

        db.create_account(
            account_id="acc_probe_gen",
            label="ProbeGen",
            cookie_header="__Secure-1PSID=psid_probe_v1_1234567890",
            psid="psid_probe_v1_1234567890",
            has_psidts=False,
            fingerprint="fpp1",
            crypto=crypto,
        )
        scheduler = AccountPoolScheduler(
            db=db,
            crypto=crypto,
            settings=settings,
            provider_factory=_ProbeHookFactory(inner_factory, _probe_hook),
        )

        stale_probe_task = asyncio.create_task(scheduler.probe_account("acc_probe_gen"))
        await v1_started.wait()

        # Rotate credentials while v1 probe is in flight, then probe v2 successfully.
        db.update_account(
            "acc_probe_gen",
            cookie_payload=(
                "__Secure-1PSID=psid_probe_v2_1234567890",
                "psid_probe_v2_1234567890",
                False,
                "fpp2",
            ),
            crypto=crypto,
        )
        await scheduler.sync_account("acc_probe_gen", credentials_changed=True)

        acc_v2, res_v2 = await scheduler.probe_account("acc_probe_gen")
        assert res_v2.healthy is True
        assert acc_v2.status == "healthy"
        assert acc_v2.available_models == ["gemini-2.5-pro", "gemini-2.5-flash"]

        # Unblock stale v1 probe returning AUTH failure: it must NOT poison v2 DB state.
        v1_release.set()
        acc_stale_ret, res_stale_ret = await stale_probe_task
        assert res_stale_ret.healthy is False
        assert res_stale_ret.error_kind == ErrorKind.AUTH
        assert acc_stale_ret.cookie_fingerprint == "fpp2"

        acc_after = db.get_account("acc_probe_gen")
        assert acc_after is not None
        assert acc_after.status == "healthy"
        assert acc_after.cooldown_until == 0.0
        assert acc_after.last_error is None
        assert acc_after.available_models == ["gemini-2.5-pro", "gemini-2.5-flash"]
        assert acc_after.cookie_fingerprint == "fpp2"
        assert scheduler._slots["acc_probe_gen"].generation == 2
        assert all(c.closed for c in inner_factory.script_for("acc_probe_gen").created_clients)

        await scheduler.close()
        db.close()

    asyncio.run(_run())


def test_probe_races_with_disable_delete_and_cancel(tmp_path: Path):
    from hub.provider import ProbeResult

    async def _run():
        settings = HubSettings(
            data_dir=tmp_path / "data",
            master_key="probe-race-disable-delete-key-1234",
        )
        settings.prepare_directories()
        db = HubDatabase(settings.resolved_db_path)
        crypto = MasterKeyManager.from_settings(settings)
        inner_factory = FakeProviderFactory()

        events = {
            "dis_err_started": asyncio.Event(),
            "dis_err_release": asyncio.Event(),
            "dis_ok_started": asyncio.Event(),
            "dis_ok_release": asyncio.Event(),
            "del_started": asyncio.Event(),
            "del_release": asyncio.Event(),
            "cancel_started": asyncio.Event(),
            "cancel_wait": asyncio.Event(),
        }

        async def _probe_hook(cookies: str, _client):
            if "psid_dis_err" in cookies:
                events["dis_err_started"].set()
                await events["dis_err_release"].wait()
                return ProbeResult(
                    healthy=False,
                    status_label="auth_error",
                    account_status_code=1001,
                    models=[],
                    error_kind=ErrorKind.AUTH,
                    error_message="auth failure while disabling",
                )
            if "psid_dis_ok" in cookies:
                events["dis_ok_started"].set()
                await events["dis_ok_release"].wait()
                return ProbeResult(
                    healthy=True,
                    status_label="healthy",
                    account_status_code=0,
                    models=["gemini-2.5-pro"],
                )
            if "psid_del" in cookies:
                events["del_started"].set()
                await events["del_release"].wait()
                return ProbeResult(
                    healthy=True,
                    status_label="healthy",
                    account_status_code=0,
                    models=["gemini-2.5-pro"],
                )
            events["cancel_started"].set()
            await events["cancel_wait"].wait()
            raise AssertionError("unreachable")

        for acc_id, psid, fp in (
            ("acc_dis_err", "psid_dis_err_1234567890", "fp_de"),
            ("acc_dis_ok", "psid_dis_ok_1234567890", "fp_do"),
            ("acc_del", "psid_del_1234567890", "fp_dl"),
            ("acc_cancel", "psid_cancel_1234567890", "fp_cn"),
        ):
            db.create_account(
                account_id=acc_id,
                label=acc_id,
                cookie_header=f"__Secure-1PSID={psid}",
                psid=psid,
                has_psidts=False,
                fingerprint=fp,
                crypto=crypto,
            )

        scheduler = AccountPoolScheduler(
            db=db,
            crypto=crypto,
            settings=settings,
            provider_factory=_ProbeHookFactory(inner_factory, _probe_hook),
        )

        # 1) Disable mid-probe when probe returns AUTH failure -> keep disabled & cooldown=0.0.
        t_dis_err = asyncio.create_task(scheduler.probe_account("acc_dis_err"))
        await events["dis_err_started"].wait()
        db.update_account("acc_dis_err", enabled=False)
        await scheduler.sync_account("acc_dis_err", credentials_changed=False)
        events["dis_err_release"].set()
        acc_de, _ = await t_dis_err
        assert acc_de.enabled is False
        assert acc_de.status == "disabled"
        assert acc_de.cooldown_until == 0.0

        # 2) Disable mid-probe when probe returns healthy -> keep disabled, not flipped back to healthy.
        t_dis_ok = asyncio.create_task(scheduler.probe_account("acc_dis_ok"))
        await events["dis_ok_started"].wait()
        db.update_account("acc_dis_ok", enabled=False)
        await scheduler.sync_account("acc_dis_ok", credentials_changed=False)
        events["dis_ok_release"].set()
        acc_do, _ = await t_dis_ok
        assert acc_do.enabled is False
        assert acc_do.status == "disabled"
        assert acc_do.cooldown_until == 0.0

        # 3) Delete account mid-probe -> no crash, no ghost row, ephemeral client closed.
        t_del = asyncio.create_task(scheduler.probe_account("acc_del"))
        await events["del_started"].wait()
        db.delete_account("acc_del")
        await scheduler.remove_account("acc_del")
        events["del_release"].set()
        _acc_del, res_del = await t_del
        assert res_del.healthy is True
        assert db.get_account("acc_del") is None
        assert "acc_del" not in scheduler._slots
        assert inner_factory.script_for("acc_del").created_clients[0].closed is True

        # 4) Cancel probe mid-flight -> ephemeral client closed.
        t_cancel = asyncio.create_task(scheduler.probe_account("acc_cancel"))
        await events["cancel_started"].wait()
        t_cancel.cancel()
        try:
            await t_cancel
            raise AssertionError("Expected CancelledError")
        except asyncio.CancelledError:
            pass
        assert inner_factory.script_for("acc_cancel").created_clients[0].closed is True

        await scheduler.close()
        db.close()

    asyncio.run(_run())
