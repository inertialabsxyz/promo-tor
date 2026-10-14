"""EV-10 — No recipient PII.

No recipient personal data is accepted or stored (D5, NFR-4). The email audience stays with the
host and the email provider: promo-tor is given a provider list ID and nothing else. Metrics
intake adds its own module in Phase A.7 (`test_ev10_metrics.py`).
"""

import re
from typing import Any, get_args

import httpx
import pytest
from pydantic import BaseModel, ValidationError
from sqlalchemy import func, select, text
from tests.conftest import SignedPost
from tests.helpers import Org, find_item

from promotor import schemas
from promotor.channels.base import PublishRequest
from promotor.db.models import Base, Campaign, Event
from promotor.runtime import Runtime
from promotor.schemas import content as content_schemas

RECIPIENT = "maria.rossi@example.org"

# Names a field or column for a recipient's personal data would have. `email_list_id` (a
# provider ID), `from_address` (the organisation's own sender) and the `email` item kind are not
# recipient data and do not match.
PII_NAME = re.compile(
    r"recipient|subscriber|attendee|audience_member|customer|buyer|purchaser|contact"
    r"|first_?name|last_?name|full_?name|surname|phone|mobile|postal|postcode|street|birth"
    r"|e_?mail_?address|^e_?mails?$|^to$|^cc$|^bcc$|^address(es)?$|^names?$",
    re.IGNORECASE,
)


def _models() -> list[type[BaseModel]]:
    found: list[type[BaseModel]] = []

    def walk(model: type[BaseModel]) -> None:
        if model in found:
            return
        found.append(model)
        for field in model.model_fields.values():
            for candidate in (field.annotation, *get_args(field.annotation)):
                for nested in (candidate, *get_args(candidate)):
                    if isinstance(nested, type) and issubclass(nested, BaseModel):
                        walk(nested)

    for model in (*schemas.REQUEST_MODELS, *schemas.RESPONSE_MODELS):
        walk(model)
    for name in dir(content_schemas):
        member = getattr(content_schemas, name)
        if isinstance(member, type) and issubclass(member, BaseModel) and member is not BaseModel:
            walk(member)
    return found


async def _stored_text(rt: Runtime) -> str:
    """Every row of every table, as text."""
    dump = []
    async with rt.sessionmaker() as session:
        for table in Base.metadata.sorted_tables:
            rows = await session.execute(text(f'SELECT * FROM "{table.name}"'))
            dump.extend(str(tuple(row)) for row in rows)
    return "\n".join(dump)


async def _count(rt: Runtime, model: Any) -> int:
    async with rt.sessionmaker() as session:
        return int(await session.scalar(select(func.count()).select_from(model)) or 0)


# --- Nothing is accepted ---------------------------------------------------------------------


@pytest.mark.parametrize(
    "extra",
    [
        {"recipients": [RECIPIENT]},
        {"audience": [{"name": "Maria Rossi", "email": RECIPIENT}]},
        {"to": RECIPIENT},
        {"email_list_id": RECIPIENT},
        {"email_list_id": [RECIPIENT]},
        {"email_list_id": "Maria Rossi <maria>"},
        {"options": {"recipients": [RECIPIENT]}},
    ],
)
async def test_a_campaign_request_carrying_recipient_data_is_rejected_and_nothing_is_stored(
    client: httpx.AsyncClient, org: Org, rt: Runtime, event: dict[str, Any], extra: dict[str, Any]
) -> None:
    response = await client.post(
        "/v1/campaigns", json={"event": event, **extra}, headers=org.headers
    )
    assert response.status_code == 400
    assert response.json()["error"] == "validation_error"
    # The rejection does not echo the data back, and nothing reached the database.
    assert RECIPIENT not in response.text
    assert await _count(rt, Campaign) == 0
    assert await _count(rt, Event) == 0
    assert RECIPIENT not in await _stored_text(rt)


@pytest.mark.parametrize(
    "extra", [{"attendees": [RECIPIENT]}, {"organiserEmail": RECIPIENT}, {"guestList": []}]
)
async def test_an_event_carrying_people_is_rejected(
    client: httpx.AsyncClient, org: Org, rt: Runtime, event: dict[str, Any], extra: dict[str, Any]
) -> None:
    response = await client.post(
        "/v1/campaigns", json={"event": {**event, **extra}}, headers=org.headers
    )
    assert response.status_code == 400
    assert await _count(rt, Event) == 0


