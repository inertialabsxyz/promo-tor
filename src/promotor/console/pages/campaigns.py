"""Campaign pages (architecture §20.3): campaigns, items and the poster. Owner: Phase B.1b.

Each page reads the api again, and each action is one call of the table in §20.3. The api is the
judge of each action (§6). The console shows only the actions that the status of an item permits
(`console/actions.py`), and shows the api's error code and details when the api refuses one.

The campaign page shows the items in tabs, one for each channel. A tab is a link to the same
page with the tab in the address (`?tab=x`): the server shows the items of that tab, so the tabs
need no script, and a reload or the back button keeps the tab. The tab `event` is the view with
the event details, the poster and the forms that make a draft again.
"""

import json
import re
import secrets
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, tzinfo
from typing import Annotated, Any
from urllib.parse import urlencode
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError, available_timezones

from fastapi import APIRouter, HTTPException, Path, Request
from fastapi.responses import HTMLResponse, Response
from pydantic import ValidationError
from starlette.datastructures import FormData

from promotor.console import actions, display, urls
from promotor.console.auth import FORM_TOKEN_FIELD
from promotor.console.client import ApiError
from promotor.console.pages import api, redirect, render
from promotor.schemas import (
    ApproveRequest,
    CampaignCreateRequest,
    CampaignResponse,
    EditContentRequest,
    EventIn,
    ItemResponse,
    RegenerateRequest,
    ScheduleRequest,
)
from promotor.schemas.enums import AssetName, ItemKind, ItemStatus

router = APIRouter()

# The event fields of architecture §7, with the names of the API. The console makes the
# `host_event_ref` (§19 item 61).
EVENT_FIELDS = (
    "title", "description", "imageUrl", "category", "eventDate", "venue", "price", "ticketUrl",
)  # fmt: skip
TIME_ZONE_FIELD = "time_zone"
# Every field that the new campaign form can send. Another field is refused (EV-10).
NEW_CAMPAIGN_FIELDS = frozenset({*EVENT_FIELDS, TIME_ZONE_FIELD, "email_list_id", FORM_TOKEN_FIELD})
# The content fields that staff can change (architecture §5). The api knows which of them an
# item has.
EDIT_TEXT_FIELDS = ("text", "subject", "body_html", "meta_title", "meta_description")
EDIT_JSON_FIELD = "json_ld"

# The time zone that each time zone field starts with: the zone of the dates of the pages.
DEFAULT_TIME_ZONE = display.DISPLAY_TIME_ZONE
UTC_NAME = "UTC"
TIME_ZONES = sorted(available_timezones() | {DEFAULT_TIME_ZONE, UTC_NAME})
# The part of a `host_event_ref` that comes from the title.
REF_TITLE_CHARS = 40
REF_RANDOM_BYTES = 4
IMAGE_TYPES = frozenset({"image/png", "image/jpeg"})
# The api's codes for an approval of content or facts that are not the current ones (§5).
CHANGED_CODES = frozenset({"hash_mismatch", "facts_changed"})

Sha256 = Annotated[str, Path(pattern=r"^[0-9a-f]{64}$")]


# --- Values of a form -------------------------------------------------------------------------


def _text(form: FormData, name: str) -> str:
    """A short value of a form, without the spaces around it. Empty if it is absent."""
    value = form.get(name)
    return value.strip() if isinstance(value, str) else ""


def _typed(form: FormData, name: str) -> str:
    """Content exactly as it was typed. A browser sends each line break of a text area as
    CR LF; the content has LF, so that content which was not changed keeps its hash."""
    value = form.get(name)
    return value.replace("\r\n", "\n") if isinstance(value, str) else ""


def _refusal(field: str, message: str) -> ApiError:
    """A form value that the console cannot send, in the shape of the api's `400`."""
    return ApiError(400, "validation_error", [{"loc": [field], "msg": message}])


def _invalid(exc: ValidationError) -> ApiError:
    """A request model refused the form values. As the api does, the error has the location
    and the message of each error and never the value that was typed (architecture §7)."""
    details = [
        {"loc": list(error["loc"]), "msg": error["msg"], "type": error["type"]}
        for error in exc.errors(include_url=False, include_input=False, include_context=False)
    ]
    return ApiError(400, "validation_error", details)


