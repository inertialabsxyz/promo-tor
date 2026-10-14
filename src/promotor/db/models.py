"""SQLAlchemy models for every table in architecture §4. Frozen.

All tables have a UUID primary key and store timestamps as `timestamptz` (UTC). "enc" columns
hold `MultiFernet` ciphertext. No table has a column for a recipient's name, address or any other
personal data (D5, EV-10). A later sequential phase that truly needs a schema change adds a new
Alembic migration; it does not edit the initial one.
"""

import uuid
from datetime import UTC, datetime
from decimal import Decimal
from enum import StrEnum
from typing import Any

from sqlalchemy import (
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    LargeBinary,
    MetaData,
    Numeric,
    Text,
    TypeDecorator,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import ARRAY, JSONB
from sqlalchemy.engine import Dialect
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

from promotor.schemas.enums import (
    ActorType,
    AgentRunStatus,
    AgentTrigger,
    AssetStatus,
    CampaignStatus,
    ConnectionChannel,
    ConnectionStatus,
    EventStatus,
    FailureCode,
    HostedAssetKind,
    ItemKind,
    ItemOrigin,
    ItemStatus,
    Locale,
    OutboxStatus,
    Platform,
    ProposalKind,
    ProposalStatus,
    PublishOutcome,
    SlotSource,
    Variant,
    VersionSource,
)

NAMING_CONVENTION = {
    "ix": "ix_%(column_0_label)s",
    "uq": "uq_%(table_name)s_%(column_0_name)s",
    "ck": "ck_%(table_name)s_%(constraint_name)s",
    "fk": "fk_%(table_name)s_%(column_0_name)s_%(referred_table_name)s",
    "pk": "pk_%(table_name)s",
}


def _in(column: str, enum: type[StrEnum], *, nullable: bool = False) -> str:
    """SQL for a CHECK that `column` holds one of the enum's values."""
    values = ", ".join(f"'{member.value}'" for member in enum)
    check = f"{column} IN ({values})"
    return f"{column} IS NULL OR {check}" if nullable else check


class UtcDateTime(TypeDecorator[datetime]):
    """`timestamptz` that always reads back in UTC, whatever the connection's time zone, and
    refuses a naive datetime."""

    impl = DateTime(timezone=True)
    cache_ok = True

    def process_bind_param(self, value: datetime | None, dialect: Dialect) -> datetime | None:
        if value is not None and value.tzinfo is None:
            raise ValueError("naive datetime: every stored time must carry an offset")
        return value

    def process_result_value(self, value: datetime | None, dialect: Dialect) -> datetime | None:
        return value.astimezone(UTC) if value is not None else None


class Base(DeclarativeBase):
    metadata = MetaData(naming_convention=NAMING_CONVENTION)
    type_annotation_map = {
        datetime: UtcDateTime(),
        dict[str, Any]: JSONB,
        list[str]: ARRAY(Text),
        str: Text,
    }


def _uuid_pk() -> Mapped[uuid.UUID]:
    return mapped_column(primary_key=True, default=uuid.uuid4)


def _created_at() -> Mapped[datetime]:
    # Services pass the clock's time; the server default only covers rows written without one.
    return mapped_column(server_default=func.now())


class Organisation(Base):
    __tablename__ = "organisations"
    __table_args__ = (CheckConstraint(_in("locale", Locale), name="locale"),)

    id: Mapped[uuid.UUID] = _uuid_pk()
    name: Mapped[str]
    # The language of the fixed text of the public pages (architecture §12).
    locale: Mapped[str] = mapped_column(default=Locale.EN.value, server_default=Locale.EN.value)
    host_webhook_url: Mapped[str | None]
    host_webhook_secret_enc: Mapped[str | None]
    inbound_webhook_secret_enc: Mapped[str | None]
    created_at: Mapped[datetime] = _created_at()


class ApiKey(Base):
    __tablename__ = "api_keys"

    id: Mapped[uuid.UUID] = _uuid_pk()
    organisation_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("organisations.id", ondelete="CASCADE"), index=True
    )
    # SHA-256 of the key; the key itself is shown once and never stored (NFR-3).
    key_hash: Mapped[str] = mapped_column(unique=True)
    label: Mapped[str | None]
    revoked_at: Mapped[datetime | None]
    created_at: Mapped[datetime] = _created_at()


