"""The campaign page of the "Harbour" design against the real api app: the tabs (one for each
channel), the title of each item, the actions that the status of an item permits, and the
Content-Security-Policy (issues 40, 41, 49 and 56; architecture §20.3, §20.7)."""

import re
from collections.abc import Callable
from datetime import timedelta
from typing import Any

import httpx
import pytest

from promotor.config import Settings
from promotor.console import actions, display, urls
from promotor.console.actions import Action
from promotor.console.app import CONTENT_SECURITY_POLICY
from promotor.console.auth import FORM_TOKEN_FIELD
from promotor.console.pages import campaigns
from promotor.console.pages.campaigns import ALL_TAB, CHANNEL_TABS, EVENT_TAB, tab_path
from promotor.runtime import Runtime
from promotor.schemas import CampaignResponse
from promotor.schemas.enums import ItemKind
from tests.console.conftest import ApiCalls
from tests.fakes.clock import FakeClock
from tests.helpers import Org, approve, find_item, get_item
from tests.scheduling import fake_channel, fake_only, tick

Submit = Callable[..., Any]

_CARD = re.compile(r'<section class="card item[^"]*" id="item-([0-9a-f-]{36})"')
_TAB = re.compile(
    r'<a class="tab" href="([^"]+)" data-tab="([a-z]+)"( aria-current="page")?>(.*?)</a>'
)
_ACTION = re.compile(r'action="[^"]*/items/[0-9a-f-]{36}/([a-z-]+)"')
_ACTIONS = {
    "approve": Action.APPROVE, "schedule": Action.SCHEDULE, "publish-now": Action.PUBLISH_NOW,
    "pause": Action.PAUSE, "resume": Action.RESUME, "cancel": Action.CANCEL,
}  # fmt: skip


@pytest.fixture
def settings(settings: Settings) -> Settings:
    # Every item goes to the recording fake channel.
    return fake_only(settings)


def _items_on(page: httpx.Response) -> list[str]:
    assert page.status_code == 200, page.text
    return _CARD.findall(page.text)


def _card(page: httpx.Response, item: dict[str, Any]) -> str:
    marker = page.text.index(f'id="item-{item["id"]}"')
    return page.text[
        page.text.rindex("<section", 0, marker) : page.text.index("</section>", marker)
    ]


def _channel(item: dict[str, Any]) -> str | None:
    if item["kind"] == "social":
        return str(item["platform"])
    return None if item["kind"] == "poster" else str(item["kind"])


# --- The tabs (issue 49) ----------------------------------------------------------------------


async def test_each_item_is_in_exactly_one_channel_tab_and_the_poster_is_in_none(
    console: httpx.AsyncClient, campaign: dict[str, Any], api_calls: ApiCalls
) -> None:
    found: dict[str, list[str]] = {}
    for key, _ in CHANNEL_TABS:
        api_calls.clear()
        found[key] = _items_on(await console.get(tab_path(campaign["id"], key)))
        # A tab is the campaign page: it makes the one call of the campaign page.
        assert api_calls.lines() == [f"GET /v1/campaigns/{campaign['id']}"]
    poster = find_item(campaign, "poster")
    for item in campaign["items"]:
        tabs = [key for key, ids in found.items() if item["id"] in ids]
        assert tabs == ([] if item is poster else [_channel(item)]), item["kind"]
    assert {key: len(ids) for key, ids in found.items()} == {
        "instagram": 3, "x": 3, "email": 1, "landing": 1,
    }  # fmt: skip
    # The tab "All" and the address with no tab show each item that can be published, in the
    # order of the api.
    order = [item["id"] for item in campaign["items"] if item is not poster]
    assert _items_on(await console.get(urls.campaign(campaign["id"]))) == order
    assert _items_on(await console.get(tab_path(campaign["id"], ALL_TAB))) == order
    # The poster is in the event details, with no item of a channel.
    assert _items_on(await console.get(tab_path(campaign["id"], EVENT_TAB))) == [poster["id"]]
    # A tab that the campaign does not have shows all items; it is not an error.
    assert _items_on(await console.get(f"{urls.campaign(campaign['id'])}?tab=fax")) == order


