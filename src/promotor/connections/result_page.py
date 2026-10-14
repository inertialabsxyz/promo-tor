"""The OAuth callback's page for people (architecture §13, §19 item 69).

The callback shows it when it cannot send the browser back to the host: no return address, an
origin that is not permitted any more, or a state that promo-tor does not know. It is the one
answer of the api in HTML. It has the result in plain words and its code, and no token, code,
state or secret (EV-9). It has no script, no form and no link.
"""

from html import escape

from promotor.schemas.enums import OAuthChannel, OAuthResult

# The status of the page for each result.
STATUS: dict[OAuthResult, int] = {
    OAuthResult.CONNECTED: 200,
    OAuthResult.CONSENT_DENIED: 400,
    OAuthResult.STATE_INVALID: 400,
    OAuthResult.EXCHANGE_FAILED: 400,
    OAuthResult.INSTAGRAM_ACCOUNT_NOT_PROFESSIONAL: 400,
    OAuthResult.PROVIDER_UNAVAILABLE: 502,
    OAuthResult.NOT_CONFIGURED: 409,
}

CONTENT_SECURITY_POLICY = (
    "default-src 'none'; style-src 'unsafe-inline'; base-uri 'none'; form-action 'none'; "
    "frame-ancestors 'none'"
)

_CHANNEL_WORDS = {OAuthChannel.X: "X", OAuthChannel.INSTAGRAM: "Instagram"}
_AGAIN = "Go back to the page where you started, and connect again."

# What occurred, and what to do. `{channel}` is the name of the platform.
_WORDS: dict[OAuthResult, tuple[str, str]] = {
    OAuthResult.CONNECTED: (
        "promo-tor can now publish to this {channel} account.",
        "Go back to the page where you started. It shows the account and when the connection "
        "expires.",
    ),
    OAuthResult.CONSENT_DENIED: ("Access was not given on {channel}.", _AGAIN),
    OAuthResult.STATE_INVALID: (
        "The connection took more than 10 minutes, or this page was used already.",
        _AGAIN,
    ),
    OAuthResult.EXCHANGE_FAILED: (
        "{channel} did not accept the connection.",
        _AGAIN + " If this occurs again, tell the operator.",
    ),
    OAuthResult.INSTAGRAM_ACCOUNT_NOT_PROFESSIONAL: (
        "This Instagram account is a personal account. promo-tor can publish only to a Business "
        "or Creator account.",
        "In the Instagram app, go to Settings → Account type and tools → Switch to professional "
        "account. Then go back to the page where you started, and connect again.",
    ),
    OAuthResult.PROVIDER_UNAVAILABLE: (
        "{channel} did not answer.",
        "Wait some minutes. Then go back to the page where you started, and connect again.",
    ),
    OAuthResult.NOT_CONFIGURED: (
        "promo-tor is not set up for {channel}.",
        "Tell the operator.",
    ),
}

_PAGE = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="robots" content="noindex">
<title>{title}</title>
<style>
body {{ font-family: system-ui, sans-serif; max-width: 36rem; margin: 4rem auto; padding: 0 1rem;
  line-height: 1.5; color: #1f2328; }}
h1 {{ font-size: 1.4rem; }}
.code {{ color: #59636e; font-size: 0.9rem; }}
</style>
</head>
<body>
<main>
<h1>{title}</h1>
<p>{what}</p>{account_type}
<p>{next}</p>
<p class="code">Result: <code id="result">{result}</code></p>
</main>
</body>
</html>
"""


def render(channel: OAuthChannel, result: OAuthResult, account_type: str | None = None) -> str:
    """The page. `account_type` is the type that Instagram gave, for a refused account."""
    name = _CHANNEL_WORDS[channel]
    shown = ""
    if result is OAuthResult.INSTAGRAM_ACCOUNT_NOT_PROFESSIONAL:
        given = (
            f"Instagram gave the account type <code>{escape(account_type)}</code>."
            if account_type
            else "Instagram gave no account type."
        )
        shown = f"\n<p>{given}</p>"
    what, next_step = _WORDS[result]
    done = "is connected" if result is OAuthResult.CONNECTED else "is not connected"
    return _PAGE.format(
        title=escape(f"{name} {done}"),
        what=escape(what.format(channel=name)),
        account_type=shown,
        next=escape(next_step.format(channel=name)),
        result=escape(result.value),
    )
