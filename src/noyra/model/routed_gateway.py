"""Model pool selection, gateway failover, and routed request recovery."""

from __future__ import annotations

import base64
import builtins
import json
import logging
import sqlite3
import threading
import time
from collections.abc import Callable, Sequence
from contextlib import ExitStack, suppress
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, ClassVar, cast

from pydantic import BaseModel, ConfigDict, SecretStr

from noyra.core.admission import OperationInvalidated, accounting_scope
from noyra.core.cognitive_waits import (
    cancel_terminal_waits,
    insert_wait_revision,
    terminal_wait_reason,
    wait_counts,
)
from noyra.core.database import Database
from noyra.core.errors import (
    IntegrityError,
    InvalidTransitionError,
    NotFoundError,
    RuntimeOwnershipError,
)
from noyra.core.evidence_capacity import (
    evidence_counts,
    evidence_row_limit,
    require_evidence_capacity,
)
from noyra.core.evidence_schema import MAX_ROUTE_FAILOVERS
from noyra.core.locking import ProcessLock
from noyra.core.private_sources import InvitationWithdrawnError, participant_invitation_withdrawn
from noyra.core.provider_health import ProviderHealthStore
from noyra.core.resource_policy import (
    LIMIT_DIMENSIONS,
)
from noyra.core.types import (
    content_hash,
    new_id,
    utc_now,
)

from .capabilities import (
    CAPABILITY_EXPIRED_STATE,
    CAPABILITY_REVALIDATION_STATES,
    CAPABILITY_RUNTIME_STATES,
    CapabilityProfileStore,
    StoredCapability,
)
from .config import OpenAICompatibleSettings
from .errors import (
    BudgetExhaustedError,
    ModelAuthorizationError,
    ModelCallConflictError,
    ModelCallStateError,
    ModelLifecycleBlockedError,
    ModelResourceInactiveError,
    ProviderCallError,
    StructuredOutputError,
)
from .gateway import ModelGateway
from .ledger import ModelLedger
from .openai_compatible import OpenAICompatibleProvider, connectivity_probe_output_tokens
from .reasoning import reasoning_profile
from .request_identity import is_business_round, logical_key_from_route
from .resource_store import (
    CognitivePool,
    CognitiveResourceGroupRecord,
    CognitiveResourceKeyRecord,
    CognitiveResourceStore,
    resource_group_limits,
)
from .types import (
    BudgetLimits,
    CallRecord,
    GatewayResult,
    ModelMessage,
    ModelPricing,
    OutputT,
    RetryPolicy,
)

# Keep the existing logging category across the split.
_logger = logging.getLogger("noyra.model.resources")


class _ModelProbeOutput(BaseModel):
    """Small structured response used by the explicit operator probe."""

    model_config = ConfigDict(extra="ignore", strict=True)

    ok: bool


@dataclass(frozen=True)
class CognitiveRouteDecisionRecord:
    decision_id: str
    selected_route: str
    pool: str | None
    group_id: str | None
    key_id: str | None
    reason_code: str
    created_at: str


@dataclass(frozen=True)
class _LogicalRouteState:
    """Durable state for one routed logical request.

    The physical ``model_calls`` row is the source of truth.  A routed request
    may have several *known failed* physical calls while failover is in
    progress, but an ``unknown`` (or still in-flight) row fences the logical
    request.  ``retry`` is only returned after the ledger has recorded an
    explicit ``prepare_unknown_retry`` authorization; it carries the original
    group/key/idempotency tuple so a retry cannot silently fail over to a new
    credential.
    """

    call: CallRecord
    group_id: str
    key_id: str
    disposition: str