async def test_the_tabs_are_links_with_the_number_and_the_state_of_their_items(
    console: httpx.AsyncClient,
    client: httpx.AsyncClient,
    org: Org,
    rt: Runtime,
    clock: FakeClock,
    campaign: dict[str, Any],
    sign_in: Any,
) -> None:
    page = await console.get(tab_path(campaign["id"], "x"))
    tabs = {
        key: (href, bool(current), text) for href, key, current, text in _TAB.findall(page.text)
    }
    assert list(tabs) == [ALL_TAB, "instagram", "x", "email", "landing"]
    assert [re.sub(r"<[^>]+>", "", text).split("  ")[0] for _, _, text in tabs.values()] == [
        "All 8 8 to approve", "Instagram 3 3 to approve", "X 3 3 to approve",
        "Email 1 1 to approve", "Web page 1 1 to approve",
    ]  # fmt: skip
    # A tab is a link to the same page: the tabs work with no script.
    assert tabs["x"][0] == f"{urls.campaign(campaign['id'])}?tab=x"
    assert tabs[ALL_TAB][0] == urls.campaign(campaign["id"])
    assert [key for key, (_, current, _) in tabs.items() if current] == ["x"]
    assert '<nav class="tabs" aria-label="Channels">' in page.text
    assert "3 items. Needs your approval: 3." in page.text

    # One X post is published, and one misses its time: the tab says so with words.
    await approve(client, org, find_item(campaign, "social", "x", "announce"))
    await tick(rt)
    late = find_item(campaign, "social", "x", "mid")
    await approve(client, org, late)
    clock.advance(timedelta(days=90))
    await tick(rt)
    assert (await get_item(client, org, late["id"]))["status"] == "failed"
    # The session ended in that time: the tester signs in again.
    assert (await sign_in(console)).status_code == 303
    page = await console.get(tab_path(campaign["id"], "x"))
    (label,) = [text for _, key, _, text in _TAB.findall(page.text) if key == "x"]
    assert '<span class="n">3</span>' in label
    assert '<span class="mark bad">1 failed</span>' in label
    assert "3 items. Published: 1. Failed: 1. Needs your approval: 1." in page.text


async def test_a_campaign_has_a_tab_only_for_a_channel_that_it_has_items_for(
    console: httpx.AsyncClient, campaign: dict[str, Any]
) -> None:
    whole = CampaignResponse.model_validate(campaign)
    assert [tab.key for tab in campaigns._tabs(whole, ALL_TAB)] == [
        ALL_TAB, "instagram", "x", "email", "landing",
    ]  # fmt: skip
    # A campaign with no email item has no Email tab, and its address shows all items.
    items = [item for item in whole.items if item.kind != ItemKind.EMAIL]
    no_email = whole.model_copy(update={"items": items})
    tabs = campaigns._tabs(no_email, "x")
    assert [tab.key for tab in tabs] == [ALL_TAB, "instagram", "x", "landing"]
    assert [tab.selected for tab in tabs] == [False, False, True, False]
    assert campaigns._view(no_email, "email") == ALL_TAB
    # A campaign with only the poster has no tabs.
    only_poster = whole.model_copy(
        update={"items": [item for item in whole.items if item.kind == ItemKind.POSTER]}
    )
    assert campaigns._tabs(only_poster, ALL_TAB) == []


@pytest.mark.parametrize("tab", ["x", ALL_TAB])
async def test_an_action_goes_back_to_the_tab_that_its_form_was_on(
    console: httpx.AsyncClient, campaign: dict[str, Any], submit: Submit, tab: str
) -> None:
    post = find_item(campaign, "social", "x", "mid")
    page_path = tab_path(campaign["id"], tab)
    back = f"{urls.campaign(campaign['id'])}?" + ("tab=x&" if tab == "x" else "")
    steps = [
        (urls.item_approve, {}, "The item is approved."),
        (urls.item_schedule, {"scheduled_at": "2026-11-20T10:00"}, "The planned time is"),
        (urls.item_pause, {}, "The item is paused."),
        (urls.item_resume, {}, "not paused now."),
        (urls.item_publish_now, {}, "The item is due now."),
    ]
    for action, data, message in steps:
        done = await submit(page_path, action(campaign["id"], post["id"]), data)
        assert done.status_code == 303, (action.__name__, done.text)
        location = done.headers["location"]
        # The same tab, with the item in the address.
        assert location.startswith(back + "message="), (action.__name__, location)
        assert location.endswith(f"#item-{post['id']}")
        after = await console.get(location)
        assert message in after.text
        assert post["id"] in _items_on(after)
    other = find_item(campaign, "social", "x", "lastcall")
    done = await submit(page_path, urls.item_cancel(campaign["id"], other["id"]))
    assert done.headers["location"].startswith(back + "message=")