class Event(Base):
    __tablename__ = "events"
    __table_args__ = (
        UniqueConstraint("organisation_id", "host_event_ref"),
        CheckConstraint(_in("status", EventStatus), name="status"),
    )

    id: Mapped[uuid.UUID] = _uuid_pk()
    organisation_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("organisations.id", ondelete="CASCADE")
    )
    host_event_ref: Mapped[str]
    payload: Mapped[dict[str, Any]]
    status: Mapped[str] = mapped_column(default=EventStatus.ACTIVE.value)
    facts_version: Mapped[int] = mapped_column(Integer, default=1)
    created_at: Mapped[datetime] = _created_at()
    updated_at: Mapped[datetime] = _created_at()


class Campaign(Base):
    __tablename__ = "campaigns"
    __table_args__ = (CheckConstraint(_in("status", CampaignStatus), name="status"),)

    id: Mapped[uuid.UUID] = _uuid_pk()
    organisation_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("organisations.id", ondelete="CASCADE"), index=True
    )
    event_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("events.id", ondelete="CASCADE"), index=True
    )
    status: Mapped[str] = mapped_column(default=CampaignStatus.ACTIVE.value)
    # The provider list/audience ID the email goes to (D5); never a recipient.
    email_list_id: Mapped[str | None]
    options: Mapped[dict[str, Any]] = mapped_column(default=dict)
    created_by: Mapped[str | None]
    kill_switch_at: Mapped[datetime | None]
    created_at: Mapped[datetime] = _created_at()


class CampaignItem(Base):
    """One row per publishable item, plus one `poster` asset row per campaign."""

    __tablename__ = "campaign_items"
    __table_args__ = (
        CheckConstraint(_in("kind", ItemKind), name="kind"),
        CheckConstraint(_in("platform", Platform, nullable=True), name="platform"),
        CheckConstraint(_in("variant", Variant, nullable=True), name="variant"),
        CheckConstraint(_in("status", ItemStatus), name="status"),
        CheckConstraint(_in("asset_status", AssetStatus), name="asset_status"),
        CheckConstraint(_in("slot_source", SlotSource), name="slot_source"),
        CheckConstraint(_in("paused_from", ItemStatus, nullable=True), name="paused_from"),
        CheckConstraint(_in("failure_code", FailureCode, nullable=True), name="failure_code"),
        CheckConstraint(_in("origin", ItemOrigin), name="origin"),
        # The publish pipeline's claim query (architecture §10.2).
        Index("ix_campaign_items_status_scheduled_at", "status", "scheduled_at"),
    )

    id: Mapped[uuid.UUID] = _uuid_pk()
    campaign_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("campaigns.id", ondelete="CASCADE"), index=True
    )
    kind: Mapped[str]
    platform: Mapped[str | None]
    variant: Mapped[str | None]
    status: Mapped[str] = mapped_column(default=ItemStatus.DRAFT.value)
    asset_status: Mapped[str] = mapped_column(default=AssetStatus.OK.value)
    asset_error: Mapped[str | None]
    current_version_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("content_versions.id", use_alter=True, ondelete="SET NULL")
    )
    depends_on: Mapped[list[str]] = mapped_column(default=list)
    scheduled_at: Mapped[datetime | None]
    slot_source: Mapped[str] = mapped_column(default=SlotSource.NONE.value)
    paused_from: Mapped[str | None]
    published_ref: Mapped[str | None]
    published_url: Mapped[str | None]
    published_at: Mapped[datetime | None]
    failure_code: Mapped[str | None]
    failure_detail: Mapped[str | None]
    origin: Mapped[str] = mapped_column(default=ItemOrigin.KIT.value)
    replaces_item_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("campaign_items.id", ondelete="SET NULL")
    )
    created_at: Mapped[datetime] = _created_at()


