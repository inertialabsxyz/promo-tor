"""Campaigns: create, edit, regenerate, versions (FR-1, FR-2; architecture §5, §9).

A campaign is a stored promo kit: one item per publishable thing, plus one `poster` asset row.
Every edit and regeneration creates a new, immutable content version; prior versions are kept.
Any new version of an unpublished item voids its approval and returns it to `draft` (EV-3).
"""

import uuid
from collections.abc import Mapping, Sequence
from datetime import datetime
from typing import Any

import structlog
from pydantic import ValidationError
from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from promotor import hashing
from promotor.api.errors import Conflict, NotFound, UpstreamUnavailable, ValidationFailed
from promotor.approvals import service as approvals
from promotor.audit import service as audit
from promotor.auth import Actor
from promotor.campaigns import lifecycle
from promotor.channels import registry
from promotor.db.models import (
    Approval,
    Blob,
    Campaign,
    CampaignItem,
    ContentVersion,
    Event,
    Organisation,
)
from promotor.events import service as events
from promotor.hosting.landing import FACT_FIELDS, TEMPLATE_VERSION, facts_of
from promotor.promokit.client import (
    AssetResult,
    EmailAsset,
    LandingAsset,
    PosterAsset,
    PosterDownloadError,
    PromoKitClient,
    SocialAsset,
)
from promotor.runtime import Runtime
from promotor.scheduler import offsets
from promotor.scheduler import service as scheduler
from promotor.schemas.campaigns import (
    ApprovalResponse,
    CampaignCreateRequest,
    CampaignResponse,
    CampaignSummary,
    ItemResponse,
)
from promotor.schemas.content import content_model, edit_model, uses_poster
from promotor.schemas.enums import (
    TRACKED_FACTS,
    AssetName,
    AssetStatus,
    CampaignStatus,
    ChannelName,
    EventStatus,
    ItemKind,
    ItemOrigin,
    ItemStatus,
    Platform,
    SlotSource,
    Variant,
    VersionSource,
)

log = structlog.get_logger(__name__)

# promo-kit's social variants (architecture §9). `extra` is only ever created by a proposal.
KIT_VARIANTS: tuple[Variant, ...] = (Variant.ANNOUNCE, Variant.MID, Variant.LASTCALL)
_KIND_ORDER = {ItemKind.POSTER: 0, ItemKind.LANDING: 1, ItemKind.EMAIL: 2, ItemKind.SOCIAL: 3}
_VARIANT_ORDER = {variant.value: index for index, variant in enumerate(Variant)}
_INCOMPLETE = "promo-kit returned incomplete content for this asset"


class InvalidContent(ValidationFailed):
    """`400`: content does not have the shape its item requires (architecture §5)."""

    code = "invalid_content"


# --- Lookups ----------------------------------------------------------------------------------


async def get_campaign(
    session: AsyncSession,
    organisation_id: uuid.UUID,
    campaign_id: uuid.UUID,
    *,
    for_update: bool = False,
) -> Campaign:
    statement = select(Campaign).where(
        Campaign.id == campaign_id, Campaign.organisation_id == organisation_id
    )
    if for_update:
        statement = statement.with_for_update()
    campaign = await session.scalar(statement)
    if campaign is None:
        raise NotFound("campaign_not_found", {"campaign_id": str(campaign_id)})
    return campaign


async def get_item(
    session: AsyncSession,
    organisation_id: uuid.UUID,
    item_id: uuid.UUID,
    *,
    for_update: bool = False,
) -> CampaignItem:
    """An item of this organisation, or `NotFound`. Later phases use this for their lookups."""
    statement = (
        select(CampaignItem)
        .join(Campaign, Campaign.id == CampaignItem.campaign_id)
        .where(CampaignItem.id == item_id, Campaign.organisation_id == organisation_id)
    )
    if for_update:
        statement = statement.with_for_update(of=CampaignItem)
    item = await session.scalar(statement)
    if item is None:
        raise NotFound("item_not_found", {"item_id": str(item_id)})
    return item


