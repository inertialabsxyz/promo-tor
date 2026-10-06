"""The tester login (architecture §20.2, §19 item 52; requirements FR-21).

Each tester has a name and an access code, both from the configuration. After the code is
checked, a signed cookie carries the name. Each form carries a token derived from that cookie.

This login is for the test period (requirements D11). Nothing outside this module knows how a
tester signs in, so a different login replaces this one module. Nothing here reads a clock: the
caller supplies `now`.
"""

import hashlib
import hmac
import re
from dataclasses import dataclass, field

SESSION_COOKIE = "promotor_console_session"
FORM_TOKEN_FIELD = "form_token"

# A name is the `X-Actor` value of each call (§19 item 53) and is in the cookie between two
# dots, so it has only characters that need no escape in either place.
_NAME = re.compile(r"^[a-z0-9_-]{1,32}$")
MIN_CODE_CHARS = 16
MIN_SECRET_CHARS = 32

# Seconds since the epoch have eleven digits until the year 5138.
_MAX_EXPIRES_DIGITS = 12


class AuthConfigError(ValueError):
    """The login configuration is absent or cannot be used. The console does not start."""


@dataclass(frozen=True)
class ConsoleAuth:
    # Not in the repr: an instance in a log line or a traceback would carry every access code
    # and the session key with it.
    testers: dict[str, str] = field(repr=False)
    secret: str = field(repr=False)
    session_seconds: int

    def check(self, name: str, code: str) -> bool:
        """True if `code` is the access code of `name`. The time does not show which name exists."""
        expected = self.testers.get(name)
        # Compared as bytes: `compare_digest` refuses a `str` with non-ASCII characters. For an
        # unknown name the code is compared with itself, so that the answer is not faster.
        given = code.encode("utf-8")
        same = hmac.compare_digest(given, (expected if expected is not None else code).encode())
        return same and expected is not None

    def issue(self, name: str, now: float) -> str:
        """The session cookie value for a tester whose code was checked."""
        expires = int(now) + self.session_seconds
        return f"{name}.{expires}.{self._sign(name, expires, self.testers[name])}"

    def verify(self, cookie: str | None, now: float) -> str | None:
        """The tester of a session cookie. `None` if it is forged or expired, or if the tester
        was removed or has a different code now."""
        if not cookie or not cookie.isascii():
            return None
        parts = cookie.split(".")
        if len(parts) != 3:
            return None
        name, raw_expires, signature = parts
        if not raw_expires.isdigit() or len(raw_expires) > _MAX_EXPIRES_DIGITS:
            return None
        expires = int(raw_expires)
        # An unknown name is signed and compared too, so that it is not refused faster.
        code = self.testers.get(name)
        genuine = hmac.compare_digest(signature, self._sign(name, expires, code or ""))
        if code is None or not genuine or expires <= now:
            return None
        return name

    def form_token(self, cookie: str) -> str:
        """The token that each form of this session carries. Another site cannot read it, so a
        `POST` with it comes from the console's own pages."""
        message = b"form-token." + cookie.encode("utf-8")
        return hmac.new(self.secret.encode("utf-8"), message, hashlib.sha256).hexdigest()

    def check_form_token(self, cookie: str, token: str | None) -> bool:
        if not token:
            return False
        expected = self.form_token(cookie)
        return hmac.compare_digest(expected.encode("ascii"), token.encode("utf-8"))

    def _sign(self, name: str, expires: int, code: str) -> str:
        # The access code is a part of the signed text. Thus a new code for a tester — the remedy
        # for a code that leaked — ends each session that was opened with the old code.
        message = f"{name}.{expires}.{code}".encode()
        return hmac.new(self.secret.encode("utf-8"), message, hashlib.sha256).hexdigest()


def parse_testers(raw: str) -> dict[str, str]:
    """The `name:code` pairs of `PROMOTOR_CONSOLE_TESTERS`."""
    testers: dict[str, str] = {}
    entries = [part.strip() for part in raw.split(",") if part.strip()]
    for position, entry in enumerate(entries, start=1):
        name, separator, code = entry.partition(":")
        # No part of an entry is in the message, not the name either: in an entry written the
        # wrong way round, the access code is where the name must be.
        if not separator or not _NAME.match(name):
            raise AuthConfigError(
                f"PROMOTOR_CONSOLE_TESTERS entry {position} must be name:code, with a name of "
                "1 to 32 characters from a-z, 0-9, _ and -"
            )
        if len(code) < MIN_CODE_CHARS:
            raise AuthConfigError(
                f"PROMOTOR_CONSOLE_TESTERS entry {position} has an access code of less than "
                f"{MIN_CODE_CHARS} characters"
            )
        if name in testers:
            raise AuthConfigError(f"PROMOTOR_CONSOLE_TESTERS entry {position} repeats a name")
        testers[name] = code
    return testers


def build_auth(*, testers: str, session_secret: str, session_seconds: int) -> ConsoleAuth:
    """The login from the configuration, or `AuthConfigError` (the start-up refusal)."""
    parsed = parse_testers(testers)
    if not parsed:
        raise AuthConfigError(
            "PROMOTOR_CONSOLE_TESTERS has no tester: the console does not start without a login"
        )
    if len(session_secret) < MIN_SECRET_CHARS:
        raise AuthConfigError(
            f"PROMOTOR_CONSOLE_SESSION_SECRET must have at least {MIN_SECRET_CHARS} characters"
        )
    return ConsoleAuth(testers=parsed, secret=session_secret, session_seconds=session_seconds)
