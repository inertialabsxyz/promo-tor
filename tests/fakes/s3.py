"""A fake S3 endpoint on localhost, for testing `R2AssetStore` offline (architecture §12).

It speaks just enough of the S3 REST API for the calls the store makes — PUT, HEAD, GET and
DELETE of `/<bucket>/<key>` — and records each request's headers, so a test can check what went
over the wire.
"""

import threading
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

_NO_SUCH_KEY = (
    b'<?xml version="1.0" encoding="UTF-8"?>'
    b"<Error><Code>NoSuchKey</Code><Message>The specified key does not exist.</Message></Error>"
)
_ACCESS_DENIED = (
    b'<?xml version="1.0" encoding="UTF-8"?>'
    b"<Error><Code>AccessDenied</Code><Message>Access Denied</Message></Error>"
)


@dataclass
class S3Request:
    method: str
    path: str
    headers: dict[str, str]


@dataclass
class FakeS3:
    endpoint: str = ""
    # "/<bucket>/<key>" -> (bytes, content type)
    objects: dict[str, tuple[bytes, str]] = field(default_factory=dict)
    requests: list[S3Request] = field(default_factory=list)
    # Answer every request with 403, as a store does for a bad key.
    deny: bool = False


def _handler(s3: FakeS3) -> type[BaseHTTPRequestHandler]:
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, format: str, *args: object) -> None:
            pass

        def _answer(self, status: int, body: bytes = b"", content_type: str = "") -> None:
            self.send_response(status)
            if content_type:
                self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(body)

        def _record(self) -> bool:
            headers = {name.lower(): value for name, value in self.headers.items()}
            s3.requests.append(S3Request(self.command, self.path, headers))
            if s3.deny:
                self._answer(403, _ACCESS_DENIED, "application/xml")
            return not s3.deny

        def do_PUT(self) -> None:
            body = self.rfile.read(int(self.headers.get("Content-Length", "0")))
            if self._record():
                s3.objects[self.path] = (body, self.headers.get("Content-Type", ""))
                self._answer(200)

        def do_GET(self) -> None:
            if self._record():
                if self.path in s3.objects:
                    body, content_type = s3.objects[self.path]
                    self._answer(200, body, content_type)
                else:
                    self._answer(404, _NO_SUCH_KEY, "application/xml")

        def do_HEAD(self) -> None:
            if self._record():
                if self.path in s3.objects:
                    body, content_type = s3.objects[self.path]
                    self._answer(200, body, content_type)
                else:
                    self._answer(404)

        def do_DELETE(self) -> None:
            if self._record():
                s3.objects.pop(self.path, None)
                self._answer(204)

    return Handler


@contextmanager
def fake_s3() -> Iterator[FakeS3]:
    s3 = FakeS3()
    server = ThreadingHTTPServer(("127.0.0.1", 0), _handler(s3))
    s3.endpoint = f"http://127.0.0.1:{server.server_port}"
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield s3
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)