async def list_campaigns(
    session: AsyncSession, organisation_id: uuid.UUID, *, host_event_ref: str | None = None
) -> Sequence[tuple[Campaign, Event]]:
    statement = (
        select(Campaign, Event)
        .join(Event, Event.id == Campaign.event_id)
        .where(Campaign.organisation_id == organisation_id)
        .order_by(Campaign.created_at.desc(), Campaign.id)
    )
    if host_event_ref is not None:
        statement = statement.where(Event.host_event_ref == host_event_ref)
    return [(campaign, event) for campaign, event in (await session.execute(statement)).all()]


async def list_items(session: AsyncSession, campaign_id: uuid.UUID) -> list[CampaignItem]:
    """A campaign's items in a stable order: poster, landing, email, then social by variant."""
    items = (
        await session.scalars(select(CampaignItem).where(CampaignItem.campaign_id == campaign_id))
    ).all()
    return sorted(
        items,
        key=lambda item: (
            _KIND_ORDER[ItemKind(item.kind)],
            _VARIANT_ORDER.get(item.variant or "", 0),
            item.platform or "",
            item.created_at,
            str(item.id),
        ),
    )


async def list_versions(session: AsyncSession, item_id: uuid.UUID) -> Sequence[ContentVersion]:
    return (
        await session.scalars(
            select(ContentVersion)
            .where(ContentVersion.item_id == item_id)
            .order_by(ContentVersion.version_no)
        )
    ).all()


async def current_version(session: AsyncSession, item: CampaignItem) -> ContentVersion | None:
    if item.current_version_id is None:
        return None
    return await session.get(ContentVersion, item.current_version_id)


# --- Content ----------------------------------------------------------------------------------


def validate_content(kind: str, platform: str | None, content: Mapping[str, Any]) -> dict[str, Any]:
    """`content` checked against the shape for this kind of item, NFC-normalised for storage."""
    try:
        model = content_model(kind, platform).model_validate(dict(content))
    except ValidationError as exc:
        raise InvalidContent(details=_error_details(exc)) from None
    try:
        normalised: dict[str, Any] = hashing.normalise(model.model_dump(mode="json"))
    except ValueError:
        # Two keys of a free-form object (the JSON-LD) are the same string once normalised.
        raise InvalidContent(details="two keys are identical after Unicode normalisation") from None
    return normalised


def _error_details(exc: ValidationError) -> list[dict[str, Any]]:
    return [
        {"loc": list(error["loc"]), "msg": error["msg"], "type": error["type"]}
        for error in exc.errors(include_url=False, include_context=False, include_input=False)
    ]


async def store_blob(session: AsyncSession, data: bytes, content_type: str, now: datetime) -> str:
    """Store image bytes by content hash (idempotent). Returns the SHA-256."""
    sha256 = hashing.sha256_hex(data)
    await session.execute(
        insert(Blob)
        .values(
            id=uuid.uuid4(), sha256=sha256, content_type=content_type, data=data, created_at=now
        )
        .on_conflict_do_nothing(index_elements=["sha256"])
    )
    return sha256


async def add_version(
    rt: Runtime,
    session: AsyncSession,
    item: CampaignItem,
    content: Mapping[str, Any],
    *,
    source: VersionSource,
    created_by: str | None,
) -> ContentVersion:
    """Add a content version to an item and make it current.

    For a publishable item this voids any standing approval and returns the item to `draft`
    (FR-3, EV-3). A published, publishing or cancelled item cannot be changed (`409`).
    Proposal acceptance (A.7) calls this with `source=proposal`.
    """
    if lifecycle.is_publishable(item) and not lifecycle.is_pending(item):
        raise Conflict("not_editable", {"item_id": str(item.id), "status": item.status})
    now = rt.clock.now()
    stored = validate_content(item.kind, item.platform, content)
    latest = await session.scalar(
        select(func.max(ContentVersion.version_no)).where(ContentVersion.item_id == item.id)
    )
    version = ContentVersion(
        item_id=item.id,
        version_no=(latest or 0) + 1,
        content=stored,
        content_hash=hashing.content_hash(stored),
        source=source.value,
        created_by=created_by,
        created_at=now,
    )
    session.add(version)
    await session.flush()
    item.current_version_id = version.id
    item.asset_status = AssetStatus.OK.value
    item.asset_error = None
    if item.kind == ItemKind.LANDING and "facts" in stored:
        # The page shows these facts, so the item depends on each of them. An item made before
        # `ticketUrl` was a tracked fact gets it here (architecture §5).
        shown = [fact for fact in FACT_FIELDS.values() if fact not in item.depends_on]
        if shown:
            item.depends_on = [*item.depends_on, *shown]
    if lifecycle.is_publishable(item):
        await approvals.void_for_item(session, item.id, reason=approvals.VOID_EDITED, now=now)
        lifecycle.return_to_draft(item)
    await session.flush()
    return version