def _shown_status(error: ApiError) -> int:
    # As in `app.py`: the api's own statuses pass through, except `401`, where the api refused
    # the console's key and not the tester.
    return error.status if error.status in (400, 404, 409) else 502


# --- Dates (architecture §20.3) ---------------------------------------------------------------


def _zone(name: str) -> tzinfo:
    if not name:
        raise _refusal(TIME_ZONE_FIELD, "Give a time zone")
    if name == UTC_NAME:
        return UTC
    try:
        return ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError, OSError):
        raise _refusal(TIME_ZONE_FIELD, "This is not a known time zone") from None


def _aware(form: FormData, field: str) -> datetime | None:
    """The local date and time of `field` in the time zone of the form, or `None` if the field
    is empty. The result has the UTC offset of that zone at that time."""
    raw = _text(form, field)
    if not raw:
        return None
    try:
        local = datetime.fromisoformat(raw)
    except ValueError:
        raise _refusal(field, "Give a date and a time") from None
    if local.tzinfo is not None:
        raise _refusal(field, "Give the local date and time; the time zone has its own field")
    return local.replace(tzinfo=_zone(_text(form, TIME_ZONE_FIELD)))


def _when(value: datetime | str | None) -> str:
    """A time with its zone, for a page: `2026-12-01 19:30 UTC+01:00`."""
    if value is None or value == "":
        return ""
    if isinstance(value, str):
        try:
            moment = datetime.fromisoformat(value)
        except ValueError:
            return value
    else:
        moment = value
    offset = moment.strftime("%z")
    if not offset:
        return moment.isoformat(sep=" ")
    zone = "UTC" if offset == "+0000" else f"UTC{offset[:3]}:{offset[3:5]}"
    clock = "%H:%M:%S" if moment.second else "%H:%M"
    return f"{moment.strftime('%Y-%m-%d ' + clock)} {zone}"


def _local_input(value: datetime | None) -> str:
    """A time as the value of a date and time field, in the default time zone of the form."""
    if value is None:
        return ""
    return value.astimezone(ZoneInfo(DEFAULT_TIME_ZONE)).strftime("%Y-%m-%dT%H:%M")


# --- Tabs (architecture §20.3) ----------------------------------------------------------------

ALL_TAB = "all"
# Not a tab of items: the view with the event details, the poster and the regenerate forms.
EVENT_TAB = "event"
# The field of an action form that holds the tab of the page that the form is on.
TAB_FIELD = "tab"
# One tab for each channel, in the order of the page. A tab shows only if it has an item.
CHANNEL_TABS = (
    ("instagram", "Instagram"),
    ("x", "X"),
    ("email", "Email"),
    ("landing", "Web page"),
)
_FAILED = ItemStatus.FAILED.value


@dataclass(frozen=True)
class Tab:
    """One tab of the campaign page, with the state of its items."""

    key: str
    label: str
    href: str
    selected: bool
    count: int
    # The number of its items that wait for an approval, and that failed.
    waiting: int
    failed: int


def tab_of(item: ItemResponse) -> str | None:
    """The tab of the channel that publishes this item. The poster is in no tab: it is not
    published as an item, so it is in the event details."""
    if item.kind == ItemKind.SOCIAL:
        return item.platform.value if item.platform is not None else None
    if item.kind == ItemKind.POSTER:
        return None
    return item.kind.value


def tab_path(
    campaign_id: uuid.UUID | str, tab: str | None, item_id: uuid.UUID | None = None
) -> str:
    """The address of one tab of a campaign page, and of one item on it."""
    path = urls.campaign(campaign_id)
    if tab and tab != ALL_TAB:
        path = f"{path}?{urlencode({TAB_FIELD: tab})}"
    return f"{path}#item-{item_id}" if item_id is not None else path


def _publishable(campaign: CampaignResponse) -> list[ItemResponse]:
    return [item for item in campaign.items if tab_of(item) is not None]


