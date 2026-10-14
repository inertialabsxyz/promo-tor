"""The origin of a web address, for the OAuth return address (architecture §13, §15).

It imports nothing of promo-tor: `config.py` checks the permitted origins with it, and
`connections/oauth.py` checks each return address with it.
"""

from urllib.parse import urlsplit

# The longest return address that is accepted.
MAX_URL_LENGTH = 2048
_SCHEMES = ("https", "http")


def origin(url: str) -> str | None:
    """The origin of an absolute `http:` or `https:` address: the scheme, the host name in
    lower case, and the port if the address gives one. `None` if the address cannot be a return
    address: it is too long, it is not ASCII, it has white space, a control character, a
    backslash, a user name, a password or a fragment, or it has no host.

    A browser and `urlsplit` do not read each of these in the same way (a backslash is a `/`
    to a browser), so they are refused, not repaired: the host that `urlsplit` finds is then the
    host that the browser goes to."""
    if not url or len(url) > MAX_URL_LENGTH or not url.isascii() or "\\" in url or "#" in url:
        return None
    if any(char.isspace() or ord(char) < 0x20 or ord(char) == 0x7F for char in url):
        return None
    try:
        parts = urlsplit(url)
        port = parts.port
    except ValueError:
        return None
    if parts.scheme not in _SCHEMES or not parts.hostname or "@" in parts.netloc:
        return None
    host = parts.hostname
    if ":" in host:
        host = f"[{host}]"
    return f"{parts.scheme}://{host}" + (f":{port}" if port is not None else "")