class RoutedModelGateway(ModelGateway):
    """Routes each cognition purpose to one isolated model pool with bounded failover."""

    requires_explicit_prepared_retry = True

    _logical_route_locks: ClassVar[dict[tuple[str, str, str], tuple[threading.Lock, int]]] = {}
    _logical_route_locks_guard: ClassVar[threading.Lock] = threading.Lock()

    _ECONOMY_PREFIXES = (
        "world_cognition:",
        "interaction_cognition:",
        "research_plan:",
        "research_model_search:",
        "research_assessment:",
        "autonomous_project_formation:",
        "autonomous_project_review:",
    )

    def __init__(
        self,
        database: Database,
        subject_id: str,
        resources: CognitiveResourceStore,
        *,
        legacy_gateway: ModelGateway | None = None,
        provider_factory: Callable[[OpenAICompatibleSettings], Any] = OpenAICompatibleProvider,
        cooldown_seconds: int = 300,
        wait_base_seconds: int = 300,
        wait_max_seconds: int = 21_600,
        max_group_failovers: int = 4,
        capture_model_io: bool = False,
        capture_model_io_getter: Callable[[], bool] | None = None,
        enforce_training_policy: bool = False,
    ):
        routed_model = legacy_gateway.model if legacy_gateway is not None else "routed"
        super().__init__(
            _NoopProvider(),
            ModelLedger(database),
            model=routed_model,
            limits=BudgetLimits(0, 0, 0, 0),
            pricing=ModelPricing(),
            retry_policy=RetryPolicy(max_attempts=1),
            resource_pool="deep",
            capture_model_io=capture_model_io,
            capture_model_io_getter=capture_model_io_getter,
            enforce_training_policy=enforce_training_policy,
        )
        self.database = database
        self.subject_id = subject_id
        self.resources = resources
        self.legacy_gateway = legacy_gateway
        self.provider_factory = provider_factory
        self.cooldown_seconds = cooldown_seconds
        self.wait_base_seconds = wait_base_seconds
        self.wait_max_seconds = wait_max_seconds
        self.max_group_failovers = max_group_failovers
        if (
            type(max_group_failovers) is not int
            or not 0 <= max_group_failovers <= MAX_ROUTE_FAILOVERS
        ):
            raise ValueError("route failovers must be between 0 and 32")
        self.capture_model_io = capture_model_io
        self.capture_model_io_getter = capture_model_io_getter
        self.enforce_training_policy = enforce_training_policy
        self.provider_health = ProviderHealthStore(database)
        self.limits = self._aggregate_limits("deep")

    @property
    def configured_model(self) -> str:
        return self.legacy_gateway.model if self.legacy_gateway is not None else self.model

    @classmethod
    def _try_claim_logical_route(cls, key: tuple[str, str, str]) -> threading.Lock | None:
        with cls._logical_route_locks_guard:
            entry = cls._logical_route_locks.get(key)
            if entry is None:
                lock = threading.Lock()
                users = 0
            else:
                lock, users = entry
            cls._logical_route_locks[key] = (lock, users + 1)
        if lock.acquire(blocking=False):
            return lock
        cls._release_logical_route(key, lock, acquired=False)
        return None

    @classmethod
    def _release_logical_route(
        cls,
        key: tuple[str, str, str],
        lock: threading.Lock,
        *,
        acquired: bool,
    ) -> None:
        if acquired:
            lock.release()
        with cls._logical_route_locks_guard:
            entry = cls._logical_route_locks.get(key)
            if entry is None or entry[0] is not lock:
                return
            users = entry[1] - 1
            if users == 0:
                del cls._logical_route_locks[key]
            else:
                cls._logical_route_locks[key] = (lock, users)

    async def complete_structured(
        self,
        subject_id: str,
        purpose: str,
        messages: Sequence[ModelMessage],
        output_type: type[OutputT],
        *,
        idempotency_key: str,
        max_output_tokens: int = 1024,
        temperature: float = 0.2,
        reasoning_effort: str | None = None,
    ) -> GatewayResult[OutputT]:
        """Serialize one logical request and fail closed on a concurrent owner.

        The lock spans durable route discovery, physical call preparation, and
        the provider request.  It is deliberately non-blocking: a second
        worker must not wait and then issue a duplicate side effect after the
        first worker's outcome becomes ambiguous.
        """
        # One unfinished business round is one identity, even for callers still
        # using pre-upgrade counter/date keys. Explicit operator probes remain
        # independent intentional requests.
        lock_identity = "business-round" if is_business_round(purpose) else idempotency_key
        lock_key = (subject_id, purpose, lock_identity)
        lock = self._try_claim_logical_route(lock_key)
        if lock is None:
            raise ProviderCallError(
                "routed_model_call_in_progress",
                retryable=False,
                outcome_unknown=True,
            )
        # Preserve the previous key-derived fence as well as the business-round
        # fence. Otherwise an upgrade could ignore a still-held v1/v2 lock for
        # exactly the same request. Both use the same fixed 256 bucket files;
        # no per-request files are created in the legacy namespace.
        with ExitStack() as cleanup:
            cleanup.callback(self._release_logical_route, lock_key, lock, acquired=True)
            digests = {
                content_hash(
                    {
                        "subject_id": subject_id,
                        "purpose": purpose,
                        "idempotency_key": identity,
                    }
                )
                for identity in (lock_identity, idempotency_key)
            }
            process_paths = {
                self.database.path.with_name(f".{self.database.path.name}.model-route-locks-v2")
                / f"{int(digest[:8], 16) % 256:02x}.lock"
                for digest in digests
            }
            legacy_paths = {
                self.database.path.with_name(f".{self.database.path.name}.model-route-locks")
                / f"{digest}.lock"
                for digest in digests
            }
            process_paths.update(path for path in legacy_paths if path.exists())
            try:
                # Non-blocking and ordered: collisions conservatively refuse
                # work; failed acquisition still releases every earlier lock.
                for path in sorted(process_paths):
                    process_lock = ProcessLock(path)
                    cleanup.callback(process_lock.release)
                    process_lock.acquire()
            except RuntimeOwnershipError as error:
                raise ProviderCallError(
                    "routed_model_call_in_progress",
                    retryable=False,
                    outcome_unknown=True,
                ) from error
            try:
                return await self._complete_structured_locked(
                    subject_id,
                    purpose,
                    messages,
                    output_type,
                    idempotency_key=idempotency_key,
                    max_output_tokens=max_output_tokens,
                    temperature=temperature,
                    reasoning_effort=reasoning_effort,
                )
            except InvitationWithdrawnError:
                # The logical-route lock still belongs to this task. Settle the
                # local withdrawal without creating a wait or trying another key.
                with self.database.connection() as connection:
                    row = connection.execute(
                        "SELECT d.decision_id FROM cognitive_route_decisions d "
                        "WHERE d.subject_id=? AND d.purpose=? AND NOT EXISTS "
                        "(SELECT 1 FROM cognitive_route_outcomes o "
                        "WHERE o.decision_id=d.decision_id) "
                        "ORDER BY d.rowid DESC LIMIT 1",
                        (subject_id, purpose),
                    ).fetchone()
                if row is not None:
                    with accounting_scope():
                        self._finish_decision(
                            row[0], "deferred", "participant_invitation_withdrawn"
                        )
                raise

    def _invitation_withdrawn(self, purpose: str) -> bool:
        if not purpose.startswith("interaction_cognition:"):
            return False
        interaction_id = purpose.removeprefix("interaction_cognition:").rpartition(":")[0]
        with self.database.connection() as connection:
            return participant_invitation_withdrawn(connection, self.subject_id, interaction_id)

    async def _complete_structured_locked(
        self,
        subject_id: str,
        purpose: str,
        messages: Sequence[ModelMessage],
        output_type: type[OutputT],
        *,
        idempotency_key: str,
        max_output_tokens: int = 1024,
        temperature: float = 0.2,
        reasoning_effort: str | None = None,
    ) -> GatewayResult[OutputT]:
        if subject_id != self.subject_id:
            raise PermissionError("routed model gateway cannot serve another subject")
        pool = self.pool_for_purpose(purpose)
        self.limits = self._aggregate_limits(pool)
        # A routed logical request is fenced by its first ambiguous physical
        # call.  This check must happen before cache recovery, retry timers, or
        # key selection: a later key can never prove that the first provider
        # did not receive the request.
        logical_state = self._logical_route_state(purpose, pool, idempotency_key)
        if logical_state is not None:
            if logical_state.disposition == "retry":
                forced_state = logical_state
            else:
                raise ProviderCallError(
                    "routed_model_call_quarantined",
                    retryable=False,
                    outcome_unknown=True,
                )
        else:
            forced_state = None
        recovered = self._recover_existing(
            purpose,
            pool,
            idempotency_key,
            output_type,
        )
        if recovered is not None and forced_state is None:
            self._resolve_wait(pool, purpose)
            return recovered
        if forced_state is None and not self._retry_due(pool, purpose):
            raise ProviderCallError(
                f"{pool}_pool_waiting",
                retryable=False,
                outcome_unknown=False,
            )
        decision = self._record_decision(
            purpose,
            pool,
            selected_route=f"{pool}_model",
            group_id=None,
            key_id=None,
            reason_code="purpose_classified_locally",
        )
        groups = self.resources.active(subject_id, pool)
        legacy_forced = forced_state is not None and forced_state.group_id == ""
        if legacy_forced:
            # A legacy authorization may only resume its original provider/model,
            # even if stored resources have since been enabled.
            if (
                self.legacy_gateway is None
                or self.legacy_gateway.resource_pool != pool
                or forced_state is None
                or self.legacy_gateway.model != forced_state.call.model
                or self.legacy_gateway.provider.name != forced_state.call.provider
            ):
                raise ProviderCallError(
                    "routed_unknown_retry_route_unavailable", retryable=False, outcome_unknown=True
                )
            groups = []
        if forced_state is not None and not legacy_forced and not groups:
            self._finish_decision(
                decision.decision_id,
                "deferred",
                "unknown_retry_route_unavailable",
            )
            raise ProviderCallError(
                "routed_unknown_retry_route_unavailable",
                retryable=False,
                outcome_unknown=True,
            )
        if not groups and self.legacy_gateway is not None:
            if self.legacy_gateway.resource_pool != pool:
                self._record_unavailable(pool, purpose, "pool_not_configured")
                self._finish_decision(
                    decision.decision_id,
                    "deferred",
                    "pool_not_configured",
                )
                raise ProviderCallError(
                    f"{pool}_pool_unavailable", retryable=False, outcome_unknown=False
                )
            groups = []
        if not groups:
            if self.legacy_gateway is None:
                self._record_unavailable(pool, purpose, "pool_not_configured")
                self._finish_decision(decision.decision_id, "deferred", "pool_not_configured")
                raise ProviderCallError(
                    f"{pool}_pool_unavailable", retryable=False, outcome_unknown=False
                )
            started = time.monotonic()
            try:
                result = await self.legacy_gateway.complete_structured(
                    subject_id,
                    purpose,
                    messages,
                    output_type,
                    idempotency_key=(
                        forced_state.call.idempotency_key
                        if legacy_forced and forced_state is not None
                        else idempotency_key
                    ),
                    max_output_tokens=max_output_tokens,
                    temperature=temperature,
                    reasoning_effort=reasoning_effort,
                )
            except Exception:
                self._record_unavailable(pool, purpose, "legacy_pool_failed")
                self._finish_decision(
                    decision.decision_id,
                    "failed",
                    "legacy_pool_failed",
                    latency_ms=int((time.monotonic() - started) * 1000),
                )
                raise
            self._resolve_wait(pool, purpose)
            self._finish_decision(
                decision.decision_id,
                "cached" if result.cached else "succeeded",
                "legacy_pool_succeeded",
                result=result,
                latency_ms=int((time.monotonic() - started) * 1000),
            )
            return result

        if forced_state is not None:
            # Explicit unknown retry is bound to the original route.  Do not
            # call ``select_key`` (which increments selection_count), rotate a
            # credential, or allow failover to another group.
            try:
                forced_group = self.resources.get(forced_state.group_id, subject_id=self.subject_id)
                forced_key = next(
                    key
                    for key in self.resources.keys(
                        forced_state.group_id, subject_id=self.subject_id
                    )
                    if key.key_id == forced_state.key_id
                )
            except (LookupError, IntegrityError, NotFoundError, StopIteration) as error:
                self._finish_decision(
                    decision.decision_id,
                    "deferred",
                    "unknown_retry_route_unavailable",
                )
                raise ProviderCallError(
                    "routed_unknown_retry_route_unavailable",
                    retryable=False,
                    outcome_unknown=True,
                ) from error
            if (
                forced_group.pool != pool
                or forced_group.status != "active"
                or forced_key.status == "revoked"
            ):
                self._finish_decision(
                    decision.decision_id,
                    "deferred",
                    "unknown_retry_route_unavailable",
                )
                raise ProviderCallError(
                    "routed_unknown_retry_route_unavailable",
                    retryable=False,
                    outcome_unknown=True,
                )
            groups = [forced_group]
        else:
            groups = self._weighted_group_order(groups)
        terminal_error: Exception | None = None
        route_in_progress = False
        expired_revalidation_attempted = False
        attempts = 0
        for group in groups:
            if attempts >= self.max_group_failovers:
                break
            tried_keys: set[str] = set()
            while attempts < self.max_group_failovers:
                if forced_state is not None:
                    key = forced_key if attempts == 0 else None
                else:
                    key = self.resources.select_key(group.group_id, subject_id=self.subject_id)
                if key is None or key.key_id in tried_keys:
                    break
                tried_keys.add(key.key_id)
                route_permit = self.provider_health.claim_route(
                    self.subject_id, "model", group.group_id
                )
                if route_permit is None:
                    break
                attempts += 1
                routed_idempotency = (
                    forced_state.call.idempotency_key
                    if forced_state is not None
                    else (
                        f"{self._route_prefix(idempotency_key, pool)}{group.group_id}:"
                        f"key:{key.key_id}:selection:{key.selection_count}"
                    )
                )
                decision = self._assign_decision(decision, group.group_id, key.key_id)
                attempt_number = attempts
                started = time.monotonic()
                self._record_attempt(
                    decision.decision_id,
                    group.group_id,
                    key.key_id,
                    attempt_number,
                    "selected",
                    "resource_selected",
                    0,
                )
                try:
                    gateway, capability = self._gateway_with_capability(group, key)
                    expired_revalidation_attempted = bool(
                        group.reasoning_effort is not None
                        and capability is not None
                        and capability.effort_status(group.reasoning_effort)
                        == CAPABILITY_EXPIRED_STATE
                    )
                except Exception as error:
                    latency = int((time.monotonic() - started) * 1000)
                    self._record_attempt(
                        decision.decision_id,
                        group.group_id,
                        key.key_id,
                        attempt_number,
                        "failed",
                        error.code
                        if isinstance(error, ProviderCallError)
                        else type(error).__name__,
                        latency,
                    )
                    terminal_error = error
                    if forced_state is not None or (
                        isinstance(error, ProviderCallError)
                        and error.code == "model_capability_probe_required"
                    ):
                        break
                    continue
                settlement = ExitStack()
                try:
                    try:
                        result = await gateway.complete_structured(
                            subject_id,
                            purpose,
                            messages,
                            output_type,
                            idempotency_key=routed_idempotency,
                            max_output_tokens=max_output_tokens,
                            temperature=temperature,
                            reasoning_effort=reasoning_effort,
                        )
                    finally:
                        # Enter only AFTER gateway dispatch and settlement return.
                        # No new model work or subject commits run in this scope.
                        settlement.enter_context(accounting_scope())
                except ModelCallConflictError:
                    self._record_attempt(
                        decision.decision_id,
                        group.group_id,
                        key.key_id,
                        attempt_number,
                        "failed",
                        "prepared_request_context_changed",
                        int((time.monotonic() - started) * 1000),
                    )
                    self._finish_decision(
                        decision.decision_id, "deferred", "prepared_request_context_changed"
                    )
                    raise
                except InvitationWithdrawnError:
                    self._record_attempt(
                        decision.decision_id,
                        group.group_id,
                        key.key_id,
                        attempt_number,
                        "failed",
                        "participant_invitation_withdrawn",
                        int((time.monotonic() - started) * 1000),
                    )
                    raise
                except (ProviderCallError, StructuredOutputError) as error:
                    if self._invitation_withdrawn(purpose):
                        self._record_attempt(
                            decision.decision_id,
                            group.group_id,
                            key.key_id,
                            attempt_number,
                            "failed",
                            "participant_invitation_withdrawn",
                            int((time.monotonic() - started) * 1000),
                        )
                        raise InvitationWithdrawnError(
                            "participant invitation has been withdrawn"
                        ) from error
                    latency = int((time.monotonic() - started) * 1000)
                    if isinstance(error, ProviderCallError) and (
                        error.code
                        in {"provider_reasoning_effort_rejected", "model_capability_probe_required"}
                    ):
                        self._record_attempt(
                            decision.decision_id,
                            group.group_id,
                            key.key_id,
                            attempt_number,
                            "failed",
                            error.code,
                            latency,
                        )
                        self._finish_decision(decision.decision_id, "failed", error.code)
                        settlement.close()
                        if error.code == "provider_reasoning_effort_rejected":
                            self._observe_reasoning(group, capability, rejected=True)
                        raise
                    with suppress(Exception):
                        self.provider_health.record_attempt(
                            self.subject_id,
                            "model",
                            group.group_id,
                            f"{routed_idempotency}:attempt:{attempt_number}",
                            False,
                            latency,
                            (
                                "outcome_unknown"
                                if isinstance(error, ProviderCallError) and error.outcome_unknown
                                else getattr(error, "code", type(error).__name__)
                            ),
                            cooldown_seconds=self.cooldown_seconds,
                            permit=route_permit,
                            outcome_unknown=(
                                isinstance(error, ProviderCallError) and error.outcome_unknown
                            ),
                        )
                    self.resources.record_failure(
                        key.key_id,
                        getattr(error, "category", getattr(error, "code", type(error).__name__)),
                        cooldown_seconds=self.cooldown_seconds,
                        subject_id=self.subject_id,
                    )
                    self._record_attempt(
                        decision.decision_id,
                        group.group_id,
                        key.key_id,
                        attempt_number,
                        (
                            "unknown"
                            if isinstance(error, ProviderCallError) and error.outcome_unknown
                            else "failed"
                        ),
                        getattr(error, "code", type(error).__name__),
                        latency,
                    )
                    terminal_error = error
                    if expired_revalidation_attempted:
                        # One real attempt per expired route; do not rotate its keys.
                        break
                    if forced_state is None and not self.provider_health.route_eligible(
                        self.subject_id, "model", group.group_id
                    ):
                        # A provider-level cooldown applies to the whole group,
                        # including its other keys. Continue with the next
                        # configured priority group instead of hammering it.
                        break
                    if forced_state is not None or (
                        isinstance(error, ProviderCallError) and error.outcome_unknown
                    ):
                        break
                except ModelLifecycleBlockedError:
                    # Local dispatch denial is neither an in-flight provider
                    # request nor resource failure. Preserve the real reason.
                    self._record_attempt(
                        decision.decision_id,
                        group.group_id,
                        key.key_id,
                        attempt_number,
                        "failed",
                        "model_lifecycle_blocked",
                        int((time.monotonic() - started) * 1000),
                    )
                    self._finish_decision(
                        decision.decision_id, "deferred", "model_lifecycle_blocked"
                    )
                    raise
                except (BudgetExhaustedError, ModelCallStateError) as error:
                    if self._invitation_withdrawn(purpose):
                        self._record_attempt(
                            decision.decision_id,
                            group.group_id,
                            key.key_id,
                            attempt_number,
                            "failed",
                            "participant_invitation_withdrawn",
                            int((time.monotonic() - started) * 1000),
                        )
                        raise InvitationWithdrawnError(
                            "participant invitation has been withdrawn"
                        ) from error
                    latency = int((time.monotonic() - started) * 1000)
                    self._record_attempt(
                        decision.decision_id,
                        group.group_id,
                        key.key_id,
                        attempt_number,
                        "failed",
                        type(error).__name__,
                        latency,
                    )
                    terminal_error = error
                    if isinstance(error, ModelCallStateError) and not isinstance(
                        error, ModelAuthorizationError
                    ):
                        # Another worker may have claimed the same logical
                        # request between route inspection and durable
                        # preparation.  This is not a provider failure and
                        # must never trigger credential failover.
                        route_in_progress = True
                    break
                except InvalidTransitionError as error:
                    if str(error) != "evidence_capacity_reached":
                        raise
                    self._record_attempt(
                        decision.decision_id,
                        group.group_id,
                        key.key_id,
                        attempt_number,
                        "failed",
                        "evidence_capacity_reached",
                        int((time.monotonic() - started) * 1000),
                    )
                    self._finish_decision(
                        decision.decision_id, "failed", "evidence_capacity_reached"
                    )
                    raise
                else:
                    latency = int((time.monotonic() - started) * 1000)
                    with suppress(Exception):
                        self.provider_health.record_attempt(
                            self.subject_id,
                            "model",
                            group.group_id,
                            f"{routed_idempotency}:attempt:{attempt_number}",
                            True,
                            latency,
                            None,
                            cooldown_seconds=self.cooldown_seconds,
                            permit=route_permit,
                        )
                    self.resources.record_success(key.key_id, subject_id=self.subject_id)
                    self._record_attempt(
                        decision.decision_id,
                        group.group_id,
                        key.key_id,
                        attempt_number,
                        "succeeded",
                        "provider_call_succeeded",
                        latency,
                    )
                    self._resolve_wait(pool, purpose)
                    self._finish_decision(
                        decision.decision_id,
                        "cached" if result.cached else "succeeded",
                        "resource_pool_succeeded",
                        result=result,
                        latency_ms=latency,
                    )
                    settlement.close()
                    if not result.cached:
                        self._observe_reasoning(group, capability)
                    return result
                finally:
                    settlement.close()
                    await self._close_gateway(gateway)
            if expired_revalidation_attempted:
                break
            if isinstance(terminal_error, ProviderCallError) and terminal_error.outcome_unknown:
                break
            if forced_state is not None:
                # An explicitly-authorized retry is still pinned to the
                # original route even when it has a known terminal failure.
                break
            if isinstance(terminal_error, BudgetExhaustedError):
                continue
            if isinstance(terminal_error, ModelCallStateError):
                break
        if isinstance(terminal_error, ProviderCallError) and terminal_error.outcome_unknown:
            self._record_unavailable(
                pool,
                purpose,
                "model_outcome_unknown_quarantined",
                force=True,
            )
            self._finish_decision(
                decision.decision_id,
                "deferred",
                "model_outcome_unknown_quarantined",
            )
            raise terminal_error
        if route_in_progress:
            self._record_unavailable(
                pool,
                purpose,
                "routed_model_call_in_progress",
                force=True,
            )
            self._finish_decision(
                decision.decision_id,
                "deferred",
                "routed_model_call_in_progress",
            )
            raise ProviderCallError(
                "routed_model_call_in_progress",
                retryable=False,
                outcome_unknown=True,
            ) from terminal_error
        self._record_unavailable(pool, purpose, "all_pool_resources_unavailable")
        self._finish_decision(decision.decision_id, "failed", "all_pool_resources_unavailable")
        if terminal_error is not None:
            raise terminal_error
        raise ProviderCallError(f"{pool}_pool_unavailable", retryable=False, outcome_unknown=False)

    @classmethod
    def pool_for_purpose(cls, purpose: str) -> CognitivePool:
        if purpose.startswith(cls._ECONOMY_PREFIXES):
            return "economy"
        return "deep"

    def limits_for_pool(self, pool: CognitivePool) -> BudgetLimits:
        return self._aggregate_limits(pool)

    def _logical_route_state(
        self, purpose: str, pool: CognitivePool, idempotency_key: str
    ) -> _LogicalRouteState | None:
        """Return the durable fence for a routed logical request.

        Physical calls intentionally include the selected group/key in their
        idempotency key so ordinary, *known* provider failures can fail over.
        That suffix is also the durable binding needed to stop an ambiguous
        call from rotating credentials on the next tick.  We inspect all
        matching physical rows in creation order and fail closed if any row is
        unknown or still in flight.  A prepared row is admitted only when the
        append-only operator authorization audit exists.
        """

        prefix = self._route_prefix(idempotency_key, pool)
        legacy_prefix = self._legacy_route_prefix(idempotency_key, pool)
        business_round = is_business_round(purpose)
        with self.database.connection() as connection:
            rows = connection.execute(
                "SELECT * FROM model_calls WHERE subject_id = ? AND purpose = ? "
                "AND resource_pool = ? AND ("
                "substr(idempotency_key, 1, ?) = ? OR "
                "substr(idempotency_key, 1, ?) = ? OR "
                "(? AND ("
                "status IN ('prepared','executing','unknown') OR "
                "(status='failed' AND EXISTS (SELECT 1 FROM audit_records a "
                "INDEXED BY idx_audit_subject_action_call "
                "WHERE a.subject_id=model_calls.subject_id "
                "AND a.action='model_unknown_retry_authorized' AND json_valid(a.payload_json) "
                "AND json_extract(a.payload_json,'$.call_id')=model_calls.call_id) "
                "AND NOT (EXISTS (SELECT 1 FROM audit_records a "
                "INDEXED BY idx_audit_subject_action_call "
                "WHERE a.subject_id=model_calls.subject_id "
                "AND a.action='model_unknown_retry_closed' AND json_valid(a.payload_json) "
                "AND json_extract(a.payload_json,'$.call_id')=model_calls.call_id) "
                "OR (model_calls.error_code='operator_cancelled' AND EXISTS "
                "(SELECT 1 FROM audit_records a "
                "INDEXED BY idx_audit_subject_action_call "
                "WHERE a.subject_id=model_calls.subject_id "
                "AND a.action='model_unknown_retry_cancelled' AND json_valid(a.payload_json) "
                "AND json_extract(a.payload_json,'$.call_id')=model_calls.call_id))))))) "
                "ORDER BY created_at, call_id LIMIT 257",
                (
                    self.subject_id,
                    purpose,
                    pool,
                    len(prefix),
                    prefix,
                    len(legacy_prefix),
                    legacy_prefix,
                    business_round,
                ),
            ).fetchall()
            if len(rows) > 256:
                row = rows[0]
                _matched, metadata = self._route_metadata(
                    str(row["idempotency_key"]), idempotency_key, pool
                )
                return _LogicalRouteState(
                    self.ledger._call_from_row(row),
                    metadata[0] if metadata else "",
                    metadata[1] if metadata else "",
                    "quarantine",
                )
            if not rows:
                return None
            call_ids = [str(row["call_id"]) for row in rows]
            placeholders = ",".join("?" for _ in call_ids)
            audit_rows = connection.execute(
                "SELECT action, payload_json FROM audit_records "
                "INDEXED BY idx_audit_subject_action_call "
                "WHERE subject_id = ? AND action IN "
                "('model_unknown_retry_authorized', 'model_unknown_retry_cancelled', "
                "'model_unknown_retry_closed') "
                "AND json_valid(payload_json) "
                f"AND json_extract(payload_json, '$.call_id') IN ({placeholders}) "
                "ORDER BY occurred_at, audit_id",
                (self.subject_id, *call_ids),
            ).fetchall()

        authorized_call_ids: set[str] = set()
        cancelled_call_ids: set[str] = set()
        closed_call_ids: set[str] = set()
        for audit_row in audit_rows:
            try:
                payload = json.loads(str(audit_row["payload_json"]))
            except (TypeError, ValueError):
                # Integrity verification owns malformed audit payloads.  A
                # malformed authorization must never grant a retry here.
                continue
            if isinstance(payload, dict) and isinstance(payload.get("call_id"), str):
                call_id = payload["call_id"]
                if audit_row["action"] == "model_unknown_retry_cancelled":
                    cancelled_call_ids.add(call_id)
                elif audit_row["action"] == "model_unknown_retry_closed":
                    closed_call_ids.add(call_id)
                else:
                    authorized_call_ids.add(call_id)

        retry_state: _LogicalRouteState | None = None
        for row in rows:
            physical_key = str(row["idempotency_key"])
            try:
                logical_key = (
                    logical_key_from_route(physical_key, pool)
                    if business_round
                    else idempotency_key
                )
                matched, metadata = self._route_metadata(physical_key, logical_key, pool)
            except ModelCallStateError:
                matched, metadata = True, None
            if not matched:
                if (
                    business_round
                    and not physical_key.startswith("noyra-route-")
                    and (row["resource_group_id"] is None)
                ):
                    # Direct legacy rows have no routed suffix, but still fence
                    # the business round. Empty route metadata pins an explicit
                    # retry to the original legacy gateway below.
                    metadata = ("", "")
                else:
                    if business_round and row["status"] in {"prepared", "executing", "unknown"}:
                        return _LogicalRouteState(
                            self.ledger._call_from_row(row), "", "", "quarantine"
                        )
                    continue
            if metadata is None or (metadata[0] and str(row["resource_group_id"]) != metadata[0]):
                call = self.ledger._call_from_row(row)
                return _LogicalRouteState(
                    call,
                    metadata[0] if metadata else "",
                    metadata[1] if metadata else "",
                    "quarantine",
                )
            group_id, key_id = metadata
            call = self.ledger._call_from_row(row)
            status = str(row["status"])
            if status == "unknown" or status == "executing":
                return _LogicalRouteState(call, group_id, key_id, "quarantine")
            if status == "prepared":
                if call.call_id in authorized_call_ids:
                    if retry_state is not None:
                        # Two independently authorized prepared rows mean the
                        # logical request already forked; do not guess which
                        # physical route is safe to execute.
                        return _LogicalRouteState(call, group_id, key_id, "quarantine")
                    retry_state = _LogicalRouteState(call, group_id, key_id, "retry")
                    continue
                return _LogicalRouteState(call, group_id, key_id, "quarantine")
            if (
                status == "failed"
                and call.call_id in authorized_call_ids
                and call.call_id not in closed_call_ids
                and not (
                    str(row["error_code"]) == "operator_cancelled"
                    and call.call_id in cancelled_call_ids
                )
            ):
                # One explicitly-authorized physical retry is terminal when
                # it fails. A later tick cannot treat the durable audit row as
                # unlimited permission to rotate credentials and call again.
                return _LogicalRouteState(call, group_id, key_id, "quarantine")
        return retry_state

    @staticmethod
    def _route_prefix(idempotency_key: str, pool: CognitivePool) -> str:
        encoded = base64.urlsafe_b64encode(idempotency_key.encode("utf-8")).decode("ascii")
        return f"noyra-route-v2:{encoded}:pool:{pool}:group:"

    @staticmethod
    def _legacy_route_prefix(idempotency_key: str, pool: CognitivePool) -> str:
        return f"{idempotency_key}:pool:{pool}:group:"

    @classmethod
    def _route_metadata(
        cls,
        physical_key: str,
        idempotency_key: str,
        pool: CognitivePool,
    ) -> tuple[bool, tuple[str, str] | None]:
        """Match and parse v2 routes without delimiter-prefix collisions.

        Legacy routes remain readable, but their logical component is recovered
        from the final pool marker and must equal the requested key exactly.
        This prevents a legacy key containing ``:pool:`` from masquerading as a
        shorter logical key.
        """
        prefix = cls._route_prefix(idempotency_key, pool)
        if physical_key.startswith(prefix):
            return True, cls._parse_route_suffix(physical_key[len(prefix) :])
        legacy_prefix = cls._legacy_route_prefix(idempotency_key, pool)
        if not physical_key.startswith(legacy_prefix):
            return False, None
        marker = f":pool:{pool}:group:"
        marker_index = physical_key.rfind(marker)
        if (
            marker_index < 0
            or physical_key[:marker_index] != idempotency_key
            or physical_key.find(marker) != marker_index
        ):
            # The row passed the broad legacy prefix query but its delimiter
            # structure is not an exact legacy route for this logical key.
            # Return a *matched malformed* result so the caller quarantines it
            # instead of silently failing over to another provider route.
            return True, None
        return True, cls._parse_route_suffix(physical_key[marker_index + len(marker) :])

    @staticmethod
    def _parse_route_suffix(remainder: str) -> tuple[str, str] | None:
        group_id, marker, remainder = remainder.partition(":key:")
        if not marker or not group_id:
            return None
        key_id, marker, selection = remainder.rpartition(":selection:")
        if not marker or not key_id or not selection.isdigit():
            return None
        return group_id, key_id

    def _retry_due(self, pool: CognitivePool, purpose: str) -> bool:
        now = utc_now()
        with self.database.connection() as connection:
            row = connection.execute(
                "SELECT status, next_retry_at FROM waiting_cognitive_tasks "
                "WHERE subject_id = ? AND pool = ? AND purpose = ?",
                (self.subject_id, pool, purpose),
            ).fetchone()
        return row is None or row["status"] != "waiting" or row["next_retry_at"] <= now

    def _recover_existing(
        self,
        purpose: str,
        pool: CognitivePool,
        idempotency_key: str,
        output_type: type[OutputT],
    ) -> GatewayResult[OutputT] | None:
        prefix = self._route_prefix(idempotency_key, pool)
        legacy_prefix = self._legacy_route_prefix(idempotency_key, pool)
        with self.database.connection() as connection:
            rows = connection.execute(
                "SELECT * FROM model_calls WHERE subject_id = ? AND purpose = ? "
                "AND resource_pool = ? AND ("
                "substr(idempotency_key, 1, ?) = ? OR "
                "substr(idempotency_key, 1, ?) = ?) "
                "AND status = 'succeeded' ORDER BY completed_at DESC LIMIT 257",
                (
                    self.subject_id,
                    purpose,
                    pool,
                    len(prefix),
                    prefix,
                    len(legacy_prefix),
                    legacy_prefix,
                ),
            ).fetchall()
        matching = []
        for row in rows:
            matched, metadata = self._route_metadata(
                str(row["idempotency_key"]), idempotency_key, pool
            )
            if matched and metadata is not None:
                matching.append(row)
        if not matching:
            return None
        return ModelGateway._cached_result(self.ledger._call_from_row(matching[0]), output_type)

    async def test_resource(self, group_id: str, *, subject_id: str) -> dict[str, Any]:
        """Run one explicit, budgeted probe against exactly one resource.

        The probe is separate from routed cognition: it never silently fails
        over to another group, and the normal model ledger records its cost and
        provider outcome. It is only invoked by an operator action.
        """
        group = self.resources.get(group_id, subject_id=subject_id)
        if group.status != "active":
            raise ModelResourceInactiveError("model resource must be active for testing")
        key = self.resources.select_key(group.group_id, subject_id=subject_id)
        if key is None:
            raise ProviderCallError(
                "model_resource_key_unavailable", retryable=False, outcome_unknown=False
            )
        # A probe is one deliberate billable attempt. It must not inherit a
        # resource's normal cognition retry policy and quietly spend several
        # attempts from a single operator click.
        gateway, capability = self._gateway_with_capability(group, key, operator_probe=True)
        started = time.monotonic()
        purpose = f"operator_model_test:{group.group_id}"
        idempotency_key = f"{purpose}:{new_id('probe')}"
        messages = (
            ModelMessage(
                role="system",
                content=(
                    "You are responding to a connectivity probe. Return only JSON "
                    '{"ok":true}; do not perform any action.'
                ),
            ),
            ModelMessage(role="user", content="Connectivity probe."),
        )
        try:
            result = await gateway.complete_structured(
                subject_id,
                purpose,
                messages,
                _ModelProbeOutput,
                idempotency_key=idempotency_key,
                max_output_tokens=connectivity_probe_output_tokens(
                    group.model, group.reasoning_effort
                ),
                temperature=0,
            )
            if not result.output.ok:
                raise StructuredOutputError("model_test_output_invalid")
        except ProviderCallError as error:
            if error.code == "provider_reasoning_effort_rejected":
                self._observe_reasoning(group, capability, rejected=True)
                raise
            self.resources.record_failure(
                key.key_id,
                getattr(error, "category", getattr(error, "code", type(error).__name__)),
                cooldown_seconds=self.cooldown_seconds,
                subject_id=subject_id,
            )
            raise
        except StructuredOutputError:
            # The provider was reachable and the ledger has a known terminal
            # failure. Keep the credential healthy; invalid structured output
            # is a provider/model contract issue, not proof that the API key is
            # bad.
            raise
        except (BudgetExhaustedError, ModelCallStateError):
            raise
        else:
            if not result.cached and group.reasoning_effort is not None:
                CapabilityProfileStore(self.database).record_probe_success(
                    subject_id,
                    group.provider_type,
                    group.base_url,
                    group.model,
                    group.reasoning_effort,
                )
            self.resources.record_success(key.key_id, subject_id=subject_id)
            return {
                "group_id": group.group_id,
                "model": group.model,
                "key_id": key.key_id,
                "status": "succeeded",
                "ok": result.output.ok,
                "cached": result.cached,
                "call_id": result.call_id,
                "latency_ms": int((time.monotonic() - started) * 1000),
            }
        finally:
            await self._close_gateway(gateway)

    def pool_status(self) -> dict[str, dict[str, Any]]:
        result: dict[str, dict[str, Any]] = {}
        pools: tuple[CognitivePool, CognitivePool] = ("economy", "deep")
        reset_at = (
            (datetime.now(UTC) + timedelta(days=1))
            .replace(hour=0, minute=0, second=0, microsecond=0)
            .isoformat()
        )
        for pool in pools:
            groups = self.resources.active(self.subject_id, pool)
            limits = self._aggregate_limits(pool)
            usage = self.ledger.budget_status(
                self.subject_id,
                limits,
                resource_pool=pool,
            )
            with self.database.connection() as connection:
                waits = wait_counts(connection, self.subject_id, pool)
            result[pool] = {
                "status": "healthy"
                if any(
                    group.available_key_count > 0 and not group.cost_only_blocked
                    for group in groups
                )
                else "unavailable",
                "group_count": len(groups),
                "cost_only_blocked_count": sum(group.cost_only_blocked for group in groups),
                "key_count": sum(group.key_count for group in groups),
                "available_key_count": sum(group.available_key_count for group in groups),
                "today_attempts": usage.attempts,
                "today_input_tokens": usage.input_tokens,
                "today_output_tokens": usage.output_tokens,
                "today_cost_microusd": usage.cost_microusd,
                "pressure": usage.pressure,
                **waits,
                "budget_reset_at_utc": reset_at,
            }
        return result

    async def aclose(self) -> None:
        if self.legacy_gateway is not None:
            close = getattr(self.legacy_gateway.provider, "aclose", None)
            if close is not None:
                await close()

    def _gateway(
        self,
        group: CognitiveResourceGroupRecord,
        key: CognitiveResourceKeyRecord,
        *,
        max_attempts: int | None = None,
    ) -> ModelGateway:
        return self._gateway_with_capability(group, key, max_attempts=max_attempts)[0]

    def _observe_reasoning(
        self,
        group: CognitiveResourceGroupRecord,
        capability: StoredCapability | None,
        *,
        rejected: bool = False,
    ) -> None:
        effort = group.reasoning_effort
        if effort is None or (
            not rejected
            and (
                capability is None
                or capability.effort_status(effort) not in CAPABILITY_REVALIDATION_STATES
            )
        ):
            return
        # A paused or drained runtime may still settle the provider ledger, but
        # may not publish new capability evidence from a stale operation.
        try:
            CapabilityProfileStore(self.database).record_runtime_observation(
                self.subject_id,
                group.provider_type,
                group.base_url,
                group.model,
                effort,
                rejected=rejected,
                expected=capability,
            )
        except (OperationInvalidated, PermissionError):
            return
        except (sqlite3.Error, IntegrityError, OSError):
            # Observation failure must not change an already-settled call.
            _logger.warning("Could not store model reasoning capability observation")

    def _gateway_with_capability(
        self,
        group: CognitiveResourceGroupRecord,
        key: CognitiveResourceKeyRecord,
        *,
        max_attempts: int | None = None,
        operator_probe: bool = False,
    ) -> tuple[ModelGateway, StoredCapability | None]:
        effort = group.reasoning_effort
        capabilities = CapabilityProfileStore(self.database)

        def current_capability() -> StoredCapability | None:
            return capabilities.get(
                self.subject_id, group.provider_type, group.base_url, group.model
            )

        def require_reasoning_capability(profile: StoredCapability | None) -> None:
            if effort is None:
                return
            if profile is None:
                allowed = (
                    capability is None
                    and reasoning_profile(group.model, group.provider_type).supported
                )
            else:
                state = profile.effort_status(effort)
                allowed = state in CAPABILITY_RUNTIME_STATES and (
                    state != CAPABILITY_EXPIRED_STATE or expired_revalidation
                )
            if not allowed:
                raise ProviderCallError(
                    "model_capability_probe_required", retryable=False, outcome_unknown=False
                )

        def check_before_send() -> None:
            require_reasoning_capability(current_capability())

        capability = current_capability() if effort is not None else None
        expired_revalidation = (
            effort is not None
            and capability is not None
            and capability.effort_status(effort) == CAPABILITY_EXPIRED_STATE
        )
        if effort is not None and not operator_probe:
            require_reasoning_capability(capability)
        settings = OpenAICompatibleSettings(
            base_url=group.base_url,
            model=group.model,
            api_key=SecretStr(self.resources.api_key(key.key_id, subject_id=self.subject_id)),
        )
        provider = self.provider_factory(settings)
        return ModelGateway(
            provider,
            self.ledger,
            model=group.model,
            limits=self._limits_for_group(group),
            pricing=ModelPricing(
                group.input_microusd_per_million,
                group.output_microusd_per_million,
            ),
            retry_policy=RetryPolicy(
                max_attempts=1
                if operator_probe or expired_revalidation
                else max_attempts or group.max_attempts
            ),
            resource_pool=group.pool,
            resource_group_id=group.group_id,
            pool_limits=self._aggregate_limits(group.pool),
            resource_revision=group.limit_revision,
            resource_key_id=key.key_id,
            resource_key_fingerprint=key.key_fingerprint,
            reasoning_effort=group.reasoning_effort,
            reasoning_capability_verified=effort is not None,
            request_capability_check=check_before_send
            if effort is not None and not operator_probe
            else None,
            capture_model_io=self.capture_model_io,
            capture_model_io_getter=self.capture_model_io_getter,
            enforce_training_policy=self.enforce_training_policy,
        ), capability

    def _weighted_group_order(
        self, groups: Sequence[CognitiveResourceGroupRecord]
    ) -> builtins.list[CognitiveResourceGroupRecord]:
        """Choose the least-used weighted share within each priority tier."""
        if not groups:
            return []
        groups = [
            group
            for group in groups
            if self.provider_health.route_eligible(self.subject_id, "model", group.group_id)
        ]
        if not groups:
            return []
        group_ids = [group.group_id for group in groups]
        placeholders = ",".join("?" for _ in group_ids)
        with self.database.connection() as connection:
            rows = connection.execute(
                "SELECT group_id, COUNT(*) AS selections FROM cognitive_route_attempts "
                f"WHERE subject_id = ? AND group_id IN ({placeholders}) "
                "AND outcome = 'selected' GROUP BY group_id",
                (self.subject_id, *group_ids),
            ).fetchall()
        selections = {str(row["group_id"]): int(row["selections"]) for row in rows}
        return sorted(
            groups,
            key=lambda group: (
                group.priority,
                selections.get(group.group_id, 0) / group.weight,
                group.label,
            ),
        )

    async def _close_gateway(self, gateway: ModelGateway) -> None:
        close = getattr(gateway.provider, "aclose", None)
        if close is not None:
            await close()

    def _record_decision(
        self,
        purpose: str,
        pool: str,
        *,
        selected_route: str,
        group_id: str | None,
        key_id: str | None,
        reason_code: str,
    ) -> CognitiveRouteDecisionRecord:
        now = utc_now()
        decision_id = new_id("croute")
        payload = {
            "decision_id": decision_id,
            "subject_id": self.subject_id,
            "purpose": purpose,
            "task_kind": purpose.split(":", 1)[0],
            "selected_route": selected_route,
            "pool": pool,
            "group_id": group_id,
            "key_id": key_id,
            "importance": 0.5,
            "risk": 0.3 if pool == "economy" else 0.8,
            "ambiguity": 0.4,
            "reason_code": reason_code,
            "created_at": now,
        }
        with self.database.transaction() as connection:
            require_evidence_capacity(connection, self.subject_id, "cognitive_route_decisions")
            connection.execute(
                """INSERT INTO cognitive_route_decisions(
                    decision_id, subject_id, purpose, task_kind, selected_route, pool,
                    group_id, key_id, importance, risk, ambiguity, reason_code, state_hash,
                    created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    decision_id,
                    self.subject_id,
                    purpose,
                    payload["task_kind"],
                    selected_route,
                    pool,
                    group_id,
                    key_id,
                    payload["importance"],
                    payload["risk"],
                    payload["ambiguity"],
                    reason_code,
                    content_hash(payload),
                    now,
                ),
            )
        return CognitiveRouteDecisionRecord(
            decision_id, selected_route, pool, group_id, key_id, reason_code, now
        )

    def _assign_decision(
        self, decision: CognitiveRouteDecisionRecord, group_id: str, key_id: str
    ) -> CognitiveRouteDecisionRecord:
        # The immutable decision is the pool choice. Concrete attempts are recorded separately.
        return CognitiveRouteDecisionRecord(
            decision.decision_id,
            decision.selected_route,
            decision.pool,
            group_id,
            key_id,
            decision.reason_code,
            decision.created_at,
        )

    def _record_attempt(
        self,
        decision_id: str,
        group_id: str,
        key_id: str,
        attempt_number: int,
        outcome: str,
        reason_code: str,
        latency_ms: int,
    ) -> None:
        now = utc_now()
        payload = {
            "subject_id": self.subject_id,
            "decision_id": decision_id,
            "group_id": group_id,
            "key_id": key_id,
            "attempt_number": attempt_number,
            "outcome": outcome,
            "reason_code": reason_code,
            "latency_ms": latency_ms,
            "created_at": now,
        }
        with self.database.transaction() as connection:
            # Selection reserves its matching terminal row; settlement never checks capacity.
            existing = connection.execute(
                "SELECT outcome FROM cognitive_route_attempts "
                "WHERE decision_id=? AND attempt_number=?",
                (decision_id, attempt_number),
            ).fetchall()
            if (
                any(row[0] != "selected" for row in existing)
                or (outcome == "selected" and existing)
                or (outcome != "selected" and not existing)
            ):
                raise IntegrityError("routing attempt transition invalid")
            if outcome == "selected":
                selected = connection.execute(
                    "SELECT count(*) FROM cognitive_route_attempts WHERE decision_id=? "
                    "AND outcome='selected'",
                    (decision_id,),
                ).fetchone()[0]
                if selected >= MAX_ROUTE_FAILOVERS:
                    raise InvalidTransitionError("evidence_capacity_reached")
            connection.execute(
                """INSERT INTO cognitive_route_attempts(
                    attempt_id, subject_id, decision_id, group_id, key_id, attempt_number,
                    outcome, reason_code, latency_ms, state_hash, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    new_id("crouteattempt"),
                    self.subject_id,
                    decision_id,
                    group_id,
                    key_id,
                    attempt_number,
                    outcome,
                    reason_code,
                    latency_ms,
                    content_hash(payload),
                    now,
                ),
            )

    def _finish_decision(
        self,
        decision_id: str,
        outcome: str,
        reason_code: str,
        *,
        result: GatewayResult[Any] | None = None,
        latency_ms: int = 0,
    ) -> None:
        now = utc_now()
        input_tokens = 0 if result is None else result.usage.input_tokens
        output_tokens = 0 if result is None else result.usage.output_tokens
        cost = 0 if result is None else result.cost_microusd
        payload = {
            "subject_id": self.subject_id,
            "decision_id": decision_id,
            "outcome": outcome,
            "result_changed_state": False,
            "input_tokens": input_tokens,
            "output_tokens": output_tokens,
            "cost_microusd": cost,
            "latency_ms": latency_ms,
            "reason_code": reason_code,
            "created_at": now,
        }
        with self.database.transaction() as connection:
            exists = connection.execute(
                "SELECT 1 FROM cognitive_route_outcomes WHERE decision_id = ?", (decision_id,)
            ).fetchone()
            if exists is not None:
                return
            connection.execute(
                """INSERT INTO cognitive_route_outcomes(
                    outcome_id, subject_id, decision_id, outcome, result_changed_state,
                    input_tokens, output_tokens, cost_microusd, latency_ms, reason_code,
                    state_hash, created_at
                ) VALUES (?, ?, ?, ?, 0, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    new_id("crouteout"),
                    self.subject_id,
                    decision_id,
                    outcome,
                    input_tokens,
                    output_tokens,
                    cost,
                    latency_ms,
                    reason_code,
                    content_hash(payload),
                    now,
                ),
            )

    def _record_unavailable(
        self, pool: str, purpose: str, reason_code: str, *, force: bool = False
    ) -> None:
        now = utc_now()
        with self.database.transaction() as connection:
            if terminal_wait_reason(connection, self.subject_id, purpose) is not None:
                cancel_terminal_waits(connection, self.subject_id, purpose, now=now)
                return
            counts = evidence_counts(connection, self.subject_id)
            if counts.get("waiting_cognitive_task_revisions", 0) >= evidence_row_limit():
                return
            row = connection.execute(
                "SELECT * FROM waiting_cognitive_tasks WHERE subject_id = ? AND pool = ? "
                "AND purpose = ? AND status = 'waiting'",
                (self.subject_id, pool, purpose),
            ).fetchone()
            if row is not None and row["reason_code"] == reason_code and row["status"] == "waiting":
                return
            if row is not None and row["next_retry_at"] > now and not force:
                return
            if row is None:
                row = connection.execute(
                    "SELECT * FROM waiting_cognitive_tasks WHERE subject_id = ? AND pool = ? "
                    "AND purpose = ?",
                    (self.subject_id, pool, purpose),
                ).fetchone()
            retry_count = 1 if row is None else int(row["retry_count"]) + 1
            delay = min(
                self.wait_max_seconds, self.wait_base_seconds * (2 ** min(retry_count - 1, 32))
            )
            next_retry = (datetime.now(UTC) + timedelta(seconds=delay)).isoformat(
                timespec="milliseconds"
            )
            task_id = new_id("cwait") if row is None else str(row["task_id"])
            payload = {
                "task_id": task_id,
                "subject_id": self.subject_id,
                "pool": pool,
                "purpose": purpose,
                "status": "waiting",
                "reason_code": reason_code,
                "retry_count": retry_count,
                "next_retry_at": next_retry,
                "first_waited_at": now if row is None else row["first_waited_at"],
                "updated_at": now,
            }
            if row is None:
                if counts.get("waiting_cognitive_tasks", 0) >= evidence_row_limit():
                    return
                connection.execute(
                    """INSERT INTO waiting_cognitive_tasks(
                        task_id, subject_id, pool, purpose, status, reason_code,
                        retry_count, next_retry_at, first_waited_at, updated_at, state_hash
                    ) VALUES (?, ?, ?, ?, 'waiting', ?, ?, ?, ?, ?, ?)""",
                    (
                        task_id,
                        self.subject_id,
                        pool,
                        purpose,
                        reason_code,
                        retry_count,
                        next_retry,
                        now,
                        now,
                        content_hash(payload),
                    ),
                )
            else:
                connection.execute(
                    "UPDATE waiting_cognitive_tasks SET status = 'waiting', reason_code = ?, "
                    "retry_count = ?, next_retry_at = ?, updated_at = ?, state_hash = ? "
                    "WHERE task_id = ?",
                    (
                        reason_code,
                        retry_count,
                        next_retry,
                        now,
                        content_hash(payload),
                        task_id,
                    ),
                )
            self._insert_wait_revision(
                connection,
                task_id,
                "waiting",
                reason_code,
                retry_count,
                next_retry,
                now,
            )

    def _resolve_wait(self, pool: str, purpose: str) -> None:
        now = utc_now()
        with self.database.transaction() as connection:
            row = connection.execute(
                "SELECT * FROM waiting_cognitive_tasks WHERE subject_id = ? AND pool = ? "
                "AND purpose = ? AND status = 'waiting'",
                (self.subject_id, pool, purpose),
            ).fetchone()
            if row is None:
                return
            payload = {
                "task_id": row["task_id"],
                "subject_id": self.subject_id,
                "pool": pool,
                "purpose": purpose,
                "status": "resolved",
                "reason_code": "resource_recovered",
                "retry_count": int(row["retry_count"]),
                "next_retry_at": row["next_retry_at"],
                "first_waited_at": row["first_waited_at"],
                "updated_at": now,
            }
            connection.execute(
                "UPDATE waiting_cognitive_tasks SET status = 'resolved', "
                "reason_code = 'resource_recovered', updated_at = ?, state_hash = ? "
                "WHERE task_id = ?",
                (now, content_hash(payload), row["task_id"]),
            )
            self._insert_wait_revision(
                connection,
                row["task_id"],
                "resolved",
                "resource_recovered",
                int(row["retry_count"]),
                row["next_retry_at"],
                now,
            )

    @staticmethod
    def _insert_wait_revision(
        connection: Any,
        task_id: str,
        status: str,
        reason_code: str,
        retry_count: int,
        next_retry_at: str,
        now: str,
    ) -> None:
        if status == "waiting":
            owner = connection.execute(
                "SELECT subject_id FROM waiting_cognitive_tasks WHERE task_id=?", (task_id,)
            ).fetchone()[0]
            if (
                evidence_counts(connection, owner).get("waiting_cognitive_task_revisions", 0)
                >= evidence_row_limit()
            ):
                raise InvalidTransitionError("evidence_capacity_reached")
        insert_wait_revision(
            connection, task_id, status, reason_code, retry_count, next_retry_at, now
        )

    def _aggregate_limits(self, pool: str) -> BudgetLimits:
        if pool not in {"economy", "deep"}:
            raise ValueError("cognitive pool is invalid")
        typed_pool = cast(CognitivePool, pool)
        groups = self.resources.active(self.subject_id, typed_pool) if self.resources else []
        if not groups and self.legacy_gateway is not None:
            return self.legacy_gateway.limits
        return BudgetLimits(
            sum(group.daily_attempts for group in groups),
            sum(group.daily_input_tokens for group in groups),
            sum(group.daily_output_tokens for group in groups),
            sum(group.daily_cost_microusd for group in groups),
            tuple(all(group.limit_enabled[name] for group in groups) for name in LIMIT_DIMENSIONS),
        )

    @staticmethod
    def _limits_for_group(group: CognitiveResourceGroupRecord) -> BudgetLimits:
        return resource_group_limits(group)


class _NoopProvider:
    name = "routed"

    async def complete(self, request: Any) -> Any:
        raise ProviderCallError(
            "routed_gateway_provider_is_not_directly_callable",
            retryable=False,
            outcome_unknown=False,
        )

    async def aclose(self) -> None:
        return None
