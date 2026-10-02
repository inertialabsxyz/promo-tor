"""The poster's JPEG derivative (architecture §12; FR-9)."""

import io

from PIL import Image

from promotor.hosting import poster

SHA = "ab" * 32


def _png(mode: str, colour: tuple[int, ...], size: tuple[int, int] = (40, 50)) -> bytes:
    out = io.BytesIO()
    Image.new(mode, size, colour).save(out, format="PNG")
    return out.getvalue()


def test_the_derivative_is_a_baseline_rgb_jpeg_of_the_same_size() -> None:
    jpeg = poster.to_jpeg(_png("RGB", (200, 30, 30)))
    with Image.open(io.BytesIO(jpeg)) as image:
        assert image.format == "JPEG"
        assert image.mode == "RGB"
        assert image.size == (40, 50)
        assert not image.info.get("progressive")
        red, green, blue = image.getpixel((20, 25))
    assert abs(red - 200) <= 4 and abs(green - 30) <= 4 and abs(blue - 30) <= 4


def test_the_same_poster_always_gives_the_same_jpeg_bytes() -> None:
    png = _png("RGB", (10, 120, 240))
    assert poster.to_jpeg(png) == poster.to_jpeg(png)


def test_the_quality_is_fixed() -> None:
    png = _png("RGB", (10, 120, 240))
    with Image.open(io.BytesIO(png)) as image:
        expected = io.BytesIO()
        image.save(expected, format="JPEG", quality=90)
    assert poster.JPEG_QUALITY == 90
    assert poster.to_jpeg(png) == expected.getvalue()


def test_transparency_is_flattened_onto_white() -> None:
    jpeg = poster.to_jpeg(_png("RGBA", (0, 0, 0, 0)))
    with Image.open(io.BytesIO(jpeg)) as image:
        assert image.mode == "RGB"
        assert all(channel >= 250 for channel in image.getpixel((5, 5)))


def test_a_palette_png_converts_too() -> None:
    out = io.BytesIO()
    Image.new("RGB", (8, 8), (0, 200, 0)).convert("P").save(out, format="PNG")
    with Image.open(io.BytesIO(poster.to_jpeg(out.getvalue()))) as image:
        assert image.format == "JPEG" and image.mode == "RGB"


def test_a_jpeg_poster_is_re_encoded_at_the_fixed_quality() -> None:
    out = io.BytesIO()
    Image.new("RGB", (8, 8), (0, 0, 200)).save(out, format="JPEG", quality=100)
    with Image.open(io.BytesIO(poster.to_jpeg(out.getvalue()))) as image:
        assert image.format == "JPEG" and image.size == (8, 8)


def test_poster_keys_hold_the_hash_of_the_stored_poster() -> None:
    assert poster.png_key(SHA) == f"posters/{SHA}.png"
    assert poster.jpeg_key(SHA) == f"posters/{SHA}.jpg"
