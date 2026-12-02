"""Weighted load-aware account pool scheduler with concurrency caps, cooldowns, draining, and affinity."""

from __future__ import annotations

import asyncio
import contextlib
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any

from loguru import logger

from .config import HubSettings
from .crypto import MasterKeyManager
from .db import AccountRecord, HubDatabase
from .provider import ErrorKind, ProbeResult, ProviderClient, ProviderFactory, classify_exception
from .redaction import redact_secrets


class PoolUnavailableError(RuntimeError):
    """Raised when no eligible account can serve the request."""

    def __init__(
        self,
        message: str,
        *,
        code: str = "pool_unavailable",
        http_status: int = 503,
        retry_after_s: int | None = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.http_status = http_status
        self.retry_after_s = retry_after_s


class ModelNotSupportedError(PoolUnavailableError):
    """Raised when the requested model is unsupported across enabled accounts."""

    def __init__(self, message: str) -> None:
        super().__init__(message, code="model_not_supported", http_status=400)


@dataclass(slots=True)
class RuntimeSlot:
    account: AccountRecord
    order: int
    generation: int = 1
    client: ProviderClient | None = None
    gen_inflight: dict[int, int] = field(default_factory=dict)
    vruntime: float = 0.0
    last_used_at: float = 0.0
    draining: bool = False
    deleted: bool = False
    init_lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    retired: dict[int, ProviderClient] = field(default_factory=dict)

    @property
    def inflight(self) -> int:
        return sum(self.gen_inflight.values())


@dataclass(slots=True)
class AccountLease:
    """Exclusive bounded lease on an initialized account provider client."""

    scheduler: "AccountPoolScheduler"
    account_id: str
    client: ProviderClient
    generation: int
    _released: bool = False
    _outcome_recorded: bool = False

    def mark_success(self) -> None:
        if self._outcome_recorded:
            return
        self._outcome_recorded = True
        self.scheduler.report_success(
            self.account_id, self.client, generation=self.generation
        )

    def mark_failure(self, kind: ErrorKind, message: str, *, status_code: int | None = None) -> None:
        if self._outcome_recorded:
            return
        self._outcome_recorded = True
        self.scheduler.report_failure(
            self.account_id,
            kind=kind,
            message=message,
            generation=self.generation,
            status_code=status_code,
        )

    async def release(self) -> None:
        if self._released:
            return
        self._released = True
        await self.scheduler.release_lease(self.account_id, self.generation)


class AccountPoolScheduler:
    """Coordinates weighted scheduling, concurrency caps, cooldowns, draining, and affinity."""

    def __init__(
        self,
        *,
        db: HubDatabase,
        crypto: MasterKeyManager,
        settings: HubSettings,
        provider_factory: ProviderFactory,
    ) -> None:
        self._db = db
        self._crypto = crypto
        self._settings = settings
        self._factory = provider_factory
        self._lock = asyncio.Lock()
        self._slots: dict[str, RuntimeSlot] = {}
        self._order_counter = 0
        self.reload_from_db_sync()

    def _effective_cfg(self) -> dict[str, Any]:
        overrides = self._db.get_runtime_settings()
        return {
            "cooldown_base_s": float(overrides.get("cooldown_base_s", self._settings.cooldown_base_seconds)),
            "cooldown_max_s": float(overrides.get("cooldown_max_s", self._settings.cooldown_max_seconds)),
            "cooldown_auth_s": float(overrides.get("cooldown_auth_s", self._settings.cooldown_auth_seconds)),
            "cooldown_quota_s": float(overrides.get("cooldown_quota_s", self._settings.cooldown_quota_seconds)),
            "degrade_after": int(overrides.get("degrade_after", self._settings.degrade_after)),
            "max_failover_attempts": int(overrides.get("max_failover_attempts", self._settings.max_failover_attempts)),
            "account_timeout_s": float(overrides.get("account_timeout_s", self._settings.account_timeout_seconds)),
            "strict_affinity": bool(overrides.get("strict_affinity", self._settings.strict_affinity)),
        }

    def reload_from_db_sync(self) -> None:
        """Synchronize runtime slots with SQLite accounts at startup or test setup."""
        accounts = self._db.list_accounts()
        for acc in accounts:
            if acc.id not in self._slots:
                self._order_counter += 1
                self._slots[acc.id] = RuntimeSlot(account=acc, order=self._order_counter)
            else:
                self._slots[acc.id].account = acc

    async def sync_account(self, account_id: str, *, credentials_changed: bool = False) -> None:
        """Refresh one slot after create/update, draining old client if credentials changed or disabled."""
        acc = self._db.get_account(account_id)
        to_close: list[ProviderClient] = []
        async with self._lock:
            if acc is None:
                return
            slot = self._slots.get(account_id)
            if slot is None:
                self._order_counter += 1
                self._slots[account_id] = RuntimeSlot(account=acc, order=self._order_counter)
                return

            was_enabled = slot.account.enabled
            slot.account = acc
            if credentials_changed or (was_enabled and not acc.enabled):
                if slot.client is not None:
                    if slot.gen_inflight.get(slot.generation, 0) > 0:
                        slot.retired[slot.generation] = slot.client
                    else:
                        to_close.append(slot.client)
                    slot.client = None
                slot.generation += 1
            slot.draining = not acc.enabled and slot.inflight > 0

        for client in to_close:
            await client.close()

    async def remove_account(self, account_id: str) -> None:
        """Mark an account deleted; close immediately if idle or after active leases drain."""
        to_close: list[ProviderClient] = []
        async with self._lock:
            slot = self._slots.get(account_id)
            if slot is None:
                return
            slot.deleted = True
            slot.draining = slot.inflight > 0
            if slot.client is not None:
                if slot.gen_inflight.get(slot.generation, 0) > 0:
                    slot.retired[slot.generation] = slot.client
                else:
                    to_close.append(slot.client)
                slot.client = None
            if slot.inflight == 0 and not slot.retired:
                self._slots.pop(account_id, None)

        for client in to_close:
            await client.close()

    async def close(self) -> None:
        """Close all live and retired provider clients on shutdown."""
        clients: list[ProviderClient] = []
        async with self._lock:
            for slot in self._slots.values():
                if slot.client is not None:
                    clients.append(slot.client)
                    slot.client = None
                clients.extend(slot.retired.values())
                slot.retired.clear()
        for client in clients:
            with contextlib.suppress(Exception):
                await client.close()

    def _slot_supports_model(self, slot: RuntimeSlot, model: str | None) -> bool:
        if not model:
            return True
        if slot.client is not None and slot.client.is_running():
            return slot.client.supports_model(model)
        if slot.account.available_models:
            return model in slot.account.available_models
        return True

    def _build_exhaustion_error(
        self,
        *,
        model: str | None,
        pinned_account_id: str | None,
        now: float,
    ) -> PoolUnavailableError:
        if pinned_account_id is not None:
            slot = self._slots.get(pinned_account_id)
            if slot is None or slot.deleted:
                return PoolUnavailableError(
                    f"Pinned conversation account '{pinned_account_id}' no longer exists.",
                    code="affinity_account_missing",
                    http_status=503,
                )
            acc = slot.account
            if not acc.enabled or slot.draining:
                return PoolUnavailableError(
                    f"Pinned conversation account '{acc.id}' is disabled or draining.",
                    code="affinity_account_disabled",
                    http_status=503,
                )
            if acc.cooldown_until > now:
                retry_s = max(1, int(acc.cooldown_until - now))
                return PoolUnavailableError(
                    f"Pinned conversation account '{acc.id}' is cooling down ({acc.status}).",
                    code="affinity_account_cooling",
                    http_status=429 if acc.status in ("quota_exhausted", "blocked") else 503,
                    retry_after_s=retry_s,
                )
            if slot.inflight >= acc.max_concurrency:
                return PoolUnavailableError(
                    f"Pinned conversation account '{acc.id}' is at concurrency limit.",
                    code="affinity_account_busy",
                    http_status=503,
                    retry_after_s=1,
                )
            if model and not self._slot_supports_model(slot, model):
                return ModelNotSupportedError(
                    f"Model '{model}' is not supported by pinned account '{acc.id}'."
                )
            return PoolUnavailableError(
                f"Pinned conversation account '{acc.id}' is currently unavailable.",
                code="affinity_account_unavailable",
                http_status=503,
            )

        active_slots = [s for s in self._slots.values() if not s.deleted]
        if not active_slots:
            return PoolUnavailableError(
                "No Gemini accounts are configured. Add an account in the admin panel.",
                code="pool_empty",
                http_status=503,
            )
        enabled_slots = [s for s in active_slots if s.account.enabled and not s.draining]
        if not enabled_slots:
            return PoolUnavailableError(
                "All Gemini accounts are disabled.",
                code="all_accounts_disabled",
                http_status=503,
            )

        ready_non_cooling = [s for s in enabled_slots if s.account.cooldown_until <= now]
        if ready_non_cooling and model and not any(self._slot_supports_model(s, model) for s in ready_non_cooling):
            return ModelNotSupportedError(f"Model '{model}' is not supported by available accounts.")

        if ready_non_cooling:
            return PoolUnavailableError(
                "All eligible Gemini accounts are currently at concurrency capacity.",
                code="pool_at_capacity",
                http_status=503,
                retry_after_s=1,
            )

        min_retry = max(1, int(min(s.account.cooldown_until - now for s in enabled_slots)))
        statuses = {s.account.status for s in enabled_slots}
        if statuses == {"quota_exhausted"}:
            return PoolUnavailableError(
                "All enabled Gemini accounts have exhausted their quota.",
                code="quota_exhausted",
                http_status=429,
                retry_after_s=min_retry,
            )
        if statuses == {"auth_error"}:
            return PoolUnavailableError(
                "All enabled Gemini accounts require cookie re-authentication.",
                code="auth_required",
                http_status=503,
                retry_after_s=min_retry,
            )
        return PoolUnavailableError(
            "All enabled Gemini accounts are temporarily cooling down.",
            code="pool_cooling_down",
            http_status=503,
            retry_after_s=min_retry,
        )

    async def _reserve_slot(
        self,
        *,
        model: str | None = None,
        pinned_account_id: str | None = None,
        strict_affinity: bool | None = None,
        exclude_ids: set[str] | None = None,
    ) -> tuple[RuntimeSlot, int, float]:
        """Select and reserve a generation-scoped lease slot."""
        cfg = self._effective_cfg()
        enforce_strict = cfg["strict_affinity"] if strict_affinity is None else strict_affinity
        excluded = set(exclude_ids or ())
        now = time.time()

        async with self._lock:
            self.reload_from_db_sync()

            if pinned_account_id is not None:
                pinned_slot = self._slots.get(pinned_account_id)
                if (
                    pinned_slot is not None
                    and not pinned_slot.deleted
                    and pinned_slot.account.enabled
                    and not pinned_slot.draining
                    and pinned_slot.account.id not in excluded
                    and pinned_slot.account.cooldown_until <= now
                    and pinned_slot.inflight < pinned_slot.account.max_concurrency
                    and self._slot_supports_model(pinned_slot, model)
                ):
                    chosen = pinned_slot
                elif enforce_strict:
                    raise self._build_exhaustion_error(
                        model=model, pinned_account_id=pinned_account_id, now=now
                    )
                else:
                    chosen = None
            else:
                chosen = None

            if chosen is None:
                candidates = [
                    s
                    for s in self._slots.values()
                    if not s.deleted
                    and s.account.enabled
                    and not s.draining
                    and s.account.id not in excluded
                    and s.account.cooldown_until <= now
                    and s.inflight < s.account.max_concurrency
                    and self._slot_supports_model(s, model)
                ]
                if not candidates:
                    raise self._build_exhaustion_error(
                        model=model,
                        pinned_account_id=pinned_account_id if enforce_strict else None,
                        now=now,
                    )

                min_vr = min(s.vruntime for s in candidates)
                for s in candidates:
                    if s.vruntime < min_vr:
                        s.vruntime = min_vr

                degrade_after = cfg["degrade_after"]
                healthy_candidates = [
                    s for s in candidates if s.account.consecutive_failures < degrade_after
                ]
                pool_candidates = healthy_candidates or candidates
                pool_candidates.sort(
                    key=lambda s: (
                        s.inflight / max(1, s.account.weight),
                        s.vruntime,
                        -s.account.weight,
                        s.account.consecutive_failures,
                        s.order,
                    )
                )
                chosen = pool_candidates[0]

            lease_gen = chosen.generation
            chosen.gen_inflight[lease_gen] = chosen.gen_inflight.get(lease_gen, 0) + 1
            chosen.last_used_at = now
            chosen.vruntime += 1.0 / max(1, chosen.account.weight)
            return chosen, lease_gen, float(cfg["account_timeout_s"])

    async def _shielded_release(self, account_id: str, generation: int) -> None:
        try:
            await asyncio.shield(self.release_lease(account_id, generation))
        except asyncio.CancelledError:
            pass

    async def acquire(
        self,
        *,
        model: str | None = None,
        pinned_account_id: str | None = None,
        strict_affinity: bool | None = None,
        exclude_ids: set[str] | None = None,
    ) -> AccountLease:
        """Acquire a weighted least-loaded account lease and initialize its client if needed."""
        chosen, lease_gen, timeout_s = await self._reserve_slot(
            model=model,
            pinned_account_id=pinned_account_id,
            strict_affinity=strict_affinity,
            exclude_ids=exclude_ids,
        )

        try:
            client = await self._ensure_client(chosen, lease_gen, timeout_s)
        except BaseException as exc:
            if not isinstance(exc, asyncio.CancelledError):
                kind, message = classify_exception(exc)
                if kind != ErrorKind.CANCELLED:
                    self.report_failure(
                        chosen.account.id, kind=kind, message=message, generation=lease_gen
                    )
            await self._shielded_release(chosen.account.id, lease_gen)
            raise

        return AccountLease(
            scheduler=self,
            account_id=chosen.account.id,
            client=client,
            generation=lease_gen,
        )

    async def _ensure_client(
        self, slot: RuntimeSlot, expected_gen: int, timeout_s: float
    ) -> ProviderClient:
        async with slot.init_lock:
            if slot.generation != expected_gen or slot.deleted:
                raise PoolUnavailableError(
                    f"Account '{slot.account.id}' configuration changed while initializing.",
                    code="account_reloading",
                    http_status=503,
                )
            if slot.client is not None and slot.client.is_running():
                return slot.client

            cookies = self._db.decrypt_account_cookies(slot.account, self._crypto)
            client = self._factory.create(
                account_id=slot.account.id,
                cookies=cookies,
                proxy=slot.account.proxy,
                impersonate=slot.account.impersonate,
            )
            try:
                async with asyncio.timeout(timeout_s):
                    await client.init()
            except BaseException:
                with contextlib.suppress(Exception):
                    await client.close()
                raise
            if slot.generation != expected_gen or slot.deleted:
                await client.close()
                raise PoolUnavailableError(
                    f"Account '{slot.account.id}' was modified during initialization.",
                    code="account_reloading",
                    http_status=503,
                )
            slot.client = client
            return client

    async def release_lease(self, account_id: str, generation: int) -> None:
        """Release one generation-scoped in-flight lease and close drained/retired clients."""
        to_close: list[ProviderClient] = []
        async with self._lock:
            slot = self._slots.get(account_id)
            if slot is None:
                return
            remaining_for_gen = slot.gen_inflight.get(generation, 0) - 1
            if remaining_for_gen > 0:
                slot.gen_inflight[generation] = remaining_for_gen
            else:
                slot.gen_inflight.pop(generation, None)
                if retired_client := slot.retired.pop(generation, None):
                    to_close.append(retired_client)

            if slot.inflight == 0:
                if (slot.deleted or not slot.account.enabled) and slot.client is not None:
                    to_close.append(slot.client)
                    slot.client = None
                slot.draining = False
                if slot.deleted and not slot.retired:
                    self._slots.pop(account_id, None)

        for client in to_close:
            with contextlib.suppress(Exception):
                await client.close()

    def report_success(
        self,
        account_id: str,
        client: ProviderClient | None = None,
        *,
        generation: int | None = None,
    ) -> None:
        slot = self._slots.get(account_id)
        if slot is not None:
            if slot.deleted:
                return
            if generation is not None and slot.generation != generation:
                logger.debug(
                    f"Ignoring stale generation {generation} success for account {account_id} (current={slot.generation})."
                )
                return

        models = client.list_models() if client is not None else None
        usage = client.usage_info() if client is not None else None
        self._db.record_account_success(
            account_id,
            models=models if models else None,
            usage_info=usage if usage else None,
        )
        if slot is not None:
            refreshed = self._db.get_account(account_id)
            if refreshed is not None:
                slot.account = refreshed

    def report_failure(
        self,
        account_id: str,
        *,
        kind: ErrorKind,
        message: str,
        generation: int | None = None,
        status_code: int | None = None,
    ) -> None:
        if kind == ErrorKind.CANCELLED:
            return
        slot = self._slots.get(account_id)
        if slot is not None:
            if slot.deleted:
                return
            if generation is not None and slot.generation != generation:
                logger.debug(
                    f"Ignoring stale generation {generation} failure for account {account_id} (current={slot.generation})."
                )
                return
        acc = self._db.get_account(account_id)
        if acc is None:
            return

        if kind == ErrorKind.MODEL_INVALID:
            # Invalid model or stale chat metadata is not an account cookie failure.
            return

        cfg = self._effective_cfg()
        now = time.time()
        failures = acc.consecutive_failures + 1

        if kind == ErrorKind.AUTH:
            cooldown = cfg["cooldown_auth_s"]
            status_label = "auth_error"
            if slot is not None and slot.client is not None and (generation is None or slot.generation == generation):
                # Force re-init next time once auth cooldown clears or cookies are updated.
                old = slot.client
                slot.client = None
                if slot.gen_inflight.get(slot.generation, 0) > 0:
                    slot.retired[slot.generation] = old
                else:
                    with contextlib.suppress(RuntimeError):
                        asyncio.get_running_loop().create_task(old.close())
                slot.generation += 1
        elif kind == ErrorKind.QUOTA_EXHAUSTED:
            cooldown = cfg["cooldown_quota_s"]
            status_label = "quota_exhausted"
        elif kind == ErrorKind.RATE_LIMITED:
            cooldown = min(cfg["cooldown_max_s"], cfg["cooldown_base_s"] * (2 ** min(failures, 6)))
            status_label = "blocked"
        else:
            cooldown = min(cfg["cooldown_max_s"], cfg["cooldown_base_s"] * (2 ** (failures - 1)))
            status_label = "error" if failures >= cfg["degrade_after"] else acc.status
            if status_label == "unknown":
                status_label = "degraded"

        cooldown_until = now + cooldown
        self._db.record_account_failure(
            account_id,
            status_label=status_label,
            last_error=redact_secrets(message),
            cooldown_until=cooldown_until,
            consecutive_failures=failures,
            status_code=status_code,
        )
        refreshed = self._db.get_account(account_id)
        if refreshed is not None and slot is not None:
            slot.account = refreshed

        logger.warning(
            f"Account {account_id} failure ({kind.value}), cooldown {int(cooldown)}s: {redact_secrets(message)}"
        )

    async def probe_account(self, account_id: str) -> tuple[AccountRecord, ProbeResult]:
        """Probe an account's session and available models without generating chat content."""
        async with self._lock:
            self.reload_from_db_sync()
            acc = self._db.get_account(account_id)
            slot = self._slots.get(account_id)
            if acc is None or slot is None or slot.deleted:
                raise KeyError(account_id)
            probe_generation = slot.generation
            probe_fingerprint = acc.cookie_fingerprint
            cookies = self._db.decrypt_account_cookies(acc, self._crypto)
            proxy = acc.proxy
            impersonate = acc.impersonate
            cfg = self._effective_cfg()

        probe_client = self._factory.create(
            account_id=acc.id,
            cookies=cookies,
            proxy=proxy,
            impersonate=impersonate,
        )
        try:
            async with asyncio.timeout(cfg["account_timeout_s"]):
                result = await probe_client.probe()
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            kind, msg = classify_exception(exc)
            result = ProbeResult(
                healthy=False,
                status_label="auth_error" if kind == ErrorKind.AUTH else "error",
                error_kind=kind,
                error_message=msg,
            )
        finally:
            with contextlib.suppress(BaseException):
                await asyncio.shield(probe_client.close())

        async with self._lock:
            acc_now = self._db.get_account(account_id)
            slot_now = self._slots.get(account_id)
            if acc_now is None or slot_now is None or slot_now.deleted:
                return acc, result

            # Protect newer credential generation, transport settings, or disable/delete from stale probe results.
            if (
                slot_now.generation != probe_generation
                or acc_now.cookie_fingerprint != probe_fingerprint
                or acc_now.proxy != proxy
                or acc_now.impersonate != impersonate
            ):
                logger.debug(
                    f"Ignoring stale probe result for account {account_id} "
                    f"(probe_gen={probe_generation}, current_gen={slot_now.generation})."
                )
                return acc_now, result

            if not acc_now.enabled:
                cooldown_until = 0.0
                status_label = "disabled"
            elif result.healthy:
                cooldown_until = 0.0
                status_label = result.status_label
            else:
                status_label = result.status_label
                if result.error_kind == ErrorKind.AUTH:
                    cooldown_until = time.time() + cfg["cooldown_auth_s"]
                elif result.error_kind == ErrorKind.RATE_LIMITED:
                    cooldown_until = time.time() + cfg["cooldown_base_s"]
                else:
                    cooldown_until = time.time() + cfg["cooldown_base_s"]

            updated = self._db.record_account_probe(
                account_id,
                status_label=status_label,
                status_code=result.account_status_code,
                models=result.models,
                usage_info=result.usage_info,
                last_error=result.error_message,
                cooldown_until=cooldown_until,
                reset_failures=result.healthy,
            )
            if updated is None:
                return acc_now, result
            slot_now.account = updated
            return updated, result

    async def run_with_failover(
        self,
        *,
        model: str | None,
        pinned_account_id: str | None,
        strict_affinity: bool | None,
        attempt_fn: Callable[[AccountLease], Awaitable[Any]],
    ) -> tuple[AccountLease, Any]:
        """Run an operation acquiring a lease with bounded pre-first-chunk failover.

        On success, returns (lease, result); the CALLER owns `await lease.release()`.
        On failure or cancellation, all leases are guaranteed released before raising.
        """
        cfg = self._effective_cfg()
        enforce_strict = cfg["strict_affinity"] if strict_affinity is None else strict_affinity
        budget = 1 if (pinned_account_id is not None and enforce_strict) else max(1, cfg["max_failover_attempts"])
        excluded: set[str] = set()
        last_error: BaseException | None = None

        for _ in range(budget):
            try:
                chosen, lease_gen, timeout_s = await self._reserve_slot(
                    model=model,
                    pinned_account_id=pinned_account_id,
                    strict_affinity=enforce_strict,
                    exclude_ids=excluded,
                )
            except PoolUnavailableError:
                if last_error is not None:
                    raise last_error
                raise

            excluded.add(chosen.account.id)
            lease: AccountLease | None = None
            try:
                client = await self._ensure_client(chosen, lease_gen, timeout_s)
                lease = AccountLease(
                    scheduler=self,
                    account_id=chosen.account.id,
                    client=client,
                    generation=lease_gen,
                )
                result = await attempt_fn(lease)
                return lease, result
            except asyncio.CancelledError:
                if lease is not None:
                    await lease.release()
                else:
                    await self._shielded_release(chosen.account.id, lease_gen)
                raise
            except BaseException as exc:
                kind, message = classify_exception(exc)
                if lease is not None:
                    lease.mark_failure(kind, message)
                    await lease.release()
                else:
                    self.report_failure(
                        chosen.account.id, kind=kind, message=message, generation=lease_gen
                    )
                    await self._shielded_release(chosen.account.id, lease_gen)
                last_error = exc
                if kind == ErrorKind.MODEL_INVALID:
                    raise
                if pinned_account_id is not None and enforce_strict:
                    raise

        assert last_error is not None
        raise last_error

    def list_public_accounts(self) -> list[dict[str, Any]]:
        now = time.time()
        accounts = self._db.list_accounts()
        result: list[dict[str, Any]] = []
        for acc in accounts:
            slot = self._slots.get(acc.id)
            inflight = slot.inflight if slot is not None else 0
            draining = slot.draining if slot is not None else False
            result.append(acc.to_public(inflight=inflight, draining=draining, now=now))
        return result

    def available_models(self) -> list[str]:
        seen: dict[str, None] = {}
        for acc in self._db.list_accounts():
            if not acc.enabled or acc.status == "auth_error":
                continue
            slot = self._slots.get(acc.id)
            if slot is not None and slot.client is not None and slot.client.is_running():
                for name in slot.client.list_models():
                    seen.setdefault(name, None)
            for name in acc.available_models:
                seen.setdefault(name, None)
        return list(seen.keys())

    def summary(self) -> dict[str, Any]:
        now = time.time()
        accounts = self._db.list_accounts()
        total = len(accounts)
        enabled = 0
        healthy = 0
        cooling_down = 0
        auth_errors = 0
        draining = 0
        inflight = 0

        for acc in accounts:
            slot = self._slots.get(acc.id)
            if slot is not None:
                inflight += slot.inflight
                if slot.draining:
                    draining += 1
            if not acc.enabled:
                continue
            enabled += 1
            if acc.status == "auth_error":
                auth_errors += 1
            if acc.cooldown_until > now:
                cooling_down += 1
            elif acc.status != "auth_error":
                healthy += 1

        if total == 0 or enabled == 0:
            ready = False
            reason = "no_enabled_accounts"
        elif healthy == 0 and auth_errors == enabled:
            ready = False
            reason = "all_accounts_auth_error"
        elif healthy == 0:
            ready = False
            reason = "no_healthy_accounts"
        else:
            ready = True
            reason = "ready"

        return {
            "total": total,
            "enabled": enabled,
            "healthy": healthy,
            "cooling_down": cooling_down,
            "auth_errors": auth_errors,
            "draining": draining,
            "inflight": inflight,
            "ready": ready,
            "reason": reason,
        }
