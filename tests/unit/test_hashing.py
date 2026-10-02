"""Canonical JSON and the content hash (architecture §5)."""

import hashlib

import pytest

from promotor.hashing import canonical_json, content_hash, normalise, sha256_hex


def test_canonical_form_sorts_keys_and_drops_whitespace() -> None:
    assert canonical_json({"b": 1, "a": {"d": [1, 2], "c": None}}) == (
        b'{"a":{"c":null,"d":[1,2]},"b":1}'
    )


def test_canonical_form_is_utf8_not_ascii_escaped() -> None:
    assert canonical_json({"text": "café €12"}) == '{"text":"café €12"}'.encode()


def test_strings_are_nfc_normalised() -> None:
    composed = "café"
    decomposed = "café"
    assert composed != decomposed
    assert canonical_json({"text": decomposed}) == canonical_json({"text": composed})
    assert content_hash({"text": decomposed}) == content_hash({"text": composed})


def test_keys_are_nfc_normalised_and_collisions_rejected() -> None:
    assert normalise({"café": 1}) == {"café": 1}
    with pytest.raises(ValueError, match="duplicate key"):
        normalise({"café": 1, "café": 2})


def test_hash_is_sha256_of_the_canonical_form() -> None:
    content = {"subject": "Hello", "body_html": "<p>Hi</p>"}
    expected = hashlib.sha256(b'{"body_html":"<p>Hi</p>","subject":"Hello"}').hexdigest()
    assert content_hash(content) == expected


def test_hash_ignores_key_order_but_not_values() -> None:
    assert content_hash({"a": 1, "b": 2}) == content_hash({"b": 2, "a": 1})
    assert content_hash({"text": "Hello"}) != content_hash({"text": "Hello "})
    assert content_hash({"text": "1"}) != content_hash({"text": 1})


def test_nested_structures_are_normalised() -> None:
    assert normalise({"a": [{"b": "é"}], "t": ("x",)}) == {"a": [{"b": "é"}], "t": ["x"]}


@pytest.mark.parametrize("bad", [{"a": float("nan")}, {"a": float("inf")}])
def test_non_finite_numbers_are_rejected(bad: dict[str, float]) -> None:
    with pytest.raises(ValueError):
        canonical_json(bad)


def test_unserialisable_values_are_rejected() -> None:
    with pytest.raises(TypeError):
        canonical_json({"a": object()})
    with pytest.raises(TypeError):
        normalise({1: "a"})


def test_sha256_hex_of_bytes() -> None:
    assert sha256_hex(b"poster") == hashlib.sha256(b"poster").hexdigest()
