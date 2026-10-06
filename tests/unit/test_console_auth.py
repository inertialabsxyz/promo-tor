"""The tester login: the name and the code, the session cookie and the form token
(architecture §20.2, §19 item 52)."""

import hashlib
import hmac

import pytest

from promotor.console.auth import (
    MIN_CODE_CHARS,
    MIN_SECRET_CHARS,
    AuthConfigError,
    ConsoleAuth,
    build_auth,
    parse_testers,
)

ANA_CODE = "ana-access-code-0123456789"
BEN_CODE = "ben-access-code-9876543210"
SECRET = "console-session-secret-0123456789abcdef"
NOW = 1_800_000_000.0
WEEK = 7 * 24 * 60 * 60


def _auth(testers: str = f"ana:{ANA_CODE},ben:{BEN_CODE}", secret: str = SECRET) -> ConsoleAuth:
    return build_auth(testers=testers, session_secret=secret, session_seconds=WEEK)


# --- The name and the code --------------------------------------------------------------------


def test_the_code_of_a_tester_is_accepted() -> None:
    auth = _auth()
    assert auth.check("ana", ANA_CODE)
    assert auth.check("ben", BEN_CODE)


@pytest.mark.parametrize(
    ("name", "code"),
    [
        ("ana", BEN_CODE),
        ("ana", ANA_CODE + "x"),
        ("ana", ANA_CODE[:-1]),
        ("ana", ""),
        ("nobody", ANA_CODE),
        ("", ""),
        ("ANA", ANA_CODE),
        ("ana", "cödé-with-ünicode-0000000"),
        ("ünknown", "cödé"),
    ],
)
def test_a_wrong_name_or_code_is_refused(name: str, code: str) -> None:
    assert not _auth().check(name, code)


def test_an_unknown_name_is_compared_too(monkeypatch: pytest.MonkeyPatch) -> None:
    compared: list[tuple[bytes, bytes]] = []
    real = hmac.compare_digest

    def spy(a: bytes, b: bytes) -> bool:
        compared.append((a, b))
        return real(a, b)

    monkeypatch.setattr(hmac, "compare_digest", spy)
    auth = _auth()
    assert not auth.check("nobody", "a-code-that-someone-typed")
    assert not auth.check("ana", "a-code-that-someone-typed")
    # One constant-time comparison for each attempt, also for a name that is not in the list.
    assert len(compared) == 2


# --- The session cookie -----------------------------------------------------------------------


def test_the_cookie_holds_the_name_the_expiry_and_an_hmac_of_the_two() -> None:
    cookie = _auth().issue("ana", NOW)
    name, expires, signature = cookie.split(".")
    assert name == "ana" and int(expires) == int(NOW) + WEEK
    # Made with the session key and that tester's code (§20.2).
    message = f"ana.{expires}.{ANA_CODE}".encode()
    assert signature == hmac.new(SECRET.encode(), message, hashlib.sha256).hexdigest()
    assert ANA_CODE not in cookie and SECRET not in cookie


def test_a_cookie_is_valid_until_its_expiry_time() -> None:
    auth = _auth()
    cookie = auth.issue("ana", NOW)
    assert auth.verify(cookie, NOW) == "ana"
    assert auth.verify(cookie, NOW + WEEK - 1) == "ana"
    assert auth.verify(cookie, NOW + WEEK) is None
    assert auth.verify(cookie, NOW + 10 * WEEK) is None


def test_the_session_length_is_the_configured_one() -> None:
    auth = build_auth(testers=f"ana:{ANA_CODE}", session_secret=SECRET, session_seconds=60)
    cookie = auth.issue("ana", NOW)
    assert auth.verify(cookie, NOW + 59) == "ana"
    assert auth.verify(cookie, NOW + 60) is None


def test_a_removed_tester_and_a_changed_code_end_the_session() -> None:
    cookie = _auth().issue("ana", NOW)
    assert _auth(f"ben:{BEN_CODE}").verify(cookie, NOW) is None
    assert _auth(f"ana:a-new-access-code-0123456789,ben:{BEN_CODE}").verify(cookie, NOW) is None
    assert _auth(secret="another-session-secret-0123456789abcdef").verify(cookie, NOW) is None
    # The same configuration after a restart accepts it.
    assert _auth().verify(cookie, NOW) == "ana"


