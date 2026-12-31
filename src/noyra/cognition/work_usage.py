from __future__ import annotations

import sqlite3
from collections import Counter
from contextlib import nullcontext
from typing import Any

from noyra.core.database import Database
from noyra.core.errors import IntegrityError
from noyra.core.payload_codec import decompress_text
from noyra.core.types import strict_bool, strict_int, strict_json_loads
from noyra.learning.outcomes import OutcomeEvaluator


class CognitiveWorkUsageProjection:
    """Read-only retained-call attribution; this is not a billing ledger."""

    def __init__(self, database: Database | sqlite3.Connection, subject_id: str):
        self.database = database
        self.subject_id = subject_id

    def for_decision(self, decision_id: str) -> dict[str, Any] | None:
        if not decision_id.strip() or len(decision_id) > 256:
            raise ValueError("metacognitive decision ID is invalid")
        # The admin observer supplies its existing query-only snapshot. Do not
        # load legacy response bodies there: absent attempt evidence stays unknown.
        snapshot = isinstance(self.database, sqlite3.Connection)
        scope = (
            nullcontext(self.database)
            if isinstance(self.database, sqlite3.Connection)
            else self.database.read_transaction()
        )
        with scope as connection:
            outcome = connection.execute(
                "SELECT o.strategy,o.source_type,o.source_id,o.token_cost,"
                "d.target_type,d.target_id "
                "FROM metacognitive_outcomes o JOIN metacognitive_decisions d "
                "ON d.subject_id=o.subject_id AND d.decision_id=o.decision_id "
                "WHERE o.subject_id=? AND o.decision_id=?",
                (self.subject_id, decision_id),
            ).fetchone()
            if outcome is None or outcome["strategy"] != "research":
                return None
            if outcome["source_type"] != "research_run":
                return self._not_attributable(decision_id, "research run identity is absent")
            run = connection.execute(
                "SELECT research_id,planner_call_id,rounds_json,goal_id,status "
                "FROM research_search_runs "
                "WHERE subject_id=? AND research_id=?",
                (self.subject_id, outcome["source_id"]),
            ).fetchone()
            if run is None:
                return self._not_attributable(decision_id, "committed research run is unavailable")
            # Never infer benefit from token use, candidate URLs or unrelated
            # goal progress. Only the actual run's evaluation may qualify it.
            evaluation = connection.execute(
                "SELECT * FROM outcome_evaluations WHERE subject_id=? AND source_type='research' "
                "AND source_id=? AND goal_id=? AND source_status=?",
                (self.subject_id, run["research_id"], run["goal_id"], run["status"]),
            ).fetchone()
            benefit = (
                "pending_evaluation"
                if run["goal_id"] and run["status"] in {"accepted", "no_results", "failed"}
                else "not_evaluated"
            )
            if evaluation is not None:
                verified = OutcomeEvaluator._evaluation_from_row(evaluation)
                benefit = {
                    "informative": "candidate_sources_only",
                    "no_change": "no_new_sources",
                    "failure": "failed",
                    "ignored": "ignored",
                }.get(verified.outcome, "not_evaluated")
            planner = connection.execute(
                "SELECT call_id,purpose FROM model_calls WHERE subject_id=? AND call_id=?",
                (self.subject_id, run["planner_call_id"]),
            ).fetchone()
            if planner is None:
                return self._not_attributable(decision_id, "planner call is unavailable")
            sequence = self._planner_sequence(str(planner["purpose"]))
            try:
                rounds = strict_json_loads(str(run["rounds_json"]))
            except (TypeError, ValueError) as error:
                raise IntegrityError("research rounds are invalid for usage attribution") from error
            if not isinstance(rounds, list) or len(rounds) > 64:
                raise IntegrityError("research rounds exceed usage-attribution bounds")

            roles: dict[str, set[str]] = {str(planner["call_id"]): {"planner"}}
            ambiguous_keys: set[str] = set()
            if sequence is None:
                ambiguous_keys.add("planner_sequence_unavailable")
            cited_readings: set[str] = set()
            action_ids: set[str] = set()
            auxiliary_keys: set[tuple[str, str]] = set()
            for index, round_record in enumerate(rounds, 1):
                if not isinstance(round_record, dict):
                    raise IntegrityError("research round is invalid for usage attribution")
                if strict_int(round_record.get("round")) != index:
                    raise IntegrityError("research round sequence is inconsistent")
                attempts = round_record.get("search_attempts", [])
                if not isinstance(attempts, list) or len(attempts) > 8:
                    raise IntegrityError("research search attempts exceed attribution bounds")
                for attempt in attempts:
                    if not isinstance(attempt, dict):
                        raise IntegrityError("research search attempt is invalid")
                    action_id = attempt.get("action_id")
                    if isinstance(action_id, str) and action_id:
                        action_ids.add(action_id)
                    if attempt.get("method") == "model" and sequence is not None:
                        auxiliary_keys.add((f"research-model:{sequence}:{index}", "model_search"))
                attention = round_record.get("attention", [])
                if not isinstance(attention, list) or len(attention) > 64:
                    raise IntegrityError("research reading decisions exceed attribution bounds")
                for reading in attention:
                    if not isinstance(reading, dict):
                        raise IntegrityError("research reading decision is invalid")
                    call_id = reading.get("model_call_id")
                    if isinstance(call_id, str) and call_id:
                        cited_readings.add(call_id)
                if sequence is not None:
                    auxiliary_keys.add((f"research-assessment:{sequence}:{index}", "assessment"))

            sequence_collisions = 0
            if sequence is not None:
                sequence_prefix = f"research_plan:{sequence}"
                # Binary text order: [prefix + ':', prefix + ';') includes
                # every suffix after the delimiter, but not sequence 40 for 4.
                # Separate seeks avoid scanning every purpose in the subject.
                count = connection.execute(
                    "SELECT count(*) FROM (SELECT purpose FROM model_calls "
                    "WHERE subject_id=? AND purpose=? UNION SELECT purpose FROM model_calls "
                    "WHERE subject_id=? AND purpose>=? AND purpose<?)",
                    (
                        self.subject_id,
                        sequence_prefix,
                        self.subject_id,
                        sequence_prefix + ":",
                        sequence_prefix + ";",
                    ),
                ).fetchone()[0]
                # The same sequence is shared by model-search and assessment keys. Project
                # lanes can prepare distinct planner purposes before either commits a run,
                # so inspect all retained planner identities rather than only committed runs.
                sequence_collisions = max(0, strict_int(count) - 1)
            for key, role in sorted(auxiliary_keys):
                matches = connection.execute(
                    "SELECT call_id,purpose FROM model_calls "
                    "WHERE subject_id=? AND idempotency_key=?",
                    (self.subject_id, key),
                ).fetchall()
                if not matches:
                    continue
                prefix = "research_assessment" if role == "assessment" else "research_model_search"
                expected = prefix + ":" + key.split(":", 1)[1]
                if sequence_collisions or len(matches) != 1 or matches[0]["purpose"] != expected:
                    ambiguous_keys.add(key)
                    continue
                roles.setdefault(str(matches[0]["call_id"]), set()).add(role)

            reading_prefix = f"research_reading:{planner['call_id']}:"
            reading_rows = connection.execute(
                "SELECT call_id,idempotency_key,purpose FROM model_calls WHERE subject_id=? "
                "AND idempotency_key>=? AND idempotency_key<? ORDER BY call_id LIMIT 66",
                (self.subject_id, reading_prefix, reading_prefix[:-1] + ";"),
            ).fetchall()
            if len(reading_rows) > 64:
                raise IntegrityError("research reading calls exceed attribution bounds")
            for row in reading_rows:
                key = str(row["idempotency_key"])
                suffix = key[len(reading_prefix) :]
                try:
                    batch = strict_int(suffix)
                except (TypeError, ValueError):
                    ambiguous_keys.add(key)
                    continue
                if not 1 <= batch <= 64 or row["purpose"] != key or str(batch) != suffix:
                    ambiguous_keys.add(key)
                    continue
                roles.setdefault(str(row["call_id"]), set()).add("reading")
            for cited in cited_readings:
                if "reading" not in roles.get(cited, set()):
                    ambiguous_keys.add("unbound_reading:" + cited)
            if len(roles) > 128:
                raise IntegrityError("research model work exceeds attribution bounds")

            call_ids = sorted(roles)
            if not call_ids:
                call_rows: list[Any] = []
            else:
                marks = ",".join("?" for _ in call_ids)
                response = "response_json" if not snapshot else "NULL AS response_json"
                call_rows = connection.execute(
                    f"SELECT call_id,status,{response},usage_estimated FROM model_calls "
                    f"WHERE subject_id=? AND call_id IN ({marks}) ORDER BY call_id",
                    (self.subject_id, *call_ids),
                ).fetchall()
            if {str(row["call_id"]) for row in call_rows} != set(call_ids):
                raise IntegrityError("attributed model call disappeared during projection")

            calls: list[dict[str, Any]] = []
            totals: Counter[str] = Counter()
            final_tokens = None
            planner_tokens = 0
            for call in call_rows:
                call_id = str(call["call_id"])
                attempts = connection.execute(
                    "SELECT attempt_number,status,input_tokens,output_tokens,cost_microusd,"
                    "usage_source,reserved_input_tokens,reserved_output_tokens,"
                    "reserved_cost_microusd "
                    "FROM model_attempts WHERE subject_id=? AND call_id=? "
                    "ORDER BY attempt_number LIMIT 33",
                    (self.subject_id, call_id),
                ).fetchall()
                if len(attempts) > 32:
                    raise IntegrityError("one model call exceeds attribution attempt bounds")
                usage = self._usage_for_call(call, attempts)
                if call_id == planner["call_id"]:
                    planner_tokens = usage["known_input_tokens"] + usage["known_output_tokens"]
                    if attempts:
                        last = attempts[-1]
                        if (
                            last["status"] == "succeeded"
                            and last["input_tokens"] is not None
                            and last["output_tokens"] is not None
                        ):
                            final_tokens = strict_int(last["input_tokens"]) + strict_int(
                                last["output_tokens"]
                            )
                    elif call["status"] == "succeeded" and not usage["unknown_usage_legacy_calls"]:
                        final_tokens = planner_tokens
                for key, value in usage.items():
                    totals[key] += value
                calls.append(
                    {
                        "call_id": call_id,
                        "roles": sorted(roles[call_id]),
                        "status": str(call["status"]),
                        **usage,
                        "known_total_tokens": (
                            usage["known_input_tokens"] + usage["known_output_tokens"]
                        ),
                        "known_cost_microusd": (
                            usage["known_provider_cost_microusd"]
                            + usage["known_estimated_cost_microusd"]
                            + usage["known_legacy_cost_microusd"]
                        ),
                    }
                )
            provider_uses = 0
            if action_ids:
                action_list = sorted(action_ids)
                marks = ",".join("?" for _ in action_list)
                provider_uses = strict_int(
                    connection.execute(
                        f"SELECT COUNT(*) FROM search_provider_uses WHERE subject_id=? "
                        f"AND action_id IN ({marks})",
                        (self.subject_id, *action_list),
                    ).fetchone()[0]
                )

        ambiguous = bool(ambiguous_keys)
        unknown_usage = totals["unknown_usage_attempts"] + totals["unknown_usage_legacy_calls"]
        unknown_cost = totals["unknown_price_attempts"] + totals["unknown_cost_legacy_calls"]
        return {
            "decision_id": decision_id,
            "research_id": str(run["research_id"]),
            "research_benefit": benefit,
            "goal_acceptance": "not_assessed",
            "suggested_goal_id": outcome["target_id"] if outcome["target_type"] == "goal" else None,
            "actual_goal_id": run["goal_id"],
            "goal_alignment": (
                "unbound"
                if not run["goal_id"] or outcome["target_type"] != "goal"
                else "matched"
                if run["goal_id"] == outcome["target_id"]
                else "different"
            ),
            "decision_recorded_tokens": strict_int(outcome["token_cost"]),
            "planner_final_tokens": final_tokens,
            "planner_known_tokens": planner_tokens,
            "auxiliary_known_tokens": totals["known_input_tokens"]
            + totals["known_output_tokens"]
            - planner_tokens,
            "unsettled_reserved_tokens": totals["unsettled_reserved_tokens"],
            "unsettled_reserved_cost_microusd": totals["unsettled_reserved_cost_microusd"],
            "unsettled_attempts": totals["unsettled_attempts"],
            "attribution_status": "partial" if ambiguous else "exact_linkage",
            "attribution_basis": "planner call, exact idempotency keys, and reading call IDs",
            "logical_call_count": len(calls),
            "attempt_count": totals["attempt_count"],
            "retry_attempt_count": totals["retry_attempt_count"],
            "known_input_tokens": totals["known_input_tokens"],
            "known_output_tokens": totals["known_output_tokens"],
            "known_total_tokens": totals["known_input_tokens"] + totals["known_output_tokens"],
            "provider_usage_tokens": totals["provider_usage_tokens"],
            "estimated_usage_tokens": totals["estimated_usage_tokens"],
            "legacy_usage_tokens": totals["legacy_usage_tokens"],
            "unknown_usage_attempts": totals["unknown_usage_attempts"],
            "unknown_usage_legacy_calls": totals["unknown_usage_legacy_calls"],
            "usage_complete": unknown_usage == 0
            and not ambiguous
            and not totals["unsettled_attempts"],
            "known_provider_cost_microusd": totals["known_provider_cost_microusd"],
            "known_estimated_cost_microusd": totals["known_estimated_cost_microusd"],
            "known_legacy_cost_microusd": totals["known_legacy_cost_microusd"],
            "unknown_price_attempts": totals["unknown_price_attempts"],
            "unknown_cost_legacy_calls": totals["unknown_cost_legacy_calls"],
            "cost_complete": (
                unknown_cost == 0
                and not totals["unsettled_attempts"]
                and not ambiguous
                and provider_uses == 0
                and not action_ids
            ),
            "ambiguous_auxiliary_call_keys": len(ambiguous_keys),
            "external_search_actions": len(action_ids),
            "external_search_provider_uses": provider_uses,
            "external_search_cost_status": (
                "not_recorded_in_model_ledger"
                if action_ids
                else "no_external_search_action_attributed"
            ),
            "calls": calls,
            "billing_warning": (
                "Read-only attribution only. Known subtotals are not a complete bill when "
                "usage or pricing is unknown; estimates and external search costs remain separate."
            ),
        }

    @staticmethod
    def _not_attributable(decision_id: str, reason: str) -> dict[str, Any]:
        return {
            "decision_id": decision_id,
            "attribution_status": "not_attributable",
            "goal_alignment": "unbound",
            "planner_final_tokens": None,
            "decision_recorded_tokens": None,
            "planner_known_tokens": None,
            "auxiliary_known_tokens": None,
            "unsettled_attempts": None,
            "unsettled_reserved_tokens": None,
            "unsettled_reserved_cost_microusd": None,
            "reason": reason,
            "logical_call_count": 0,
            "attempt_count": 0,
            "known_total_tokens": None,
            "usage_complete": False,
            "known_provider_cost_microusd": None,
            "known_estimated_cost_microusd": None,
            "cost_complete": False,
            "calls": [],
        }

    @staticmethod
    def _planner_sequence(purpose: str) -> int | None:
        prefix = "research_plan:"
        if not purpose.startswith(prefix):
            return None
        suffix = purpose[len(prefix) :]
        parts = suffix.split(":")
        if (
            len(parts) not in {1, 3}
            or not parts[0].isascii()
            or not parts[0].isdigit()
            or len(parts[0]) > 10
            or any(not part for part in parts[1:])
            or (len(parts[0]) > 1 and parts[0].startswith("0"))
        ):
            return None
        return int(parts[0])

    @classmethod
    def _usage_for_call(cls, call: Any, attempts: list[Any]) -> Counter[str]:
        result: Counter[str] = Counter()
        result["attempt_count"] = len(attempts)
        result["retry_attempt_count"] = sum(
            strict_int(row["attempt_number"]) > 1 for row in attempts
        )
        if attempts:
            for attempt in attempts:
                source = str(attempt["usage_source"])
                status = str(attempt["status"])
                if status in {"authorized", "executing", "unknown"}:
                    result["unsettled_attempts"] += 1
                    for field in ("input_tokens", "output_tokens", "cost_microusd"):
                        if attempt[field] is None:
                            reserved = strict_int(attempt["reserved_" + field])
                            if reserved < 0:
                                raise IntegrityError("negative attempt reservation")
                            result[
                                "unsettled_reserved_cost_microusd"
                                if field == "cost_microusd"
                                else "unsettled_reserved_tokens"
                            ] += reserved
                dispatched = status not in {"authorized", "cancelled"}
                input_tokens, output_tokens = attempt["input_tokens"], attempt["output_tokens"]
                if input_tokens is None or output_tokens is None:
                    if dispatched:
                        result["unknown_usage_attempts"] += 1
                else:
                    inputs = strict_int(input_tokens)
                    outputs = strict_int(output_tokens)
                    if inputs < 0 or outputs < 0:
                        raise IntegrityError("model attempt token usage is negative")
                    result["known_input_tokens"] += inputs
                    result["known_output_tokens"] += outputs
                    category = {
                        "provider": "provider_usage_tokens",
                        "estimated": "estimated_usage_tokens",
                    }.get(source, "legacy_usage_tokens")
                    result[category] += inputs + outputs
                cost = attempt["cost_microusd"]
                if cost is None:
                    if dispatched:
                        result["unknown_price_attempts"] += 1
                    continue
                cost_value = strict_int(cost)
                if cost_value < 0:
                    raise IntegrityError("model attempt cost is negative")
                category = {
                    "provider": "known_provider_cost_microusd",
                    "estimated": "known_estimated_cost_microusd",
                }.get(source, "known_legacy_cost_microusd")
                result[category] += cost_value
            return result

        raw = call["response_json"]
        status = str(call["status"])
        if raw is None:
            if status in {"succeeded", "unknown", "failed"}:
                result["unknown_usage_legacy_calls"] += 1
                result["unknown_cost_legacy_calls"] += 1
            elif status == "prepared":
                # No provider attempt is recorded, so this is not a sent request.
                return result
            return result
        try:
            decoded = decompress_text(raw)
            response = strict_json_loads(decoded) if decoded else None
        except (IntegrityError, TypeError, ValueError) as error:
            raise IntegrityError("legacy model response usage is invalid") from error
        usage = response.get("usage") if isinstance(response, dict) else None
        if (
            not isinstance(usage, dict)
            or "input_tokens" not in usage
            or "output_tokens" not in usage
        ):
            result["unknown_usage_legacy_calls"] += 1
            result["unknown_cost_legacy_calls"] += 1
            return result
        inputs = strict_int(usage["input_tokens"])
        outputs = strict_int(usage["output_tokens"])
        if inputs < 0 or outputs < 0:
            raise IntegrityError("legacy model usage is negative")
        result["known_input_tokens"] += inputs
        result["known_output_tokens"] += outputs
        estimated = strict_bool(call["usage_estimated"])
        result["estimated_usage_tokens" if estimated else "legacy_usage_tokens"] += inputs + outputs
        raw_cost = response.get("cost_microusd") if isinstance(response, dict) else None
        if raw_cost is None:
            result["unknown_cost_legacy_calls"] += 1
        else:
            cost = strict_int(raw_cost)
            if cost < 0:
                raise IntegrityError("legacy model cost is negative")
            label = "known_estimated_cost_microusd" if estimated else "known_legacy_cost_microusd"
            result[label] += cost
        return result