class ContentVersion(Base):
    """An immutable version of an item's content (FR-2). Rows are never updated."""

    __tablename__ = "content_versions"
    __table_args__ = (
        UniqueConstraint("item_id", "version_no"),
        CheckConstraint(_in("source", VersionSource), name="source"),
    )

    id: Mapped[uuid.UUID] = _uuid_pk()
    item_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("campaign_items.id", ondelete="CASCADE"), index=True
    )
    version_no: Mapped[int] = mapped_column(Integer)
    content: Mapped[dict[str, Any]]
    content_hash: Mapped[str]
    source: Mapped[str]
    created_by: Mapped[str | None]
    created_at: Mapped[datetime] = _created_at()


class Blob(Base):
    """Poster image bytes, stored by content hash (architecture §5)."""

    __tablename__ = "blobs"

    id: Mapped[uuid.UUID] = _uuid_pk()
    sha256: Mapped[str] = mapped_column(unique=True)
    content_type: Mapped[str]
    data: Mapped[bytes] = mapped_column(LargeBinary)
    created_at: Mapped[datetime] = _created_at()


class Approval(Base):
    """An approval bound to the hash of the exact content approved (FR-3, D2)."""

    __tablename__ = "approvals"
    __table_args__ = (
        # An item has at most one standing approval; approving again voids the previous one.
        Index(
            "uq_approvals_item_id_standing",
            "item_id",
            unique=True,
            postgresql_where=text("voided_at IS NULL"),
        ),
    )

    id: Mapped[uuid.UUID] = _uuid_pk()
    item_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("campaign_items.id", ondelete="CASCADE"), index=True
    )
    version_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("content_versions.id", ondelete="CASCADE")
    )
    content_hash: Mapped[str]
    approved_by: Mapped[str]
    approved_at: Mapped[datetime]
    voided_at: Mapped[datetime | None]
    void_reason: Mapped[str | None]


class PublishAttempt(Base):
    __tablename__ = "publish_attempts"
    __table_args__ = (
        UniqueConstraint("item_id", "attempt_no"),
        CheckConstraint(_in("outcome", PublishOutcome, nullable=True), name="outcome"),
    )

    id: Mapped[uuid.UUID] = _uuid_pk()
    item_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("campaign_items.id", ondelete="CASCADE"), index=True
    )
    version_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("content_versions.id", ondelete="CASCADE")
    )
    attempt_no: Mapped[int] = mapped_column(Integer)
    # "<item id>:<version id>" — the same for every attempt at one version (EV-6).
    idempotency_key: Mapped[str] = mapped_column(index=True)
    checkpoint: Mapped[dict[str, Any]] = mapped_column(default=dict)
    started_at: Mapped[datetime]
    finished_at: Mapped[datetime | None]
    outcome: Mapped[str | None]
    error: Mapped[str | None]


class HostedAsset(Base):
    __tablename__ = "hosted_assets"
    __table_args__ = (CheckConstraint(_in("kind", HostedAssetKind), name="kind"),)

    id: Mapped[uuid.UUID] = _uuid_pk()
    campaign_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("campaigns.id", ondelete="CASCADE"), index=True
    )
    item_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("campaign_items.id", ondelete="SET NULL")
    )
    kind: Mapped[str]
    key: Mapped[str]
    public_url: Mapped[str]
    sha256: Mapped[str]
    expires_at: Mapped[datetime | None] = mapped_column(index=True)
    removed_at: Mapped[datetime | None]
    created_at: Mapped[datetime] = _created_at()


class Connection(Base):
    """A channel connection. `credentials_enc` never leaves the server (NFR-3)."""

    __tablename__ = "connections"
    __table_args__ = (
        UniqueConstraint("organisation_id", "channel"),
        CheckConstraint(_in("channel", ConnectionChannel), name="channel"),
        CheckConstraint(_in("status", ConnectionStatus), name="status"),
    )

    id: Mapped[uuid.UUID] = _uuid_pk()
    organisation_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("organisations.id", ondelete="CASCADE")
    )
    channel: Mapped[str]
    status: Mapped[str] = mapped_column(default=ConnectionStatus.CONNECTED.value)
    credentials_enc: Mapped[str]
    scopes: Mapped[list[str]] = mapped_column(default=list)
    account_ref: Mapped[str | None]
    settings: Mapped[dict[str, Any]] = mapped_column(default=dict)
    expires_at: Mapped[datetime | None]
    # Refreshes in a row that failed and can be tried again, and when the next one is due
    # (architecture §13). A successful refresh or a new connect sets them back.
    refresh_failures: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    refresh_retry_at: Mapped[datetime | None]
    created_at: Mapped[datetime] = _created_at()
    updated_at: Mapped[datetime] = _created_at()


