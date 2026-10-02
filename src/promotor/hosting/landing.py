"""Landing page rendering (architecture §12; FR-8). Owner: Phase A.3."""

from collections.abc import Mapping
from typing import Any

# Part of a landing item's content, so the approved hash fixes the rendered output (§12).
# Campaign creation stamps new landing content with this value.
TEMPLATE_VERSION = "1"


# Phase A.3 stub — owner implements
def render_landing(content: Mapping[str, Any], *, poster_url: str | None) -> str:
    """Render landing content to static HTML with the template named by `template_version`."""
    raise NotImplementedError("Phase A.3")


# Phase A.3 stub — owner implements
def landing_key(event: Mapping[str, Any], campaign_id: str) -> str:
    """The object key of a campaign's landing page: `events/<slug>-<short id>/index.html`."""
    raise NotImplementedError("Phase A.3")
