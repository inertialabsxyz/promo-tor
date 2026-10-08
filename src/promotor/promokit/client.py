"""promo-kit HTTP client (architecture §9).

promo-kit's contract is in its own `docs/promo-kit-architecture.md` §5. promo-tor never generates
marketing copy itself: generation and regeneration go through this client.

- An unreachable promo-kit — or one that answers with anything unusable — is `PromoKitUnavailable`
  (a `502` to the caller); nothing is stored.
- A `400` from promo-kit means it rejected the event, so it is passed on as a `400`.
- A per-asset `status: "error"` is not an exception: the caller preserves it per asset (FR-1).
"""

import base64
import binascii
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Literal, TypeVar

import httpx
import structlog
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from promotor.api.errors import UpstreamUnavailable, ValidationFailed
from promotor.runtime import Runtime
from promotor.schemas.enums import AssetName

log = structlog.get_logger(__name__)

# promo-kit's poster is at most a few megabytes; refuse anything far beyond that.
MAX_POSTER_BYTES = 20_000_000
ALLOWED_POSTER_TYPES = ("image/png", "image/jpeg")
POSTER_DOWNLOAD_TIMEOUT_SECONDS = 30.0


class PromoKitUnavailable(UpstreamUnavailable):
    """`502`: promo-kit is unreachable or its response is unusable."""


class PromoKitRejected(ValidationFailed):
    """`400`: promo-kit rejected the request as invalid."""

    code = "promokit_rejected"


class PosterDownloadError(Exception):
    """The poster image could not be fetched or is not an acceptable image."""


# --- Response models (promo-kit architecture §5) ---------------------------------------------
# promo-kit is a trusted peer but a separate release: unknown fields are ignored rather than
# rejected, so an additive change there does not break promo-tor.


class _Asset(BaseModel):
    model_config = ConfigDict(extra="ignore")

    status: Literal["ok", "error"]
    message: str | None = None


class SocialVariant(BaseModel):
    model_config = ConfigDict(extra="ignore")

    variant: str
    platform: str
    text: str


class SocialAsset(_Asset):
    variants: list[SocialVariant] = Field(default_factory=list)


class PosterAsset(_Asset):
    imageUrl: str | None = None
    templateId: str | None = None


class LandingAsset(_Asset):
    metaTitle: str | None = None
    metaDescription: str | None = None
    bodyHtml: str | None = None
    jsonLd: dict[str, Any] | None = None


class EmailAsset(_Asset):
    subject: str | None = None
    bodyHtml: str | None = None


class Assets(BaseModel):
    model_config = ConfigDict(extra="ignore")

    social: SocialAsset
    poster: PosterAsset
    landing: LandingAsset
    email: EmailAsset


class PromoKit(BaseModel):
    model_config = ConfigDict(extra="ignore")

    generatedAt: str | None = None
    assets: Assets


AssetResult = SocialAsset | PosterAsset | LandingAsset | EmailAsset

_ASSET_MODELS: dict[AssetName, type[_Asset]] = {
    AssetName.SOCIAL: SocialAsset,
    AssetName.POSTER: PosterAsset,
    AssetName.LANDING: LandingAsset,
    AssetName.EMAIL: EmailAsset,
}

_ModelT = TypeVar("_ModelT", bound=BaseModel)


@dataclass(frozen=True)
class PosterImage:
    data: bytes
    content_type: str