def _tabs(campaign: CampaignResponse, selected: str) -> list[Tab]:
    items = _publishable(campaign)
    if not items:
        return []
    found: list[Tab] = []
    for key, label in ((ALL_TAB, "All"), *CHANNEL_TABS):
        mine = [item for item in items if key in (ALL_TAB, tab_of(item))]
        if not mine:
            continue
        found.append(
            Tab(
                key=key,
                label=label,
                href=tab_path(campaign.id, key),
                selected=key == selected,
                count=len(mine),
                waiting=sum(1 for item in mine if actions.waits_for_approval(item)),
                failed=sum(1 for item in mine if item.status.value == _FAILED),
            )
        )
    return found


def _summary(items: list[ItemResponse]) -> str:
    """The state of the items of a tab in words: `3 items. Published: 1. Approved and
    planned: 2.`"""
    counts: dict[str, int] = {}
    for item in items:
        words = display.status_words("item", item.status)[0]
        counts[words] = counts.get(words, 0) + 1
    parts = " ".join(f"{words}: {count}." for words, count in counts.items())
    return f"{len(items)} item{'' if len(items) == 1 else 's'}. {parts}"


def _view(campaign: CampaignResponse, asked: str | None) -> str:
    """The tab to show for the tab that the address or a form names. A tab that the campaign
    does not have gives all items."""
    if asked == EVENT_TAB:
        return EVENT_TAB
    has = {tab_of(item) for item in campaign.items}
    return asked if asked is not None and asked in has else ALL_TAB


def _form_tab(form: FormData) -> str | None:
    value = form.get(TAB_FIELD)
    return value if isinstance(value, str) and value else None


def _back(campaign_id: uuid.UUID, form: FormData, item: ItemResponse) -> str:
    """Where an action on an item sends the browser: the tab that the form was on, or the tab of
    the channel of the item, with the item in the address."""
    known = {ALL_TAB, *(key for key, _ in CHANNEL_TABS)}
    asked = _form_tab(form)
    return tab_path(campaign_id, asked if asked in known else tab_of(item), item.id)


# --- Pages ------------------------------------------------------------------------------------


def _page(request: Request, template: str, *, status_code: int = 200, **context: Any) -> Response:
    return render(
        request,
        f"campaigns/{template}",
        status_code=status_code,
        when=_when,
        local_input=_local_input,
        tab_path=tab_path,
        time_zones=TIME_ZONES,
        default_time_zone=DEFAULT_TIME_ZONE,
        **context,
    )


def _title(campaign: CampaignResponse) -> str:
    return str(campaign.event.get("title") or campaign.host_event_ref)


def _pending_count(campaign: CampaignResponse) -> int:
    """The number of items that the kill switch would stop in this campaign."""
    return sum(1 for item in _publishable(campaign) if item.status in actions.PENDING_STATUSES)


def _campaign(
    request: Request, campaign: CampaignResponse, *, tab: str | None = None, **context: Any
) -> Response:
    """The page of a campaign. `tab` is the tab that a form named; without it, the address
    names the tab."""
    view = _view(campaign, tab or request.query_params.get(TAB_FIELD))
    items = _publishable(campaign)
    shown = [item for item in items if view in (ALL_TAB, tab_of(item))]
    waiting = [item for item in items if actions.waits_for_approval(item)]
    return _page(
        request,
        "campaign.html",
        campaign=campaign,
        campaign_id=campaign.id,
        title=_title(campaign),
        view=view,
        tabs=_tabs(campaign, view),
        shown_items=shown,
        summary=_summary(shown) if shown else "",
        posters=[item for item in campaign.items if item.kind == ItemKind.POSTER],
        waiting_count=len(waiting),
        # The first item that waits, on the tab of its channel.
        waiting_href=tab_path(campaign.id, tab_of(waiting[0]), waiting[0].id) if waiting else "",
        pending_count=_pending_count(campaign),
        assets=list(AssetName),
        **context,
    )


def _item_of(campaign: CampaignResponse, item_id: uuid.UUID) -> ItemResponse:
    for item in campaign.items:
        if item.id == item_id:
            return item
    raise HTTPException(status_code=404)