async def test_an_action_on_the_item_page_goes_to_the_tab_of_the_item(
    console: httpx.AsyncClient, campaign: dict[str, Any], submit: Submit
) -> None:
    email = find_item(campaign, "email")
    item_page = urls.item(campaign["id"], email["id"])
    # The item page links back to the tab of its item.
    page = await console.get(item_page)
    assert f'<a href="{tab_path(campaign["id"], "email", email["id"])}">' in page.text
    done = await submit(page, urls.item_approve(campaign["id"], email["id"]))
    assert done.headers["location"].startswith(f"{urls.campaign(campaign['id'])}?tab=email&")
    assert _items_on(await console.get(done.headers["location"])) == [email["id"]]
    # The value of the tab field is not trusted: an unknown tab gives the tab of the item.
    post = find_item(campaign, "social", "instagram", "mid")
    form = await console.get(tab_path(campaign["id"], "instagram"))
    done = await submit(
        form, urls.item_approve(campaign["id"], post["id"]), {"tab": "https://other.test/"}
    )
    assert done.headers["location"].startswith(f"{urls.campaign(campaign['id'])}?tab=instagram&")


async def test_a_refused_action_shows_the_tab_that_its_form_was_on(
    console: httpx.AsyncClient, campaign: dict[str, Any], submit: Submit
) -> None:
    post = find_item(campaign, "social", "x", "mid")
    refused = await submit(
        tab_path(campaign["id"], "x"),
        urls.item_schedule(campaign["id"], post["id"]),
        {"scheduled_at": "2026-01-01T10:00"},
    )
    assert refused.status_code == 400
    assert 'data-error-code="slot_in_past"' in refused.text
    shown = _CARD.findall(refused.text)
    assert len(shown) == 3 and post["id"] in shown


# --- The title of each item (issue 41) and the technical details ------------------------------


async def test_each_item_card_has_a_heading_with_its_title_in_plain_words(
    console: httpx.AsyncClient, campaign: dict[str, Any]
) -> None:
    page = await console.get(urls.campaign(campaign["id"]))
    titles = {
        ("landing", None, None): "Web page",
        ("email", None, None): "Email",
        ("social", "x", "announce"): "X: announcement post",
        ("social", "x", "mid"): "X: reminder post",
        ("social", "x", "lastcall"): "X: last call post",
        ("social", "instagram", "announce"): "Instagram: announcement post",
        ("social", "instagram", "mid"): "Instagram: reminder post",
        ("social", "instagram", "lastcall"): "Instagram: last call post",
    }
    seen = set()
    for item in campaign["items"]:
        if item["kind"] == "poster":
            continue
        key = (item["kind"], item["platform"], item["variant"])
        card = _card(page, item)
        link = urls.item(campaign["id"], item["id"])
        # The heading is the strongest text of the card, and it opens the page of the item.
        assert f'<h2 class="item-title"><a href="{link}">{titles[key]}</a></h2>' in card
        # The status has words, with the value of the api in the attribute.
        assert 'data-status="draft">Needs your approval</span>' in card
        # The values of the api, the content hash and the versions are in the technical
        # details, which are closed.
        readable, technical = card.split('<details class="tech">')
        assert "<summary>Technical details</summary>" in technical and " open" not in technical[:20]
        kind_line = " · ".join(part for part in key if part)
        assert f'<span class="item-kind">{kind_line}</span>' in technical
        assert item["content_hash"] in technical and "facts version 1" in technical
        assert item["content_hash"] not in readable.replace(
            f'value="{item["content_hash"]}"', ""
        ).replace(f'data-content-hash="{item["content_hash"]}"', "")
        assert "facts version" not in readable and 'class="item-kind"' not in readable
        # The same title is the heading of the item page.
        item_page = await console.get(link)
        assert f"<h1>{titles[key]}</h1>" in item_page.text
        seen.add(key)
    assert seen == set(titles)


