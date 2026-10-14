"""Item content shapes (architecture §5). Frozen.

Content is stored as a JSON object whose shape depends on the item. These models validate it at
the API boundary and whenever a version is created; the stored form is `model_dump(mode="json")`.
"""

from collections.abc import Mapping
from typing import Annotated, Any

from pydantic import (
    BaseModel,
    ConfigDict,
    SerializerFunctionWrapHandler,
    StringConstraints,
    model_serializer,
)

from promotor.schemas.common import AwareDatetimeField, WebUrl
from promotor.schemas.enums import ItemKind, Locale, Platform

Sha256 = Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{64}$")]
_Text = Annotated[str, StringConstraints(min_length=1, max_length=20_000)]
_Html = Annotated[str, StringConstraints(min_length=1, max_length=500_000)]
_Line = Annotated[str, StringConstraints(min_length=1, max_length=1_000)]


class _Content(BaseModel):
    model_config = ConfigDict(extra="forbid")


class XPostContent(_Content):
    text: _Text


class InstagramPostContent(_Content):
    text: _Text
    # None until the campaign has a poster (architecture §5: the hash covers the image).
    poster_sha256: Sha256 | None = None


class EmailContent(_Content):
    subject: _Line
    body_html: _Html


class LandingFacts(_Content):
    """The event facts that the landing template writes (architecture §5, §12)."""

    event_date: AwareDatetimeField | None = None
    venue: _Line | None = None
    price: _Line | None = None
    ticket_url: WebUrl | None = None


class LandingContent(_Content):
    meta_title: _Line
    meta_description: _Line
    body_html: _Html
    json_ld: dict[str, Any]
    poster_sha256: Sha256 | None = None
    template_version: Annotated[str, StringConstraints(min_length=1, max_length=50)]
    # None for template version 1, whose page shows no facts.
    facts: LandingFacts | None = None
    # The language of the page's fixed text. None before template version 3, whose pages are
    # English (architecture §5, §12).
    locale: Locale | None = None

    @model_serializer(mode="wrap")
    def _without_absent_fields(self, handler: SerializerFunctionWrapHandler) -> dict[str, Any]:
        # Content of an older template version was stored and hashed before `facts` or `locale`
        # was a field: it keeps the form it had, so an unchanged edit of it is still no change.
        data: dict[str, Any] = handler(self)
        for name in ("facts", "locale"):
            if data.get(name) is None:
                data.pop(name, None)
        return data


class PosterContent(_Content):
    sha256: Sha256
    content_type: Annotated[str, StringConstraints(min_length=1, max_length=100)]
    template_id: Annotated[str, StringConstraints(max_length=200)] | None = None


# What staff may change through `PUT /items/{id}/content`. `poster_sha256`,
# `template_version`, `facts` and `locale` are set by promo-tor, never by the caller.
class XPostEdit(_Content):
    text: _Text


class InstagramPostEdit(_Content):
    text: _Text


class EmailEdit(_Content):
    subject: _Line
    body_html: _Html


class LandingEdit(_Content):
    meta_title: _Line
    meta_description: _Line
    body_html: _Html
    json_ld: dict[str, Any]


ItemContent = Mapping[str, Any]


def content_model(kind: str, platform: str | None) -> type[BaseModel]:
    """The model that validates the stored content of an item of this kind."""
    if kind == ItemKind.SOCIAL:
        return InstagramPostContent if platform == Platform.INSTAGRAM else XPostContent
    if kind == ItemKind.EMAIL:
        return EmailContent
    if kind == ItemKind.LANDING:
        return LandingContent
    if kind == ItemKind.POSTER:
        return PosterContent
    raise ValueError(f"unknown item kind: {kind}")


def edit_model(kind: str, platform: str | None) -> type[BaseModel] | None:
    """The model that validates an edit to an item of this kind; None if it cannot be edited."""
    if kind == ItemKind.SOCIAL:
        return InstagramPostEdit if platform == Platform.INSTAGRAM else XPostEdit
    if kind == ItemKind.EMAIL:
        return EmailEdit
    if kind == ItemKind.LANDING:
        return LandingEdit
    return None


def uses_poster(kind: str, platform: str | None) -> bool:
    """True for items whose content carries `poster_sha256` (architecture §5)."""
    return kind == ItemKind.LANDING or (kind == ItemKind.SOCIAL and platform == Platform.INSTAGRAM)
