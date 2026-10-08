"""The forms that wait for promo-kit show that the console is at work (issue #39; architecture
§20.3): the new campaign form and each regenerate form.

No browser runs in these tests. They prove what the console sends: the marker on each such form,
the hidden text, the script file and the rules of the script. They do not prove that the api
refuses a second campaign for the same event: the page stops the second press, and only that.
"""

import re
from typing import Any

import httpx
import pytest

from promotor.config import Settings
from promotor.console import urls
from promotor.console.app import STATIC
from promotor.console.pages.campaigns import EVENT_TAB, tab_path
from promotor.schemas.enums import AssetName
from tests.console.conftest import ApiCalls
from tests.console.test_campaign_pages import TYPED_EVENT
from tests.fakes.promokit import FakePromoKit
from tests.scheduling import fake_only

SCRIPT = urls.STATIC + "/progress.js"
_FORM = re.compile(r"<form\b([^>]*)>(.*?)</form>", re.DOTALL)
_ACTION = re.compile(r'\baction="([^"]*)"')
_TEXT = re.compile(
    r'<p class="notice progress" role="status" data-progress-text hidden>([^<]+)</p>'
)
_SCRIPT = re.compile(r"<script\b([^>]*)>(.*?)</script>", re.DOTALL)
_BUTTON = re.compile(r"<button\b[^>]*>")


@pytest.fixture
def settings(settings: Settings) -> Settings:
    return fake_only(settings)


def _forms(page: httpx.Response) -> dict[str, tuple[str, str]]:
    """Each form of a page: its action, with its attributes and its content."""
    return {
        _ACTION.findall(attributes)[0]: (attributes, content)
        for attributes, content in _FORM.findall(page.text)
    }


def _with_progress(page: httpx.Response) -> dict[str, str]:
    """The forms of a page that have the marker: the action, with the text about the wait."""
    found = {}
    for action, (attributes, content) in _forms(page).items():
        if "data-progress" not in attributes:
            # A form without the marker has no text for the script to show.
            assert "data-progress-text" not in content, action
            continue
        texts = _TEXT.findall(content)
        assert len(texts) == 1, action
        # The page that the console sends has no disabled button: only the script disables one.
        buttons = _BUTTON.findall(content)
        assert buttons and all("disabled" not in button for button in buttons), action
        assert any('type="submit"' in button for button in buttons), action
        found[action] = texts[0]
    return found


async def test_the_script_is_a_static_file_that_needs_no_session(
    anonymous: httpx.AsyncClient,
) -> None:
    script = await anonymous.get(SCRIPT)
    assert script.status_code == 200
    assert "javascript" in script.headers["content-type"]
    assert script.text == (STATIC / "progress.js").read_text()


def test_the_script_has_the_rules_for_the_text_and_the_button() -> None:
    script = (STATIC / "progress.js").read_text()
    # It finds the forms by the marker that the form macro writes.
    assert 'document.querySelectorAll("form[data-progress]")' in script
    assert '"[data-progress-text]"' in script
    # After the first submit it shows the text and disables each submit button.
    assert 'form.addEventListener("submit"' in script
    assert "text.hidden = false;" in script
    assert '"button[type=submit]"' in script and "button.disabled = disabled;" in script
    assert "setButtons(true);" in script
    # A second submit of the page is stopped, also one that does not use the button.
    assert "event.preventDefault();" in script
    # A page that the browser shows again (the back button) has usable forms.
    assert 'window.addEventListener("pageshow"' in script
    assert "setButtons(false);" in script and "text.hidden = true;" in script
    # It only shows and disables: it sends nothing and keeps nothing.
    for word in ("fetch", "XMLHttpRequest", "cookie", "localStorage", "sessionStorage", "eval("):
        assert word not in script, word


