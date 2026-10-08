"""The console app: the login pages, the frame of each page and the shared template parts
(architecture §20.1 to §20.3)."""

import io
import json
import re
from collections.abc import Callable
from datetime import timedelta
from typing import Any

import httpx
import pytest
from fastapi import FastAPI, Request
from fastapi.responses import Response

from promotor.console import pages, urls
from promotor.console.app import create_app
from promotor.console.auth import SESSION_COOKIE, AuthConfigError
from promotor.console.client import ApiError
from promotor.console.settings import ConsoleSettings
from promotor.schemas import SalesSnapshotRequest
from tests.console.conftest import (
    OTHER_TESTER,
    OTHER_TESTER_CODE,
    TESTER,
    TESTER_CODE,
    ApiCalls,
    console_routes,
)
from tests.fakes.clock import FakeClock


async def test_healthz_and_the_style_sheet_need_no_session(anonymous: httpx.AsyncClient) -> None:
    health = await anonymous.get(urls.HEALTHZ)
    assert health.status_code == 200
    assert health.json() == {"status": "ok"}
    sheet = await anonymous.get(urls.STYLESHEET)
    assert sheet.status_code == 200
    assert sheet.headers["content-type"].startswith("text/css")
    # The style sheet uses the tokens and has no colour value of its own.
    assert "var(--accent)" in sheet.text and not re.search(r"#[0-9a-fA-F]{3,8}\b", sheet.text)
    # The design tokens of the admin tools ("Harbour"), and the font that the console hosts.
    tokens = await anonymous.get(f"{urls.STATIC}/tokens.css")
    assert tokens.status_code == 200
    assert tokens.headers["content-type"].startswith("text/css")
    assert "--accent: #0f766e" in tokens.text and "--accent: #4fd1c5" in tokens.text
    font = await anonymous.get(f"{urls.STATIC}/fonts/inter-latin-wght-normal.woff2")
    assert font.status_code == 200 and font.content[:4] == b"wOF2"
    assert 'url("fonts/inter-latin-wght-normal.woff2")' in sheet.text
    # No file of another site: the font and the styles come from the console only.
    assert "http" not in sheet.text.replace("https://", "http://").split("*/", 1)[1]


async def test_the_login_page_has_a_form_for_a_name_and_a_code(
    anonymous: httpx.AsyncClient,
) -> None:
    response = await anonymous.get(urls.LOGIN)
    assert response.status_code == 200
    assert 'action="/login"' in response.text
    assert 'name="name"' in response.text and 'name="code"' in response.text
    assert 'type="password"' in response.text
    # No navigation and no sign-out form before the sign-in.
    assert "Sign out" not in response.text and urls.CONNECTIONS not in response.text


async def test_a_correct_code_sets_the_session_cookie(
    anonymous: httpx.AsyncClient, sign_in: Callable[..., Any]
) -> None:
    response = await sign_in(anonymous)
    assert response.status_code == 303
    assert response.headers["location"] == urls.CAMPAIGNS
    cookie = response.headers["set-cookie"]
    assert cookie.startswith(f"{SESSION_COOKIE}={TESTER}.")
    lowered = cookie.lower()
    assert "httponly" in lowered and "secure" in lowered and "samesite=lax" in lowered
    assert "max-age=604800" in lowered


@pytest.mark.parametrize(
    ("name", "code"),
    [
        (TESTER, "not-the-access-code-0000"),
        (TESTER, OTHER_TESTER_CODE),
        ("nobody", TESTER_CODE),
        (TESTER, ""),
        ("", ""),
        (TESTER, "cödé-with-ünicode-000000"),
    ],
)
async def test_an_incorrect_name_or_code_is_refused(
    anonymous: httpx.AsyncClient, sign_in: Callable[..., Any], name: str, code: str
) -> None:
    response = await sign_in(anonymous, name, code)
    assert response.status_code == 401
    assert "set-cookie" not in response.headers
    assert "The name or the access code is not correct." in response.text
    # The page shows neither value again.
    assert code == "" or code not in response.text


async def test_a_login_with_no_form_fields_is_refused(anonymous: httpx.AsyncClient) -> None:
    response = await anonymous.post(urls.LOGIN)
    assert response.status_code == 401
    assert "set-cookie" not in response.headers


async def test_a_signed_in_tester_goes_from_the_login_page_and_the_root_to_the_campaigns(
    console: httpx.AsyncClient,
) -> None:
    for path in (urls.LOGIN, urls.HOME):
        response = await console.get(path)
        assert response.status_code == 303
        assert response.headers["location"] == urls.CAMPAIGNS