class OAuthState(Base):
    __tablename__ = "oauth_states"
    __table_args__ = (CheckConstraint(_in("channel", ConnectionChannel), name="channel"),)

    id: Mapped[uuid.UUID] = _uuid_pk()
    state: Mapped[str] = mapped_column(unique=True)
    organisation_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("organisations.id", ondelete="CASCADE")
    )
    channel: Mapped[str]
    verifier_enc: Mapped[str | None]
    # Where the callback sends the browser (architecture §13); its origin was permitted at the
    # start. Not a secret.
    return_url: Mapped[str | None]
    expires_at: Mapped[datetime]
    created_at: Mapped[datetime] = _created_at()


class WebhookOutbox(Base):
    """Host notifications awaiting delivery (FR-13, architecture §8.2)."""

    __tablename__ = "webhook_outbox"
    __table_args__ = (
        CheckConstraint(_in("status", OutboxStatus), name="status"),
        Index("ix_webhook_outbox_status_next_attempt_at", "status", "next_attempt_at"),
    )

    id: Mapped[uuid.UUID] = _uuid_pk()
    organisation_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("organisations.id", ondelete="CASCADE")
    )
    event_type: Mapped[str]
    payload: Mapped[dict[str, Any]]
    status: Mapped[str] = mapped_column(default=OutboxStatus.PENDING.value)
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    next_attempt_at: Mapped[datetime]
    last_error: Mapped[str | None]
    delivered_at: Mapped[datetime | None]
    created_at: Mapped[datetime] = _created_at()


class WebhookReceipt(Base):
    """Inbound deliveries already processed, for de-duplication (architecture §8.1)."""

    __tablename__ = "webhook_receipts"
    __table_args__ = (UniqueConstraint("organisation_id", "delivery_id"),)

    id: Mapped[uuid.UUID] = _uuid_pk()
    organisation_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("organisations.id", ondelete="CASCADE")
    )
    delivery_id: Mapped[str]
    received_at: Mapped[datetime]


class AuditLog(Base):
    __tablename__ = "audit_log"
    __table_args__ = (
        CheckConstraint(_in("actor_type", ActorType), name="actor_type"),
        Index("ix_audit_log_organisation_id_at", "organisation_id", "at"),
    )

    id: Mapped[uuid.UUID] = _uuid_pk()
    organisation_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("organisations.id", ondelete="CASCADE")
    )
    campaign_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("campaigns.id", ondelete="CASCADE"), index=True
    )
    item_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("campaign_items.id", ondelete="CASCADE"), index=True
    )
    action: Mapped[str]
    actor_type: Mapped[str]
    # Staff: the host's user reference (NFR-4). Agent: the agent run ID.
    actor_ref: Mapped[str | None]
    detail: Mapped[dict[str, Any]] = mapped_column(default=dict)
    at: Mapped[datetime]


class SalesSnapshot(Base):
    """Aggregate ticket sales pushed by the host (FR-15). Counts only."""

    __tablename__ = "sales_snapshots"

    id: Mapped[uuid.UUID] = _uuid_pk()
    event_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("events.id", ondelete="CASCADE"), index=True
    )
    tickets_sold: Mapped[int] = mapped_column(Integer)
    capacity: Mapped[int] = mapped_column(Integer)
    as_of: Mapped[datetime]
    created_at: Mapped[datetime] = _created_at()


class MetricSample(Base):
    """One time-series sample for a published item. `metrics` holds aggregate integers only."""

    __tablename__ = "metric_samples"

    id: Mapped[uuid.UUID] = _uuid_pk()
    item_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("campaign_items.id", ondelete="CASCADE"), index=True
    )
    source: Mapped[str]
    metrics: Mapped[dict[str, Any]]
    collected_at: Mapped[datetime]


