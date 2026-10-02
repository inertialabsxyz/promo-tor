"""The response contract: error shape, status codes, stubs and the OpenAPI document (§7)."""

import json
from typing import Any

import httpx
import pytest
from tests.conftest import SignedPost
from tests.helpers import Org, find_item

from promotor.api.app import create_app
from promotor.runtime import Runtime

ZERO = "00000000-0000-0000-0000-000000000000"

# Every method and path in architecture §7.
PATHS = {
    ("post", "/v1/campaigns"),
    ("get", "/v1/campaigns"),
    ("get", "/v1/campaigns/{campaign_id}"),
    ("get", "/v1/items/{item_id}"),
    ("get", "/v1/items/{item_id}/versions"),
    ("put", "/v1/items/{item_id}/content"),
    ("post", "/v1/campaigns/{campaign_id}/assets/{asset}/regenerate"),
    ("post", "/v1/items/{item_id}/approve"),
    ("post", "/v1/events/{host_event_ref}/changes"),
    ("get", "/v1/audit"),
    ("get", "/healthz"),
    ("get", "/metrics"),
    ("put", "/v1/items/{item_id}/schedule"),
    ("post", "/v1/items/{item_id}/pause"),
    ("post", "/v1/items/{item_id}/resume"),
    ("post", "/v1/items/{item_id}/cancel"),
    ("post", "/v1/events/{host_event_ref}/cancel-pending"),
    ("post", "/v1/organisation/cancel-pending"),
    ("get", "/v1/connections"),
    ("delete", "/v1/connections/{channel}"),
    ("put", "/v1/connections/email"),
    ("post", "/v1/connections/{channel}/oauth/start"),
    ("get", "/v1/connections/{channel}/oauth/callback"),
    ("post", "/v1/events/{host_event_ref}/sales"),
    ("get", "/v1/campaigns/{campaign_id}/proposals"),
    ("get", "/v1/proposals/{proposal_id}"),
    ("post", "/v1/proposals/{proposal_id}/accept"),
    ("post", "/v1/proposals/{proposal_id}/reject"),
}


def test_the_openapi_document_lists_exactly_the_architecture_paths(rt: Runtime) -> None:
    schema = create_app(rt).openapi()
    listed = {
        (method, path) for path, operations in schema["paths"].items() for method in operations
    }
    assert listed == PATHS


def test_the_openapi_document_never_advertises_a_422(rt: Runtime) -> None:
    schema = create_app(rt).openapi()
    for path, operations in schema["paths"].items():
        for method, operation in operations.items():
            assert "422" not in operation["responses"], (method, path)
    assert schema["paths"]["/v1/campaigns"]["post"]["responses"]["400"]["content"][
        "application/json"
    ]["schema"] == {"$ref": "#/components/schemas/ErrorResponse"}
    assert "HTTPValidationError" not in schema["components"]["schemas"]


async def test_validation_errors_are_400_in_the_error_shape(
    client: httpx.AsyncClient, org: Org
) -> None:
    response = await client.post(
        "/v1/campaigns", json={"event": {"title": 5}, "extra": True}, headers=org.headers
    )
    assert response.status_code == 400
    body = response.json()
    assert set(body) == {"error", "details"}
    assert body["error"] == "validation_error"
    assert {
        "loc": ["body", "extra"],
        "msg": "Extra inputs are not permitted",
        "type": ("extra_forbidden"),
    } in body["details"]
    # The details never echo what the caller sent.
    assert all(set(detail) == {"loc", "msg", "type"} for detail in body["details"])


async def test_malformed_json_and_bad_ids_are_400(client: httpx.AsyncClient, org: Org) -> None:
    malformed = await client.post(
        "/v1/campaigns",
        content=b"{not json",
        headers={**org.headers, "Content-Type": "application/json"},
    )
    assert malformed.status_code == 400
    bad_id = await client.get("/v1/items/not-a-uuid", headers=org.headers)
    assert bad_id.status_code == 400
    assert bad_id.json()["error"] == "validation_error"


async def test_unknown_routes_and_methods_use_the_error_shape(client: httpx.AsyncClient) -> None:
    missing = await client.get("/v1/nope")
    assert (missing.status_code, missing.json()) == (404, {"error": "not_found", "details": None})
    wrong_method = await client.delete("/healthz")
    assert wrong_method.status_code == 405
    assert wrong_method.json()["error"] == "method_not_allowed"


STUB_CALLS: list[tuple[str, str, dict[str, Any] | None, str]] = [
    ("PUT", f"/v1/items/{ZERO}/schedule", {"scheduled_at": "2030-01-01T10:00:00+00:00"}, "A.2"),
    ("PUT", f"/v1/items/{ZERO}/schedule", {"publish_now": True}, "A.2"),
    ("POST", f"/v1/items/{ZERO}/pause", None, "A.2"),
    ("POST", f"/v1/items/{ZERO}/resume", None, "A.2"),
    ("POST", f"/v1/items/{ZERO}/cancel", None, "A.2"),
    ("POST", "/v1/events/evt-1/cancel-pending", None, "A.2"),
    ("POST", "/v1/organisation/cancel-pending", None, "A.2"),
    ("GET", "/v1/connections", None, "A.4"),
    ("DELETE", "/v1/connections/email", None, "A.4"),
    (
        "PUT",
        "/v1/connections/email",
        {"api_key": "re_test_key", "from_address": "news@centre.test"},
        "A.4",
    ),
    ("POST", "/v1/connections/x/oauth/start", None, "A.5"),
    ("POST", "/v1/connections/instagram/oauth/start", None, "A.5"),
    ("GET", f"/v1/campaigns/{ZERO}/proposals", None, "A.7"),
    ("GET", f"/v1/proposals/{ZERO}", None, "A.7"),
    ("POST", f"/v1/proposals/{ZERO}/accept", {"content_hash": "0" * 64}, "A.7"),
    ("POST", f"/v1/proposals/{ZERO}/reject", {"reason": "not our tone"}, "A.7"),
]