async def test_logout_removes_the_cookie_and_goes_to_the_login_page(
    console: httpx.AsyncClient, submit: Callable[..., Any]
) -> None:
    response = await submit("/test/campaign", urls.LOGOUT)
    assert response.status_code == 303
    assert response.headers["location"] == urls.LOGIN
    assert f'{SESSION_COOKIE}="";' in response.headers["set-cookie"]
    assert console.cookies.get(SESSION_COOKIE) is None
    after = await console.get("/test/campaign")
    assert after.status_code == 303 and after.headers["location"] == urls.LOGIN


async def test_the_session_ends_at_the_time_of_the_app_time_source(
    console: httpx.AsyncClient, clock: FakeClock
) -> None:
    clock.advance(timedelta(days=7) - timedelta(seconds=1))
    assert (await console.get("/test/now")).status_code == 200
    clock.advance(timedelta(seconds=1))
    response = await console.get("/test/now")
    assert response.status_code == 303 and response.headers["location"] == urls.LOGIN


async def test_the_frame_has_the_navigation_the_tester_name_and_the_sign_out_form(
    console: httpx.AsyncClient, read_form: Callable[..., Any]
) -> None:
    response = await console.get("/test/campaign")
    assert response.status_code == 200
    # The areas of the shell. "New campaign" is the primary action of the campaign list, not
    # an area of the navigation.
    for path in (urls.CAMPAIGNS, urls.CONNECTIONS):
        assert f'href="{path}"' in response.text
    assert f'href="{urls.CAMPAIGN_NEW}"' not in response.text
    assert '<span class="brand-name">Promo-tor</span>' in response.text
    assert '<html lang="en" class="admin-theme">' in response.text
    assert f'<code id="tester">{TESTER}</code>' in response.text
    assert f'href="{urls.STATIC}/tokens.css"' in response.text
    assert f'href="{urls.STYLESHEET}"' in response.text
    # The tokens come first: the style sheet uses them.
    assert response.text.index("tokens.css") < response.text.index(urls.STYLESHEET)
    form = await read_form(response, urls.LOGOUT)
    assert form.method == "post" and form.token


def test_the_app_has_no_path_that_is_not_in_urls(console_app: FastAPI) -> None:
    contract = {value for name, value in vars(urls).items() if name.isupper()}
    registered = {route.path for route in console_routes(console_app)} | {urls.STATIC}
    registered = {path for path in registered if not path.startswith("/test/")}
    # A page module cannot add a path: each links to the other's pages with the names of `urls`.
    # Each path of `urls` has its route.
    assert registered == contract - {urls.STYLESHEET}


async def test_the_new_campaign_form_is_not_taken_for_a_campaign(
    console: httpx.AsyncClient,
) -> None:
    # `/campaigns/new` has the shape of `/campaigns/{campaign_id}`; a `400` would show that the
    # campaign page took it.
    assert (await console.get(urls.CAMPAIGN_NEW)).status_code == 200


async def test_an_unknown_path_is_a_404_page(console: httpx.AsyncClient) -> None:
    response = await console.get("/no-such-page")
    assert response.status_code == 404
    assert "Not found" in response.text


async def test_a_path_value_that_is_not_valid_is_a_400_page_without_the_value(
    console: httpx.AsyncClient,
) -> None:
    response = await console.get("/test/number/not-a-number-value")
    assert response.status_code == 400
    assert response.headers["content-type"].startswith("text/html")
    assert "not-a-number-value" not in response.text


async def test_the_api_has_no_console_route_and_the_console_has_no_api_route(
    console: httpx.AsyncClient, client: httpx.AsyncClient
) -> None:
    assert (await client.get(urls.LOGIN)).status_code == 404
    assert (await client.get(urls.CAMPAIGNS)).status_code == 404
    assert (await console.get("/v1/campaigns")).status_code == 404
    for path in ("/docs", "/redoc", "/openapi.json"):
        assert (await console.get(path)).status_code == 404


# --- The shared parts that the page modules use -----------------------------------------------


def _add_test_pages(app: FastAPI) -> None:
    """Routes that use the shared parts as the page modules of B.1b and B.1c will."""

    @app.get("/test/missing")
    async def missing(request: Request) -> Response:
        # An `ApiError` that the page does not handle: the app shows it.
        await pages.api(request).get_campaign("00000000-0000-0000-0000-000000000000")
        raise AssertionError("the api must refuse this call")

    @app.get("/test/shown")
    async def shown(request: Request, status: int, code: str) -> Response:
        details = [{"loc": ["body", "event", "title"], "msg": "Field required", "type": "missing"}]
        error = ApiError(status, code, details if status == 400 else {"status": "published"})
        return pages.render(request, "error.html", title="Shown", text=None, error=error)

    @app.get("/test/campaign")
    async def campaign_frame(request: Request) -> Response:
        return pages.render(
            request, "error.html", title="A campaign", text=None, campaign_id="abc-123"
        )

    @app.post("/test/act")
    async def act(request: Request) -> Response:
        return pages.redirect("/test/campaign", message="The item is approved & <scheduled>")

    @app.get("/test/number/{number}")
    async def number(number: int) -> Response:
        return Response(str(number))

    @app.post("/test/model")
    async def model(request: Request) -> Response:
        # A page that makes a request model from the form and does not handle its error.
        form = await request.form()
        SalesSnapshotRequest.model_validate(
            {
                "tickets_sold": form.get("tickets_sold"),
                "capacity": form.get("capacity"),
                "as_of": pages.now(request),
            }
        )
        return Response("made")

    @app.get("/test/now")
    async def now(request: Request) -> Response:
        return Response(pages.now(request).isoformat())


