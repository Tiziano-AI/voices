"""The ASGI gate outside every other studio layer: who may ask, what every answer carries, and which bodies enter.

Admission (``voices.edge.local_admission``) runs before routing. Every response, the page shell and errors
included, refuses to be framed by another site; ``/api`` responses also stay out of other sites and caches.
A body whose declared length passes its route's cap is refused before a byte is read, received bytes are
counted as they arrive, and each upload takes one of a few slots plus its worst-case share of one spool budget
before its body is accepted. WebSocket handshakes are refused: no route speaks that protocol.
"""

from collections.abc import Mapping
from dataclasses import dataclass

from starlette.datastructures import Headers, MutableHeaders
from starlette.exceptions import HTTPException
from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from voices.edge.local_admission import PublicOrigin, Refusal, admission_refusal, is_private_path

FRAME_HEADERS = (("content-security-policy", "frame-ancestors 'none'"), ("x-frame-options", "DENY"))
PRIVATE_HEADERS = (("cross-origin-resource-policy", "same-origin"), ("cache-control", "private, no-store"))
BODY_TOO_LARGE = "Request body is too large."
LONGER_THAN_DECLARED = "The request body is longer than its Content-Length."
MAX_LENGTH_DIGITS = 18  # Every body cap has fewer digits; Python refuses to convert past 4300.


@dataclass(frozen=True, slots=True)
class UploadRoute:
    """One upload route's body cap, how its refusal names that cap, and the decoded bytes its work may add."""

    body_max: int
    too_large: str
    decoded_max: int = 0

    def spool_need(self, length: int) -> int:
        """Spool bytes a body of ``length`` may hold at once: the parser's copy, the attempt's copy, decoded audio."""
        return 2 * length + self.decoded_max


@dataclass(frozen=True, slots=True)
class GatePolicy:
    """What the listener admits: its public origin, body caps, and how many uploads and spool bytes at once."""

    public: PublicOrigin | None
    body_max: int
    uploads: Mapping[str, UploadRoute]
    max_uploads: int
    spool_budget: int

    def __post_init__(self) -> None:
        """Refuse a budget that could never admit one full upload, so a budget refusal always means "wait"."""
        for path, route in self.uploads.items():
            if route.spool_need(route.body_max) > self.spool_budget:
                raise ValueError(f"A spool budget of {self.spool_budget} bytes cannot hold one full upload to {path}.")


class ListenerGate:
    """Apply one ``GatePolicy`` to every connection before the app sees it."""

    def __init__(self, app: ASGIApp, policy: GatePolicy) -> None:
        self.app = app
        self._policy = policy
        self._active_uploads = 0
        self._reserved_bytes = 0

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        """Refuse before the app runs, or pass the request through with its headers, counted body and reservation."""
        if scope["type"] == "lifespan":
            await self.app(scope, receive, send)
            return
        if scope["type"] == "websocket":
            # A close before accept makes the server answer the handshake with 403.
            await send({"type": "websocket.close", "code": 1008})
            return
        if scope["type"] != "http":
            raise RuntimeError(f"The studio listener does not serve ASGI {scope['type']!r} connections.")
        upload = self._policy.uploads.get(scope["path"]) if scope["method"] == "POST" else None
        cap = self._policy.body_max if upload is None else upload.body_max
        too_large = BODY_TOO_LARGE if upload is None else upload.too_large
        lengths = Headers(scope=scope).getlist("content-length")
        refusal = admission_refusal(scope, self._policy.public) or _length_refusal(lengths, cap, too_large)
        if refusal is not None:
            await _refuse(scope, receive, _with_headers(send, private=True), refusal)
            return
        declared = _declared(lengths[0]) if lengths else None
        send = _with_headers(send, private=is_private_path(scope["path"]))
        receive = _counted(receive, cap=cap, declared=declared, too_large=too_large)
        if upload is None:
            await self.app(scope, receive, send)
            return
        need = upload.spool_need(cap if declared is None else declared)
        busy = self._upload_busy(need)
        if busy is not None:
            await _refuse(scope, receive, send, Refusal(429, busy, "UploadBusy"))
            return
        self._active_uploads += 1
        self._reserved_bytes += need
        try:
            await self.app(scope, receive, send)
        finally:
            self._active_uploads -= 1
            self._reserved_bytes -= need

    def _upload_busy(self, need: int) -> str | None:
        """Say why one more upload must wait for others to finish, or ``None`` when it fits now."""
        if self._active_uploads >= self._policy.max_uploads:
            return "Another upload is still being processed. Try again when it finishes."
        if self._reserved_bytes + need > self._policy.spool_budget:
            return "Other uploads are using the studio's temporary space. Try again when they finish."
        return None


def _length_refusal(lengths: list[str], cap: int, too_large: str) -> Refusal | None:
    """Refuse a malformed Content-Length, or a declared body past its cap, before any byte is read."""
    if len(lengths) > 1 or (lengths and not (lengths[0].isascii() and lengths[0].isdigit())):
        return Refusal(400, "Send at most one decimal Content-Length header.")
    if lengths and _declared(lengths[0]) > cap:
        return Refusal(413, too_large, "RequestTooLarge")
    return None


def _declared(digits: str) -> int:
    """The length a decimal Content-Length declares, converted only when it is short enough to be any cap's: a
    longer one (leading zeros aside) is past every cap, and converting it would raise past this gate."""
    significant = digits.lstrip("0") or "0"
    return int(significant) if len(significant) <= MAX_LENGTH_DIGITS else 10**MAX_LENGTH_DIGITS


def _counted(receive: Receive, *, cap: int, declared: int | None, too_large: str) -> Receive:
    """Count body bytes as they arrive; past the cap or the declared length, fail the read the app is making."""
    received = 0

    async def receive_counted() -> Message:
        nonlocal received
        message = await receive()
        if message["type"] == "http.request":
            received += len(message.get("body", b""))
            if received > cap:
                raise HTTPException(413, too_large)
            if declared is not None and received > declared:
                raise HTTPException(400, LONGER_THAN_DECLARED)
        return message

    return receive_counted


def _with_headers(send: Send, *, private: bool) -> Send:
    """Mark every response as never framed by another site and, when private, as same-origin and never stored."""
    added = FRAME_HEADERS + PRIVATE_HEADERS if private else FRAME_HEADERS

    async def send_with_headers(message: Message) -> None:
        if message["type"] == "http.response.start":
            headers = MutableHeaders(scope=message)
            for name, value in added:
                headers[name] = value
        await send(message)

    return send_with_headers


async def _refuse(scope: Scope, receive: Receive, send: Send, refusal: Refusal) -> None:
    """Answer in the browser error envelope without reading the request body."""
    content = {"error_code": refusal.error_code, "detail": refusal.detail}
    await JSONResponse(status_code=refusal.status, content=content)(scope, receive, send)
