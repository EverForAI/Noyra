from __future__ import annotations

import asyncio
import logging
import random
from collections.abc import Awaitable, Callable, Sequence
from typing import Any

from pydantic import ValidationError

from noyra.core.admission import OperationInvalidated, assert_current_lease
from noyra.core.errors import IntegrityError, InvalidTransitionError
from noyra.core.model_admission import notify_model_admission
from noyra.core.private_sources import InvitationWithdrawnError
from noyra.core.redaction import redact_payload
from noyra.core.types import canonical_json, content_hash

from .errors import (
    BudgetExhaustedError,
    ModelAuthorizationError,
    ModelCallStateError,
    ModelLifecycleBlockedError,
    ProviderCallError,
    StructuredOutputError,
)
from .ledger import ModelLedger
from .provider import ModelProvider
from .reasoning import REASONING_EFFORTS, normalize_reasoning_effort
from .types import (
    BudgetLimits,
    CallRecord,
    CompletionRequest,
    GatewayResult,
    ModelMessage,
    ModelPricing,
    ModelUsage,
    OutputT,
    RetryPolicy,
)

_quality_log = logging.getLogger("noyra.model.output_quality")


def _output_failure_kind(error: Exception) -> str:
    # Never serialize messages, field paths, values or validator context.
    if not isinstance(error, ValidationError):
        return "validator_error"
    kinds = {
        item["type"]
        for item in error.errors(include_input=False, include_context=False, include_url=False)
    }
    if "json_invalid" in kinds:
        return "invalid_json"
    if "missing" in kinds:
        return "missing_field"
    if "extra_forbidden" in kinds:
        return "unexpected_field"
    if any(k.endswith(("_type", "_parsing")) for k in kinds):
        return "wrong_type"
    return "constraint"