class MetricHold(Base):
    """A published item whose metrics are not collected for now (architecture §14.1).

    With `retry_at`, the collection failed and can be tried again at that time. Without it, the
    failure cannot pass by itself: the item waits until the organisation's connection to
    `channel` changes (`connections.updated_at` later than `held_at`).
    """

    __tablename__ = "metric_holds"
    __table_args__ = (
        CheckConstraint(_in("channel", ConnectionChannel, nullable=True), name="channel"),
    )

    id: Mapped[uuid.UUID] = _uuid_pk()
    # One hold per item.
    item_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("campaign_items.id", ondelete="CASCADE"), unique=True
    )
    channel: Mapped[str | None]
    failure_code: Mapped[str | None]
    held_at: Mapped[datetime]
    retry_at: Mapped[datetime | None]


class AgentRun(Base):
    __tablename__ = "agent_runs"
    __table_args__ = (
        CheckConstraint(_in("status", AgentRunStatus), name="status"),
        CheckConstraint(_in("trigger", AgentTrigger), name="trigger"),
        # At most one pending run per campaign and trigger type (architecture §14.2).
        Index(
            "uq_agent_runs_pending_campaign_trigger",
            "campaign_id",
            "trigger",
            unique=True,
            postgresql_where=text("status = 'pending'"),
        ),
        Index("ix_agent_runs_status_not_before", "status", "not_before"),
    )

    id: Mapped[uuid.UUID] = _uuid_pk()
    campaign_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("campaigns.id", ondelete="CASCADE"))
    trigger: Mapped[str]
    status: Mapped[str] = mapped_column(default=AgentRunStatus.PENDING.value)
    not_before: Mapped[datetime]
    started_at: Mapped[datetime | None]
    finished_at: Mapped[datetime | None]
    model: Mapped[str | None]
    input_tokens: Mapped[int | None] = mapped_column(Integer)
    output_tokens: Mapped[int | None] = mapped_column(Integer)
    cost_usd: Mapped[Decimal | None] = mapped_column(Numeric(12, 6))
    error: Mapped[str | None]
    created_at: Mapped[datetime] = _created_at()


class Proposal(Base):
    __tablename__ = "proposals"
    __table_args__ = (
        CheckConstraint(_in("kind", ProposalKind), name="kind"),
        CheckConstraint(_in("status", ProposalStatus), name="status"),
        CheckConstraint(_in("platform", Platform, nullable=True), name="platform"),
        CheckConstraint(_in("event_status", EventStatus), name="event_status"),
        Index("ix_proposals_campaign_id_status", "campaign_id", "status"),
    )

    id: Mapped[uuid.UUID] = _uuid_pk()
    campaign_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("campaigns.id", ondelete="CASCADE"))
    agent_run_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("agent_runs.id", ondelete="SET NULL")
    )
    kind: Mapped[str]
    status: Mapped[str] = mapped_column(default=ProposalStatus.OPEN.value)
    target_item_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("campaign_items.id", ondelete="CASCADE")
    )
    replaces_item_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("campaign_items.id", ondelete="CASCADE")
    )
    platform: Mapped[str | None]
    proposed_content: Mapped[dict[str, Any] | None]
    proposed_content_hash: Mapped[str | None]
    proposed_scheduled_at: Mapped[datetime | None]
    rationale: Mapped[str]
    evidence: Mapped[dict[str, Any]] = mapped_column(default=dict)
    # Snapshot of what the proposal was based on; freshness compares against it (§14.4).
    base_version_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("content_versions.id", ondelete="SET NULL")
    )
    base_scheduled_at: Mapped[datetime | None]
    facts_version: Mapped[int] = mapped_column(Integer)
    event_status: Mapped[str]
    decided_by: Mapped[str | None]
    decided_at: Mapped[datetime | None]
    reject_reason: Mapped[str | None]
    expire_reason: Mapped[str | None]
    created_at: Mapped[datetime] = _created_at()
