"""A fake promo-kit, served through `httpx.MockTransport`. The real one is never called.

It answers `POST /promokit` and `POST /promokit/regenerate` with the shapes in promo-kit's
architecture §5, records every request, and can be told to fail one asset, reject the event, or
be unreachable.

It also refuses what promo-kit refuses: a request without a valid key is a `401`, and one outside
the published request contract (§5, and the input bounds of its §10) is the structured `400`. So
a client that drifts from the contract fails here, not first against the real service.
"""

import base64
import json
import struct
import zlib
from typing import Any

import httpx

BASE_URL = "https://promokit.test"
API_KEY = "pk-test-0123456789abcdef"  # made up
KIT_VARIANTS = ("announce", "mid", "lastcall")

# promo-kit's request contract (its `schemas.py` and the defaults of its `Settings`).
ASSETS = ("social", "poster", "landing", "email")
SUPPORTED_PLATFORMS = ("instagram", "x")
MAX_TITLE_CHARS = 300
MAX_DESCRIPTION_CHARS = 5000
MAX_SHORT_FIELD_CHARS = 512
MAX_HINT_CHARS = 500
MAX_BRAND_VOICE_EXAMPLES = 10
MAX_BRAND_VOICE_CHARS = 5000
MAX_PLATFORMS = 2
_SHORT_FIELDS = ("imageUrl", "category", "eventDate", "venue", "price")


def contract_violations(path: str, body: Any) -> list[dict[str, Any]]:
    """Why promo-kit would refuse this request body, as the `details` of its `400`. An empty
    list means the body is inside the contract."""
    found: list[dict[str, Any]] = []

    def refuse(message: str, *location: str | int) -> None:
        found.append({"loc": ["body", *location], "msg": message})

    def text(value: Any, limit: int, *location: str | int) -> None:
        if not isinstance(value, str):
            refuse("Input should be a valid string", *location)
        elif len(value) > limit:
            refuse(f"String should have at most {limit} characters", *location)

    if not isinstance(body, dict):
        return [{"loc": ["body"], "msg": "Input should be a valid dictionary"}]
    if path == "/promokit/regenerate" and body.get("asset") not in ASSETS:
        refuse("Input should be 'social', 'poster', 'landing' or 'email'", "asset")

    event = body.get("event")
    if not isinstance(event, dict):
        refuse("Field required", "event")
    else:
        for name, limit in (("title", MAX_TITLE_CHARS), ("description", MAX_DESCRIPTION_CHARS)):
            if name not in event:
                refuse("Field required", "event", name)
            else:
                text(event[name], limit, "event", name)
        for name in _SHORT_FIELDS:
            if event.get(name) is not None:
                text(event[name], MAX_SHORT_FIELD_CHARS, "event", name)

    options = body.get("options", {})
    if not isinstance(options, dict):
        refuse("Input should be a valid dictionary", "options")
        return found
    platforms = options.get("platforms", [])
    if not isinstance(platforms, list) or len(platforms) > MAX_PLATFORMS:
        refuse(f"List should have at most {MAX_PLATFORMS} items", "options", "platforms")
    elif any(name not in SUPPORTED_PLATFORMS for name in platforms):
        refuse("Value error, unsupported platform(s)", "options", "platforms")
    examples = options.get("brandVoiceExamples", [])
    if not isinstance(examples, list) or len(examples) > MAX_BRAND_VOICE_EXAMPLES:
        refuse(
            f"List should have at most {MAX_BRAND_VOICE_EXAMPLES} items",
            "options",
            "brandVoiceExamples",
        )
    else:
        for index, example in enumerate(examples):
            text(example, MAX_BRAND_VOICE_CHARS, "options", "brandVoiceExamples", index)
    if path == "/promokit/regenerate" and options.get("tweakHint") is not None:
        text(options["tweakHint"], MAX_HINT_CHARS, "options", "tweakHint")
    return found


