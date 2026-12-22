"""uvicorn with limits on the request head, on a body nobody reads and on pipelined requests.

uvicorn parses the head before the app runs, and its httptools parser has no limit, so a client without a token could
fill the memory with endless headers. The h11 parser has a limit, but it is pure Python: 1 MB of 1-byte chunks blocks
the event loop for seconds.

uvicorn also queues requests that arrive before the previous answer is complete. It stops reading then, but reads
another block after each answer, so without a limit the queue of a client that only sends keeps growing.
"""

import uvicorn
from starlette.types import ASGIApp
from uvicorn.protocols.http.httptools_impl import HttpToolsProtocol

MAX_HEAD = 64 * 1024  # bytes
MAX_IGNORED = 64 * 1024  # body bytes that arrive after the response is complete
MAX_PIPELINED = 16  # requests waiting for the answer to an earlier one


class BoundedHeadProtocol(HttpToolsProtocol):
    """Drops a client that sends more than MAX_HEAD bytes without completing a head or delivering body data (this also
    covers endless trailers), that keeps sending a body after its response, or that has more than MAX_PIPELINED requests
    waiting for an answer."""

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
        if len(self.pipeline) > MAX_PIPELINED:
            # An exception stops the parser at once. uvicorn then answers 400 and closes the connection.
            raise RuntimeError("too many pipelined requests")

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