async def test_an_event_change_carrying_recipient_data_is_rejected(
    signed_post: SignedPost,
    client: httpx.AsyncClient,
    org: Org,
    rt: Runtime,
    campaign: dict[str, Any],
    event: dict[str, Any],
) -> None:
    for body in (
        {"delivery_id": "d-1", "type": "sold_out", "buyers": [RECIPIENT]},
        {"delivery_id": "d-2", "type": "updated", "event": {**event, "attendees": [RECIPIENT]}},
    ):
        response = await signed_post("/v1/events/evt-1001/changes", body)
        assert response.status_code == 400
    after = (await client.get(f"/v1/campaigns/{campaign['id']}", headers=org.headers)).json()
    assert after["event_status"] == "active"
    assert RECIPIENT not in await _stored_text(rt)


async def test_item_content_cannot_carry_recipients(
    client: httpx.AsyncClient, org: Org, rt: Runtime, campaign: dict[str, Any]
) -> None:
    email = find_item(campaign, "email")
    response = await client.put(
        f"/v1/items/{email['id']}/content",
        json={"content": {"subject": "Hi", "body_html": "<p>Hi</p>", "to": [RECIPIENT]}},
        headers=org.headers,
    )
    assert response.status_code == 400
    assert RECIPIENT not in await _stored_text(rt)


async def test_a_sales_report_is_aggregate_counts_only(signed_post: SignedPost, org: Org) -> None:
    body = {"tickets_sold": 40, "capacity": 100, "as_of": "2026-10-02T09:00:00Z"}
    for extra in ({"buyers": [RECIPIENT]}, {"last_purchaser": "Maria Rossi"}):
        response = await signed_post("/v1/events/evt-1001/sales", {**body, **extra})
        assert response.status_code == 400
    with pytest.raises(ValidationError):
        schemas.SalesSnapshotRequest.model_validate({**body, "tickets_sold": [RECIPIENT]})


# --- Nothing has a place to be stored --------------------------------------------------------


def test_every_request_model_rejects_unknown_fields() -> None:
    for model in schemas.REQUEST_MODELS:
        assert model.model_config.get("extra") == "forbid", model.__name__
        with pytest.raises(ValidationError):
            model.model_validate({"recipients": [RECIPIENT]})


def test_no_model_has_a_field_for_recipient_personal_data() -> None:
    models = _models()
    assert len(models) > 30
    for model in models:
        for name in model.model_fields:
            assert not PII_NAME.search(name), f"{model.__name__}.{name}"


def test_no_table_has_a_column_for_recipient_personal_data() -> None:
    assert len(Base.metadata.tables) == 20
    for table in Base.metadata.tables.values():
        assert not PII_NAME.search(table.name), table.name
        for column in table.columns:
            # `organisations.name` is the centre's own name, not a person's.
            if (table.name, column.name) == ("organisations", "name"):
                continue
            assert not PII_NAME.search(column.name), f"{table.name}.{column.name}"


def test_what_a_channel_is_handed_names_a_list_never_a_recipient() -> None:
    fields = set(PublishRequest.__dataclass_fields__)
    assert "email_list_id" in fields
    assert not [name for name in fields if PII_NAME.search(name)]


def test_the_pii_name_check_catches_what_it_should() -> None:
    caught = (
        "recipients recipient_email to email email_address first_name lastName phone "
        "subscriber_id attendees address name"
    )
    allowed = (
        "email_list_id from_address host_event_ref actor_ref account_ref template_id "
        "public_url meta_title event_type tickets_sold"
    )
    for name in caught.split():
        assert PII_NAME.search(name), name
    for name in allowed.split():
        assert not PII_NAME.search(name), name


async def test_a_campaign_stores_the_list_id_and_no_audience(
    rt: Runtime, campaign: dict[str, Any]
) -> None:
    assert campaign["email_list_id"] == "aud_123"
    async with rt.sessionmaker() as session:
        [row] = (await session.scalars(select(Campaign))).all()
    assert row.email_list_id == "aud_123"
    assert "@" not in (row.email_list_id or "")