async def test_a_published_item_with_a_reference_and_no_address_shows_it_on_its_own_line(
    console: httpx.AsyncClient,
) -> None:
    from types import SimpleNamespace

    from promotor.console import pages

    template = pages.environment.from_string(
        '{% from "campaigns/_item.html" import item_state with context %}{{ item_state(item) }}'
    )
    item = SimpleNamespace(
        status="published", asset_status="ok", kind="email", scheduled_at=None, approval=None,
        published_at="2026-10-07T09:25:45+00:00", published_url=None, published_ref="re_abc123",
        failure_code=None,
    )  # fmt: skip
    shown = template.render(item=item)
    # Issue 40: the time and the reference are separate elements.
    assert re.search(
        r'<p class="when">Published on <time datetime="2026-10-07T09:25:45\+00:00">'
        r"Wednesday 7 October 2026, 11:25</time></p>\s*"
        r'<p class="published">Reference of the channel: <code>re_abc123</code></p>',
        shown,
    )
    assert "href" not in shown


# --- Only the actions that the status permits (issue 56) --------------------------------------


async def test_each_item_shows_only_the_actions_that_the_api_accepts_for_its_status(
    console: httpx.AsyncClient,
    client: httpx.AsyncClient,
    org: Org,
    rt: Runtime,
    clock: FakeClock,
    campaign: dict[str, Any],
    form_token: Callable[..., str],
    sign_in: Any,
) -> None:
    """One item in each status that a tester can make. The page shows the actions of
    `actions.permitted` and no other, and the api refuses each action that the page does not
    show: the console hides only what cannot be done."""
    cid = campaign["id"]
    draft = find_item(campaign, "social", "x", "announce")
    # `approved`: the email has no slot, so its approval does not plan it.
    approved = find_item(campaign, "email")
    await approve(client, org, approved)
    scheduled = find_item(campaign, "social", "x", "lastcall")
    await approve(client, org, scheduled)
    paused = find_item(campaign, "social", "instagram", "lastcall")
    await approve(client, org, paused)
    assert (await client.post(f"/v1/items/{paused['id']}/pause", headers=org.headers)).is_success
    cancelled = find_item(campaign, "social", "instagram", "mid")
    assert (
        await client.post(f"/v1/items/{cancelled['id']}/cancel", headers=org.headers)
    ).is_success
    # `published`: the landing page is published at its approval.
    published = find_item(campaign, "landing")
    await approve(client, org, published)
    await tick(rt)
    # `failed`: the slot passes with no worker.
    failed = find_item(campaign, "social", "x", "mid")
    await approve(client, org, failed)
    clock.advance(timedelta(days=45))
    await tick(rt)
    # The session ended in that time: the tester signs in again.
    assert (await sign_in(console)).status_code == 303

    expected = {
        "draft": (draft, {Action.APPROVE, Action.EDIT, Action.SCHEDULE, Action.CANCEL}),
        "approved": (
            approved,
            {Action.EDIT, Action.SCHEDULE, Action.PAUSE, Action.PUBLISH_NOW, Action.CANCEL},
        ),
        "paused": (paused, {Action.RESUME, Action.EDIT, Action.SCHEDULE, Action.CANCEL}),
        "cancelled": (cancelled, set()),
        "published": (published, set()),
        # The approval of the failed item still stands, so it can be sent again.
        "failed": (
            failed,
            {Action.APPROVE, Action.EDIT, Action.SCHEDULE, Action.PUBLISH_NOW, Action.CANCEL},
        ),
    }
    page = await console.get(urls.campaign(cid))
    token = form_token(console)
    paths = {
        Action.APPROVE: urls.item_approve, Action.SCHEDULE: urls.item_schedule,
        Action.PUBLISH_NOW: urls.item_publish_now, Action.PAUSE: urls.item_pause,
        Action.RESUME: urls.item_resume, Action.CANCEL: urls.item_cancel,
        Action.EDIT: urls.item_content,
    }  # fmt: skip
    statuses = set()
    for status, (item, permitted) in expected.items():
        now = await get_item(client, org, item["id"])
        assert now["status"] == status, item["kind"]
        statuses.add(status)
        card = _card(page, item)
        shown = {_ACTIONS[name] for name in _ACTION.findall(card)}
        if f'href="{urls.item(cid, item["id"])}#edit"' in card:
            shown.add(Action.EDIT)
        assert shown == permitted, status
        # The page and the rules of the console agree.
        from types import SimpleNamespace

        approval = now["approval"] and SimpleNamespace(**now["approval"])
        mirror = SimpleNamespace(**{**now, "approval": approval})
        assert set(actions.permitted(mirror)) == permitted, status
        # One primary action at most: the fill button that is not in a confirmation.
        visible = re.sub(r'<div class="confirm-box.*?</div>', "", card, flags=re.DOTALL)
        primary = re.findall(r'class="(?:button )?primary">([^<]+)<', visible)
        assert len(primary) <= 1, status
        assert primary == {
            "draft": ["Approve"], "paused": ["Resume"], "failed": ["Publish now"],
        }.get(status, []), status  # fmt: skip
        # The item page shows the same actions, and an edit form only if an edit is permitted.
        item_page = await console.get(urls.item(cid, item["id"]))
        on_item_page = {
            _ACTIONS[name] for name in _ACTION.findall(item_page.text) if name != "content"
        }
        assert on_item_page == permitted - {Action.EDIT}, status
        assert (urls.item_content(cid, item["id"]) in item_page.text) == (Action.EDIT in permitted)

        # The api refuses each action that the page does not show, and changes nothing.
        for action in set(Action) - permitted:
            data = {FORM_TOKEN_FIELD: token}
            if action == Action.APPROVE:
                data |= {"content_hash": now["content_hash"], "facts_version": now["facts_version"]}
            if action == Action.SCHEDULE:
                data |= {"scheduled_at": "2027-06-01T10:00", "time_zone": "UTC"}
            if action == Action.EDIT:
                data |= {"text": "A new text", "subject": "S", "body_html": "<p>x</p>"}
                data |= {"meta_title": "T", "meta_description": "D", "json_ld": "{}"}
            refused = await console.post(paths[action](cid, item["id"]), data=data)
            assert refused.status_code == 409, (status, action, refused.status_code)
            assert 'data-error-status="409"' in refused.text
            assert (await get_item(client, org, item["id"]))["status"] == status, (status, action)
    assert statuses == {"draft", "approved", "paused", "cancelled", "published", "failed"}
    assert len(fake_channel(rt).calls) == 1


