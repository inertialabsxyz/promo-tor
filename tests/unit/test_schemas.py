"""Request and response models (architecture §7): strictness and shapes."""

from typing import Any

import pytest
from pydantic import BaseModel, ValidationError

from promotor import schemas
from promotor.schemas import (
    CampaignCreateRequest,
    EventChangeRequest,
    EventIn,
    SalesSnapshotRequest,
    ScheduleRequest,
)
from promotor.schemas.content import (
    InstagramPostContent,
    LandingContent,
    XPostContent,
    content_model,
    edit_model,
    uses_poster,
)

EVENT = {"host_event_ref": "evt-1", "title": "T", "description": "D"}


@pytest.mark.parametrize("model", schemas.REQUEST_MODELS)
def test_request_models_reject_unknown_fields(model: type[BaseModel]) -> None:
    assert model.model_config.get("extra") == "forbid"


def test_unknown_field_in_a_request_fails_validation() -> None:
    with pytest.raises(ValidationError, match="extra_forbidden"):
        CampaignCreateRequest.model_validate({"event": EVENT, "audience": ["a@example.org"]})
    with pytest.raises(ValidationError, match="extra_forbidden"):
        EventIn.model_validate({**EVENT, "organiserEmail": "a@example.org"})


def test_event_date_must_carry_an_offset() -> None:
    with pytest.raises(ValidationError, match="timezone"):
        EventIn.model_validate({**EVENT, "eventDate": "2026-12-01T19:30:00"})
    event = EventIn.model_validate({**EVENT, "eventDate": "2026-12-01T19:30:00+01:00"})
    # The stored payload keeps the host's offset: it is the event's local time.
    assert event.payload()["eventDate"] == "2026-12-01T19:30:00+01:00"
    assert "host_event_ref" not in event.payload()


@pytest.mark.parametrize("ref", ["", "has space", "a/b", "x" * 201])
def test_host_event_ref_must_be_path_safe(ref: str) -> None:
    with pytest.raises(ValidationError):
        EventIn.model_validate({**EVENT, "host_event_ref": ref})


def test_event_bounds_are_promokits() -> None:
    with pytest.raises(ValidationError):
        EventIn.model_validate({**EVENT, "title": "x" * 301})
    with pytest.raises(ValidationError):
        EventIn.model_validate({**EVENT, "description": "x" * 5001})


def test_event_change_carries_an_event_only_when_updated() -> None:
    EventChangeRequest.model_validate({"delivery_id": "d1", "type": "cancelled"})
    EventChangeRequest.model_validate({"delivery_id": "d1", "type": "updated", "event": EVENT})
    with pytest.raises(ValidationError):
        EventChangeRequest.model_validate({"delivery_id": "d1", "type": "updated"})
    with pytest.raises(ValidationError):
        EventChangeRequest.model_validate({"delivery_id": "d1", "type": "sold_out", "event": EVENT})
    with pytest.raises(ValidationError):
        EventChangeRequest.model_validate({"delivery_id": "d1", "type": "postponed"})


def test_schedule_request_is_a_slot_or_publish_now() -> None:
    assert ScheduleRequest.model_validate({"publish_now": True}).scheduled_at is None
    ScheduleRequest.model_validate({"scheduled_at": "2030-01-01T10:00:00+00:00"})
    for bad in ({}, {"publish_now": True, "scheduled_at": "2030-01-01T10:00:00+00:00"}):
        with pytest.raises(ValidationError):
            ScheduleRequest.model_validate(bad)
    with pytest.raises(ValidationError):
        ScheduleRequest.model_validate({"scheduled_at": "2030-01-01T10:00:00"})


def test_sales_snapshot_is_aggregate_counts_only() -> None:
    body: dict[str, Any] = {"tickets_sold": 40, "capacity": 100, "as_of": "2026-10-02T09:00:00Z"}
    SalesSnapshotRequest.model_validate(body)
    with pytest.raises(ValidationError):
        SalesSnapshotRequest.model_validate({**body, "buyers": ["a@example.org"]})
    with pytest.raises(ValidationError):
        SalesSnapshotRequest.model_validate({**body, "tickets_sold": 101})
    with pytest.raises(ValidationError):
        SalesSnapshotRequest.model_validate({**body, "as_of": "2026-10-02T09:00:00"})