def png_bytes(seed: int = 0) -> bytes:
    """A valid 1x1 PNG whose pixel (and so whose hash) depends on `seed`."""

    def chunk(kind: bytes, data: bytes) -> bytes:
        body = kind + data
        return struct.pack(">I", len(data)) + body + struct.pack(">I", zlib.crc32(body))

    pixel = bytes([seed % 256, (seed // 256) % 256, 128])
    return (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", struct.pack(">IIBBBBB", 1, 1, 8, 2, 0, 0, 0))
        + chunk(b"IDAT", zlib.compress(b"\x00" + pixel))
        + chunk(b"IEND", b"")
    )


def data_url(data: bytes, content_type: str = "image/png") -> str:
    return f"data:{content_type};base64," + base64.b64encode(data).decode("ascii")


class FakePromoKit:
    def __init__(self) -> None:
        self.requests: list[tuple[str, dict[str, Any]]] = []
        # Asset name -> error message: that asset comes back with status "error".
        self.asset_errors: dict[str, str] = {}
        self.unreachable = False
        self.reject_with: dict[str, Any] | None = None
        self.status_code: int | None = None
        # Serve the poster from an https URL instead of promo-kit's inline data URL.
        self.poster_over_http = False
        self.poster_download_fails = False
        self.generation = 0

    # --- what it would generate ---

    def poster_png(self, generation: int | None = None) -> bytes:
        return png_bytes(self.generation if generation is None else generation)

    def social_text(self, variant: str, platform: str, hint: str | None = None) -> str:
        suffix = f" [{hint}]" if hint else ""
        return f"{variant} post for {platform} (v{self.generation}){suffix}"

    def _asset(self, name: str, event: dict[str, Any], options: dict[str, Any]) -> dict[str, Any]:
        if name in self.asset_errors:
            return {"status": "error", "message": self.asset_errors[name]}
        hint = options.get("tweakHint")
        title = event["title"]
        if name == "social":
            platforms = options.get("platforms", list(SUPPORTED_PLATFORMS))
            return {
                "status": "ok",
                "variants": [
                    {"variant": v, "platform": p, "text": self.social_text(v, p, hint)}
                    for p in platforms
                    for v in KIT_VARIANTS
                ],
            }
        if name == "poster":
            url = (
                f"{BASE_URL}/posters/{self.generation}.png"
                if self.poster_over_http
                else data_url(self.poster_png())
            )
            return {"status": "ok", "imageUrl": url, "templateId": "default"}
        if name == "landing":
            return {
                "status": "ok",
                "metaTitle": f"{title} (v{self.generation})",
                "metaDescription": f"All about {title}",
                "bodyHtml": f"<p>{event['description']}</p>",
                "jsonLd": {"@context": "https://schema.org", "@type": "Event", "name": title},
            }
        return {
            "status": "ok",
            "subject": f"{title} (v{self.generation})" + (f" [{hint}]" if hint else ""),
            "bodyHtml": f"<p>{event['description']}</p><p>{{{{unsubscribe}}}}</p>",
        }

    # --- the transport handler ---

    def handle(self, request: httpx.Request) -> httpx.Response:
        if self.unreachable:
            raise httpx.ConnectError("promo-kit is down", request=request)
        if request.method == "GET" and request.url.path.startswith("/posters/"):
            if self.poster_download_fails:
                return httpx.Response(500)
            generation = int(request.url.path.rsplit("/", 1)[1].removesuffix(".png"))
            return httpx.Response(
                200, content=self.poster_png(generation), headers={"content-type": "image/png"}
            )
        if request.headers.get("authorization") != f"Bearer {API_KEY}":
            return httpx.Response(401, json={"detail": "Invalid or missing API key"})
        body = json.loads(request.content)
        self.requests.append((request.url.path, body))
        if self.status_code is not None:
            return httpx.Response(self.status_code, json={"error": "upstream"})
        if self.reject_with is not None:
            return httpx.Response(400, json=self.reject_with)
        if request.url.path not in ("/promokit", "/promokit/regenerate"):
            return httpx.Response(404, json={"detail": "Not Found"})
        violations = contract_violations(request.url.path, body)
        if violations:
            return httpx.Response(400, json={"error": "validation_error", "details": violations})
        self.generation += 1
        event, options = body["event"], body.get("options", {})
        if request.url.path == "/promokit":
            assets = {
                name: self._asset(name, event, options)
                for name in ("social", "poster", "landing", "email")
            }
            return httpx.Response(
                200, json={"generatedAt": "2026-10-02T09:00:00Z", "assets": assets}
            )
        if request.url.path == "/promokit/regenerate":
            return httpx.Response(200, json=self._asset(body["asset"], event, options))
        return httpx.Response(404)