async def add_item(
    rt: Runtime,
    session: AsyncSession,
    campaign: Campaign,
    *,
    kind: ItemKind,
    platform: Platform | None,
    variant: Variant | None,
    content: Mapping[str, Any],
    created_by: str | None,
    origin: ItemOrigin = ItemOrigin.PROPOSAL,
    source: VersionSource = VersionSource.PROPOSAL,
    replaces_item_id: uuid.UUID | None = None,
) -> CampaignItem:
    """Add one item with its first content version to a campaign, in `draft`.

    Proposal acceptance (A.7, architecture §14.4) calls this for a `new_post`.
    """
    if campaign.status != CampaignStatus.ACTIVE:
        raise Conflict("campaign_cancelled", {"campaign_id": str(campaign.id)})
    item = _new_item(campaign, kind, platform, variant, rt.clock.now(), origin=origin)
    item.replaces_item_id = replaces_item_id
    validate_content(kind, platform, content)
    session.add(item)
    await session.flush()
    await add_version(rt, session, item, content, source=source, created_by=created_by)
    return item


def _new_item(
    campaign: Campaign,
    kind: ItemKind,
    platform: Platform | None,
    variant: Variant | None,
    now: datetime,
    *,
    origin: ItemOrigin = ItemOrigin.KIT,
) -> CampaignItem:
    return CampaignItem(
        id=uuid.uuid4(),
        campaign_id=campaign.id,
        kind=kind.value,
        platform=platform.value if platform else None,
        variant=variant.value if variant else None,
        # Every item depends on all the tracked facts (architecture §5, §19.1).
        depends_on=list(TRACKED_FACTS),
        slot_source=SlotSource.NONE.value,
        origin=origin.value,
        created_at=now,
    )


def social_content(platform: str, text: str, poster_sha256: str | None) -> dict[str, Any]:
    if platform == Platform.INSTAGRAM:
        return {"text": text, "poster_sha256": poster_sha256}
    return {"text": text}


def email_content(asset: EmailAsset) -> dict[str, Any]:
    return {"subject": asset.subject, "body_html": asset.bodyHtml}


def landing_content(
    asset: LandingAsset, poster_sha256: str | None, event: Mapping[str, Any], locale: str
) -> dict[str, Any]:
    """New landing content: promo-kit's text, with the fields that promo-tor sets (architecture
    §5). `event` is the event payload that the page shows the facts of; `locale` is the language
    of the organisation."""
    return {
        "meta_title": asset.metaTitle,
        "meta_description": asset.metaDescription,
        "body_html": asset.bodyHtml,
        "json_ld": asset.jsonLd,
        "poster_sha256": poster_sha256,
        "template_version": TEMPLATE_VERSION,
        "facts": facts_of(event),
        "locale": locale,
    }


async def organisation_locale(session: AsyncSession, organisation_id: uuid.UUID) -> str:
    """The language of the organisation's public pages (architecture §12)."""
    return (await session.get_one(Organisation, organisation_id)).locale


async def poster_sha256(session: AsyncSession, campaign_id: uuid.UUID) -> str | None:
    """The hash of the campaign's current poster, if it has one."""
    content = await session.scalar(
        select(ContentVersion.content)
        .join(CampaignItem, CampaignItem.current_version_id == ContentVersion.id)
        .where(CampaignItem.campaign_id == campaign_id, CampaignItem.kind == ItemKind.POSTER.value)
    )
    return content["sha256"] if content else None


async def get_poster_blob(session: AsyncSession, organisation_id: uuid.UUID, sha256: str) -> Blob:
    """The image with this hash, if it is — or was — the poster of one of the organisation's
    campaigns. `blobs` is shared storage keyed by content hash, so the organisation check is on
    the poster versions that reference it."""
    blob = await session.scalar(
        select(Blob)
        .where(Blob.sha256 == sha256)
        .where(
            select(ContentVersion.id)
            .join(CampaignItem, CampaignItem.id == ContentVersion.item_id)
            .join(Campaign, Campaign.id == CampaignItem.campaign_id)
            .where(
                Campaign.organisation_id == organisation_id,
                CampaignItem.kind == ItemKind.POSTER.value,
                ContentVersion.content["sha256"].astext == sha256,
            )
            .exists()
        )
    )
    if blob is None:
        raise NotFound("blob_not_found", {"sha256": sha256})
    return blob