def test_content_model_is_chosen_by_kind_and_platform() -> None:
    assert content_model("social", "x") is XPostContent
    assert content_model("social", "instagram") is InstagramPostContent
    assert content_model("landing", None) is LandingContent
    assert edit_model("poster", None) is None
    assert uses_poster("landing", None) and uses_poster("social", "instagram")
    assert not uses_poster("social", "x") and not uses_poster("email", None)
    with pytest.raises(ValueError):
        content_model("video", None)


def test_content_models_are_strict() -> None:
    with pytest.raises(ValidationError):
        XPostContent.model_validate({"text": "hi", "poster_sha256": "0" * 64})
    with pytest.raises(ValidationError):
        XPostContent.model_validate({"text": ""})
    with pytest.raises(ValidationError):
        InstagramPostContent.model_validate({"text": "hi", "poster_sha256": "not-a-hash"})


def test_every_documented_model_is_exported() -> None:
    for model in (*schemas.REQUEST_MODELS, *schemas.RESPONSE_MODELS):
        assert model.__name__ in schemas.__all__ or model.__name__ in {"ErrorResponse"}


@pytest.mark.parametrize("bad", ["a\x00b", "a\ud800b"])
def test_text_that_cannot_be_stored_is_rejected_anywhere_in_a_request(bad: str) -> None:
    # Postgres cannot hold a NUL, and an unpaired surrogate is not valid UTF-8.
    bodies: list[tuple[type[BaseModel], dict[str, Any]]] = [
        (EventIn, {**EVENT, "venue": bad}),
        (CampaignCreateRequest, {"event": EVENT, "options": {"brand_voice_examples": [bad]}}),
        (EventChangeRequest, {"delivery_id": bad, "type": "sold_out"}),
        (schemas.EditContentRequest, {"content": {"json_ld": {"name": [bad]}}}),
        (schemas.EditContentRequest, {"content": {"json_ld": {bad: 1}}}),
        (schemas.ProposalAcceptRequest, {"content": {"text": bad}}),
        (schemas.ProposalRejectRequest, {"reason": bad}),
    ]
    for model, body in bodies:
        with pytest.raises(ValidationError) as raised:
            model.model_validate(body)
        # The error never echoes the text it refused.
        assert bad not in str(raised.value.errors(include_input=False))


def test_ordinary_unicode_text_is_accepted() -> None:
    event = EventIn.model_validate({**EVENT, "title": "Café \U0001f3b7 night\n\ttonight"})
    assert event.title == "Café \U0001f3b7 night\n\ttonight"


@pytest.mark.parametrize(
    "url", ["https://host.test/tickets/1", "http://host.test/t?a=1&b=2", "https://host.test/é"]
)
def test_a_ticket_address_is_a_web_address(url: str) -> None:
    assert EventIn.model_validate({**EVENT, "ticketUrl": url}).payload()["ticketUrl"] == url


@pytest.mark.parametrize(
    "url",
    [
        "",
        "host.test/tickets",
        "javascript:alert(1)",
        "mailto:box@host.test",
        "https://host.test/a b",
        "https://host.test/\n",
        " https://host.test/",
        "https://" + "x" * 512,
    ],
)
def test_a_ticket_address_that_is_not_a_web_address_is_refused(url: str) -> None:
    with pytest.raises(ValidationError):
        EventIn.model_validate({**EVENT, "ticketUrl": url})


def test_an_event_needs_no_ticket_address() -> None:
    assert EventIn.model_validate(EVENT).payload()["ticketUrl"] is None


_LANDING = {
    "meta_title": "Jazz",
    "meta_description": "An evening",
    "body_html": "<p>Hi</p>",
    "json_ld": {"@type": "Event"},
    "poster_sha256": None,
}


def test_landing_content_of_template_version_1_has_no_facts_key() -> None:
    # It was stored and hashed before `facts` was a field: the stored form does not change.
    content = {**_LANDING, "template_version": "1"}
    assert content_model("landing", None).model_validate(content).model_dump(mode="json") == content


def test_landing_facts_are_validated() -> None:
    model = content_model("landing", None)
    facts = {
        "event_date": "2026-08-01T20:00:00+02:00",
        "venue": "The Courtyard",
        "price": None,
        "ticket_url": "https://host.test/t",
    }
    content = {**_LANDING, "template_version": "2", "facts": facts}
    assert model.model_validate(content).model_dump(mode="json") == content
    for bad in (
        {"ticket_url": "javascript:alert(1)"},
        {"event_date": "2026-08-01T20:00:00"},
        {"event_date": "next week"},
        {"email": "a@b.test"},
    ):
        with pytest.raises(ValidationError):
            model.model_validate({**content, "facts": {**facts, **bad}})