# --- The Content-Security-Policy and the shell (issue 56) -------------------------------------


async def test_each_answer_has_the_policy_and_it_permits_only_the_files_of_the_console(
    console: httpx.AsyncClient, anonymous: httpx.AsyncClient, campaign: dict[str, Any]
) -> None:
    policy = dict(part.split(" ", 1) for part in CONTENT_SECURITY_POLICY.split("; "))
    assert policy["default-src"] == "'none'"
    # The one script of the console, and no script in a page.
    assert policy["script-src"] == "'self'"
    # The font file that the console hosts, and nothing more.
    assert policy["font-src"] == "'self'"
    # The style sheets of the console. `'unsafe-inline'` is for the HTML of an email or a
    # landing page in a frame, which has styles of its own (see `console/app.py`).
    assert policy["style-src"] == "'self' 'unsafe-inline'"
    assert policy["base-uri"] == "'none'" and policy["frame-ancestors"] == "'none'"
    # No directive names a different site, and nothing loads from one by a script or a frame.
    assert set(policy) == {
        "default-src", "script-src", "style-src", "font-src", "img-src", "base-uri",
        "frame-ancestors",
    }  # fmt: skip
    assert not re.search(r"[a-z0-9-]+\.[a-z]{2,}", CONTENT_SECURITY_POLICY)

    pages = [
        await anonymous.get(urls.LOGIN),
        await anonymous.get(urls.STYLESHEET),
        await console.get(urls.CAMPAIGNS),
        await console.get(urls.CAMPAIGN_NEW),
        await console.get(urls.campaign(campaign["id"])),
        await console.get(tab_path(campaign["id"], EVENT_TAB)),
        await console.get(urls.kill_switch(campaign["id"])),
        await console.get(urls.item(campaign["id"], campaign["items"][0]["id"])),
        await console.get(urls.proposals(campaign["id"])),
        await console.get(urls.standin(campaign["id"])),
        await console.get(urls.CONNECTIONS),
        await console.get("/no-such-page"),
    ]
    for page in pages:
        assert page.headers["content-security-policy"] == CONTENT_SECURITY_POLICY, page.url
        assert page.headers["x-content-type-options"] == "nosniff"
        if not page.headers["content-type"].startswith("text/html"):
            continue
        # What the page loads is a file of the console: two style sheets and one script.
        assert re.findall(r'<link rel="stylesheet" href="([^"]+)"', page.text) == [
            f"{urls.STATIC}/tokens.css", urls.STYLESHEET,
        ]  # fmt: skip
        assert re.findall(r"<script[^>]*>", page.text) == [
            f'<script src="{urls.STATIC}/progress.js" defer>'
        ]
        # No style and no event handler of its own, so the policy needs no exception for the
        # console itself.
        assert "<style" not in page.text and not re.search(r'\s(style|on[a-z]+)="', page.text)
        # The theme follows the device: the tokens are on the root element, with no switch.
        assert '<html lang="en" class="admin-theme">' in page.text
        assert "data-theme" not in page.text and "prefers-color-scheme" not in page.text