def _item(
    request: Request, campaign: CampaignResponse, item_id: uuid.UUID, **context: Any
) -> Response:
    item = _item_of(campaign, item_id)
    content = item.content or {}
    json_ld = content.get(EDIT_JSON_FIELD)
    values = {name: content[name] for name in EDIT_TEXT_FIELDS if name in content}
    if json_ld is not None:
        values[EDIT_JSON_FIELD] = json.dumps(json_ld, indent=2, ensure_ascii=False)
    values.update(context.pop("typed", None) or {})
    return _page(
        request,
        "item.html",
        campaign=campaign,
        campaign_id=campaign.id,
        title=_title(campaign),
        # The tab of the campaign page that has this item.
        back=tab_path(campaign.id, tab_of(item) or EVENT_TAB, item.id),
        item=item,
        values=values,
        **context,
    )


async def _refused(
    request: Request,
    campaign_id: uuid.UUID,
    error: ApiError,
    item_id: uuid.UUID | None = None,
    *,
    tab: str | None = None,
) -> Response:
    """The page of the campaign, or of one item, as it is now, with the error of the action
    that was refused (architecture §20.3, "Errors"). `tab` is the tab that the form was on."""
    try:
        campaign = await api(request).get_campaign(campaign_id)
    except ApiError:
        # No page to show the error on: the app shows the error of the action.
        raise error from None
    status_code = _shown_status(error)
    if item_id is None:
        return _campaign(request, campaign, tab=tab, error=error, status_code=status_code)
    return _item(request, campaign, item_id, error=error, status_code=status_code)


@router.get(urls.CAMPAIGNS, response_class=HTMLResponse)
async def campaign_list(request: Request) -> Response:
    listed = await api(request).list_campaigns()
    return _page(request, "list.html", campaigns=listed.campaigns)


def _new_form(
    request: Request, values: dict[str, str] | None = None, error: ApiError | None = None
) -> Response:
    return _page(
        request,
        "new.html",
        values=values or {TIME_ZONE_FIELD: DEFAULT_TIME_ZONE},
        error=error,
        status_code=_shown_status(error) if error else 200,
    )


# Registered before `CAMPAIGN`, which has the same shape.
@router.get(urls.CAMPAIGN_NEW, response_class=HTMLResponse)
async def new_campaign_form(request: Request) -> Response:
    return _new_form(request)


def _host_event_ref(title: str) -> str:
    """A reference for an event that a tester typed: the title and a short random part, with
    only the characters that architecture §7 permits (§19 item 61)."""
    slug = re.sub(r"[^a-z0-9]+", "-", title.lower()).strip("-")[:REF_TITLE_CHARS].strip("-")
    return f"{slug or 'event'}-{secrets.token_hex(REF_RANDOM_BYTES)}"


@router.post(urls.CAMPAIGNS, response_class=HTMLResponse)
async def create_campaign(request: Request) -> Response:
    form = await request.form()
    values = {name: _text(form, name) for name in NEW_CAMPAIGN_FIELDS - {FORM_TOKEN_FIELD}}
    try:
        added = sorted(set(form.keys()) - NEW_CAMPAIGN_FIELDS)
        if added:
            # The event form has only the fields of §7: no field for recipient data (EV-10).
            details = [{"loc": [name], "msg": "Extra inputs are not permitted"} for name in added]
            raise ApiError(400, "validation_error", details)
        event = EventIn(
            host_event_ref=_host_event_ref(values["title"]),
            title=values["title"],
            description=values["description"],
            imageUrl=values["imageUrl"] or None,
            category=values["category"] or None,
            eventDate=_aware(form, "eventDate"),
            venue=values["venue"] or None,
            price=values["price"] or None,
            ticketUrl=values["ticketUrl"] or None,
        )
        body = CampaignCreateRequest(event=event, email_list_id=values["email_list_id"] or None)
        campaign = await api(request).create_campaign(body)
    except ValidationError as exc:
        return _new_form(request, values, _invalid(exc))
    except ApiError as exc:
        return _new_form(request, values, exc)
    return redirect(urls.campaign(campaign.id), message="The campaign is made.")


@router.get(urls.CAMPAIGN, response_class=HTMLResponse)
async def campaign_page(request: Request, campaign_id: uuid.UUID) -> Response:
    return _campaign(request, await api(request).get_campaign(campaign_id))


