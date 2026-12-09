from __future__ import annotations

import json
import re
from collections.abc import Mapping
from datetime import datetime
from typing import TYPE_CHECKING, Any

from .errors import IntegrityError
from .types import canonical_json, content_hash, strict_bool, strict_json_loads
from .wallet_schema import WalletLegacyApproval

if TYPE_CHECKING:
    from .integrity_contracts import IntegrityContext

_CORE_AUDIT_ACTIONS = frozenset(
    {
        "integrity_safe_pause_fallback",
        "model_request_context_conflict",
        "model_unknown_reconciled",
        "model_unknown_retry_authorized",
        "model_unknown_retry_cancelled",
        "model_unknown_retry_closed",
        "participant_application_withdrawn",
        "participant_source_bound",
        "private_route_changed",
        "private_route_unlinked",
        "private_erasure_requested",
        "runtime_exported",
        "training_export_aborted",
        "training_exported",
        "training_policy_updated",
        "wallet_legacy_state_authorized",
    }
)
# audit_records is shared by the core and wallet domains. Only these exact
# wallet actions may leave the core-specific validator; their references are
# checked below, and wallet.state still verifies the associated durable state.
_WALLET_AUDIT_REFERENCES = {
    **{
        f"wallet_{resource}_{operation}": (table, f"{resource}_id")
        for resource, table in (
            ("network", "wallet_networks"),
            ("asset", "wallet_assets"),
            ("address", "wallet_addresses"),
        )
        for operation in ("registered", "revoked")
    },
    **{
        f"wallet_balance_acquisition_{operation}": ("wallet_balance_acquisition_runs", "run_id")
        for operation in ("queued", "failed", "unknown", "retried", "succeeded", "cancelled")
    },
    **{
        f"wallet_bounty_{operation}": ("wallet_bounties", "bounty_id")
        for operation in ("created", "published", "closed", "cancelled", "expired")
    },
    **{
        action: ("wallet_bounty_submissions", "submission_id")
        for action in (
            "wallet_bounty_submission_created",
            "wallet_submission_accepted",
            "wallet_submission_rejected",
            "wallet_submission_withdrawn",
            "wallet_payment_order_created",
        )
    },
    **{
        f"wallet_payment_order_{operation}": ("wallet_payment_orders", "order_id")
        for operation in (
            "awaiting_confirmation",
            "reserved",
            "rejected",
            "cancelled",
            "expired",
            "signing",
            "broadcast",
            "unknown",
            "failed",
            "confirmed",
            "refunded",
        )
    },
    **{
        f"wallet_payment_{operation}": ("wallet_payment_orders", "order_id")
        for operation in (
            "execution_signing",
            "execution_retry",
            "broadcast",
            "unknown",
            "failed",
            "confirmed",
        )
    },
    **{
        f"wallet_reward_workflow_{operation}": ("wallet_reward_workflows", "workflow_id")
        for operation in ("created", "open", "closed", "manual_intervention")
    },
    **{
        f"wallet_reward_submission_{operation}": ("wallet_reward_submission_links", "submission_id")
        for operation in ("linked", "accepted", "rejected")
    },
    "wallet_reward_incident_opened": ("wallet_reward_workflows", "workflow_id"),
    "wallet_reward_incident_resolved": ("wallet_reward_incidents", "incident_id"),
}
_AUDIT_REFERENCE_PAIRS = frozenset(
    {
        ("actions", "action_id"),
        ("model_calls", "call_id"),
        ("search_provider_configs", "config_id"),
        ("public_posts", "post_id"),
        ("interaction_inbound_events", "event_id"),
        ("interactions", "interaction_id"),
        ("participant_applications", "application_id"),
        ("participant_entities", "entity_id"),
        ("interaction_bindings", "binding_id"),
        ("private_erasure_jobs", "job_id"),
        ("private_conversations", "conversation_id"),
    }
    | frozenset(_WALLET_AUDIT_REFERENCES.values())
)
_LEGACY_ROOT_WALLET_TESTNET_OPT_IN_ACTION = "wallet_testnet_opt_in_enabled"
_LEGACY_ROOT_WALLET_PROFILE_EXPLICIT_ACTION = "wallet_testnet_profile_explicit"
_LEGACY_ROOT_MAINTENANCE_AUDIT_ACTOR = "codex-authorized-root-maintenance"
_OPERATOR_AUDIT_ACTIONS = frozenset(
    {
        "operator_pause",
        "operator_resume",
        "operator_reset",
        "operator_wake",
        "operator_action_reconcile",
        "operator_model_call_reconcile",
    }
)
_MODEL_RESOURCE_AUDIT_FIELDS = {
    "model_resource_discovery_succeeded": {"model_count"},
    "model_resource_discovery_failed": {"error"},
    "model_resource_discovery_rejected": {"error"},
    "model_resource_draft_test_succeeded": {"model"},
    "model_resource_draft_test_failed": {"error"},
    "model_resource_draft_test_rejected": {"error"},
}
_SEARCH_MANAGEMENT_AUDIT_FIELDS = {
    "search_routing_updated": {"mode"},
    "search_provider_test_succeeded": {"provider_type", "result_count"},
    "search_provider_test_failed": {"provider_type", "error"},
}
_OPERATION_MANAGEMENT_AUDIT_FIELDS = {
    "admin_login_rate_limited": {"path"},
    "retention_batch_run": {"reason", "deleted_by_table", "protected_rows"},
    "retention_policy_updated": {"settings", "revision", "source", "updated_at", "backup"},
    "search_provider_routing_updated": {"config_id", "priority", "weight", "reason"},
    "admin_upgrade_rejected": {"error_code"},
    "admin_upgrade_started": {"task_id", "target_short_sha", "reason"},
}
_ADMIN_AUDIT_ACTIONS = frozenset(
    {
        "admin_login_succeeded",
        "admin_login_failed",
        "admin_logout",
        "admin_break_glass_rejected_session",
        _LEGACY_ROOT_WALLET_TESTNET_OPT_IN_ACTION,
        _LEGACY_ROOT_WALLET_PROFILE_EXPLICIT_ACTION,
        "public_post_moderated",
        "public_post_controls_updated",
        "inbound_message_received",
        *_MODEL_RESOURCE_AUDIT_FIELDS,
        *_SEARCH_MANAGEMENT_AUDIT_FIELDS,
        *_OPERATION_MANAGEMENT_AUDIT_FIELDS,
    }
)
# Only these two pre-canonical participant writers emitted json.dumps defaults.
# Keep that exact historical encoding without accepting arbitrary JSON for other actions.
_PARTICIPANT_LEGACY_JSON_ACTIONS = frozenset(
    {"participant_application_withdrawn", "participant_source_bound"}
)
_TRAINING_POLICY_FIELDS = (
    "record_enabled",
    "export_enabled",
    "include_private_psychology",
    "include_conversations",
    "include_model_io",
    "include_external_actions",
    "include_workspace",
)
_INITIAL_TRAINING_POLICY = {
    "record_enabled": True,
    "export_enabled": True,
    "include_private_psychology": False,
    "include_conversations": False,
    "include_model_io": False,
    "include_external_actions": True,
    "include_workspace": False,
}


