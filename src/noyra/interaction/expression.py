"""Subject-owned writing and fixed-route outbox using existing durable ledgers."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from noyra.capability import CapabilityGrant, CapabilityStore
from noyra.capability.types import CapabilityType
from noyra.core.actions import ActionLedger
from noyra.core.admission import accounting_scope, assert_current_lease
from noyra.core.database import Database
from noyra.core.errors import IntegrityError
from noyra.core.events import EventStore
from noyra.core.redaction import redact_secret_text
from noyra.core.types import ActionRecord, content_hash, utc_now
from noyra.model import ModelLedger

from .outreach import (
    OutreachAuthorization,
    OutreachDenied,
    eligible_recipients,
    expression_outbox_event_id,
    recipient_key,
    recipient_policy,
    route_allows,
)
from .public_archive import PublicArchive
from .store import InteractionStore


class ExpressionProposal(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)
    operation: Literal["write", "revise", "withdraw", "message", "wait"]
    title: str = Field(default="", max_length=240)
    summary: str = Field(default="", max_length=1_000)
    body: str = Field(default="", max_length=20_000)
    publication_id: str | None = Field(default=None, max_length=100)
    expected_revision: int = Field(default=0, ge=0)
    transport_id: str | None = Field(default=None, max_length=256)
    recipient: str | None = Field(default=None, max_length=512)
    observation_ids: tuple[str, ...] = Field(default=(), max_length=8)
    reason: str = Field(min_length=1, max_length=2_000)

    @model_validator(mode="after")
    def shape(self) -> ExpressionProposal:
        if not self.reason.strip():
            raise ValueError("expression reason is blank")
        if self.operation in {"write", "revise"} and not all(
            value.strip() for value in (self.title, self.summary, self.body)
        ):
            raise ValueError("article requires title summary and body")
        if self.operation == "message" and (
            not self.body.strip() or not self.transport_id or not self.recipient
        ):
            raise ValueError("message requires a fixed transport recipient and content")
        if self.operation in {"revise", "withdraw"} and (
            not self.publication_id or self.expected_revision < 1
        ):
            raise ValueError("revision requires an owned publication version")
        if self.operation not in {"revise", "withdraw"} and self.publication_id is not None:
            raise ValueError("new expression cannot target an existing publication")
        if self.operation != "message" and (
            self.transport_id is not None or self.recipient is not None
        ):
            raise ValueError("non-message cannot have a recipient")
        if len(set(self.observation_ids)) != len(self.observation_ids):
            raise ValueError("expression evidence must be distinct")
        return self


class ExpressionReview(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)
    approved: bool
    reason: str = Field(min_length=1, max_length=2_000)

    @field_validator("reason")
    @classmethod
    def reason_is_nonblank(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("self-review reason is blank")
        return value


class ExpressionStore:
    def __init__(self, database: Database, subject_id: str):
        self.database, self.subject_id = database, subject_id
        self.actions = ActionLedger(database)
        self.capabilities = CapabilityStore(database)
        self.events = EventStore(database)
        self.archive = PublicArchive(database)

    def ensure_grants(self, *, enabled: bool, rate: int) -> None:
        """Environment-managed sustained consent; an explicit revoke is durable."""
        targets: list[tuple[CapabilityType, str]] = [("publish", "instance:" + self.subject_id)]
        with self.database.connection() as connection:
            transports = connection.execute(
                "SELECT * FROM interaction_transports WHERE subject_id=? AND status='active'",
                (self.subject_id,),
            ).fetchall()
        from .transport import TransportStore

        for row in transports:
            if eligible_recipients(TransportStore._config(row), str(row["channel"])):
                targets.append(("message", "transport:" + str(row["transport_id"])))
        grants = self.capabilities.list(self.subject_id)
        if not enabled:
            for grant in grants:
                if grant.issuer == "environment-expression" and grant.status == "active":
                    self.capabilities.revoke(
                        grant.grant_id,
                        reason="expression disabled by configuration",
                        actor="environment-operator",
                        subject_id=self.subject_id,
                    )
            return
        for kind, target in targets:
            managed = [
                grant
                for grant in grants
                if grant.capability_type == kind
                and grant.scope == {"exact": [target]}
                and grant.issuer == "environment-expression"
            ]
            automatic = {"expression disabled by configuration", "expression limits changed"}
            if any(
                grant.status == "revoked" and grant.revoke_reason not in automatic
                for grant in managed
            ):
                continue
            if any(
                grant.status == "active" and grant.rate_limit_per_hour == rate for grant in managed
            ):
                continue
            for grant in managed:
                if grant.status == "active":
                    self.capabilities.revoke(
                        grant.grant_id,
                        reason="expression limits changed",
                        actor="environment-operator",
                        subject_id=self.subject_id,
                    )
            proposal = CapabilityGrant(
                capability_type=kind,
                scope={"exact": [target]},
                issuer="environment-expression",
                rate_limit_per_hour=rate,
                side_effect=True,
            )
            self.capabilities.grant(self.subject_id, proposal, actor="environment-operator")

    @staticmethod
    def validate_text(proposal: ExpressionProposal) -> None:
        for value in (proposal.title, proposal.summary, proposal.body):
            if redact_secret_text(value) != value:
                raise ValueError("expression contains credential material")
        if proposal.recipient is not None and (
            not proposal.recipient.strip()
            or any(ord(char) < 32 or ord(char) == 127 for char in proposal.recipient)
        ):
            raise ValueError("invalid expression recipient")

    def prepare(self, proposal: ExpressionProposal, planner_call_id: str) -> ActionRecord:
        self.validate_text(proposal)
        if proposal.operation == "wait":
            raise ValueError("a wait has no external action")
        target = (
            "transport:" + str(proposal.transport_id)
            if proposal.operation == "message"
            else "instance:" + self.subject_id
        )

        def bind_recipient(connection: Any) -> None:
            _, authorization = self.require_outreach(
                connection, str(proposal.transport_id), str(proposal.recipient)
            )
            event_id = self._recipient_binding_id(planner_call_id)
            payload = {
                "draft_hash": content_hash(proposal.model_dump(mode="json")),
                "authorization_id": authorization.authorization_id,
            }
            existing = self._recipient_binding(connection, event_id)
            if existing is not None:
                if existing != payload:
                    raise OutreachDenied("outreach draft authorization changed")
                return
            self.events._append_connection(
                connection,
                self.subject_id,
                "expression_recipient_bound",
                "expression_supervisor",
                payload,
                privacy_level="private",
                causal_parent_ids=(),
                occurred_at=None,
                event_id=event_id,
            )

        return self.actions.prepare(
            self.subject_id,
            "expression",
            "autonomous_expression",
            target,
            proposal.model_dump(mode="json"),
            side_effect=True,
            idempotency_key="expression:" + planner_call_id,
            before_prepare=bind_recipient if proposal.operation == "message" else None,
        )

    def execute(
        self,
        action_id: str,
        proposal: ExpressionProposal,
        *,
        review_call_id: str,
        before_commit: Callable[[], None] | None = None,
    ) -> dict[str, Any]:
        self.validate_text(proposal)
        review = ModelLedger(self.database).get_call(review_call_id)
        if (
            review.subject_id != self.subject_id
            or review.status != "succeeded"
            or review.purpose != "expression_review:" + action_id
        ):
            raise PermissionError("expression self-review is unavailable")
        output = ExpressionReview.model_validate_json(
            str((review.response or {}).get("content", ""))
        )
        if not output.approved:
            raise PermissionError("expression was not approved by its self-review")
        with self.database.connection() as connection:
            action = ActionLedger._load_connection(connection, action_id)
        if (
            action.subject_id != self.subject_id
            or action.tool != "autonomous_expression"
            or action.input_hash != content_hash(proposal.model_dump(mode="json"))
        ):
            raise IntegrityError("expression draft action mismatch")
        if action.status == "succeeded":
            return action.result or {}
        if action.status != "prepared":
            return {"status": action.status, "action_id": action_id}
        kind = "message" if proposal.operation == "message" else "publish"
        if kind == "message":
            try:
                with self.database.read_transaction() as connection:
                    self._authorize_draft(connection, action, proposal)
            except OutreachDenied:
                self.actions.cancel(action_id, "outreach recipient authorization unavailable")
                raise
        with self.database.connection() as connection:
            charged = connection.execute(
                "SELECT grant_id FROM capability_uses WHERE subject_id=? "
                "AND action_id=? AND resource=? ORDER BY created_at LIMIT 1",
                (self.subject_id, action_id, action.target),
            ).fetchone()
        if charged is None:
            grant = self.capabilities.use(
                self.subject_id, kind, action.target, side_effect=True, action_id=action_id
            )
        else:
            grant = self.capabilities.revalidate_use(
                str(charged[0]), self.subject_id, kind, action.target, side_effect=True
            )
        self.actions.start(action_id)

        def authorize() -> None:
            assert_current_lease()
            self.capabilities.revalidate_use(
                grant.grant_id, self.subject_id, kind, action.target, side_effect=True
            )
            if before_commit is not None:
                before_commit()
            assert_current_lease()

        # The local effect and terminal action receipt share one transaction.
        # External network delivery happens later through DeliveryDispatcher.
        try:
            with self.database.transaction() as connection:
                authorize()
                if proposal.observation_ids:
                    from noyra.world import ObservationStore

                    for observation_id in proposal.observation_ids:
                        evidence = ObservationStore(self.database).get(
                            observation_id, subject_id=self.subject_id
                        )
                        if evidence.injection_signals:
                            raise PermissionError(
                                "expression evidence requires untrusted-data handling"
                            )
                identifier = proposal.publication_id or "expression_" + content_hash(action_id)[:48]
                if proposal.operation == "message":
                    channel, authorization = self._authorize_draft(connection, action, proposal)
                    body = authorization.notice() + proposal.body
                    interaction = InteractionStore(self.database)._create_connection(
                        connection,
                        self.subject_id,
                        "outgoing",
                        "subject_message",
                        channel,
                        str(proposal.recipient),
                        body,
                        None,
                        "expression-message:" + action_id,
                        "sent",
                        "subject self-reviewed expression",
                    )
                    event_id = expression_outbox_event_id(interaction.interaction_id)
                    self.events._append_connection(
                        connection,
                        self.subject_id,
                        "expression_outbox",
                        "subject",
                        {
                            "interaction_id": interaction.interaction_id,
                            "transport_id": proposal.transport_id,
                            "recipient": proposal.recipient,
                            "grant_id": grant.grant_id,
                            "action_id": action_id,
                            "authorization_id": authorization.authorization_id,
                        },
                        privacy_level="private",
                        causal_parent_ids=(),
                        occurred_at=utc_now(),
                        event_id=event_id,
                    )
                    receipt = {
                        "status": "queued",
                        "interaction_id": interaction.interaction_id,
                        "transport_id": proposal.transport_id,
                        "action_id": action_id,
                    }
                elif proposal.operation == "withdraw":
                    self.archive.withdraw(
                        self.subject_id,
                        identifier,
                        proposal.expected_revision,
                        actor="subject",
                        _connection=connection,
                        _subject_action=action_id,
                        _authorize=authorize,
                    )
                    receipt = {
                        "status": "withdrawn",
                        "publication_id": identifier,
                        "action_id": action_id,
                    }
                else:
                    item = self.archive.publish(
                        self.subject_id,
                        {
                            "publication_id": identifier,
                            "kind": "update",
                            "title": proposal.title,
                            "summary": proposal.summary,
                            "body": proposal.body,
                            "details": {},
                            "expected_revision": proposal.expected_revision,
                            "confirm_public": True,
                        },
                        actor="subject",
                        _connection=connection,
                        _subject_action=action_id,
                        _authorize=authorize,
                    )
                    receipt = {
                        "status": "published",
                        "publication_id": identifier,
                        "revision": item["revision"],
                        "action_id": action_id,
                    }
                self.actions.finish(
                    action_id,
                    "succeeded",
                    receipt,
                    _connection=connection,
                    public_target="instance" if kind == "publish" else "[private-recipient]",
                    public_explanation="Self-reviewed expression published."
                    if kind == "publish"
                    else "Self-reviewed message queued; delivery is tracked separately.",
                    side_effect_summary=str(receipt["status"]),
                )
                return receipt
        except Exception:
            # A fresh read distinguishes rollback from a commit whose response
            # was lost. The effect and receipt are atomic, so an executing
            # action here proves that neither was committed. If storage cannot
            # be read, leave the intent for ordinary unknown recovery.
            with accounting_scope():
                with self.database.connection() as connection:
                    current = ActionLedger._load_connection(connection, action_id)
                if current.status == "succeeded":
                    return current.result or {}
                if current.status == "executing":
                    self.actions.finish(
                        action_id,
                        "failed",
                        {"error": "expression_commit_failed"},
                        public_target="[private]",
                        public_explanation="Expression stopped before publication.",
                    )
            raise

    def verify_integrity(self) -> int:
        """Bind historical effects to self-review and charged consent, even after revocation."""
        with self.database.connection() as connection:
            rows = connection.execute(
                "SELECT * FROM actions WHERE subject_id=? "
                "AND tool='autonomous_expression' AND status='succeeded'",
                (self.subject_id,),
            ).fetchall()
            for row in rows:
                action = ActionLedger._from_row(row)
                reviews = connection.execute(
                    "SELECT call_id FROM model_calls WHERE subject_id=? "
                    "AND purpose=? AND status='succeeded'",
                    (self.subject_id, "expression_review:" + action.action_id),
                ).fetchall()
                if len(reviews) != 1:
                    raise IntegrityError("expression effect lacks one successful self-review")
                call = ModelLedger(self.database).get_call(str(reviews[0][0]))
                approved = ExpressionReview.model_validate_json(
                    str((call.response or {}).get("content", ""))
                )
                if not approved.approved:
                    raise IntegrityError("expression effect contradicts its self-review")
                consent = connection.execute(
                    "SELECT 1 FROM capability_uses u JOIN capability_grants g "
                    "ON g.grant_id=u.grant_id AND g.subject_id=u.subject_id "
                    "WHERE u.subject_id=? AND u.action_id=? AND u.resource=? AND g.side_effect=1 "
                    "AND g.capability_type=? LIMIT 1",
                    (
                        self.subject_id,
                        action.action_id,
                        action.target,
                        "message" if action.target.startswith("transport:") else "publish",
                    ),
                ).fetchone()
                if consent is None:
                    raise IntegrityError("expression effect lacks charged capability evidence")
                receipt = action.result or {}
                if receipt.get("action_id") != action.action_id:
                    raise IntegrityError("expression action receipt mismatch")
                if action.target.startswith("transport:"):
                    message = connection.execute(
                        "SELECT subject_id FROM interactions WHERE interaction_id=?",
                        (receipt.get("interaction_id"),),
                    ).fetchone()
                    if (
                        message is None
                        or message[0] != self.subject_id
                        or receipt.get("status") != "queued"
                    ):
                        raise IntegrityError("expression outbox message ownership mismatch")
                else:
                    self.archive._subject_owned(
                        connection, self.subject_id, str(receipt.get("publication_id"))
                    )
                    item = connection.execute(
                        "SELECT * FROM public_publications WHERE subject_id=? AND publication_id=?",
                        (self.subject_id, receipt.get("publication_id")),
                    ).fetchone()
                    if item is None:
                        raise IntegrityError("expression publication is missing")
                    self.archive._verify(item)
        return len(rows)

    def _recipient_binding_id(self, planner_call_id: str) -> str:
        return "evt_expression_recipient_" + content_hash([self.subject_id, planner_call_id])

    def _recipient_binding(self, connection: Any, event_id: str) -> dict[str, Any] | None:
        row = connection.execute(
            "SELECT * FROM events WHERE subject_id=? AND event_id=?",
            (self.subject_id, event_id),
        ).fetchone()
        if row is None:
            return None
        payload = self.events.payload_from_row(row, connection=connection)
        if (
            row["event_type"] != "expression_recipient_bound"
            or content_hash(payload) != row["payload_hash"]
            or set(payload) != {"draft_hash", "authorization_id"}
        ):
            raise IntegrityError("invalid outreach draft authorization evidence")
        return payload

    def _authorize_draft(
        self, connection: Any, action: ActionRecord, proposal: ExpressionProposal
    ) -> tuple[str, OutreachAuthorization]:
        channel, authorization = self.require_outreach(
            connection, str(proposal.transport_id), str(proposal.recipient)
        )
        binding = self._recipient_binding(
            connection,
            self._recipient_binding_id(action.idempotency_key.removeprefix("expression:")),
        )
        if binding != {
            "draft_hash": action.input_hash,
            "authorization_id": authorization.authorization_id,
        }:
            raise OutreachDenied("outreach draft authorization missing or superseded")
        if len(authorization.notice()) + len(proposal.body) > 20_000:
            raise OutreachDenied("outreach body leaves no space for the required notice")
        return channel, authorization

    def require_outreach(
        self, connection: Any, transport_id: str, recipient: str
    ) -> tuple[str, OutreachAuthorization]:
        from .transport import TransportStore

        row = connection.execute(
            "SELECT * FROM interaction_transports WHERE subject_id=? "
            "AND transport_id=? AND status='active'",
            (self.subject_id, transport_id),
        ).fetchone()
        if row is None:
            raise OutreachDenied("expression transport unavailable")
        channel = TransportStore._record(row).channel
        config = TransportStore._config(row)
        try:
            key = recipient_key(channel, recipient)
        except ValueError:
            raise OutreachDenied("invalid outreach recipient") from None
        authorization = recipient_policy(config, channel).get(key)
        if (
            authorization is None
            or not authorization.active
            or not route_allows(config, channel, key)
        ):
            raise OutreachDenied("outreach recipient has no current authorization")
        return channel, authorization
