"""The webhook signature in `signing.py` (architecture §8, §19 item 60)."""

import ast
import hashlib
import hmac
from datetime import UTC, datetime
from pathlib import Path

from promotor import auth, signing
from promotor.webhooks import outbound

NOW = datetime(2026, 10, 2, 9, 0, tzinfo=UTC)


def test_the_signature_format_and_value() -> None:
    header = signing.sign("s3cret", b'{"a":1}', NOW)
    timestamp = int(NOW.timestamp())
    expected = hmac.new(b"s3cret", f"{timestamp}.".encode() + b'{"a":1}', hashlib.sha256)
    assert header == f"t={timestamp},v1={expected.hexdigest()}"
    assert signing.SIGNATURE_HEADER == "X-Promotor-Signature"


def test_the_signature_changes_with_the_secret_the_body_and_the_time() -> None:
    base = signing.sign("s3cret", b"body", NOW)
    assert signing.sign("other", b"body", NOW) != base
    assert signing.sign("s3cret", b"body2", NOW) != base
    assert signing.sign("s3cret", b"body", NOW.replace(second=1)) != base
    assert signing.sign("s3cret", b"body", NOW) == base


def test_auth_exports_the_same_names_again() -> None:
    assert auth.sign is signing.sign
    assert auth.SIGNATURE_HEADER is signing.SIGNATURE_HEADER
    assert auth._signature is signing._signature
    # `webhooks/outbound.py` did not change: it gets the names from `auth`.
    assert outbound.sign is signing.sign
    assert outbound.SIGNATURE_HEADER is signing.SIGNATURE_HEADER


def test_the_api_accepts_a_signature_that_signing_made() -> None:
    header = signing.sign("s3cret", b"body", NOW)
    assert auth.verify_signature("s3cret", b"body", header, NOW, 300)
    assert not auth.verify_signature("s3cret", b"other", header, NOW, 300)


def test_signing_imports_only_the_standard_library() -> None:
    tree = ast.parse(Path(str(signing.__file__)).read_text())
    modules = {
        alias.name if isinstance(node, ast.Import) else node.module
        for node in ast.walk(tree)
        if isinstance(node, ast.Import | ast.ImportFrom)
        for alias in node.names
    }
    assert modules == {"hashlib", "hmac", "datetime"}