# --- Create (FR-1) ----------------------------------------------------------------------------


async def create_campaign(
    rt: Runtime,
    session: AsyncSession,
    organisation_id: uuid.UUID,
    request: CampaignCreateRequest,
    actor: Actor,
) -> Campaign:
    """Request a promo kit for the event and store it as a campaign in draft.

    promo-kit is called before anything is written, so an unreachable promo-kit stores nothing.
    Its per-asset errors are preserved per item; the campaign is created even if some failed.
    """
    existing = await session.scalar(
        select(Event.status).where(
            Event.organisation_id == organisation_id,
            Event.host_event_ref == request.event.host_event_ref,
        )
    )
    if existing == EventStatus.CANCELLED:
        raise Conflict("event_cancelled", {"host_event_ref": request.event.host_event_ref})

    client = PromoKitClient.from_runtime(rt)
    platforms = registry.enabled_platforms(rt)
    kit = await client.generate(
        request.event.payload(),
        platforms=[platform.value for platform in platforms],
        brand_voice_examples=request.options.brand_voice_examples,
    )
    poster, poster_error = await _fetch_poster(client, kit.assets.poster)

    now = rt.clock.now()
    event = await events.ensure_event(rt, session, organisation_id, request.event, actor)
    campaign = Campaign(
        id=uuid.uuid4(),
        organisation_id=organisation_id,
        event_id=event.id,
        status=CampaignStatus.ACTIVE.value,
        email_list_id=request.email_list_id,
        options=request.options.model_dump(mode="json"),
        created_by=actor.ref,
        created_at=now,
    )
    session.add(campaign)
    await session.flush()

    # The poster asset row: never approved or published; its status stays `draft`.
    poster_item = _new_item(campaign, ItemKind.POSTER, None, None, now)
    session.add(poster_item)
    await session.flush()
    sha256: str | None = None
    if poster is not None:
        sha256 = await store_blob(session, poster.data, poster.content_type, now)
        await add_version(
            rt,
            session,
            poster_item,
            {
                "sha256": sha256,
                "content_type": poster.content_type,
                "template_id": kit.assets.poster.templateId,
            },
            source=VersionSource.GENERATED,
            created_by=actor.ref,
        )
    else:
        _set_asset_error(poster_item, poster_error)

    if registry.is_enabled(rt, ChannelName.LANDING):
        await _create_kit_item(
            rt,
            session,
            campaign,
            ItemKind.LANDING,
            None,
            None,
            ok=kit.assets.landing.status == "ok",
            content=landing_content(
                kit.assets.landing,
                sha256,
                event.payload,
                await organisation_locale(session, organisation_id),
            ),
            error=kit.assets.landing.message,
            actor=actor,
        )
    if registry.is_enabled(rt, ChannelName.EMAIL):
        await _create_kit_item(
            rt,
            session,
            campaign,
            ItemKind.EMAIL,
            None,
            None,
            ok=kit.assets.email.status == "ok",
            content=email_content(kit.assets.email),
            error=kit.assets.email.message,
            actor=actor,
        )
    await _create_social_items(rt, session, campaign, kit.assets.social, platforms, sha256, actor)

    await audit.record(
        session,
        organisation_id=organisation_id,
        campaign_id=campaign.id,
        action="campaign.created",
        actor=actor,
        at=now,
        detail={"host_event_ref": event.host_event_ref, "facts_version": event.facts_version},
    )
    await scheduler.assign_default_slots(rt, session, campaign.id)
    await session.flush()
    log.info("campaign_created", campaign_id=str(campaign.id), host_event_ref=event.host_event_ref)
    return campaign


async def _fetch_poster(
    client: PromoKitClient, asset: PosterAsset
) -> tuple[Any | None, str | None]:
    if asset.status != "ok" or not asset.imageUrl:
        return None, asset.message or _INCOMPLETE
    try:
        return await client.fetch_poster(asset.imageUrl), None
    except PosterDownloadError as exc:
        return None, str(exc)


