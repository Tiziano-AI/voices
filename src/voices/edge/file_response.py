"""Answers that carry audio or a sidecar: whole, or the one byte range a media element asks for.

:func:`byte_span` reads a ``Range`` header against a body's size; a range it cannot read (several ranges, another
unit, numbers too long to be offsets) is ignored and the whole body is sent, as HTTP allows.
:class:`OpenedFileResponse` sends a file the Studio has already opened and checked, reading only that descriptor, so
a name swapped after the check cannot change what is sent; it closes the descriptor however the response ends.
"""

import os
import re
from dataclasses import dataclass, field

from starlette.concurrency import run_in_threadpool
from starlette.responses import Response
from starlette.types import Receive, Scope, Send

CHUNK_BYTES = 64 * 1024
_RANGE = re.compile(r"bytes=(\d{0,18})-(\d{0,18})")  # 18 digits pass every file's size.


@dataclass(frozen=True, slots=True)
class ByteSpan:
    """What one request gets of a body: its status, the bytes ``[start, end)`` and the headers that say so."""

    status: int
    start: int
    end: int
    headers: dict[str, str] = field(default_factory=dict)


def byte_span(size: int, range_header: str | None) -> ByteSpan:
    """The whole body (200), the one range asked for (206), or none of it when that range starts past its end (416)."""
    headers = {"Accept-Ranges": "bytes"}
    match = _RANGE.fullmatch(range_header or "")
    if match is None or match.groups() == ("", ""):
        return ByteSpan(200, 0, size, headers)
    first, last = match.group(1), match.group(2)
    if first:
        start, end = int(first), min(int(last), size - 1) if last else size - 1
    else:
        start, end = max(size - int(last), 0), size - 1
    if start > end:
        return ByteSpan(416, 0, 0, {**headers, "Content-Range": f"bytes */{size}"})
    return ByteSpan(206, start, end + 1, {**headers, "Content-Range": f"bytes {start}-{end}/{size}"})


def bytes_response(body: bytes, media_type: str, range_header: str | None) -> Response:
    """Send bytes held in memory, whole or the one range asked for."""
    span = byte_span(len(body), range_header)
    return Response(body[span.start : span.end], span.status, span.headers, media_type)


class OpenedFileResponse(Response):
    """Send ``size`` bytes of the open regular file ``fd`` as an attachment named ``filename`` (a canonical artifact
    name, which needs no quoting), whole or one range. The descriptor is this response's from construction and is
    closed once it is sent, or fails to be."""

    def __init__(self, fd: int, size: int, *, media_type: str, filename: str, range_header: str | None) -> None:
        self._fd = fd
        self._span = byte_span(size, range_header)
        self.status_code = self._span.status
        self.media_type = media_type
        self.background = None
        self.init_headers(
            {
                **self._span.headers,
                "Content-Length": str(self._span.end - self._span.start),
                "Content-Disposition": f'attachment; filename="{filename}"',
            }
        )

    async def __call__(self, _scope: Scope, _receive: Receive, send: Send) -> None:
        try:
            await send({"type": "http.response.start", "status": self.status_code, "headers": self.raw_headers})
            offset, end = self._span.start, self._span.end
            if offset == end:
                await send({"type": "http.response.body", "body": b"", "more_body": False})
            while offset < end:
                chunk = await run_in_threadpool(os.pread, self._fd, min(CHUNK_BYTES, end - offset), offset)
                if not chunk:
                    raise OSError(f"The file became shorter while it was sent, {end - offset} bytes before its end.")
                offset += len(chunk)
                await send({"type": "http.response.body", "body": chunk, "more_body": offset < end})
        finally:
            os.close(self._fd)
