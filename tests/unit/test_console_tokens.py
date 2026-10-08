"""The design tokens of the console: the "Harbour" admin design.

The token file, the Inter font file and its licence are copies of files of the efimera-ticket
repository (`github.com/inertialabsxyz/efimera-ticket`):

    src/styles/admin/tokens.css
    src/styles/admin/fonts/inter-latin-wght-normal.woff2
    src/styles/admin/fonts/OFL.txt

They were copied from commit 2915302363733eee314ead0dcbea0ed0e5a502a3 (the last change of the
three files; the branch `staging` was at 30f383e4e7f6f78747c738c93a18c27d5f25168c).

The copies are byte for byte. Do not edit a copy. To change a value, change the guidelines and
the token file in efimera-ticket first (`planning/admin-design-guidelines.md`, "The token
file"), copy the file again, then record the new checksum and the new commit here and in
`docs/promo-tor-architecture.md` §20.7.
"""

import hashlib
import re
from pathlib import Path

import pytest

from promotor.console import app

FONTS = app.STATIC / "fonts"

# The SHA-256 of each file at the commit above.
CHECKSUMS = {
    app.STATIC / "tokens.css": "12820ec5aaf0731a507d4306d71da7878aa25e72e4bfaeb8fa78f7b798ae2f08",
    FONTS / "inter-latin-wght-normal.woff2": (
        "3100e775e8616cd2611beecfa23a4263d7037586789b43f035236a2e6fbd4c62"
    ),
    FONTS / "OFL.txt": "3b0a5fca3d17942cde889069889dedbbbd075e9b599968c82a95f4d944e9b345",
}

_TOKEN = re.compile(r"(--[a-z0-9-]+):\s*(#[0-9a-f]{6});")
_DARK = "@media (prefers-color-scheme: dark)"

# Text on its background: 4.5:1 or more (WCAG 2.2, 1.4.3). These are the pairs that
# `static/styles.css` uses.
TEXT_PAIRS = (
    ("--text", "--bg"), ("--text", "--surface"), ("--text", "--surface-2"),
    ("--soft", "--bg"), ("--soft", "--surface"), ("--soft", "--surface-2"),
    ("--on-accent", "--accent"), ("--accent-text", "--bg"), ("--accent-text", "--surface"),
    ("--accent-text", "--tint"), ("--nav-text", "--nav-bg"), ("--nav-soft", "--nav-bg"),
    ("--nav-on-text", "--nav-on-bg"), ("--ok", "--ok-bg"), ("--warn", "--warn-bg"),
    ("--bad", "--bad-bg"), ("--info", "--info-bg"), ("--bad", "--surface"),
    ("--on-bad", "--bad-fill"), ("--text", "--warn-bg"), ("--text", "--ok-bg"),
    ("--text", "--bad-bg"), ("--text", "--info-bg"),
)  # fmt: skip
# The border of a control and the focus ring: 3:1 or more (WCAG 2.2, 1.4.11).
CONTROL_PAIRS = (
    ("--soft", "--surface"), ("--soft", "--bg"), ("--accent", "--bg"), ("--accent", "--surface"),
    ("--accent", "--surface-2"), ("--bad", "--surface"), ("--bad-fill", "--surface"),
)  # fmt: skip


@pytest.mark.parametrize("path", CHECKSUMS, ids=lambda path: path.name)
def test_a_copied_file_is_the_same_as_the_file_of_efimera_ticket(path: Path) -> None:
    found = hashlib.sha256(path.read_bytes()).hexdigest()
    assert found == CHECKSUMS[path], (
        f"{path.name} is not the file that was copied from efimera-ticket. Do not edit the "
        "copy: copy the file again, then record its checksum and its commit in this module."
    )


def test_the_licence_is_next_to_the_font_file() -> None:
    assert {path.name for path in FONTS.iterdir()} == {"inter-latin-wght-normal.woff2", "OFL.txt"}
    assert "SIL OPEN FONT LICENSE" in (FONTS / "OFL.txt").read_text().upper()


def _themes() -> dict[str, dict[str, str]]:
    """The colour tokens of the light and of the dark theme."""
    light, dark = (app.STATIC / "tokens.css").read_text().split(_DARK)
    tokens = {"light": dict(_TOKEN.findall(light))}
    # A token that the dark block does not give keeps its light value.
    tokens["dark"] = {**tokens["light"], **dict(_TOKEN.findall(dark))}
    return tokens


def _luminance(colour: str) -> float:
    def channel(value: int) -> float:
        part = value / 255
        return part / 12.92 if part <= 0.03928 else ((part + 0.055) / 1.055) ** 2.4

    red, green, blue = (int(colour[index : index + 2], 16) for index in (1, 3, 5))
    return 0.2126 * channel(red) + 0.7152 * channel(green) + 0.0722 * channel(blue)


def _contrast(first: str, second: str) -> float:
    lighter, darker = sorted((_luminance(first), _luminance(second)), reverse=True)
    return (lighter + 0.05) / (darker + 0.05)


@pytest.mark.parametrize("theme", ["light", "dark"])
def test_each_pair_of_tokens_that_the_console_uses_has_sufficient_contrast(theme: str) -> None:
    tokens = _themes()[theme]
    assert len(tokens) >= 26
    for pairs, minimum in ((TEXT_PAIRS, 4.5), (CONTROL_PAIRS, 3.0)):
        for front, back in pairs:
            ratio = _contrast(tokens[front], tokens[back])
            assert ratio >= minimum, f"{theme}: {front} on {back} is {ratio:.2f}, below {minimum}"


def test_the_two_themes_follow_the_device_and_there_is_no_other_theme() -> None:
    sheet = (app.STATIC / "tokens.css").read_text()
    assert sheet.count(_DARK) == 1 and "data-theme" not in sheet
    assert sheet.count(".admin-theme {") == 2


def test_no_text_of_the_style_sheet_is_smaller_than_13_px() -> None:
    sheet = (app.STATIC / "styles.css").read_text()
    # Each size is a part of the 16 px of the page, or a number of pixels.
    sizes = re.findall(r"font-size:\s*([0-9.]+)(em|px);", sheet)
    assert len(sizes) >= 15
    for number, unit in sizes:
        pixels = float(number) * (16 if unit == "em" else 1)
        assert pixels >= 13, f"font-size: {number}{unit}"
    # A value (`code`, `pre`) is 0.87em. In a part that is 0.87em already, it is not made
    # smaller a second time: 0.87em of 0.87em is 12.1 px.
    nested = sheet[sheet.index(".hint code,") :].split("}")[0]
    assert "details.tech code," in nested and "details.tech pre {" in nested
    assert "font-size: 1em;" in nested


def test_a_label_in_the_content_of_the_recipient_has_the_text_colour_of_the_canvas() -> None:
    # `GrayText` on `Canvas` is below 4.5:1 in some browsers (3.9:1 for #808080 on white).
    sheet = (app.STATIC / "styles.css").read_text()
    assert "GrayText" not in sheet.split("*/", 1)[1].replace("Not `GrayText`", "")
    rule = sheet[sheet.index(".landing-preview dl.facts dt {") :].split("}")[0]
    assert "color: CanvasText;" in rule