async def test_each_page_loads_the_script_from_a_file_and_has_no_script_of_its_own(
    console: httpx.AsyncClient, anonymous: httpx.AsyncClient, campaign: dict[str, Any]
) -> None:
    pages = [
        await anonymous.get(urls.LOGIN),
        await console.get(urls.CAMPAIGNS),
        await console.get(urls.CAMPAIGN_NEW),
        await console.get(urls.campaign(campaign["id"])),
        await console.get(tab_path(campaign["id"], EVENT_TAB)),
    ]
    for page in pages:
        assert page.status_code == 200
        # One script element, with an address and no content. Thus the policy of the console
        # permits only the scripts of the console itself: no script in a page.
        assert _SCRIPT.findall(page.text) == [(f' src="{SCRIPT}" defer', "")], page.url
        policy = dict(
            part.strip().split(" ", 1)
            for part in page.headers["content-security-policy"].split(";")
        )
        assert policy["script-src"] == "'self'" and policy["default-src"] == "'none'"
        # No event attribute in the HTML: the script adds its listeners itself.
        assert not re.search(r"\son(submit|click|load)=", page.text), page.url


async def test_the_new_campaign_form_has_the_marker_and_the_text_about_the_wait(
    console: httpx.AsyncClient,
) -> None:
    page = await console.get(urls.CAMPAIGN_NEW)
    marked = _with_progress(page)
    assert set(marked) == {urls.CAMPAIGNS}
    text = marked[urls.CAMPAIGNS]
    # The text gives the state, the cause and the time.
    assert "The request is in progress." in text
    # The text does not name an internal service (the admin design guidelines, "Words").
    assert "The drafts and the poster are being made." in text and "promo-kit" not in text
    assert "up to two minutes" in text


async def test_each_regenerate_form_has_the_marker_and_no_other_form_has_it(
    console: httpx.AsyncClient, campaign: dict[str, Any]
) -> None:
    # The regenerate forms are in the event details of the campaign page.
    page = await console.get(tab_path(campaign["id"], EVENT_TAB))
    marked = _with_progress(page)
    assert set(marked) == {
        urls.asset_regenerate(campaign["id"], asset.value) for asset in AssetName
    }
    words = {
        AssetName.SOCIAL: "The social posts are being made again.",
        AssetName.EMAIL: "The email is being made again.",
        AssetName.LANDING: "The web page is being made again.",
        AssetName.POSTER: "The poster is being made again.",
    }
    for asset in AssetName:
        text = marked[urls.asset_regenerate(campaign["id"], asset.value)]
        assert "The request is in progress." in text
        assert words[asset] in text and "promo-kit" not in text
        assert "up to two minutes" in text
    # The forms that do not wait for promo-kit are not changed.
    assert len(_forms(page)) > len(marked)
    for path in (
        urls.CAMPAIGNS,
        urls.campaign(campaign["id"]),
        urls.proposals(campaign["id"]),
        urls.standin(campaign["id"]),
    ):
        assert _with_progress(await console.get(path)) == {}, path


async def test_a_form_that_is_shown_again_after_a_promokit_failure_is_usable(
    campaign: dict[str, Any], submit: Any, promokit: FakePromoKit, api_calls: ApiCalls
) -> None:
    promokit.unreachable = True
    again = await submit(urls.CAMPAIGN_NEW, urls.CAMPAIGNS, TYPED_EVENT)
    assert again.status_code == 502
    assert "The service did not answer. Try again." in again.text
    # `_with_progress` also makes sure that no button of the form is disabled.
    assert set(_with_progress(again)) == {urls.CAMPAIGNS}

    action = urls.asset_regenerate(campaign["id"], "social")
    again = await submit(tab_path(campaign["id"], EVENT_TAB), action)
    assert again.status_code == 502
    assert action in _with_progress(again)

    # The form of the error page is sent again, and now promo-kit answers.
    promokit.unreachable = False
    api_calls.clear()
    response = await submit(again, action)
    assert response.status_code == 303
    assert api_calls.last.url.path.endswith("/assets/social/regenerate")