@router.post(urls.ASSET_REGENERATE, response_class=HTMLResponse)
async def regenerate_asset(request: Request, campaign_id: uuid.UUID, asset: AssetName) -> Response:
    form = await request.form()
    try:
        body = RegenerateRequest(tweak_hint=_text(form, "tweak_hint") or None)
        await api(request).regenerate(campaign_id, asset, body)
    except ValidationError as exc:
        return await _refused(request, campaign_id, _invalid(exc), tab=EVENT_TAB)
    except ApiError as exc:
        return await _refused(request, campaign_id, exc, tab=EVENT_TAB)
    words = display.asset_words(asset)
    verb = "are" if words.endswith("s") else "is"
    # The browser goes to the tab that shows the new draft. The poster is in the event details.
    shown = {AssetName.EMAIL: "email", AssetName.LANDING: "landing", AssetName.POSTER: EVENT_TAB}
    return redirect(
        tab_path(campaign_id, shown.get(asset, ALL_TAB)), message=f"The {words} {verb} made again."
    )


@router.get(urls.KILL_SWITCH, response_class=HTMLResponse)
async def confirm_kill_switch(request: Request, campaign_id: uuid.UUID) -> Response:
    """The confirmation of "Stop all planned posts": it names the event and the result. It
    stops nothing. The form of this page does."""
    campaign = await api(request).get_campaign(campaign_id)
    return _page(
        request,
        "stop.html",
        campaign=campaign,
        campaign_id=campaign.id,
        title=_title(campaign),
        pending_count=_pending_count(campaign),
    )


@router.post(urls.KILL_SWITCH, response_class=HTMLResponse)
async def kill_switch(request: Request, campaign_id: uuid.UUID) -> Response:
    # The api's call is for an event; the campaign gives the reference of its event.
    campaign = await api(request).get_campaign(campaign_id)
    try:
        stopped = await api(request).cancel_pending_for_event(campaign.host_event_ref)
    except ApiError as exc:
        return await _refused(request, campaign_id, exc)
    count = len(stopped.cancelled_item_ids)
    return redirect(
        urls.campaign(campaign_id),
        message=(
            "All planned posts are stopped: "
            f"{count} item{' is' if count == 1 else 's are'} cancelled."
        ),
    )


@router.get(urls.ITEM, response_class=HTMLResponse)
async def item_page(request: Request, campaign_id: uuid.UUID, item_id: uuid.UUID) -> Response:
    return _item(request, await api(request).get_campaign(campaign_id), item_id)


@router.post(urls.ITEM_CONTENT, response_class=HTMLResponse)
async def edit_item(request: Request, campaign_id: uuid.UUID, item_id: uuid.UUID) -> Response:
    form = await request.form()
    typed = {
        name: _typed(form, name) for name in (*EDIT_TEXT_FIELDS, EDIT_JSON_FIELD) if name in form
    }
    try:
        content: dict[str, Any] = dict(typed)
        if EDIT_JSON_FIELD in typed:
            try:
                content[EDIT_JSON_FIELD] = json.loads(typed[EDIT_JSON_FIELD])
            except (ValueError, RecursionError):
                # `RecursionError`: JSON with too many levels.
                raise _refusal(EDIT_JSON_FIELD, "This is not valid JSON") from None
        await api(request).edit_content(item_id, EditContentRequest(content=content))
    except ValidationError as exc:
        error = _invalid(exc)
    except ApiError as exc:
        error = exc
    else:
        return redirect(urls.item(campaign_id, item_id), message="The content is saved.")
    try:
        campaign = await api(request).get_campaign(campaign_id)
    except ApiError:
        raise error from None
    # The form keeps what the tester typed, so that a small error is not a new start.
    return _item(
        request, campaign, item_id, error=error, status_code=_shown_status(error), typed=typed
    )