class ModelGateway:
    """Validated, budgeted, idempotent boundary around an untrusted model provider."""

    requires_explicit_prepared_retry = False

    def __init__(
        self,
        provider: ModelProvider,
        ledger: ModelLedger,
        *,
        model: str,
        limits: BudgetLimits,
        pricing: ModelPricing | None = None,
        retry_policy: RetryPolicy | None = None,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        random_source: Callable[[], float] = random.random,
        resource_pool: str = "deep",
        resource_group_id: str | None = None,
        pool_limits: BudgetLimits | None = None,
        capture_model_io: bool = False,
        capture_model_io_getter: Callable[[], bool] | None = None,
        enforce_training_policy: bool = False,
        resource_revision: int | None = None,
        resource_key_id: str | None = None,
        resource_key_fingerprint: str | None = None,
        reasoning_effort: str | None = None,
        reasoning_capability_verified: bool = False,
        request_capability_check: Callable[[], None] | None = None,
    ):
        if not model.strip():
            raise ValueError("model name is required")
        self.provider = provider
        self.ledger = ledger
        self.model = model
        self.limits = limits
        self.pricing = pricing or ModelPricing()
        self.retry_policy = retry_policy or RetryPolicy()
        self._sleep = sleep
        self._random = random_source
        if resource_pool not in {"economy", "deep"}:
            raise ValueError("model resource pool is invalid")
        self.resource_pool = resource_pool
        self.resource_group_id = resource_group_id
        self.pool_limits = pool_limits
        self.capture_model_io = capture_model_io
        self.capture_model_io_getter = capture_model_io_getter
        self.enforce_training_policy = enforce_training_policy
        self.resource_revision = resource_revision
        self.resource_key_id = resource_key_id
        self.resource_key_fingerprint = resource_key_fingerprint
        self.reasoning_effort = reasoning_effort
        self.reasoning_capability_verified = reasoning_capability_verified
        self.request_capability_check = request_capability_check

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
        if not subject_id.strip() or not purpose.strip() or not idempotency_key.strip():
            raise ValueError("subject_id, purpose and idempotency_key are required")
        self.ledger.check_lifecycle(subject_id, purpose)
        selected_reasoning = self.reasoning_effort if reasoning_effort is None else reasoning_effort
        if self.reasoning_capability_verified:
            if selected_reasoning != self.reasoning_effort:
                raise ValueError("reasoning effort was not verified for this resource")
            if selected_reasoning is not None and selected_reasoning not in REASONING_EFFORTS:
                raise ValueError("reasoning effort is invalid")
            normalized_reasoning = selected_reasoning
        else:
            normalized_reasoning = normalize_reasoning_effort(self.model, selected_reasoning)
        request = CompletionRequest(
            model=self.model,
            messages=tuple(messages),
            max_output_tokens=max_output_tokens,
            temperature=temperature,
            schema_name=output_type.__name__,
            output_schema=output_type.model_json_schema(),
            reasoning_effort=normalized_reasoning,
        )
        request_hash = content_hash(request.model_dump(mode="json"))
        call, created = self.ledger.prepare_call(
            subject_id,
            self.provider.name,
            self.model,
            purpose,
            request_hash,
            idempotency_key,
            resource_pool=self.resource_pool,
            resource_group_id=self.resource_group_id,
            request=(
                redact_payload(request.model_dump(mode="json"))
                if self.enforce_training_policy or self._capture_model_io_enabled()
                else None
            ),
            enforce_training_policy=self.enforce_training_policy,
        )
        if not created:
            if call.status == "succeeded":
                return self._cached_result(call, output_type)
            if call.status != "prepared":
                raise ModelCallStateError(
                    f"idempotent model call already exists in state {call.status}"
                )

        reserved_usage = ModelUsage(
            input_tokens=self.estimate_input_tokens(request),
            output_tokens=request.max_output_tokens,
        )
        reserved_cost = self.pricing.cost_microusd(reserved_usage)

        # Evidence of the last attempt settled by THIS invocation. A stale
        # worker cannot close another worker's active call at a retry boundary.
        settled_attempt_id: str | None = None
        one_shot_unknown_retry = not created and self.ledger.prepared_unknown_retry_authorized(
            call.call_id
        )
        attempt_limit = 1 if one_shot_unknown_retry else self.retry_policy.max_attempts
        prior_invalid: str | None = None
        for attempt_index in range(1, attempt_limit + 1):
            try:
                assert_current_lease()
            except OperationInvalidated:
                self.ledger.fail_before_attempt(
                    call.call_id,
                    error_code="runtime_epoch_invalidated",
                    settled_attempt_id=settled_attempt_id,
                )
                raise
            try:
                attempt = self.ledger.authorize_attempt(
                    call.call_id,
                    self.limits,
                    reserved_input_tokens=reserved_usage.input_tokens,
                    reserved_output_tokens=reserved_usage.output_tokens,
                    reserved_cost_microusd=reserved_cost,
                    resource_group_id=self.resource_group_id,
                    pool_limits=self.pool_limits,
                    continuation=attempt_index > 1,
                    expected_resource_revision=self.resource_revision,
                    refresh_pool_limits=self.resource_revision is not None,
                    resource_key_id=self.resource_key_id,
                    resource_key_fingerprint=self.resource_key_fingerprint,
                    pricing=self.pricing,
                )
            except OperationInvalidated:
                # Authorization's fenced transaction did not commit a new
                # attempt. Its rollback is distinct from an in-flight request.
                self.ledger.fail_before_attempt(
                    call.call_id,
                    error_code="runtime_epoch_invalidated",
                    settled_attempt_id=settled_attempt_id,
                )
                raise
            except (
                BudgetExhaustedError,
                InvitationWithdrawnError,
                ModelAuthorizationError,
                ModelLifecycleBlockedError,
            ) as error:
                self.ledger.fail_before_attempt(
                    call.call_id,
                    settled_attempt_id=settled_attempt_id,
                    error_code=(
                        str(error)
                        if str(error) in {"cost_only_pricing_unknown", "model_budget_clock_wait"}
                        else "budget_exhausted"
                    )
                    if isinstance(error, BudgetExhaustedError)
                    else "model_lifecycle_blocked"
                    if isinstance(error, ModelLifecycleBlockedError)
                    else "model_authorization_denied",
                )
                raise
            except InvalidTransitionError as error:
                if str(error) != "evidence_capacity_reached":
                    self.ledger.fail_before_attempt(
                        call.call_id,
                        error_code=self._pre_send_error_code(error),
                        settled_attempt_id=settled_attempt_id,
                    )
                    raise
                # No new attempt was admitted; preserve all earlier settled usage.
                self.ledger.fail_before_attempt(
                    call.call_id,
                    error_code="evidence_capacity_reached",
                    settled_attempt_id=settled_attempt_id,
                )
                raise
            except (Exception, asyncio.CancelledError) as error:
                # A failed authorization transaction has not yielded an owned
                # attempt. Close only the original safe phase; if an active row
                # did commit, retain it for conservative recovery.
                self.ledger.fail_before_attempt(
                    call.call_id,
                    error_code=self._pre_send_error_code(error),
                    settled_attempt_id=settled_attempt_id,
                )
                raise

            guard_error: BaseException | None = None

            def before_send() -> None:
                nonlocal guard_error
                try:
                    assert_current_lease()
                    self.ledger.check_request_authorization(
                        call.call_id,
                        resource_key_id=self.resource_key_id,
                        resource_key_fingerprint=self.resource_key_fingerprint,
                        expected_resource_revision=self.resource_revision,
                    )
                    if self.request_capability_check is not None:
                        self.request_capability_check()
                    assert_current_lease()
                except (Exception, asyncio.CancelledError) as error:
                    # Keep evidence of a failed final guard separately from a
                    # provider failure; HTTP adapters may wrap its exception.
                    guard_error = error
                    raise

            try:
                notify_model_admission()
                self.ledger.start_attempt(
                    attempt.attempt_id,
                    resource_key_id=self.resource_key_id,
                    resource_key_fingerprint=self.resource_key_fingerprint,
                    expected_resource_revision=self.resource_revision,
                )
                before_send()
                from .openai_compatible import OpenAICompatibleProvider

                if isinstance(self.provider, OpenAICompatibleProvider):
                    self.provider.before_send = before_send
            except (Exception, asyncio.CancelledError) as error:
                self.ledger.fail_unsent_attempt(
                    call.call_id, attempt.attempt_id, error_code=self._pre_send_error_code(error)
                )
                raise

            stale_operation = False
            try:
                before_send()
                provider_response = await self.provider.complete(request)
                try:
                    assert_current_lease()
                except OperationInvalidated:
                    stale_operation = True
            except (Exception, asyncio.CancelledError) as error:
                if guard_error is not None:
                    self.ledger.fail_unsent_attempt(
                        call.call_id,
                        attempt.attempt_id,
                        error_code=self._pre_send_error_code(guard_error),
                    )
                    if error is not guard_error:
                        raise guard_error from error
                    raise
                # Without a guard refusal, provider execution may have begun.
                # Never infer "unsent" from an exception class alone.
                if isinstance(error, (OperationInvalidated, asyncio.CancelledError)):
                    code = (
                        "runtime_epoch_invalidated"
                        if isinstance(error, OperationInvalidated)
                        else "model_call_cancelled"
                    )
                    self.ledger.finish_attempt(
                        attempt.attempt_id,
                        "unknown",
                        usage=None,
                        cost_microusd=None,
                        error_code=code,
                    )
                    self.ledger.finish_call(call.call_id, "unknown", error_code=code)
                    raise
                if isinstance(error, ProviderCallError):
                    if error.outcome_unknown:
                        self.ledger.finish_attempt(
                            attempt.attempt_id,
                            "unknown",
                            usage=None,
                            cost_microusd=None,
                            provider_request_id=error.provider_request_id,
                            error_code=error.code,
                        )
                        self.ledger.finish_call(call.call_id, "unknown", error_code=error.code)
                        raise
                    self.ledger.finish_attempt(
                        attempt.attempt_id,
                        "failed",
                        usage=None if error.usage_unknown else ModelUsage(0, 0),
                        cost_microusd=None if error.usage_unknown else 0,
                        provider_request_id=error.provider_request_id,
                        error_code=error.code,
                    )
                    settled_attempt_id = attempt.attempt_id
                    if error.retryable and attempt_index < attempt_limit:
                        try:
                            assert_current_lease()
                        except OperationInvalidated:
                            self.ledger.fail_before_attempt(
                                call.call_id,
                                error_code="runtime_epoch_invalidated",
                                settled_attempt_id=settled_attempt_id,
                            )
                            raise
                        await self._retry_after_settlement(call.call_id, attempt_index)
                        continue
                    self.ledger.finish_call(call.call_id, "failed", error_code=error.code)
                    raise
                self.ledger.finish_attempt(
                    attempt.attempt_id,
                    "unknown",
                    usage=None,
                    cost_microusd=None,
                    error_code="provider_contract_failure",
                )
                self.ledger.finish_call(
                    call.call_id,
                    "unknown",
                    error_code="provider_contract_failure",
                )
                raise ProviderCallError(
                    "provider_contract_failure",
                    retryable=False,
                    outcome_unknown=True,
                ) from error

            usage_estimated = provider_response.usage is None
            usage = provider_response.usage or reserved_usage
            cost_microusd = self.pricing.cost_microusd(usage)
            self.ledger.finish_attempt(
                attempt.attempt_id,
                "succeeded",
                usage=usage,
                cost_microusd=cost_microusd,
                provider_request_id=provider_response.provider_request_id,
                usage_estimated=usage_estimated,
            )
            settled_attempt_id = attempt.attempt_id
            if stale_operation:
                # The provider side effect is already complete, so preserve
                # its accounting before fencing the result out of cognition.
                # Do not retry or surface a parser/provider error from this
                # stale epoch: either terminal accounting outcome must still
                # be represented by OperationInvalidated to the caller.
                stale_response_record: dict[str, Any] = {
                    "content": provider_response.content,
                    "usage": {
                        "input_tokens": usage.input_tokens,
                        "output_tokens": usage.output_tokens,
                    },
                    "cost_microusd": self._total_call_cost(call.call_id),
                    "finish_reason": provider_response.finish_reason,
                    "provider_request_id": provider_response.provider_request_id,
                    "attempts": attempt_index,
                }
                try:
                    output_type.model_validate_json(provider_response.content)
                except Exception as error:
                    self.ledger.finish_call(
                        call.call_id,
                        "failed",
                        error_code="structured_output_invalid",
                    )
                    raise OperationInvalidated(
                        "model result belongs to a stale runtime epoch"
                    ) from error
                self.ledger.finish_call(
                    call.call_id,
                    "succeeded",
                    response=stale_response_record,
                    usage_estimated=usage_estimated,
                )
                raise OperationInvalidated("model result belongs to a stale runtime epoch")
            try:
                output = output_type.model_validate_json(provider_response.content)
            except Exception as error:
                # Usage may include reasoning tokens: only report an explicit provider signal.
                family = purpose.partition(":")[0]
                if family not in {
                    "world_cognition",
                    "sleep_reflection",
                    "self_model",
                    "expression_plan",
                    "expression_review",
                    "research_plan",
                    "goal_governance",
                }:
                    family = "other"
                _quality_log.warning(
                    "structured_output_invalid family=%s kind=%s length_signal=%s attempt=%d",
                    family,
                    _output_failure_kind(error),
                    provider_response.finish_reason in ("length", "max_tokens"),
                    attempt_index,
                )
                # Stop only byte-identical invalid world responses. A second, different
                # answer may still improve; other tasks retain their configured policy.
                repeated = False
                if family == "world_cognition":
                    digest = content_hash(provider_response.content)
                    repeated = prior_invalid == digest
                    prior_invalid = digest
                if (
                    not repeated
                    and self.retry_policy.retry_invalid_output
                    and attempt_index < attempt_limit
                ):
                    try:
                        assert_current_lease()
                    except OperationInvalidated:
                        self.ledger.fail_before_attempt(
                            call.call_id,
                            error_code="runtime_epoch_invalidated",
                            settled_attempt_id=settled_attempt_id,
                        )
                        raise
                    await self._retry_after_settlement(call.call_id, attempt_index)
                    continue
                self.ledger.finish_call(
                    call.call_id,
                    "failed",
                    error_code="structured_output_invalid",
                )
                raise StructuredOutputError("structured_output_invalid") from error

            response_record: dict[str, Any] = {
                "content": provider_response.content,
                "usage": {
                    "input_tokens": usage.input_tokens,
                    "output_tokens": usage.output_tokens,
                },
                "cost_microusd": self._total_call_cost(call.call_id),
                "finish_reason": provider_response.finish_reason,
                "provider_request_id": provider_response.provider_request_id,
                "attempts": attempt_index,
            }
            self.ledger.finish_call(
                call.call_id,
                "succeeded",
                response=response_record,
                usage_estimated=usage_estimated,
            )
            return GatewayResult(
                output=output,
                raw_content=provider_response.content,
                usage=usage,
                usage_estimated=usage_estimated,
                cost_microusd=int(response_record["cost_microusd"]),
                call_id=call.call_id,
                attempts=attempt_index,
                cached=False,
            )

        raise AssertionError("retry loop ended without a terminal model-call result")

    @staticmethod
    def _pre_send_error_code(error: BaseException) -> str:
        if isinstance(error, OperationInvalidated):
            return "runtime_epoch_invalidated"
        if isinstance(error, ModelLifecycleBlockedError):
            return "model_lifecycle_blocked"
        if isinstance(error, (InvitationWithdrawnError, ModelAuthorizationError)):
            return "model_authorization_denied"
        if isinstance(error, ProviderCallError) and error.code == "model_capability_probe_required":
            return error.code
        if isinstance(error, asyncio.CancelledError):
            return "model_call_cancelled_before_send"
        return "model_pre_send_failure"

    async def _retry_after_settlement(self, call_id: str, completed_attempts: int) -> None:
        """Wait only after an attempt is settled and before admitting another.

        Cancellation here has no in-flight provider request. Finish the logical
        call without rewriting paid attempts or releasing unknown usage. Actual
        request cancellation retains its separate, conservative unknown outcome.
        """
        try:
            await self._retry_delay(completed_attempts)
        except asyncio.CancelledError:
            # finish_call uses the existing synchronous accounting transaction:
            # no await or new provider work can interrupt this terminal write.
            self.ledger.finish_call(call_id, "failed", error_code="model_retry_cancelled")
            raise

    async def _retry_delay(self, completed_attempts: int) -> None:
        unjittered = min(
            self.retry_policy.max_delay_seconds,
            self.retry_policy.base_delay_seconds * (2 ** (completed_attempts - 1)),
        )
        await self._sleep(unjittered * (0.5 + self._random() * 0.5))

    @staticmethod
    def estimate_input_tokens(request: CompletionRequest) -> int:
        serialized = canonical_json(request.model_dump(mode="json"))
        return max(1, len(serialized.encode("utf-8")) + 32)

    def _capture_model_io_enabled(self) -> bool:
        getter = self.capture_model_io_getter
        if getter is None:
            return self.capture_model_io
        try:
            return bool(getter())
        except Exception:
            # A policy read failure must fail closed for privacy.
            return False

    def _total_call_cost(self, call_id: str) -> int:
        return sum(
            attempt.cost_microusd
            if attempt.cost_microusd is not None
            else attempt.reserved_cost_microusd
            for attempt in self.ledger.attempts(call_id)
            if attempt.status != "cancelled"
        )

    @staticmethod
    def _cached_result(call: CallRecord, output_type: type[OutputT]) -> GatewayResult[OutputT]:
        response = call.response
        if response is None:
            raise IntegrityError(f"successful model call has no response: {call.call_id}")
        try:
            content = response["content"]
            usage_payload = response["usage"]
            usage = ModelUsage(
                input_tokens=int(usage_payload["input_tokens"]),
                output_tokens=int(usage_payload["output_tokens"]),
            )
            output = output_type.model_validate_json(content)
            cost_microusd = int(response["cost_microusd"])
            attempts = int(response["attempts"])
            if not isinstance(content, str) or cost_microusd < 0 or attempts < 1:
                raise ValueError("invalid cached model response")
        except Exception as error:
            raise IntegrityError(f"cached model response is invalid: {call.call_id}") from error
        return GatewayResult(
            output=output,
            raw_content=content,
            usage=usage,
            usage_estimated=call.usage_estimated,
            cost_microusd=cost_microusd,
            call_id=call.call_id,
            attempts=attempts,
            cached=True,
        )