def _set_asset_error(item: CampaignItem, message: str | None) -> None:
    item.asset_status = AssetStatus.ERROR.value
    item.asset_error = (message or "promo-kit could not generate this asset")[:2000]


async def _create_kit_item(
    rt: Runtime,
    session: AsyncSession,
    campaign: Campaign,
    kind: ItemKind,
    platform: Platform | None,
    variant: Variant | None,
    *,
    ok: bool,
    content: Mapping[str, Any] | None,
    error: str | None,
    actor: Actor,
) -> CampaignItem:
    """One item from the promo kit. An errored asset has no content version until it is
    regenerated or edited (architecture §9)."""
    item = _new_item(campaign, kind, platform, variant, rt.clock.now())
    session.add(item)
    await session.flush()
    if ok and content is not None:
        try:
            await add_version(
                rt, session, item, content, source=VersionSource.GENERATED, created_by=actor.ref
            )
        except InvalidContent:
            _set_asset_error(item, _INCOMPLETE)
    else:
        _set_asset_error(item, error)
    return item


async def _create_social_items(
    rt: Runtime,
    session: AsyncSession,
    campaign: Campaign,
    asset: SocialAsset,
    platforms: Sequence[Platform],
    sha256: str | None,
    actor: Actor,
) -> None:
    """Each `(variant, platform)` pair in the social asset becomes one `social` item."""
    if asset.status != "ok":
        # The asset failed as a whole: keep a row per expected post so each can be regenerated.
        for platform in platforms:
            for variant in KIT_VARIANTS:
                await _create_kit_item(
                    rt,
                    session,
                    campaign,
                    ItemKind.SOCIAL,
                    platform,
                    variant,
                    ok=False,
                    content=None,
                    error=asset.message,
                    actor=actor,
                )
        return
    seen: set[tuple[str, str]] = set()
    for entry in asset.variants:
        pair = (entry.variant, entry.platform)
        if (
            pair in seen
            or entry.variant not in {variant.value for variant in KIT_VARIANTS}
            or entry.platform not in {platform.value for platform in platforms}
        ):
            continue
        seen.add(pair)
        await _create_kit_item(
            rt,
            session,
            campaign,
            ItemKind.SOCIAL,
            Platform(entry.platform),
            Variant(entry.variant),
            ok=True,
            content=social_content(entry.platform, entry.text, sha256),
            error=None,
            actor=actor,
        )


# --- Edit (FR-2) ------------------------------------------------------------------------------


async def edit_content(
    rt: Runtime,
    session: AsyncSession,
    item: CampaignItem,
    content: Mapping[str, Any],
    actor: Actor,
) -> CampaignItem:
    """Store an edit as a new version. Voids the item's approval and returns it to `draft`.

    Saving content identical to the current version changes nothing and creates no version.
    """
    model = edit_model(item.kind, item.platform)
    if model is None:
        raise Conflict("not_editable", "the poster is changed by regenerating it")
    if not lifecycle.is_pending(item):
        raise Conflict("not_editable", {"item_id": str(item.id), "status": item.status})
    try:
        edited = model.model_validate(dict(content)).model_dump(mode="json")
    except ValidationError as exc:
        raise InvalidContent(details=_error_details(exc)) from None

    current = await current_version(session, item)
    if uses_poster(item.kind, item.platform):
        # Set by promo-tor, never by the caller: carried over from the current version.
        edited["poster_sha256"] = (
            current.content.get("poster_sha256")
            if current
            else await poster_sha256(session, item.campaign_id)
        )
    if item.kind == ItemKind.LANDING:
        edited.update(await _landing_set_fields(session, item, current))
    stored = validate_content(item.kind, item.platform, edited)
    if current is not None and current.content_hash == hashing.content_hash(stored):
        return item

    version = await add_version(
        rt, session, item, stored, source=VersionSource.EDITED, created_by=actor.ref
    )
    await _audit_content_change(rt, session, item, version, actor)
    return item