@pytest.fixture
def console_app(console_app: FastAPI) -> FastAPI:
    _add_test_pages(console_app)
    return console_app


async def test_an_api_error_that_a_page_does_not_handle_is_shown_with_its_code(
    console: httpx.AsyncClient, api_calls: ApiCalls
) -> None:
    response = await console.get("/test/missing")
    assert response.status_code == 404
    assert 'data-error-code="campaign_not_found"' in response.text
    assert "<code>campaign_not_found</code>" in response.text
    # The call carried the tester's name.
    assert api_calls.last.headers["X-Actor"] == TESTER


async def test_the_error_part_shows_the_details_and_marks_a_502_as_try_again(
    console: httpx.AsyncClient,
) -> None:
    refused = await console.get("/test/shown", params={"status": 400, "code": "validation_error"})
    assert "The request was refused." in refused.text
    assert "<code>body.event.title</code>: Field required" in refused.text
    conflict = await console.get("/test/shown", params={"status": 409, "code": "invalid_state"})
    assert "<code>invalid_state</code>" in conflict.text
    assert "<code>status</code>: published" in conflict.text
    upstream = await console.get("/test/shown", params={"status": 502, "code": "promokit_error"})
    assert "Try again." in upstream.text
    assert "<code>promokit_error</code>" in upstream.text