def _provenance_text(value: object, context: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise IntegrityError(f"{context} is invalid")
    return value


def _provenance_int(value: object, context: str, *, minimum: int = 0) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < minimum:
        raise IntegrityError(f"{context} is invalid")
    return value


def _provenance_bool(value: object, context: str) -> bool:
    if isinstance(value, bool) or not isinstance(value, int):
        raise IntegrityError(f"{context} is invalid")
    try:
        return strict_bool(value)
    except (TypeError, ValueError) as error:
        raise IntegrityError(f"{context} is invalid") from error


def _provenance_json_bool(value: object, context: str) -> bool:
    if not isinstance(value, bool):
        raise IntegrityError(f"{context} is invalid")
    return value


def _provenance_hash(value: object, context: str) -> str:
    if (
        not isinstance(value, str)
        or len(value) != 64
        or any(character not in "0123456789abcdef" for character in value)
    ):
        raise IntegrityError(f"{context} is invalid")
    return value


def _provenance_time(value: object, context: str) -> str:
    timestamp = _provenance_text(value, context)
    try:
        parsed = datetime.fromisoformat(timestamp)
    except ValueError as error:
        raise IntegrityError(f"{context} is invalid") from error
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise IntegrityError(f"{context} is invalid")
    return timestamp


def _provenance_object(
    value: object,
    context: str,
    *,
    legacy_admin_json: bool = False,
    legacy_participant_json: bool = False,
) -> dict[str, Any]:
    if not isinstance(value, str):
        raise IntegrityError(f"{context} JSON is invalid")
    try:
        parsed = strict_json_loads(value)
    except (TypeError, ValueError) as error:
        raise IntegrityError(f"{context} JSON is invalid") from error
    # The management HTTP writer historically used json.dumps(sort_keys=True),
    # including spaces and ASCII escapes. Accept only that exact legacy form
    # for its known actions; duplicate keys and non-finite values remain invalid.
    if not isinstance(parsed, dict) or (
        canonical_json(parsed) != value
        and not (legacy_admin_json and json.dumps(parsed, sort_keys=True) == value)
        and not (legacy_participant_json and json.dumps(parsed) == value)
    ):
        raise IntegrityError(f"{context} JSON is invalid")
    return {str(key): item for key, item in parsed.items()}


def _provenance_keys(payload: Mapping[str, Any], expected: set[str], context: str) -> None:
    if set(payload) != expected:
        raise IntegrityError(f"{context} payload is invalid")


def _audit_reference(
    context: IntegrityContext, table: str, key: str, identifier: object, label: str
) -> Any:
    if (
        not isinstance(table, str)
        or not isinstance(key, str)
        or (table, key) not in _AUDIT_REFERENCE_PAIRS
    ):
        raise IntegrityError("audit reference selector is invalid")
    value = _provenance_text(identifier, f"{label} {key}")
    row = context.connection.execute(f"SELECT * FROM {table} WHERE {key}=?", (value,)).fetchone()
    if row is None or row["subject_id"] != context.subject_id:
        raise IntegrityError(f"{label} reference ownership is invalid")
    return row


def _verify_operation_management_audit(
    context: IntegrityContext, row: Any, payload: Mapping[str, Any]
) -> None:
    action, actor = row["action"], row["actor"]
    label = f"audit record {row['audit_id']}"
    fields = _OPERATION_MANAGEMENT_AUDIT_FIELDS[action]
    # Early configurable-retention summaries predate backup policy support.
    if action == "retention_policy_updated" and "backup" not in payload:
        fields = fields - {"backup"}
    _provenance_keys(payload, fields, label)
    if action == "admin_login_rate_limited":
        if actor != "web-anonymous" or payload["path"] != "/admin/session":
            raise IntegrityError(f"{label} login evidence is invalid")
        return
    standard_management_actors = {"web-admin", "web-operator", "web-break_glass"}
    upgrade_approver_action = actor == "web-upgrade-approver" and action in {
        "admin_upgrade_rejected",
        "admin_upgrade_started",
    }
    legacy_root_upgrade_start = (
        action == "admin_upgrade_started" and actor == _LEGACY_ROOT_MAINTENANCE_AUDIT_ACTOR
    )
    # This recognizes historical evidence from the pinned root-maintenance
    # bridge only; it does not authorize or represent a web request identity.
    if (
        actor not in standard_management_actors
        and not upgrade_approver_action
        and not legacy_root_upgrade_start
    ):
        raise IntegrityError(f"{label} management actor is invalid")
    if action == "retention_batch_run":
        from .retention import RETENTION_REGISTRY

        # Runs can legitimately be pruned. Validate the historical summary,
        # not the current maintenance result or a transient run row.
        reason = payload["reason"]
        if not isinstance(reason, str):
            raise IntegrityError(f"{label} retention reason is invalid")
        counts = payload["deleted_by_table"]
        # Historical runs also summarized now-preserved evidence domains.
        tables = {spec.table for spec in RETENTION_REGISTRY}
        if not isinstance(counts, dict) or not counts or set(counts) - tables:
            raise IntegrityError(f"{label} retention tables are invalid")
        for name, count in counts.items():
            _provenance_int(count, f"{label} {name} count")
        _provenance_int(payload["protected_rows"], f"{label} protected count")
    elif action == "retention_policy_updated":
        from .backup_retention import BackupRetentionPolicy
        from .retention import RetentionSettings

        if not isinstance(payload["settings"], dict) or (
            "backup" in payload and not isinstance(payload["backup"], dict)
        ):
            raise IntegrityError(f"{label} retention settings are invalid")
        try:
            settings = payload["settings"]
            if "runtime_days" not in settings:
                settings = {**settings, "runtime_days": 90}
            RetentionSettings.from_payload(settings)
            backup = payload.get(
                "backup",
                {
                    "settings": BackupRetentionPolicy().public(),
                    "revision": 0,
                    "source": "environment",
                },
            )
            saved = backup.get("source") == "saved"
            _provenance_keys(
                backup,
                {"settings", "revision", "source"}
                | ({"updated_at", "updated_by"} if saved else set()),
                label,
            )
            BackupRetentionPolicy.from_payload(backup["settings"])
        except (ValueError, TypeError, KeyError) as error:
            raise IntegrityError(f"{label} retention policy is invalid") from error
        for part, revision_query, minimum in (
            (
                payload,
                "SELECT revision FROM retention_policies WHERE subject_id=?",
                1,
            ),
            (
                backup,
                "SELECT revision FROM backup_retention_policies WHERE subject_id=?",
                0,
            ),
        ):
            revision = _provenance_int(part["revision"], f"{label} revision", minimum=minimum)
            source = "saved" if revision else "environment"
            if part["source"] != source:
                raise IntegrityError(f"{label} retention source is invalid")
            if revision:
                _provenance_time(part["updated_at"], f"{label} updated time")
                current = context.connection.execute(
                    revision_query, (context.subject_id,)
                ).fetchone()
                if current is None or revision > current[0]:
                    raise IntegrityError(f"{label} retention revision is unavailable")
        if backup["revision"]:
            _provenance_text(backup["updated_by"], f"{label} backup actor")
    elif action == "search_provider_routing_updated":
        _audit_reference(
            context, "search_provider_configs", "config_id", payload["config_id"], label
        )
        priority = _provenance_int(payload["priority"], f"{label} priority")
        weight = _provenance_int(payload["weight"], f"{label} weight", minimum=1)
        if (
            priority > 1000
            or weight > 1000
            or len(_provenance_text(payload["reason"], label)) > 500
        ):
            raise IntegrityError(f"{label} provider routing is invalid")
    elif action == "admin_upgrade_rejected":
        code = _provenance_text(payload["error_code"], f"{label} error code")
        if len(code) > 128 or not re.fullmatch(r"(?:upgrade_[a-z0-9_]+|storage_unavailable)", code):
            raise IntegrityError(f"{label} upgrade error is invalid")
    elif action == "admin_upgrade_started":
        if (
            not isinstance(payload["task_id"], str)
            or not re.fullmatch(r"[0-9a-f]{32}", payload["task_id"])
            or not isinstance(payload["target_short_sha"], str)
            or not re.fullmatch(r"[0-9a-f]{12}", payload["target_short_sha"])
            or len(_provenance_text(payload["reason"], label)) > 256
        ):
            raise IntegrityError(f"{label} upgrade evidence is invalid")


def _verify_legacy_root_wallet_configuration_audit(
    row: Any, payload: Mapping[str, Any], label: str
) -> None:
    action = row["action"]
    if row["actor"] != _LEGACY_ROOT_MAINTENANCE_AUDIT_ACTOR:
        raise IntegrityError(f"{label} historical wallet configuration actor is invalid")
    if action == _LEGACY_ROOT_WALLET_TESTNET_OPT_IN_ACTION:
        expected = {
            "setting",
            "profile",
            "wallet_mode",
            "reason",
            "active_network_chain_ids",
            "rpc_chain_ids",
        }
        _provenance_keys(payload, expected, label)
        if (
            payload["setting"] != "NOYRA_WALLET_TESTNET_ENABLED=true"
            or payload["profile"] != "development"
            or payload["wallet_mode"] != "local"
        ):
            raise IntegrityError(f"{label} historical wallet testnet opt-in is invalid")
    elif action == _LEGACY_ROOT_WALLET_PROFILE_EXPLICIT_ACTION:
        expected = {
            "setting",
            "prior_effective_default",
            "wallet_testnet_enabled",
            "wallet_mode",
            "reason",
            "active_network_chain_ids",
            "rpc_chain_ids",
        }
        _provenance_keys(payload, expected, label)
        if (
            payload["setting"] != "NOYRA_PROFILE=development"
            or payload["prior_effective_default"] != "development"
            or payload["wallet_testnet_enabled"] is not True
            or payload["wallet_mode"] != "local"
        ):
            raise IntegrityError(f"{label} historical wallet profile evidence is invalid")
    else:
        raise IntegrityError(f"{label} historical wallet configuration action is invalid")

    reason = _provenance_text(payload["reason"], f"{label} reason")
    if len(reason) > 256:
        raise IntegrityError(f"{label} historical wallet configuration reason is invalid")
    active_ids = payload["active_network_chain_ids"]
    rpc_ids = payload["rpc_chain_ids"]
    if (
        not isinstance(active_ids, list)
        or not active_ids
        or len(active_ids) > 64
        or not isinstance(rpc_ids, list)
        or not rpc_ids
        or len(rpc_ids) > 64
    ):
        raise IntegrityError(f"{label} historical wallet configuration references are invalid")
    active_values = [
        _provenance_int(value, f"{label} active network chain id", minimum=1)
        for value in active_ids
    ]
    if len(active_values) != len(set(active_values)):
        raise IntegrityError(f"{label} historical wallet configuration references are invalid")
    rpc_values: list[str] = []
    for value in rpc_ids:
        chain_id = _provenance_text(value, f"{label} RPC chain id")
        if len(chain_id) > 20 or not re.fullmatch(r"[1-9][0-9]*", chain_id):
            raise IntegrityError(f"{label} historical wallet configuration references are invalid")
        rpc_values.append(chain_id)
    if len(rpc_values) != len(set(rpc_values)):
        raise IntegrityError(f"{label} historical wallet configuration references are invalid")


def _verify_management_audit_provenance(
    context: IntegrityContext, row: Any, payload: Mapping[str, Any]
) -> bool:
    action, actor = row["action"], row["actor"]
    label = f"audit record {row['audit_id']}"
    if action in {
        _LEGACY_ROOT_WALLET_TESTNET_OPT_IN_ACTION,
        _LEGACY_ROOT_WALLET_PROFILE_EXPLICIT_ACTION,
    }:
        _verify_legacy_root_wallet_configuration_audit(row, payload, label)
        return True
    if action in _OPERATOR_AUDIT_ACTIONS:
        reason = _provenance_text(payload.get("reason"), f"{label} reason")
        if (
            actor.strip().casefold() == "subject"
            or len(actor) > 256
            or len(reason) > 2000
            or payload.get("reason_hash") != content_hash(reason)
        ):
            raise IntegrityError(f"{label} operator evidence is invalid")
        base = {"reason", "reason_hash"}
        if action in {"operator_pause", "operator_resume", "operator_reset", "operator_wake"}:
            _provenance_keys(
                payload,
                base
                | {"idempotent"}
                | ({"preserved_subject_data"} if action == "operator_reset" else set()),
                label,
            )
            _provenance_json_bool(payload["idempotent"], f"{label} idempotent")
            if action == "operator_reset" and (
                payload["preserved_subject_data"] is not True or payload["idempotent"] is not False
            ):
                raise IntegrityError(f"{label} reset evidence is invalid")
        else:
            is_action = action == "operator_action_reconcile"
            table, key = ("actions", "action_id") if is_action else ("model_calls", "call_id")
            _provenance_keys(payload, base | {key, "outcome"}, label)
            _audit_reference(context, table, key, payload[key], label)
            allowed = {"succeeded", "failed", "cancelled" if is_action else "prepared"}
            if _provenance_text(payload["outcome"], f"{label} outcome") not in allowed:
                raise IntegrityError(f"{label} reconciliation outcome is invalid")
        return True
    if action not in _ADMIN_AUDIT_ACTIONS:
        return False
    if action in _OPERATION_MANAGEMENT_AUDIT_FIELDS:
        _verify_operation_management_audit(context, row, payload)
    elif action in _MODEL_RESOURCE_AUDIT_FIELDS:
        # These drafts intentionally have no persisted resource to reference.
        # Validate the exact redacted writer summary, never infer provider
        # success from it or relax validation of unrelated audit actions.
        _provenance_keys(payload, _MODEL_RESOURCE_AUDIT_FIELDS[action], label)
        if actor.strip().casefold() == "subject" or len(actor) > 256:
            raise IntegrityError(f"{label} model management actor is invalid")
        if action == "model_resource_discovery_succeeded":
            count = _provenance_int(payload["model_count"], f"{label} model count")
            if count > 500:
                raise IntegrityError(f"{label} model count is invalid")
        elif action == "model_resource_draft_test_succeeded":
            model = _provenance_text(payload["model"], f"{label} model")
            if len(model) > 256:
                raise IntegrityError(f"{label} model is invalid")
        else:
            code = _provenance_text(payload["error"], f"{label} error code")
            if len(code) > 128 or any(
                character not in "abcdefghijklmnopqrstuvwxyz0123456789_" for character in code
            ):
                raise IntegrityError(f"{label} error code is invalid")
            rejected_codes = {
                "model_resource_discovery_rejected": "invalid_model_discovery",
                "model_resource_draft_test_rejected": "invalid_model_resource_test",
            }
            if action in rejected_codes and code != rejected_codes[action]:
                raise IntegrityError(f"{label} rejection code is invalid")
    elif action in _SEARCH_MANAGEMENT_AUDIT_FIELDS:
        _provenance_keys(payload, _SEARCH_MANAGEMENT_AUDIT_FIELDS[action], label)
        if actor.strip().casefold() == "subject" or len(actor) > 256:
            raise IntegrityError(f"{label} search management actor is invalid")
        if action == "search_routing_updated":
            # This is an immutable historical summary. A later routing change
            # must not invalidate an earlier valid mode.
            if _provenance_text(payload["mode"], f"{label} routing mode") not in {
                "model_first",
                "api_first",
                "auto",
            }:
                raise IntegrityError(f"{label} routing mode is invalid")
        else:
            # Draft probes create neither a provider record nor a search action.
            if _provenance_text(payload["provider_type"], f"{label} provider type") not in {
                "brave",
                "bing",
                "tavily",
                "serper",
            }:
                raise IntegrityError(f"{label} search provider type is invalid")
            if action == "search_provider_test_succeeded":
                count = _provenance_int(payload["result_count"], f"{label} result count")
                if count > 3:
                    raise IntegrityError(f"{label} search result count is invalid")
            elif _provenance_text(payload["error"], f"{label} error code") not in {
                "search_provider_test_failed",
                "search_provider_test_unknown",
            }:
                raise IntegrityError(f"{label} search error code is invalid")
    elif action in {"admin_login_succeeded", "admin_logout"}:
        _provenance_keys(payload, {"role"}, label)
        if _provenance_text(payload["role"], f"{label} role") not in {"operator", "admin"}:
            raise IntegrityError(f"{label} session role is invalid")
    elif action == "admin_login_failed":
        _provenance_keys(payload, {"path"}, label)
        if payload["path"] != "/admin/session":
            raise IntegrityError(f"{label} login path is invalid")
    elif action == "admin_break_glass_rejected_session":
        _provenance_keys(payload, set(), label)
    elif action == "public_post_moderated":
        _provenance_keys(payload, {"post_id", "operation", "reason", "status"}, label)
        _audit_reference(context, "public_posts", "post_id", payload["post_id"], label)
        _provenance_text(payload["reason"], f"{label} reason")
        operation = _provenance_text(payload["operation"], f"{label} operation")
        if _provenance_text(payload["status"], f"{label} status") != {
            "publish": "published",
            "reject": "rejected",
            "archive": "archived",
        }.get(operation):
            raise IntegrityError(f"{label} moderation status is invalid")
    elif action == "inbound_message_received":
        _provenance_keys(
            payload,
            {"event_id", "interaction_id", "channel", "duplicate", "scheduling_priority"},
            label,
        )
        event = _audit_reference(
            context, "interaction_inbound_events", "event_id", payload["event_id"], label
        )
        _audit_reference(
            context, "interactions", "interaction_id", payload["interaction_id"], label
        )
        priority = _provenance_int(payload["scheduling_priority"], f"{label} priority")
        _provenance_json_bool(payload["duplicate"], f"{label} duplicate")
        if (
            event["interaction_id"] != payload["interaction_id"]
            or event["channel"] != payload["channel"]
            or priority != event["scheduling_priority"]
            or actor != f"transport:{event['channel']}"
        ):
            raise IntegrityError(f"{label} inbound evidence is invalid")
    elif action == "public_post_controls_updated":
        from .public_policy import MIN_PUBLIC_POST_STORAGE_BYTES

        bounds = {
            "rate_limit_per_hour": (1, 100_000),
            "queue_cap": (1, None),
            "captcha_ttl_seconds": (30, 3600),
            "captcha_max_attempts": (1, 20),
            "storage_cap_bytes": (MIN_PUBLIC_POST_STORAGE_BYTES, 2_000_000_000),
            "captcha_issue_limit_per_hour": (1, 100_000),
            "captcha_global_rate_per_minute": (1, 100_000),
        }
        # The schema-82 writer added both length fields. Historical summaries
        # retain their original eight fields and must not be rewritten. A
        # partial pair or any other extra field remains an integrity failure.
        expected = set(bounds) | {"captcha_mode"}
        if {"max_content_chars", "length_revision"} & payload.keys():
            bounds.update(max_content_chars=(1, 20_000), length_revision=(1, None))
            expected.update({"max_content_chars", "length_revision"})
        _provenance_keys(payload, expected, label)
        for key, (minimum, maximum) in bounds.items():
            value = _provenance_int(payload[key], f"{label} {key}", minimum=minimum)
            if maximum is not None and value > maximum:
                raise IntegrityError(f"{label} control value is invalid")
        if _provenance_text(payload["captcha_mode"], f"{label} CAPTCHA mode") not in {
            "letters",
            "digits",
            "alphanumeric",
        }:
            raise IntegrityError(f"{label} CAPTCHA mode is invalid")
    else:
        raise IntegrityError(f"{label} management action has no validator")
    return True


def _verify_wallet_audit_provenance(
    context: IntegrityContext, row: Any, payload: Mapping[str, Any]
) -> bool:
    connection = context.connection
    subject_id = context.subject_id
    action = row["action"]
    label = f"audit record {row['audit_id']}"
    if action != "wallet_payment_policy_updated" and action not in _WALLET_AUDIT_REFERENCES:
        return False
    if row["actor"].strip() == "subject":
        raise IntegrityError(f"{label} wallet actor is invalid")
    if action == "wallet_payment_policy_updated":
        _provenance_keys(payload, {"policy_version", "mode"}, label)
        version = _provenance_int(payload["policy_version"], f"{label} policy version", minimum=2)
        mode = _provenance_text(payload["mode"], f"{label} mode")
        policy = connection.execute(
            "SELECT policy_version, mode FROM wallet_payment_policies WHERE subject_id=?",
            (subject_id,),
        ).fetchone()
        if (
            policy is None
            or version > policy["policy_version"]
            or mode not in {"disabled", "conditional_confirmation", "automatic"}
            or (version == policy["policy_version"] and mode != policy["mode"])
        ):
            raise IntegrityError(f"{label} wallet policy reference is invalid")
        return True
    reference = _WALLET_AUDIT_REFERENCES.get(action)
    if reference is None:
        return False
    table, key = reference
    resource = _audit_reference(context, table, key, payload.get(key), label)
    if "subject_id" in payload and payload["subject_id"] != subject_id:
        raise IntegrityError(f"{label} wallet reference ownership is invalid")
    if table in {"wallet_networks", "wallet_assets", "wallet_addresses"}:
        from noyra.wallet.store import WalletStore

        audit_key = "created_audit_id" if action.endswith("_registered") else "revoked_audit_id"
        if resource[audit_key] != row["audit_id"]:
            raise IntegrityError(f"{label} wallet lifecycle audit is unbound")
        resource_type = action.split("_")[1]
        store = WalletStore(context.database)
        record = getattr(store, f"_{resource_type}_from_row")(resource)
        store._verify_resource_audits(connection, resource_type, resource, record)
    return True


def _verify_core_provenance(
    context: IntegrityContext, *, core_audit_actions: frozenset[str] | None = None
) -> Mapping[str, int]:
    from .storage import TrainingStore

    allowed_core_actions = _CORE_AUDIT_ACTIONS if core_audit_actions is None else core_audit_actions

    subject_id = context.subject_id
    policy_cursor = context.connection.execute(
        "SELECT * FROM training_policies WHERE subject_id = ?", (subject_id,)
    )
    policy = policy_cursor.fetchone()
    if policy is None or policy_cursor.fetchone() is not None:
        raise IntegrityError("training policy is missing or duplicated")
    if _provenance_text(policy["subject_id"], "training policy subject") != subject_id:
        raise IntegrityError("training policy ownership is invalid")
    policy_flags = {
        field: _provenance_bool(policy[field], f"training policy {field}")
        for field in _TRAINING_POLICY_FIELDS
    }
    policy_version = _provenance_int(policy["policy_version"], "training policy version", minimum=1)
    policy_updated_at = _provenance_time(policy["updated_at"], "training policy updated_at")

    record_rows = context.connection.execute(
        "SELECT r.*, e.subject_id AS event_subject_id, "
        "e.event_type AS event_record_kind, e.privacy_level AS event_privacy_level, "
        "e.payload_hash AS event_source_hash, e.occurred_at AS event_created_at, "
        "e.observed_at AS event_observed_at "
        "FROM training_records r LEFT JOIN events e ON e.event_id = r.event_id "
        "WHERE r.subject_id = ? OR e.subject_id = ? "
        "ORDER BY r.created_at, r.record_id",
        (subject_id, subject_id),
    )
    record_count = 0
    for row in record_rows:
        record_count += 1
        record_id = _provenance_text(row["record_id"], "training record id")
        context_label = f"training record {record_id}"
        row_subject = _provenance_text(row["subject_id"], f"{context_label} subject")
        event_id = _provenance_text(row["event_id"], f"{context_label} event")
        record_kind = _provenance_text(row["record_kind"], f"{context_label} record kind")
        privacy_level = _provenance_text(row["privacy_level"], f"{context_label} privacy level")
        eligibility = _provenance_text(row["eligibility"], f"{context_label} eligibility")
        redaction_status = _provenance_text(
            row["redaction_status"], f"{context_label} redaction status"
        )
        source_hash = _provenance_hash(row["source_hash"], f"{context_label} source hash")
        consent_version = _provenance_int(
            row["consent_version"], f"{context_label} consent version", minimum=1
        )
        created_at = _provenance_time(row["created_at"], f"{context_label} created_at")
        updated_at = _provenance_time(row["updated_at"], f"{context_label} updated_at")
        event_observed_at = _provenance_time(
            row["event_observed_at"], f"{context_label} event observed_at"
        )
        expected = TrainingStore._classification(record_kind, privacy_level, policy_flags)
        if (
            row_subject != subject_id
            or row["event_subject_id"] != subject_id
            or row["event_record_kind"] != record_kind
            or row["event_privacy_level"] != privacy_level
            or row["event_source_hash"] != source_hash
            or row["event_created_at"] != created_at
            or consent_version != policy_version
            or (eligibility, redaction_status) != expected
            or datetime.fromisoformat(updated_at) < datetime.fromisoformat(created_at)
            or datetime.fromisoformat(updated_at) < datetime.fromisoformat(event_observed_at)
        ):
            raise IntegrityError(f"{context_label} ownership or state is invalid")
        if not event_id:
            raise IntegrityError(f"{context_label} event is invalid")

    export_rows = context.connection.execute(
        "SELECT * FROM training_exports WHERE subject_id = ? ORDER BY created_at, export_id",
        (subject_id,),
    )
    exports: dict[str, dict[str, Any]] = {}
    export_count = 0
    for row in export_rows:
        export_count += 1
        export_id = _provenance_text(row["export_id"], "training export id")
        context_label = f"training export {export_id}"
        row_subject = _provenance_text(row["subject_id"], f"{context_label} subject")
        export_format = _provenance_text(row["format"], f"{context_label} format")
        manifest_hash = _provenance_hash(row["manifest_hash"], f"{context_label} manifest hash")
        row_count = _provenance_int(row["row_count"], f"{context_label} row count")
        byte_size = _provenance_int(row["byte_size"], f"{context_label} byte size")
        consent_version = _provenance_int(
            row["consent_version"], f"{context_label} consent version", minimum=1
        )
        created_at = _provenance_time(row["created_at"], f"{context_label} created_at")
        if (
            row_subject != subject_id
            or export_format != "jsonl-zip"
            or consent_version > policy_version
        ):
            raise IntegrityError(f"{context_label} ownership or state is invalid")
        exports[export_id] = {
            "manifest_hash": manifest_hash,
            "row_count": row_count,
            "byte_size": byte_size,
            "consent_version": consent_version,
            "created_at": created_at,
        }

    audit_rows = context.connection.execute(
        "SELECT a.*, referenced_call.subject_id AS referenced_call_subject_id, "
        "referenced_export.subject_id AS referenced_export_subject_id "
        "FROM audit_records a "
        "LEFT JOIN model_calls referenced_call ON "
        "a.action IN ('model_request_context_conflict', 'model_unknown_retry_authorized', "
        "'model_unknown_retry_cancelled', "
        "'model_unknown_retry_closed', "
        "'model_unknown_reconciled') "
        "AND referenced_call.call_id = CASE "
        "WHEN typeof(a.payload_json) = 'text' AND json_valid(a.payload_json) "
        "THEN json_extract(a.payload_json, '$.call_id') END "
        "LEFT JOIN training_exports referenced_export ON "
        "a.action IN ('training_exported', 'training_export_aborted') "
        "AND referenced_export.export_id = CASE "
        "WHEN typeof(a.payload_json) = 'text' AND json_valid(a.payload_json) "
        "THEN json_extract(a.payload_json, '$.export_id') END "
        "WHERE a.subject_id = ? OR referenced_call.subject_id = ? "
        "OR referenced_export.subject_id = ? "
        "ORDER BY a.occurred_at, a.audit_id",
        (subject_id, subject_id, subject_id),
    )
    policy_updates: list[dict[str, Any]] = []
    export_audits: dict[str, int] = {}
    audit_count = 0
    for row in audit_rows:
        audit_count += 1
        audit_id = _provenance_text(row["audit_id"], "audit record id")
        context_label = f"audit record {audit_id}"
        row_subject = _provenance_text(row["subject_id"], f"{context_label} subject")
        action = _provenance_text(row["action"], f"{context_label} action")
        _provenance_text(row["actor"], f"{context_label} actor")
        payload = _provenance_object(
            row["payload_json"],
            f"{context_label} payload",
            legacy_admin_json=action in _ADMIN_AUDIT_ACTIONS,
            legacy_participant_json=action in _PARTICIPANT_LEGACY_JSON_ACTIONS,
        )
        occurred_at = _provenance_time(row["occurred_at"], f"{context_label} occurred_at")
        if row_subject != subject_id:
            raise IntegrityError(f"{context_label} ownership or action is invalid")
        if action not in allowed_core_actions:
            if _verify_management_audit_provenance(context, row, payload):
                continue
            if _verify_wallet_audit_provenance(context, row, payload):
                continue
            raise IntegrityError(f"{context_label} ownership or action is invalid")

        if action == "integrity_safe_pause_fallback":
            _provenance_keys(payload, {"from", "to", "reason", "version"}, context_label)
            if (
                payload["from"] != "active"
                or payload["to"] != "paused"
                or not isinstance(payload["reason"], str)
                or not payload["reason"].strip()
            ):
                raise IntegrityError(f"{context_label} payload is invalid")
            _provenance_int(payload["version"], f"{context_label} version", minimum=1)
        elif action == "model_request_context_conflict":
            _provenance_keys(payload, {"call_id", "purpose", "reason"}, context_label)
            call_id = _provenance_text(payload["call_id"], f"{context_label} call id")
            purpose = _provenance_text(payload["purpose"], f"{context_label} purpose")
            reason = _provenance_text(payload["reason"], f"{context_label} reason")
            if row["actor"] != "runtime" or reason != "prepared_request_context_changed":
                raise IntegrityError(f"{context_label} context conflict reason is invalid")
            call = _audit_reference(context, "model_calls", "call_id", call_id, context_label)
            if call["purpose"] != purpose or call["status"] not in {"prepared", "failed"}:
                raise IntegrityError(f"{context_label} model call purpose is invalid")
        elif action == "participant_application_withdrawn":
            _provenance_keys(payload, {"application_id", "interaction_id"}, context_label)
            application_id = _provenance_text(
                payload["application_id"], f"{context_label} application id"
            )
            application = _audit_reference(
                context, "participant_applications", "application_id", application_id, context_label
            )
            if application["status"] != "withdrawn" or row["actor"] != (
                "participant:" + application["entity_id"]
            ):
                raise IntegrityError(f"{context_label} application withdrawal is invalid")
            interaction_id = payload["interaction_id"]
            if interaction_id is not None:
                interaction_id = _provenance_text(interaction_id, f"{context_label} interaction id")
                interaction = _audit_reference(
                    context, "interactions", "interaction_id", interaction_id, context_label
                )
                link = context.connection.execute(
                    "SELECT entity_id FROM participant_message_links WHERE subject_id=? "
                    "AND interaction_id=?",
                    (subject_id, interaction_id),
                ).fetchone()
                if (
                    interaction["idempotency_key"] != application["idempotency_key"] + ":interest"
                    or interaction["direction"] != "incoming"
                    or link is None
                    or link["entity_id"] != application["entity_id"]
                ):
                    raise IntegrityError(f"{context_label} invitation reference is invalid")
        elif action == "participant_source_bound":
            _provenance_keys(payload, {"entity_id", "binding_id"}, context_label)
            entity_id = _provenance_text(payload["entity_id"], f"{context_label} entity id")
            binding_id = _provenance_text(payload["binding_id"], f"{context_label} binding id")
            _audit_reference(context, "participant_entities", "entity_id", entity_id, context_label)
            if row["actor"] != "operator":
                raise IntegrityError(f"{context_label} participant binding is invalid")
            binding = _audit_reference(
                context, "interaction_bindings", "binding_id", binding_id, context_label
            )
            from noyra.interaction.participants import source_namespace

            namespace = source_namespace(
                binding["channel"], binding["transport_id"], binding["external_account_id"]
            )
            source = context.connection.execute(
                "SELECT entity_id FROM participant_sources WHERE subject_id=? AND channel=? "
                "AND namespace=? AND sender_id=?",
                (
                    subject_id,
                    binding["channel"],
                    namespace,
                    binding["external_sender_id"],
                ),
            ).fetchone()
            if source is None or source["entity_id"] != entity_id:
                raise IntegrityError(f"{context_label} participant source reference is invalid")
        elif action == "private_erasure_requested":
            _provenance_keys(payload, {"job_id"}, context_label)
            if row["actor"] != "operator":
                raise IntegrityError(f"{context_label} erasure actor is invalid")
            job = _audit_reference(
                context, "private_erasure_jobs", "job_id", payload["job_id"], context_label
            )
            _audit_reference(
                context,
                "private_conversations",
                "conversation_id",
                job["conversation_id"],
                context_label,
            )
        elif action in {"private_route_changed", "private_route_unlinked"}:
            _provenance_keys(
                payload,
                {"binding_id", "push_web_replies"}
                if action == "private_route_changed"
                else {"binding_id"},
                context_label,
            )
            if row["actor"] != "operator":
                raise IntegrityError(f"{context_label} private route actor is invalid")
            binding = _audit_reference(
                context, "interaction_bindings", "binding_id", payload["binding_id"], context_label
            )
            if action == "private_route_changed":
                _provenance_json_bool(
                    payload["push_web_replies"], f"{context_label} reply push consent"
                )
                if binding["channel"] != "qq":
                    raise IntegrityError(f"{context_label} private route channel is invalid")
            # This is historical consent evidence. Later unlinking, disabling,
            # revocation or consent changes must not invalidate the old audit.
        elif action == "wallet_legacy_state_authorized":
            _provenance_keys(
                payload,
                {
                    "expected_fingerprint",
                    "reason",
                    "target_schema",
                    "historical_authenticity_proven",
                },
                context_label,
            )
            _provenance_hash(
                payload["expected_fingerprint"],
                f"{context_label} expected fingerprint",
            )
            _provenance_text(payload["reason"], f"{context_label} reason")
            try:
                WalletLegacyApproval(
                    payload["expected_fingerprint"], row["actor"], payload["reason"]
                )
            except ValueError as error:
                raise IntegrityError(f"{context_label} wallet authorization is invalid") from error
            if _provenance_int(payload["target_schema"], f"{context_label} target schema") != 60:
                raise IntegrityError(f"{context_label} target schema is invalid")
            if _provenance_json_bool(
                payload["historical_authenticity_proven"],
                f"{context_label} historical authenticity",
            ):
                raise IntegrityError(f"{context_label} historical authenticity is invalid")
        elif action in {
            "model_unknown_retry_authorized",
            "model_unknown_retry_cancelled",
            "model_unknown_retry_closed",
        }:
            keys = set(payload)
            basic_keys = {"call_id", "reason"}
            resolution_keys = basic_keys | {
                "resolution_evidence_hash",
                "duplicate_risk_accepted",
            }
            if action == "model_unknown_retry_authorized" and keys == basic_keys | {
                "retry_attempt_number"
            }:
                _provenance_int(payload["retry_attempt_number"], context_label, minimum=2)
            elif action in {"model_unknown_retry_authorized", "model_unknown_retry_cancelled"}:
                _provenance_keys(payload, basic_keys, context_label)
            elif keys == resolution_keys:
                _provenance_hash(
                    payload["resolution_evidence_hash"],
                    f"{context_label} resolution evidence hash",
                )
                if not _provenance_json_bool(
                    payload["duplicate_risk_accepted"],
                    f"{context_label} duplicate risk acceptance",
                ):
                    raise IntegrityError(f"{context_label} risk acceptance is invalid")
            else:
                raise IntegrityError(f"{context_label} payload is invalid")
            _provenance_text(payload["call_id"], f"{context_label} call id")
            _provenance_text(payload["reason"], f"{context_label} reason")
            if row["referenced_call_subject_id"] != subject_id:
                raise IntegrityError(f"{context_label} model call ownership is invalid")
        elif action == "model_unknown_reconciled":
            _provenance_keys(payload, {"call_id", "outcome", "reason"}, context_label)
            _provenance_text(payload["call_id"], f"{context_label} call id")
            _provenance_text(payload["reason"], f"{context_label} reason")
            if (
                payload["outcome"] not in {"succeeded", "failed"}
                or row["referenced_call_subject_id"] != subject_id
            ):
                raise IntegrityError(f"{context_label} model call ownership is invalid")
        elif action == "runtime_exported":
            _provenance_keys(
                payload,
                {"export_id", "archive_sha256", "table_count", "row_count"},
                context_label,
            )
            _provenance_text(payload["export_id"], f"{context_label} export id")
            _provenance_hash(payload["archive_sha256"], f"{context_label} archive hash")
            _provenance_int(payload["table_count"], f"{context_label} table count")
            _provenance_int(payload["row_count"], f"{context_label} row count")
        elif action == "training_export_aborted":
            _provenance_keys(
                payload,
                {
                    "export_id",
                    "reason",
                    "lease_policy_version",
                    "current_policy_version",
                    "staged_disposition",
                },
                context_label,
            )
            _provenance_text(payload["export_id"], f"{context_label} export id")
            _provenance_int(
                payload["lease_policy_version"],
                f"{context_label} lease policy version",
                minimum=1,
            )
            current_version = payload["current_policy_version"]
            if current_version is not None:
                _provenance_int(
                    current_version,
                    f"{context_label} current policy version",
                    minimum=1,
                )
            if (
                payload["reason"] != "training_policy_changed_before_publication"
                or payload["staged_disposition"] not in {"destroyed", "cleanup_failed"}
                or row["referenced_export_subject_id"] is not None
            ):
                raise IntegrityError(f"{context_label} aborted export state is invalid")
        elif action == "training_exported":
            _provenance_keys(
                payload,
                {"export_id", "archive_sha256", "row_count", "consent_version"},
                context_label,
            )
            export_id = _provenance_text(payload["export_id"], f"{context_label} export id")
            _provenance_hash(payload["archive_sha256"], f"{context_label} archive hash")
            row_count = _provenance_int(payload["row_count"], f"{context_label} row count")
            consent_version = _provenance_int(
                payload["consent_version"],
                f"{context_label} consent version",
                minimum=1,
            )
            export = exports.get(export_id)
            if (
                row["referenced_export_subject_id"] != subject_id
                or export is None
                or export["row_count"] != row_count
                or export["consent_version"] != consent_version
                or export["created_at"] != occurred_at
            ):
                raise IntegrityError(f"{context_label} training export linkage is invalid")
            export_audits[export_id] = export_audits.get(export_id, 0) + 1
        else:
            _provenance_keys(
                payload,
                {
                    "reason",
                    "changed",
                    "before",
                    "after",
                    "previous_policy_version",
                    "policy_version",
                    "effective_at",
                },
                context_label,
            )
            _provenance_text(payload["reason"], f"{context_label} reason")
            if not isinstance(payload["changed"], dict) or not payload["changed"]:
                raise IntegrityError(f"{context_label} policy change is invalid")
            changes = {str(key): value for key, value in payload["changed"].items()}
            if set(changes) - set(_TRAINING_POLICY_FIELDS):
                raise IntegrityError(f"{context_label} policy change is invalid")
            for field, value in changes.items():
                _provenance_json_bool(value, f"{context_label} changed {field}")
            if not isinstance(payload["before"], dict) or not isinstance(payload["after"], dict):
                raise IntegrityError(f"{context_label} policy snapshots are invalid")
            before = {str(key): value for key, value in payload["before"].items()}
            after = {str(key): value for key, value in payload["after"].items()}
            snapshot_keys = set(_TRAINING_POLICY_FIELDS) | {"policy_version", "updated_at"}
            _provenance_keys(before, snapshot_keys, f"{context_label} before")
            _provenance_keys(after, snapshot_keys, f"{context_label} after")
            for field in _TRAINING_POLICY_FIELDS:
                _provenance_json_bool(before[field], f"{context_label} before {field}")
                _provenance_json_bool(after[field], f"{context_label} after {field}")
            previous_version = _provenance_int(
                payload["previous_policy_version"],
                f"{context_label} previous policy version",
                minimum=1,
            )
            next_version = _provenance_int(
                payload["policy_version"],
                f"{context_label} policy version",
                minimum=2,
            )
            if (
                _provenance_int(
                    before["policy_version"],
                    f"{context_label} before policy version",
                    minimum=1,
                )
                != previous_version
                or _provenance_int(
                    after["policy_version"],
                    f"{context_label} after policy version",
                    minimum=2,
                )
                != next_version
                or next_version != previous_version + 1
            ):
                raise IntegrityError(f"{context_label} policy versions are invalid")
            before_updated_at = _provenance_time(
                before["updated_at"], f"{context_label} before updated_at"
            )
            after_updated_at = _provenance_time(
                after["updated_at"], f"{context_label} after updated_at"
            )
            effective_at = _provenance_time(
                payload["effective_at"], f"{context_label} effective_at"
            )
            if after_updated_at != effective_at or occurred_at != effective_at:
                raise IntegrityError(f"{context_label} policy timestamps are invalid")
            policy_updates.append(
                {
                    "previous_version": previous_version,
                    "next_version": next_version,
                    "changes": changes,
                    "before": before,
                    "after": after,
                    "before_updated_at": before_updated_at,
                    "after_updated_at": after_updated_at,
                }
            )

    if any(export_audits.get(export_id, 0) != 1 for export_id in exports):
        raise IntegrityError("training export audit history is invalid")

    policy_updates.sort(key=lambda item: int(item["previous_version"]))
    tracked_flags = dict(_INITIAL_TRAINING_POLICY)
    tracked_version = 1
    tracked_updated_at = (
        policy_updated_at if not policy_updates else str(policy_updates[0]["before_updated_at"])
    )
    for update in policy_updates:
        before = update["before"]
        after = update["after"]
        if (
            update["previous_version"] != tracked_version
            or before["policy_version"] != tracked_version
            or before["updated_at"] != tracked_updated_at
            or any(before[field] != tracked_flags[field] for field in _TRAINING_POLICY_FIELDS)
        ):
            raise IntegrityError("training policy audit chain is invalid")
        expected_flags = dict(tracked_flags)
        expected_flags.update(update["changes"])
        if any(after[field] != expected_flags[field] for field in _TRAINING_POLICY_FIELDS):
            raise IntegrityError("training policy audit chain is invalid")
        tracked_flags = expected_flags
        tracked_version = int(update["next_version"])
        tracked_updated_at = str(update["after_updated_at"])
    if (
        tracked_version != policy_version
        or tracked_updated_at != policy_updated_at
        or tracked_flags != policy_flags
    ):
        raise IntegrityError("training policy current state does not match its audit history")

    return {
        "audit_records": audit_count,
        "training_policies": 1,
        "training_records": record_count,
        "training_exports": export_count,
    }