async def _landing_set_fields(
    session: AsyncSession, item: CampaignItem, current: ContentVersion | None
) -> dict[str, Any]:
    """`template_version`, `facts` and `locale` of a landing edit. Set by promo-tor, never by the
    caller: carried over from the current version, or as new content gets them (architecture §5,
    §12)."""
    if current is not None:
        return {
            name: current.content[name]
            for name in ("template_version", "facts", "locale")
            if name in current.content
        }
    campaign = await session.get_one(Campaign, item.campaign_id)
    event = await session.get_one(Event, campaign.event_id)
    return {
        "template_version": TEMPLATE_VERSION,
        "facts": facts_of(event.payload),
        "locale": await organisation_locale(session, campaign.organisation_id),
    }


async def _audit_content_change(
    rt: Runtime, session: AsyncSession, item: CampaignItem, version: ContentVersion, actor: Actor
) -> None:
    campaign = await session.get_one(Campaign, item.campaign_id)
    await audit.record(
        session,
        organisation_id=campaign.organisation_id,
        campaign_id=campaign.id,
        item_id=item.id,
        action="item.content_changed",
        actor=actor,
        at=rt.clock.now(),
        detail={
            "version_id": str(version.id),
            "version_no": version.version_no,
            "content_hash": version.content_hash,
            "source": version.source,
        },
    )


# --- Regenerate (FR-2) ------------------------------------------------------------------------


async def regenerate(
    rt: Runtime,
    session: AsyncSession,
    campaign: Campaign,
    asset: AssetName,
    *,
    tweak_hint: str | None,
    item_ids: Sequence[uuid.UUID] | None,
    actor: Actor,
) -> list[CampaignItem]:
    """Regenerate one asset through promo-kit and store the result as new versions.

    `item_ids` restricts the change to those items of the asset (e.g. one social variant).
    Returns the items that received a new version. If promo-kit cannot produce the asset the
    call is a `502` and nothing changes.
    """
    if campaign.status != CampaignStatus.ACTIVE:
        raise Conflict("campaign_cancelled", {"campaign_id": str(campaign.id)})
    kind = ItemKind(asset.value)
    targets = await _regeneration_targets(session, campaign, kind, item_ids)
    event = await session.get_one(Event, campaign.event_id)

    client = PromoKitClient.from_runtime(rt)
    result = await client.regenerate(
        asset,
        event.payload,
        tweak_hint=tweak_hint,
        platforms=[platform.value for platform in registry.enabled_platforms(rt)],
        brand_voice_examples=campaign.options.get("brand_voice_examples", []),
    )
    if result.status != "ok":
        raise UpstreamUnavailable("promokit_asset_error", result.message or _INCOMPLETE)

    try:
        changed = await _apply_regenerated(
            rt, session, client, campaign, event, targets, result, actor
        )
    except InvalidContent:
        raise UpstreamUnavailable("promokit_asset_error", _INCOMPLETE) from None
    if not changed:
        raise UpstreamUnavailable("promokit_asset_error", _INCOMPLETE)
    await session.flush()
    return changed


async def _regeneration_targets(
    session: AsyncSession,
    campaign: Campaign,
    kind: ItemKind,
    item_ids: Sequence[uuid.UUID] | None,
) -> list[CampaignItem]:
    items = (
        await session.scalars(
            select(CampaignItem)
            .where(CampaignItem.campaign_id == campaign.id)
            .order_by(CampaignItem.created_at, CampaignItem.id)
            .with_for_update()
        )
    ).all()

    def regenerable(item: CampaignItem) -> bool:
        if kind == ItemKind.POSTER:
            return True
        if not lifecycle.is_pending(item):
            return False
        # promo-kit only writes the three kit variants; an `extra` post came from a proposal.
        return kind != ItemKind.SOCIAL or item.variant in {v.value for v in KIT_VARIANTS}

    if item_ids is None:
        targets = [item for item in items if item.kind == kind and regenerable(item)]
        if not targets:
            raise Conflict("nothing_to_regenerate", {"asset": kind.value})
        return targets

    by_id = {item.id: item for item in items}
    targets = []
    for item_id in dict.fromkeys(item_ids):
        item = by_id.get(item_id)
        if item is None:
            raise NotFound("item_not_found", {"item_id": str(item_id)})
        if item.kind != kind:
            raise ValidationFailed(details=f"item {item_id} is not part of the {kind.value} asset")
        if not regenerable(item):
            raise Conflict("not_editable", {"item_id": str(item.id), "status": item.status})
        targets.append(item)
    return targets