def test_the_style_sheet_and_the_templates_load_nothing_from_another_site() -> None:
    from promotor.console import app, pages

    sheet = (app.STATIC / "styles.css").read_text()
    assert "@import" not in sheet and "fonts.googleapis" not in sheet
    assert re.findall(r"url\(([^)]+)\)", sheet) == ['"fonts/inter-latin-wght-normal.woff2"']
    assert "font-family: Inter;" in sheet and "font-weight: 100 900;" in sheet
    # No colour value: the style sheet uses the tokens.
    assert not re.search(r"#[0-9a-fA-F]{3,8}\b", sheet)
    # The border of a control has 3:1 or more: it uses `--soft`, not `--line`.
    for selector in ("button,\n.button {", 'input[type="text"],'):
        rule = sheet[sheet.index(selector) :].split("}")[0]
        assert "border: 1px solid var(--soft);" in rule, selector
    assert "outline: 3px solid var(--accent);" in sheet
    for template in pages.TEMPLATES.rglob("*.html"):
        source = template.read_text()
        # The one place with a scheme is the rule "only a web address is a link".
        rest = source.replace('startswith(("https://", "http://"))', "")
        assert "https://" not in rest and "http://" not in rest, template.name


async def test_the_shell_has_the_name_the_venue_the_areas_and_the_tester(
    console: httpx.AsyncClient, console_app: Any, campaign: dict[str, Any]
) -> None:
    page = await console.get(urls.campaign(campaign["id"]))
    assert '<span class="brand-name">Promo-tor</span>' in page.text
    assert f'<a href="{urls.CAMPAIGNS}" aria-current="page">Campaigns</a>' in page.text
    assert f'<a href="{urls.CONNECTIONS}">Connections</a>' in page.text
    assert '<button type="submit" class="link">Sign out</button>' in page.text
    # With no name of the organisation in the settings, there is no venue field.
    assert 'class="venue"' not in page.text
    console_app.state.organisation = "Efímera <Bilbao>"
    page = await console.get(urls.CONNECTIONS)
    assert '<p class="venue"><span>Venue</span> Efímera &lt;Bilbao&gt;</p>' in page.text
    assert f'<a href="{urls.CONNECTIONS}" aria-current="page">Connections</a>' in page.text
    # The page header: where the page is, the title, the status and the actions.
    page = await console.get(urls.campaign(campaign["id"]))
    crumbs = (
        f'<p class="crumbs"><a href="{urls.CAMPAIGNS}">Campaigns</a> / Midsummer Jazz Night</p>'
    )
    assert crumbs in page.text
    assert "<h1>Midsummer Jazz Night</h1>" in page.text
    assert display.status_words("campaign", "active")[0] in page.text
    assert page.text.count("<h1>") == 1
    # The items wait for an approval: the page says so, with one action.
    assert "<b>8 items wait for your approval.</b> Nothing is published until you approve it." in (
        page.text
    )
