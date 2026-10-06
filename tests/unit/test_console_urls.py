"""The console's paths (`console/urls.py`): the contract between the page modules."""

import inspect
import re
import uuid

from promotor.console import urls

CAMPAIGN_ID = uuid.UUID("11111111-1111-1111-1111-111111111111")
ITEM_ID = uuid.UUID("22222222-2222-2222-2222-222222222222")
PROPOSAL_ID = uuid.UUID("33333333-3333-3333-3333-333333333333")
VALUES = {
    "campaign_id": CAMPAIGN_ID,
    "item_id": ITEM_ID,
    "proposal_id": PROPOSAL_ID,
    "asset": "social",
    "channel": "x",
    "sha256": "ab" * 32,
}


def _patterns() -> dict[str, str]:
    return {name: value for name, value in vars(urls).items() if name.isupper()}


def test_each_pattern_with_a_parameter_has_a_function_that_fills_it() -> None:
    functions = dict(inspect.getmembers(urls, inspect.isfunction))
    with_parameters = {name for name, pattern in _patterns().items() if "{" in pattern}
    assert {name.upper() for name in functions} == with_parameters
    for name, function in functions.items():
        pattern = _patterns()[name.upper()]
        parameters = list(inspect.signature(function).parameters)
        assert parameters == re.findall(r"{(\w+)}", pattern), name
        assert function(*(VALUES[p] for p in parameters)) == pattern.format(**VALUES), name


def test_a_path_takes_an_id_as_text_too() -> None:
    assert urls.campaign(str(CAMPAIGN_ID)) == urls.campaign(CAMPAIGN_ID)
    assert urls.item(CAMPAIGN_ID, ITEM_ID) == f"/campaigns/{CAMPAIGN_ID}/items/{ITEM_ID}"
    assert urls.poster("ab" * 32) == "/posters/" + "ab" * 32


def test_there_is_a_path_for_each_page_and_action_of_the_architecture() -> None:
    # Architecture §20.3 and §20.4, row by row.
    assert _patterns() == {
        "HOME": "/",
        "LOGIN": "/login",
        "LOGOUT": "/logout",
        "HEALTHZ": "/healthz",
        "STATIC": "/static",
        "STYLESHEET": "/static/styles.css",
        # Campaign list; new campaign.
        "CAMPAIGNS": "/campaigns",
        "CAMPAIGN_NEW": "/campaigns/new",
        # One campaign, with the poster.
        "CAMPAIGN": "/campaigns/{campaign_id}",
        "POSTER": "/posters/{sha256}",
        # Edit an item; regenerate an asset.
        "ITEM": "/campaigns/{campaign_id}/items/{item_id}",
        "ITEM_CONTENT": "/campaigns/{campaign_id}/items/{item_id}/content",
        "ASSET_REGENERATE": "/campaigns/{campaign_id}/assets/{asset}/regenerate",
        # Approve; set a slot, publish now; pause, resume, cancel.
        "ITEM_APPROVE": "/campaigns/{campaign_id}/items/{item_id}/approve",
        "ITEM_SCHEDULE": "/campaigns/{campaign_id}/items/{item_id}/schedule",
        "ITEM_PUBLISH_NOW": "/campaigns/{campaign_id}/items/{item_id}/publish-now",
        "ITEM_PAUSE": "/campaigns/{campaign_id}/items/{item_id}/pause",
        "ITEM_RESUME": "/campaigns/{campaign_id}/items/{item_id}/resume",
        "ITEM_CANCEL": "/campaigns/{campaign_id}/items/{item_id}/cancel",
        # Kill switch for an event.
        "KILL_SWITCH": "/campaigns/{campaign_id}/cancel-pending",
        # Connections: status, connect email, connect X or Instagram, disconnect.
        "CONNECTIONS": "/connections",
        "CONNECTION_EMAIL": "/connections/email",
        "CONNECTION_OAUTH_START": "/connections/{channel}/oauth/start",
        "CONNECTION_DISCONNECT": "/connections/{channel}/disconnect",
        # Proposals: list, accept, reject.
        "PROPOSALS": "/campaigns/{campaign_id}/proposals",
        "PROPOSAL_ACCEPT": "/campaigns/{campaign_id}/proposals/{proposal_id}/accept",
        "PROPOSAL_REJECT": "/campaigns/{campaign_id}/proposals/{proposal_id}/reject",
        # Host stand-in: event change, sales snapshot.
        "STANDIN": "/campaigns/{campaign_id}/host",
        "STANDIN_EVENT_CHANGE": "/campaigns/{campaign_id}/host/event-change",
        "STANDIN_SALES": "/campaigns/{campaign_id}/host/sales",
    }


def test_no_two_names_have_the_same_path() -> None:
    paths = list(_patterns().values())
    assert len(paths) == len(set(paths))