@router.post(urls.ITEM_APPROVE, response_class=HTMLResponse)
async def approve_item(request: Request, campaign_id: uuid.UUID, item_id: uuid.UUID) -> Response:
    form = await request.form()
    # Exactly the two values that the page showed (D2). The item is not read before the call:
    # that would approve content that the tester did not see (architecture §20.3).
    body = ApproveRequest.model_validate(
        {"content_hash": form.get("content_hash"), "facts_version": form.get("facts_version")}
    )
    try:
        approved = await api(request).approve(item_id, body)
    except ApiError as exc:
        if exc.status != 409:
            return await _refused(request, campaign_id, exc, tab=_form_tab(form))
        # Nothing was approved. The page shows the current content, to look at again.
        try:
            campaign = await api(request).get_campaign(campaign_id)
        except ApiError:
            raise exc from None
        return _item(
            request,
            campaign,
            item_id,
            error=exc,
            status_code=409,
            changed=exc.code in CHANGED_CODES,
        )
    return redirect(_back(campaign_id, form, approved), message="The item is approved.")


@router.post(urls.ITEM_SCHEDULE, response_class=HTMLResponse)
async def set_slot(request: Request, campaign_id: uuid.UUID, item_id: uuid.UUID) -> Response:
    form = await request.form()
    try:
        slot = _aware(form, "scheduled_at")
        if slot is None:
            raise _refusal("scheduled_at", "Give a date and a time")
        item = await api(request).set_schedule(item_id, ScheduleRequest(scheduled_at=slot))
    except ValidationError as exc:
        return await _refused(request, campaign_id, _invalid(exc), tab=_form_tab(form))
    except ApiError as exc:
        return await _refused(request, campaign_id, exc, tab=_form_tab(form))
    status = display.status_words("item", item.status)[0]
    return redirect(
        _back(campaign_id, form, item),
        message=f"The planned time is {display.people_date(slot)}. Status: {status}.",
    )


@router.post(urls.ITEM_PUBLISH_NOW, response_class=HTMLResponse)
async def publish_now(request: Request, campaign_id: uuid.UUID, item_id: uuid.UUID) -> Response:
    form = await request.form()
    try:
        item = await api(request).set_schedule(item_id, ScheduleRequest(publish_now=True))
    except ApiError as exc:
        return await _refused(request, campaign_id, exc, tab=_form_tab(form))
    return redirect(_back(campaign_id, form, item), message="The item is due now.")


@router.post(urls.ITEM_PAUSE, response_class=HTMLResponse)
async def pause_item(request: Request, campaign_id: uuid.UUID, item_id: uuid.UUID) -> Response:
    form = await request.form()
    try:
        item = await api(request).pause_item(item_id)
    except ApiError as exc:
        return await _refused(request, campaign_id, exc, tab=_form_tab(form))
    return redirect(_back(campaign_id, form, item), message="The item is paused.")


@router.post(urls.ITEM_RESUME, response_class=HTMLResponse)
async def resume_item(request: Request, campaign_id: uuid.UUID, item_id: uuid.UUID) -> Response:
    form = await request.form()
    try:
        item = await api(request).resume_item(item_id)
    except ApiError as exc:
        return await _refused(request, campaign_id, exc, tab=_form_tab(form))
    status = display.status_words("item", item.status)[0]
    return redirect(
        _back(campaign_id, form, item), message=f"The item is not paused now. Status: {status}."
    )


@router.post(urls.ITEM_CANCEL, response_class=HTMLResponse)
async def cancel_item(request: Request, campaign_id: uuid.UUID, item_id: uuid.UUID) -> Response:
    form = await request.form()
    try:
        item = await api(request).cancel_item(item_id)
    except ApiError as exc:
        return await _refused(request, campaign_id, exc, tab=_form_tab(form))
    return redirect(_back(campaign_id, form, item), message="The item is cancelled.")


@router.get(urls.POSTER, response_class=Response)
async def poster(request: Request, sha256: Sha256) -> Response:
    """The poster image, passed on from the api. The browser needs no API key (§19 item 58)."""
    blob = await api(request).get_blob(sha256)
    content_type = blob.content_type.split(";")[0].strip().lower()
    if content_type not in IMAGE_TYPES:
        raise ApiError(502, "unexpected_response")
    return Response(
        content=blob.data,
        media_type=content_type,
        headers={
            # As the api serves it: the bytes for a hash never change, and they are not public.
            "Cache-Control": "private, max-age=31536000, immutable",
            "X-Content-Type-Options": "nosniff",
        },
    )