class PromoKitClient:
    def __init__(
        self,
        http: httpx.AsyncClient,
        *,
        base_url: str,
        api_key: str | None,
        timeout_seconds: float,
    ) -> None:
        self._http = http
        self._base_url = base_url.rstrip("/")
        self._api_key = api_key
        self._timeout = timeout_seconds

    @classmethod
    def from_runtime(cls, rt: Runtime) -> "PromoKitClient":
        key = rt.settings.promokit_api_key
        return cls(
            rt.http,
            base_url=rt.settings.promokit_base_url,
            api_key=key.get_secret_value() if key else None,
            timeout_seconds=rt.settings.promokit_timeout_seconds,
        )

    async def generate(
        self,
        event: Mapping[str, Any],
        *,
        platforms: Sequence[str],
        brand_voice_examples: Sequence[str] = (),
    ) -> PromoKit:
        """`POST /promokit`: a full promo kit for the event."""
        body = {
            "event": _event_body(event),
            "options": {
                "platforms": list(platforms),
                "brandVoiceExamples": list(brand_voice_examples),
            },
        }
        return _parse(PromoKit, await self._post("/promokit", body))

    async def regenerate(
        self,
        asset: AssetName,
        event: Mapping[str, Any],
        *,
        tweak_hint: str | None = None,
        platforms: Sequence[str] = (),
        brand_voice_examples: Sequence[str] = (),
    ) -> AssetResult:
        """`POST /promokit/regenerate`: one asset again, optionally steered by a hint."""
        options: dict[str, Any] = {"brandVoiceExamples": list(brand_voice_examples)}
        if tweak_hint:
            options["tweakHint"] = tweak_hint
        if platforms:
            options["platforms"] = list(platforms)
        body = {"asset": asset.value, "event": _event_body(event), "options": options}
        payload = await self._post("/promokit/regenerate", body)
        result: AssetResult = _parse(_ASSET_MODELS[asset], payload)  # type: ignore[assignment]  # the model is chosen by `asset`, which mypy cannot follow
        return result

    async def fetch_poster(self, image_url: str) -> PosterImage:
        """The poster's bytes, from the `data:` or `https:` URL promo-kit returned."""
        if image_url.startswith("data:"):
            return _decode_data_url(image_url)
        try:
            response = await self._http.get(
                image_url, timeout=POSTER_DOWNLOAD_TIMEOUT_SECONDS, follow_redirects=False
            )
        except httpx.HTTPError as exc:
            raise PosterDownloadError(f"poster download failed: {type(exc).__name__}") from exc
        if not response.is_success:
            raise PosterDownloadError(f"poster download returned {response.status_code}")
        content_type = response.headers.get("content-type", "").split(";")[0].strip().lower()
        return _checked_poster(response.content, content_type)

    async def _post(self, path: str, body: Mapping[str, Any]) -> Any:
        headers = {"Authorization": f"Bearer {self._api_key}"} if self._api_key else {}
        try:
            response = await self._http.post(
                self._base_url + path, json=body, headers=headers, timeout=self._timeout
            )
        except httpx.HTTPError as exc:
            log.warning("promokit_unreachable", path=path, error=type(exc).__name__)
            raise PromoKitUnavailable(
                "promokit_unavailable", "promo-kit could not be reached"
            ) from exc
        if response.status_code == 400:
            raise PromoKitRejected(details=_safe_json(response))
        if not response.is_success:
            log.warning("promokit_error_status", path=path, status=response.status_code)
            raise PromoKitUnavailable(
                "promokit_unavailable", f"promo-kit responded {response.status_code}"
            )
        try:
            return response.json()
        except ValueError as exc:
            raise PromoKitUnavailable(
                "promokit_unavailable", "promo-kit returned a response that is not JSON"
            ) from exc


def _event_body(event: Mapping[str, Any]) -> dict[str, Any]:
    """The event as promo-kit accepts it, without unset optionals. promo-kit ignores a field it
    does not know, so `ticketUrl` is safe to send before promo-kit uses it (architecture §9)."""
    fields = (
        "title", "description", "imageUrl", "category", "eventDate", "venue", "price", "ticketUrl",
    )  # fmt: skip
    return {name: event[name] for name in fields if event.get(name) is not None}


def _parse(model: type[_ModelT], payload: Any) -> _ModelT:
    try:
        return model.model_validate(payload)
    except ValidationError as exc:
        raise PromoKitUnavailable(
            "promokit_unavailable", "promo-kit returned a response of an unexpected shape"
        ) from exc


def _safe_json(response: httpx.Response) -> Any:
    try:
        return response.json()
    except ValueError:
        return None


def _decode_data_url(url: str) -> PosterImage:
    header, separator, encoded = url.partition(",")
    if not separator or not header.endswith(";base64"):
        raise PosterDownloadError("poster data URL is not base64-encoded")
    content_type = header[len("data:") : -len(";base64")].strip().lower()
    try:
        data = base64.b64decode(encoded, validate=True)
    except (binascii.Error, ValueError) as exc:
        raise PosterDownloadError("poster data URL is not valid base64") from exc
    return _checked_poster(data, content_type)


def _checked_poster(data: bytes, content_type: str) -> PosterImage:
    if content_type not in ALLOWED_POSTER_TYPES:
        raise PosterDownloadError(f"poster has an unsupported content type: {content_type!r}")
    if not data:
        raise PosterDownloadError("poster is empty")
    if len(data) > MAX_POSTER_BYTES:
        raise PosterDownloadError("poster is too large")
    return PosterImage(data=data, content_type=content_type)
