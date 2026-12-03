"""Exercise real HTTP connections and count only bytes sent into the server socket."""

import http.client
import socket
import time

from cliprelay.config import CHUNK_BYTES


class TransferInterrupted(Exception):
    pass


class PatchWire:
    def __init__(self, port: int, bytes_per_second: int | None = None):
        self.connection = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
        self.rate = bytes_per_second
        self.forwarded = 0

    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        self.connection.close()

    def patch(
        self,
        path: str,
        offset: int,
        body: bytes,
        *,
        cut_after: int | None = None,
        lose_response: bool = False,
    ) -> int:
        if not 0 < len(body) <= CHUNK_BYTES:
            raise ValueError("a chunk must contain between 1 byte and 1 MiB")
        if cut_after is not None and not 0 < cut_after < len(body):
            raise ValueError("the cut must be strictly within the chunk")

        conn = self.connection
        conn.putrequest("PATCH", path)
        conn.putheader("Content-Type", "application/octet-stream")
        conn.putheader("Content-Length", str(len(body)))
        conn.putheader("Upload-Chunk-Length", str(len(body)))
        conn.putheader("Upload-Offset", str(offset))
        conn.endheaders()

        sock = conn.sock
        assert sock is not None
        started = time.perf_counter()
        limit = len(body) if cut_after is None else cut_after
        view = memoryview(body)
        sent = 0
        while sent < limit:
            boundary = min(sent + 64 * 1024, limit)
            if self.rate:
                delay = started + boundary / self.rate - time.perf_counter()
                if delay > 0:
                    time.sleep(delay)
            while sent < boundary:
                written = sock.send(view[sent:boundary])
                if written == 0:
                    raise ConnectionError("socket closed during PATCH")
                sent += written
                self.forwarded += written

        if cut_after is not None:
            try:
                sock.shutdown(socket.SHUT_WR)
            finally:
                conn.close()
            raise TransferInterrupted("connection closed inside a PATCH body")

        response = conn.getresponse()
        content = response.read()
        if response.status != 204:
            raise RuntimeError(f"PATCH failed with {response.status}: {content!r}")
        if lose_response:
            conn.close()
            raise TransferInterrupted(
                "the harness discarded the upstream acknowledgement"
            )
        saved = int(response.getheader("Upload-Offset", "-1"))
        if saved != offset + len(body):
            raise RuntimeError(f"unexpected acknowledged offset {saved}")
        return saved
