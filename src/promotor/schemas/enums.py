"""Closed vocabularies shared by the database models, the API schemas and the services.

Frozen (architecture §3): the values here are the ones named in architecture §4, §6, §8 and §14.
"""

from enum import StrEnum


class EventStatus(StrEnum):
    ACTIVE = "active"
    SOLD_OUT = "sold_out"
    CANCELLED = "cancelled"


class CampaignStatus(StrEnum):
    ACTIVE = "active"
    CANCELLED = "cancelled"


class ItemKind(StrEnum):
    SOCIAL = "social"
    EMAIL = "email"
    LANDING = "landing"
    POSTER = "poster"


class Platform(StrEnum):
    X = "x"
    INSTAGRAM = "instagram"


class Variant(StrEnum):
    ANNOUNCE = "announce"
    MID = "mid"
    LASTCALL = "lastcall"
    EXTRA = "extra"


class ItemStatus(StrEnum):
    """Item lifecycle (requirements FR-5, architecture §6)."""

    DRAFT = "draft"
    APPROVED = "approved"
    SCHEDULED = "scheduled"
    PUBLISHING = "publishing"
    PUBLISHED = "published"
    FAILED = "failed"
    CANCELLED = "cancelled"
    NEEDS_REAPPROVAL = "needs_reapproval"
    PAUSED = "paused"


class AssetStatus(StrEnum):
    OK = "ok"
    ERROR = "error"


class AssetName(StrEnum):
    """promo-kit's four assets (the `{asset}` path parameter of regenerate)."""

    SOCIAL = "social"
    EMAIL = "email"
    LANDING = "landing"
    POSTER = "poster"


class SlotSource(StrEnum):
    DEFAULT = "default"
    OVERRIDE = "override"
    ON_APPROVAL = "on_approval"
    NONE = "none"
    # The default slot had already passed when it was computed: staff give a time.
    PASSED = "passed"


class ItemOrigin(StrEnum):
    KIT = "kit"
    PROPOSAL = "proposal"


class VersionSource(StrEnum):
    GENERATED = "generated"
    EDITED = "edited"
    REGENERATED = "regenerated"
    PROPOSAL = "proposal"
    DERIVED = "derived"


class FailureCode(StrEnum):
    MISSED_SLOT = "missed_slot"
    CONNECTION_EXPIRED = "connection_expired"
    CONNECTION_MISSING = "connection_missing"
    CONSTRAINT_VIOLATION = "constraint_violation"
    CHANNEL_ERROR = "channel_error"
    APPROVAL_INVALID = "approval_invalid"


class ChannelName(StrEnum):
    LANDING = "landing"
    EMAIL = "email"
    X = "x"
    INSTAGRAM = "instagram"
    FAKE = "fake"


class ConnectionChannel(StrEnum):
    EMAIL = "email"
    X = "x"
    INSTAGRAM = "instagram"


class OAuthChannel(StrEnum):
    X = "x"
    INSTAGRAM = "instagram"


class OAuthResult(StrEnum):
    """How an OAuth round trip ended: the `result` that the callback gives the return address
    (architecture §13). Each one except `connected` is also an error code of the api."""

    CONNECTED = "connected"
    CONSENT_DENIED = "oauth_consent_denied"
    STATE_INVALID = "oauth_state_invalid"
    EXCHANGE_FAILED = "oauth_exchange_failed"
    INSTAGRAM_ACCOUNT_NOT_PROFESSIONAL = "instagram_account_not_professional"
    PROVIDER_UNAVAILABLE = "oauth_provider_unavailable"
    NOT_CONFIGURED = "oauth_not_configured"


class ConnectionStatus(StrEnum):
    CONNECTED = "connected"
    EXPIRED = "expired"
    REVOKED = "revoked"


class HostedAssetKind(StrEnum):
    LANDING = "landing"
    POSTER_PNG = "poster_png"
    POSTER_JPEG = "poster_jpeg"
    ENDED_PAGE = "ended_page"
    CANCELLED_PAGE = "cancelled_page"


class OutboxStatus(StrEnum):
    PENDING = "pending"
    DELIVERED = "delivered"
    FAILED = "failed"


class WebhookEventType(StrEnum):
    """Outbound host notifications (architecture §8.2)."""

    ITEM_PUBLISHED = "item.published"
    ITEM_FAILED = "item.failed"
    ITEM_NEEDS_REAPPROVAL = "item.needs_reapproval"
    ITEMS_PAUSED = "items.paused"
    PUBLISHED_ITEMS_AFFECTED = "published_items.affected"
    PROPOSAL_CREATED = "proposal.created"
    PROPOSAL_EXPIRED = "proposal.expired"
    CONNECTION_UNUSABLE = "connection.unusable"


class EventChangeType(StrEnum):
    """Inbound host notifications (architecture §8.1)."""

    UPDATED = "updated"
    CANCELLED = "cancelled"
    SOLD_OUT = "sold_out"


class ActorType(StrEnum):
    STAFF = "staff"
    HOST = "host"
    SYSTEM = "system"
    AGENT = "agent"


class AgentRunStatus(StrEnum):
    PENDING = "pending"
    RUNNING = "running"
    OK = "ok"
    ERROR = "error"
    TIMEOUT = "timeout"
    BUDGET = "budget"


class AgentTrigger(StrEnum):
    SCHEDULED = "scheduled"
    POST_PUBLISHED = "post_published"
    SALES_MILESTONE = "sales_milestone"
    SOLD_OUT = "sold_out"
    PUBLISH_FAILED = "publish_failed"


class ProposalKind(StrEnum):
    NEW_POST = "new_post"
    RESCHEDULE = "reschedule"
    REWRITE = "rewrite"
    PAUSE = "pause"


class ProposalStatus(StrEnum):
    OPEN = "open"
    ACCEPTED = "accepted"
    REJECTED = "rejected"
    EXPIRED = "expired"


class PublishOutcome(StrEnum):
    PUBLISHED = "published"
    FAILED = "failed"
    RETRY = "retry"


class LandingExpiryAction(StrEnum):
    REPLACE = "replace"
    REMOVE = "remove"


class Locale(StrEnum):
    """The language of the fixed text of an organisation's public pages (architecture §12)."""

    EN = "en"
    ES = "es"


# The event facts whose change voids dependent approvals (architecture §5, D4).
TRACKED_FACTS: tuple[str, ...] = ("title", "eventDate", "venue", "price", "ticketUrl")