@pytest.mark.parametrize(("method", "path", "body", "phase"), STUB_CALLS)
async def test_later_phase_routes_exist_and_answer_501(
    client: httpx.AsyncClient,
    org: Org,
    method: str,
    path: str,
    body: dict[str, Any] | None,
    phase: str,
) -> None:
    response = await client.request(method, path, json=body, headers=org.headers)
    assert response.status_code == 501, response.text
    assert response.json() == {"error": "not_implemented", "details": f"Phase {phase}"}


async def test_the_sales_webhook_is_signed_and_reaches_its_stub(
    signed_post: Any, client: httpx.AsyncClient, org: Org
) -> None:
    body = {"tickets_sold": 40, "capacity": 100, "as_of": "2026-10-02T09:00:00Z"}
    unsigned = await client.post("/v1/events/evt-1/sales", json=body, headers=org.headers)
    assert unsigned.status_code == 401
    signed = await signed_post("/v1/events/evt-1/sales", body)
    assert signed.status_code == 501
    assert signed.json()["details"] == "Phase A.7"


async def test_later_phase_routes_validate_their_bodies_before_the_stub(
    client: httpx.AsyncClient, org: Org
) -> None:
    for method, path, body in (
        ("PUT", f"/v1/items/{ZERO}/schedule", {"scheduled_at": "2030-01-01T10:00:00"}),
        ("PUT", f"/v1/items/{ZERO}/schedule", {}),
        ("PUT", "/v1/connections/email", {"api_key": "re_test_key"}),
        ("POST", "/v1/connections/email/oauth/start", None),
        ("POST", f"/v1/proposals/{ZERO}/accept", {"content_hash": "short"}),
    ):
        response = await client.request(method, path, json=body, headers=org.headers)
        assert response.status_code == 400, (path, body)


async def test_text_the_database_cannot_store_is_a_400_not_a_500(
    client: httpx.AsyncClient,
    org: Org,
    campaign: dict[str, Any],
    signed_post: SignedPost,
    event: dict[str, Any],
) -> None:
    landing = find_item(campaign, "landing")
    content = {key: landing["content"][key] for key in ("meta_title", "meta_description")}
    for bad in ("a\x00b", "a\ud800b"):
        calls = [
            ("POST", "/v1/campaigns", {"event": {**event, "title": bad}}),
            (
                "PUT",
                f"/v1/items/{landing['id']}/content",
                {"content": {**content, "body_html": "<p>x</p>", "json_ld": {"name": bad}}},
            ),
        ]
        for method, path, body in calls:
            response = await client.request(
                method,
                path,
                # Sent as escaped JSON, the way a client would have to send it.
                content=json.dumps(body).encode(),
                headers={**org.headers, "Content-Type": "application/json"},
            )
            assert response.status_code == 400, (path, response.text)
            assert response.json()["error"] == "validation_error"
        change = await signed_post(
            "/v1/events/evt-1001/changes", {"delivery_id": bad, "type": "sold_out"}
        )
        assert change.status_code == 400

    audit = await client.get("/v1/audit", params={"action": "a\x00b"}, headers=org.headers)
    assert audit.status_code == 400
    named = await client.get(
        "/v1/audit", params={"action": "campaign.created"}, headers=org.headers
    )
    assert [entry["action"] for entry in named.json()["entries"]] == ["campaign.created"]
    # Nothing was stored or changed by the refused calls.
    unchanged = await client.get(f"/v1/campaigns/{campaign['id']}", headers=org.headers)
    assert unchanged.json() == campaign


async def test_responses_carry_a_correlation_id(client: httpx.AsyncClient) -> None:
    generated = await client.get("/healthz")
    assert len(generated.headers["x-request-id"]) == 32
    given = await client.get("/healthz", headers={"X-Request-ID": "host-trace-7"})
    assert given.headers["x-request-id"] == "host-trace-7"


async def test_an_unexpected_error_is_a_500_without_details(
    client: httpx.AsyncClient, org: Org, monkeypatch: pytest.MonkeyPatch, rt: Runtime
) -> None:
    from promotor.campaigns import service

    async def boom(*args: Any, **kwargs: Any) -> None:
        raise RuntimeError("database password is hunter2")

    monkeypatch.setattr(service, "list_campaigns", boom)
    app = create_app(rt)
    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as quiet:
        response = await quiet.get("/v1/campaigns", headers=org.headers)
    assert response.status_code == 500
    assert response.json() == {"error": "internal_error", "details": None}