async def _apply_regenerated(
    rt: Runtime,
    session: AsyncSession,
    client: PromoKitClient,
    campaign: Campaign,
    event: Event,
    targets: Sequence[CampaignItem],
    result: AssetResult,
    actor: Actor,
) -> list[CampaignItem]:
    changed: list[CampaignItem] = []

    async def new_version(item: CampaignItem, content: Mapping[str, Any]) -> None:
        version = await add_version(
            rt, session, item, content, source=VersionSource.REGENERATED, created_by=actor.ref
        )
        await _audit_content_change(rt, session, item, version, actor)
        changed.append(item)

    if isinstance(result, PosterAsset):
        if not result.imageUrl:
            return []
        try:
            poster = await client.fetch_poster(result.imageUrl)
        except PosterDownloadError as exc:
            raise UpstreamUnavailable("promokit_asset_error", str(exc)) from None
        sha256 = await store_blob(session, poster.data, poster.content_type, rt.clock.now())
        for item in targets:
            await new_version(
                item,
                {
                    "sha256": sha256,
                    "content_type": poster.content_type,
                    "template_id": result.templateId,
                },
            )
        changed.extend(await _derive_for_new_poster(rt, session, campaign, sha256, actor))
        return changed

    sha256_now = await poster_sha256(session, campaign.id)
    if isinstance(result, SocialAsset):
        texts = {(entry.variant, entry.platform): entry.text for entry in result.variants}
        for item in targets:
            text = texts.get((item.variant or "", item.platform or ""))
            if text is not None:
                await new_version(item, social_content(item.platform or "", text, sha256_now))
    elif isinstance(result, EmailAsset):
        for item in targets:
            await new_version(item, email_content(result))
    else:
        locale = await organisation_locale(session, campaign.organisation_id)
        for item in targets:
            await new_version(item, landing_content(result, sha256_now, event.payload, locale))
    return changed


async def _derive_for_new_poster(
    rt: Runtime, session: AsyncSession, campaign: Campaign, sha256: str, actor: Actor
) -> list[CampaignItem]:
    """A new poster creates a `derived` version of each unpublished item that shows it, which
    voids that item's approval (architecture §5, EV-3)."""
    derived: list[CampaignItem] = []
    for item in await list_items(session, campaign.id):
        if not uses_poster(item.kind, item.platform) or not lifecycle.is_pending(item):
            continue
        current = await current_version(session, item)
        if current is None or current.content.get("poster_sha256") == sha256:
            continue
        version = await add_version(
            rt,
            session,
            item,
            {**current.content, "poster_sha256": sha256},
            source=VersionSource.DERIVED,
            created_by=actor.ref,
        )
        await _audit_content_change(rt, session, item, version, actor)
        derived.append(item)
    return derived


async def derive_for_changed_facts(
    rt: Runtime, session: AsyncSession, event: Event, actor: Actor
) -> list[CampaignItem]:
    """New event facts create a `derived` version of each unpublished landing item that shows
    them, so the content staff approve again has the new values (architecture §5, §8.1).

    Returns the items that received a version. Each is back in `draft`: the caller decides the
    status that a fact change gives it.
    """
    facts = facts_of(event.payload)
    items = (
        await session.scalars(
            select(CampaignItem)
            .join(Campaign, Campaign.id == CampaignItem.campaign_id)
            .where(Campaign.event_id == event.id, CampaignItem.kind == ItemKind.LANDING.value)
            .order_by(CampaignItem.created_at, CampaignItem.id)
        )
    ).all()
    derived: list[CampaignItem] = []
    for item in items:
        if not lifecycle.is_pending(item):
            continue
        current = await current_version(session, item)
        # Content of template version 1 has no facts: its page does not show them.
        if current is None or "facts" not in current.content:
            continue
        content = validate_content(item.kind, item.platform, {**current.content, "facts": facts})
        if hashing.content_hash(content) == current.content_hash:
            continue
        version = await add_version(
            rt, session, item, content, source=VersionSource.DERIVED, created_by=actor.ref
        )
        await _audit_content_change(rt, session, item, version, actor)
        derived.append(item)
    return derived


# --- Views ------------------------------------------------------------------------------------