async def test_an_api_that_does_not_answer_is_shown_as_try_again(
    console_settings: ConsoleSettings,
    console_client: Callable[..., httpx.AsyncClient],
    sign_in: Callable[..., Any],
    console_logs: io.StringIO,
) -> None:
    # Regression: an api that was not reachable was shown as "The request was refused.", as if
    # the tester had done something incorrect.
    def no_answer(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("no-route-to-the-api")

    app = create_app(
        console_settings, transport=httpx.MockTransport(no_answer), log_stream=console_logs
    )
    client = console_client(app)
    assert (await sign_in(client)).status_code == 303
    page = await client.get(urls.CAMPAIGNS)
    assert page.status_code == 502
    assert "The service did not answer. Try again." in page.text
    assert "The request was refused." not in page.text
    assert 'data-error-code="api_unreachable"' in page.text
    # The page and the log have the type of the failure only, not its message.
    assert "no-route-to-the-api" not in page.text + console_logs.getvalue()
    assert ApiError(503, "api_unreachable").try_again
    assert not ApiError(409, "invalid_state").try_again


async def test_form_values_that_a_request_model_refuses_are_a_400_page_without_the_values(
    console: httpx.AsyncClient,
    form_token: Callable[[httpx.AsyncClient], str],
    api_calls: ApiCalls,
) -> None:
    token = form_token(console)
    good = await console.post(
        "/test/model", data={"form_token": token, "tickets_sold": "1", "capacity": "2"}
    )
    assert good.status_code == 200
    response = await console.post(
        "/test/model",
        data={"form_token": token, "tickets_sold": "typed-by-staff-123", "capacity": "2"},
    )
    assert response.status_code == 400
    assert 'data-error-code="validation_error"' in response.text
    assert "<code>tickets_sold</code>: " in response.text
    assert "typed-by-staff-123" not in response.text
    assert len(api_calls) == 0


async def test_a_page_of_a_campaign_has_the_links_to_its_other_pages(
    console: httpx.AsyncClient,
) -> None:
    response = await console.get("/test/campaign")
    # The shell of a page of a campaign has the suggestions of that campaign.
    assert f'<a href="{urls.proposals("abc-123")}">Suggestions</a>' in response.text
    # The host stand-in is a test tool: it is not in the navigation. The event details of the
    # campaign page link to it (`test_campaign_pages.py`).
    assert urls.standin("abc-123") not in response.text and "Host stand-in" not in response.text
    plain = await console.get("/test/shown", params={"status": 409, "code": "invalid_state"})
    assert "Suggestions" not in plain.text and "/proposals" not in plain.text


async def test_the_message_of_an_action_is_shown_once_on_the_next_page_and_escaped(
    console: httpx.AsyncClient, form_token: Callable[[httpx.AsyncClient], str]
) -> None:
    acted = await console.post("/test/act", data={"form_token": form_token(console)})
    assert acted.status_code == 303
    page = await console.get(acted.headers["location"])
    assert '<p class="notice" role="status">The item is approved &amp; &lt;scheduled&gt;</p>' in (
        page.text
    )
    assert "notice" not in (await console.get("/test/campaign")).text


async def test_pages_read_the_time_from_the_app_time_source(
    console: httpx.AsyncClient, clock: FakeClock
) -> None:
    assert (await console.get("/test/now")).text == clock.now().isoformat()


def test_the_form_macro_puts_the_token_in_the_form_and_fails_without_one() -> None:
    source = (
        '{% from "_parts.html" import form with context %}'
        '{% call form("/go", class="inline") %}<button>Go</button>{% endcall %}'
    )
    template = pages.environment.from_string(source)
    html = template.render(form_token="tok-123")
    assert '<form method="post" action="/go" class="inline">' in html
    assert '<input type="hidden" name="form_token" value="tok-123" />' in html
    with pytest.raises(pages.TemplateError, match="with context"):
        template.render()
    without_context = pages.environment.from_string(source.replace(" with context", ""))
    with pytest.raises(pages.TemplateError):
        without_context.render(form_token="tok-123")


def test_templates_escape_what_they_show() -> None:
    template = pages.environment.from_string(
        '{% from "_parts.html" import status_label, api_error %}'
        "{{ status_label(status) }}{{ api_error(error) }}"
    )
    html = template.render(
        status="needs_reapproval", error=ApiError(409, "<b>x</b>", "<script>alert(1)</script>")
    )
    # The words of the status for a person, with the value of the api in the attribute.
    assert (
        '<span class="status warn" data-status="needs_reapproval">Needs a new approval</span>'
        in html
    )
    assert "<script>" not in html and "<b>x</b>" not in html


# --- Start-up ---------------------------------------------------------------------------------

ENVIRONMENT = {
    "PROMOTOR_CONSOLE_API_BASE_URL": "http://localhost:8000",
    "PROMOTOR_CONSOLE_API_KEY": "test-key",
    "PROMOTOR_CONSOLE_INBOUND_WEBHOOK_SECRET": "test-secret",
    "PROMOTOR_CONSOLE_SESSION_SECRET": "0123456789abcdef0123456789abcdef",
    "PROMOTOR_CONSOLE_TESTERS": f"{TESTER}:{TESTER_CODE}",
}


@pytest.fixture
def environment(monkeypatch: pytest.MonkeyPatch, tmp_path: Any) -> pytest.MonkeyPatch:
    # No `.env` file of the developer is read.
    monkeypatch.chdir(tmp_path)
    for name, value in ENVIRONMENT.items():
        monkeypatch.setenv(name, value)
    return monkeypatch


def test_with_no_argument_the_app_reads_its_settings_from_the_environment(
    environment: pytest.MonkeyPatch, console_logs: io.StringIO
) -> None:
    app = create_app(log_stream=console_logs)
    assert str(app.state.api._http.base_url) == "http://localhost:8000/v1/"
    assert app.state.now().tzinfo is not None


@pytest.mark.parametrize(
    ("name", "value", "names"),
    [
        ("PROMOTOR_CONSOLE_TESTERS", "", "PROMOTOR_CONSOLE_TESTERS"),
        ("PROMOTOR_CONSOLE_TESTERS", f"{TESTER}:too-short", "PROMOTOR_CONSOLE_TESTERS"),
        ("PROMOTOR_CONSOLE_SESSION_SECRET", "too-short", "PROMOTOR_CONSOLE_SESSION_SECRET"),
    ],
)
def test_the_app_does_not_start_without_a_login(
    environment: pytest.MonkeyPatch, console_logs: io.StringIO, name: str, value: str, names: str
) -> None:
    environment.setenv(name, value)
    with pytest.raises(AuthConfigError, match=names) as raised:
        create_app(log_stream=console_logs)
    assert "too-short" not in str(raised.value)


async def test_each_request_is_one_json_log_line_with_the_tester_and_no_query(
    console: httpx.AsyncClient, console_logs: io.StringIO
) -> None:
    await console.get("/test/campaign", params={"message": "typed by staff"})
    lines = [json.loads(line) for line in console_logs.getvalue().splitlines()]
    requests = [line for line in lines if line["event"] == "request"]
    last = requests[-1]
    assert last["method"] == "GET" and last["path"] == "/test/campaign"
    assert last["status"] == 200 and last["tester"] == TESTER
    assert "typed by staff" not in console_logs.getvalue()
    assert any(line["event"] == "login" and line["tester"] == TESTER for line in lines)
    assert OTHER_TESTER not in console_logs.getvalue()
