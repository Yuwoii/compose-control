"""uvicorn with a limit on the request head and on a body nobody reads.

uvicorn parses the head before the app runs, and its httptools parser has no limit, so a client without a token could
fill the memory with endless headers. The h11 parser has a limit, but it is pure Python: 1 MB of 1-byte chunks blocks
the event loop for seconds.
"""

import uvicorn
from starlette.types import ASGIApp
from uvicorn.protocols.http.httptools_impl import HttpToolsProtocol

MAX_HEAD = 64 * 1024  # bytes
MAX_IGNORED = 64 * 1024  # body bytes that arrive after the response is complete


class BoundedHeadProtocol(HttpToolsProtocol):
    """Drops a client that sends more than MAX_HEAD bytes without completing a head or delivering body data (this also
    covers endless trailers), or that keeps sending a body after its response."""

    _pending = 0
    _ignored = 0

    def data_received(self, data: bytes) -> None:
        self._pending += len(data)
        super().data_received(data)
        if self._pending > MAX_HEAD and not self.transport.is_closing():
            self.send_400_response("Request head too large.")

    def on_headers_complete(self) -> None:
        self._pending = self._ignored = 0
        super().on_headers_complete()

    def on_body(self, body: bytes) -> None:
        self._pending = 0
        super().on_body(body)
        if self.cycle is not None and self.cycle.response_complete:
            self._ignored += len(body)
            if self._ignored > MAX_IGNORED:
                self.transport.close()

    def on_message_complete(self) -> None:
        self._pending = 0
        super().on_message_complete()


def serve(app: ASGIApp, host: str, port: int) -> None:
    uvicorn.run(app, host=host, port=port, http=BoundedHeadProtocol, ws="none")