async def item_responses(
    session: AsyncSession, items: Sequence[CampaignItem], now: datetime
) -> list[ItemResponse]:
    """Items as the API returns them: with current content, its hash and the latest approval."""
    version_ids = [item.current_version_id for item in items if item.current_version_id]
    versions: dict[uuid.UUID, ContentVersion] = {}
    if version_ids:
        rows = await session.scalars(
            select(ContentVersion).where(ContentVersion.id.in_(version_ids))
        )
        versions = {version.id: version for version in rows}
    latest: dict[uuid.UUID, Approval] = {}
    if items:
        rows_approvals = await session.scalars(
            select(Approval)
            .where(Approval.item_id.in_([item.id for item in items]))
            .order_by(*approvals.LATEST_FIRST)
        )
        for approval in rows_approvals:
            latest.setdefault(approval.item_id, approval)
    facts: dict[uuid.UUID, int] = {}
    if items:
        rows_facts = await session.execute(
            select(Campaign.id, Event.facts_version)
            .join(Event, Event.id == Campaign.event_id)
            .where(Campaign.id.in_({item.campaign_id for item in items}))
        )
        facts = {campaign_id: version for campaign_id, version in rows_facts}

    responses = []
    for item in items:
        version = versions.get(item.current_version_id) if item.current_version_id else None
        latest_approval = latest.get(item.id)
        responses.append(
            ItemResponse(
                id=item.id,
                campaign_id=item.campaign_id,
                facts_version=facts[item.campaign_id],
                kind=item.kind,
                platform=item.platform,
                variant=item.variant,
                status=item.status,
                asset_status=item.asset_status,
                asset_error=item.asset_error,
                current_version_id=item.current_version_id,
                version_no=version.version_no if version else None,
                content=version.content if version else None,
                content_hash=version.content_hash if version else None,
                depends_on=list(item.depends_on),
                scheduled_at=item.scheduled_at,
                slot_source=item.slot_source,
                slot_passed=_slot_passed(item, now),
                paused_from=item.paused_from,
                published_ref=item.published_ref,
                published_url=item.published_url,
                published_at=item.published_at,
                failure_code=item.failure_code,
                failure_detail=item.failure_detail,
                origin=item.origin,
                replaces_item_id=item.replaces_item_id,
                approval=(
                    _approval_response(latest_approval, version) if latest_approval else None
                ),
                created_at=item.created_at,
            )
        )
    return responses


async def item_response(session: AsyncSession, item: CampaignItem, now: datetime) -> ItemResponse:
    await session.flush()
    return (await item_responses(session, [item], now))[0]


def _slot_passed(item: CampaignItem, now: datetime) -> bool:
    """An item that waits for staff because its slot can no longer be used (architecture §6).

    A `scheduled` item is left out: the pipeline publishes it inside the grace window, or fails
    it with `missed_slot`.
    """
    return (
        lifecycle.is_pending(item)
        and lifecycle.status_of(item) != ItemStatus.SCHEDULED
        and offsets.slot_has_passed(item.scheduled_at, item.slot_source, now)
    )


def _approval_response(approval: Approval, version: ContentVersion | None) -> ApprovalResponse:
    return ApprovalResponse(
        id=approval.id,
        version_id=approval.version_id,
        content_hash=approval.content_hash,
        approved_by=approval.approved_by,
        approved_at=approval.approved_at,
        voided_at=approval.voided_at,
        void_reason=approval.void_reason,
        valid=approvals.is_valid(approval, version),
    )


def campaign_summary(campaign: Campaign, event: Event) -> CampaignSummary:
    return CampaignSummary(
        id=campaign.id,
        host_event_ref=event.host_event_ref,
        event=event.payload,
        event_status=event.status,
        facts_version=event.facts_version,
        status=campaign.status,
        email_list_id=campaign.email_list_id,
        options=campaign.options,
        created_by=campaign.created_by,
        created_at=campaign.created_at,
        kill_switch_at=campaign.kill_switch_at,
    )


async def campaign_response(
    session: AsyncSession, campaign: Campaign, now: datetime
) -> CampaignResponse:
    await session.flush()
    event = await session.get_one(Event, campaign.event_id)
    items = await item_responses(session, await list_items(session, campaign.id), now)
    return CampaignResponse(**campaign_summary(campaign, event).model_dump(), items=items)