def _tampered() -> list[str | None]:
    auth = _auth()
    name, expires, signature = auth.issue("ana", NOW).split(".")
    other = auth.issue("ben", NOW).split(".")[2]
    return [
        None,
        "",
        "ana",
        "..",
        f"ben.{expires}.{signature}",
        f"ana.{int(expires) + 1}.{signature}",
        f"ana.{expires}.{other}",
        f"ana.{expires}.{signature[:-1]}",
        f"ana.{expires}.",
        f"ana.{expires}.{signature}.extra",
        f"ana.-1.{signature}",
        f"ana.{'9' * 13}.{signature}",
        f"ana.1e9.{signature}",
        f"nobody.{expires}.{signature}",
        f"àna.{expires}.{signature}",
        f"ana.{expires}.sïgnature",
    ]


@pytest.mark.parametrize("cookie", _tampered())
def test_a_forged_cookie_is_refused_and_never_raises(cookie: str | None) -> None:
    assert _auth().verify(cookie, NOW) is None


# --- The form token ---------------------------------------------------------------------------


def test_the_form_token_is_derived_from_the_session() -> None:
    auth = _auth()
    ana, ben = auth.issue("ana", NOW), auth.issue("ben", NOW)
    token = auth.form_token(ana)
    assert token == auth.form_token(ana) and len(token) == 64
    assert token != auth.form_token(ben)
    # A new session of the same tester has a new token.
    assert token != auth.form_token(auth.issue("ana", NOW + 1))
    assert token != _auth(secret="another-session-secret-0123456789abcdef").form_token(ana)
    # The token is in each page; it shows nothing of the cookie or the key.
    assert token not in ana and ana.split(".")[2] not in token and SECRET not in token


def test_only_the_token_of_the_session_is_accepted() -> None:
    auth = _auth()
    ana, ben = auth.issue("ana", NOW), auth.issue("ben", NOW)
    assert auth.check_form_token(ana, auth.form_token(ana))
    for token in (None, "", "0" * 64, auth.form_token(ben), auth.form_token(ana)[:-1], "tökén"):
        assert not auth.check_form_token(ana, token)


# --- The configuration ------------------------------------------------------------------------


def test_the_testers_are_name_code_pairs_with_a_comma_between_them() -> None:
    assert parse_testers(f"ana:{ANA_CODE}, ben_2-x:{BEN_CODE} ,") == {
        "ana": ANA_CODE,
        "ben_2-x": BEN_CODE,
    }
    # A code can have a colon: the name ends at the first one.
    assert parse_testers("ana:code:with:colons-0123") == {"ana": "code:with:colons-0123"}
    assert parse_testers("") == {} and parse_testers(" , ") == {}
    assert parse_testers(f"{'a' * 32}:{'c' * MIN_CODE_CHARS}") == {"a" * 32: "c" * MIN_CODE_CHARS}


@pytest.mark.parametrize(
    ("raw", "message"),
    [
        ("ana", "entry 1 must be name:code"),
        (f"Ana:{ANA_CODE}", "entry 1 must be name:code"),
        (f"ana:{ANA_CODE},ben smith:{BEN_CODE}", "entry 2 must be name:code"),
        (f"{'a' * 33}:{ANA_CODE}", "entry 1 must be name:code"),
        (f":{ANA_CODE}", "entry 1 must be name:code"),
        (f"{ANA_CODE}:ana", "entry 1 has an access code of less than 16"),
        (f"ana:{'c' * (MIN_CODE_CHARS - 1)}", "entry 1 has an access code of less than 16"),
        (f"ana:{ANA_CODE},ana:{BEN_CODE}", "entry 2 repeats a name"),
    ],
)
def test_an_entry_that_does_not_agree_is_an_error_that_shows_no_part_of_it(
    raw: str, message: str
) -> None:
    with pytest.raises(AuthConfigError, match=message) as raised:
        parse_testers(raw)
    assert "PROMOTOR_CONSOLE_TESTERS" in str(raised.value)
    assert ANA_CODE not in str(raised.value) and BEN_CODE not in str(raised.value)


def test_the_login_is_refused_without_a_tester_or_with_a_short_session_key() -> None:
    with pytest.raises(AuthConfigError, match="PROMOTOR_CONSOLE_TESTERS has no tester"):
        build_auth(testers="", session_secret=SECRET, session_seconds=WEEK)
    with pytest.raises(AuthConfigError, match="PROMOTOR_CONSOLE_SESSION_SECRET") as raised:
        build_auth(
            testers=f"ana:{ANA_CODE}",
            session_secret="s" * (MIN_SECRET_CHARS - 1),
            session_seconds=WEEK,
        )
    assert "sss" not in str(raised.value)
    assert build_auth(
        testers=f"ana:{ANA_CODE}", session_secret="s" * MIN_SECRET_CHARS, session_seconds=WEEK
    ).testers == {"ana": ANA_CODE}


def test_the_repr_has_no_code_and_no_key() -> None:
    shown = repr(_auth())
    assert ANA_CODE not in shown and BEN_CODE not in shown and SECRET not in shown
