"""The command line's side of a Voices listener over 127.0.0.1: a DGX Spark's service, or for ``voices jobs`` a Mac's
Studio. It never runs a model of its own.

On a Spark, every command that needs the library, the outputs or a model asks the service through it; ``voices
release``, ``voices service status`` and doctor use it too. A listener that is not there is
:class:`ServiceNotRunningError`, whose words name the command that starts it; a request that may have reached the
listener but got no answer is :class:`LostConnection`, so a caller can tell "nothing was sent" from "the outcome is
unknown". :meth:`ServiceClient.connect` refuses anything answering there that is not this home's Voices, and a
Voices that runs other source than this command (``service_version_mismatch``). The listener's own refusal is the
product error it names (:class:`~voices.domain.errors.ReportedError`), with the code and exit status a Mac gives it.
"""

from collections.abc import Callable, Iterable, Iterator, MutableMapping
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Final, Literal, Self, cast

import httpcore
import httpx
from pydantic import ValidationError

import voices
from voices.domain.errors import (
    ServiceControlError,
    ServiceNotRunningError,
    ServiceVersionMismatchError,
    VoicesError,
)
from voices.edge.contracts import ServiceView
from voices.edge.errors import EdgeErrorPayload, reported_error
from voices.edge.local_admission import LISTEN_HOST
from voices.home import Home
from voices.runtime_identity import source_sha256
from voices.spark import places

TIMEOUT: Final = 5.0
PROBE_TIMEOUT: Final = 2.0
NOT_RUNNING: Final = "The Voices service is not running on this DGX Spark. Start it with `voices service start`."
RESTART: Final[dict[Home, str]] = {
    "spark": "Restart it so both are the same: `voices service stop`, then `voices service start`.",
    "mac": "Stop that Studio and start it again with `voices ui`.",
}
Method = Literal["GET", "POST", "DELETE"]


class LostConnection(ServiceNotRunningError):
    """The request may have reached the listener, but no answer came back: whatever it asked may have happened."""


_HTTPCORE_ERRORS: Final = (
    httpcore.NetworkError,
    httpcore.TimeoutException,
    httpcore.ProtocolError,
    httpcore.ConnectionNotAvailable,
)


class _Stream(httpx.SyncByteStream):
    """Bridge an ``httpcore`` response stream into ``httpx``, disconnecting on read error."""

    def __init__(self, body: object, on_error: Callable[[], None]) -> None:
        self._body = body
        self._on_error = on_error

    def __iter__(self) -> Iterator[bytes]:
        try:
            for chunk in cast(Iterable[bytes], self._body):
                yield chunk
        except _HTTPCORE_ERRORS as error:
            self._on_error()
            raise _map_httpcore(error) from error
        except BaseException:
            self._on_error()
            raise

    def close(self) -> None:
        close = getattr(self._body, "close", None)
        if callable(close):
            close()


class _PinnedTransport(httpx.BaseTransport):
    """One loopback HTTP/1.1 connection opened only on ``open``; never silently dials another listener."""

    def __init__(self, host: str, port: int) -> None:
        self._host = host
        self._port = port
        self._origin = httpcore.Origin(b"http", host.encode("ascii"), port)
        self._backend = httpcore.SyncBackend()
        self._stream: httpcore.NetworkStream | None = None
        self._conn: httpcore.HTTP11Connection | None = None

    def open(self, timeout: float) -> None:
        self.disconnect()
        try:
            stream = self._backend.connect_tcp(self._host, self._port, timeout=timeout)
        except _HTTPCORE_ERRORS as error:
            raise _map_httpcore(error) from error
        self._stream = stream
        self._conn = httpcore.HTTP11Connection(self._origin, stream)

    def is_alive(self) -> bool:
        if self._conn is None or self._stream is None or not self._conn.is_available():
            self.disconnect()
            return False
        try:
            readable = bool(self._stream.get_extra_info("is_readable"))
        except OSError:
            self.disconnect()
            return False
        if readable:  # An idle keep-alive socket is readable only on peer FIN/RST or unexpected trailing bytes.
            self.disconnect()
            return False
        return True

    def disconnect(self) -> None:
        conn, self._conn, self._stream = self._conn, None, None
        if conn is not None:
            with suppress(Exception):
                conn.close()

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        conn = self._conn
        if conn is None or conn.is_closed():
            raise httpx.RemoteProtocolError("No open verified connection to the Voices listener.")
        core = httpcore.Request(
            method=request.method,
            url=httpcore.URL(
                scheme=request.url.raw_scheme,
                host=request.url.raw_host,
                port=request.url.port,
                target=request.url.raw_path,
            ),
            headers=request.headers.raw,
            content=cast(Iterable[bytes], request.stream),
            extensions=request.extensions,
        )
        try:
            response = conn.handle_request(core)
        except _HTTPCORE_ERRORS as error:
            self.disconnect()
            raise _map_httpcore(error) from error
        except BaseException:
            self.disconnect()
            raise
        return httpx.Response(
            status_code=response.status,
            headers=response.headers,
            stream=_Stream(response.stream, self.disconnect),
            extensions=cast(MutableMapping[str, Any], response.extensions),
        )

    def close(self) -> None:
        """Keep the pinned TCP connection open across ``httpx.Client`` scopes; ``ServiceClient.close`` ends it."""


def _map_httpcore(error: Exception) -> httpx.HTTPError:
    mapping: tuple[tuple[type[Exception], type[httpx.HTTPError]], ...] = (
        (httpcore.ConnectTimeout, httpx.ConnectTimeout),
        (httpcore.ConnectError, httpx.ConnectError),
        (httpcore.ReadTimeout, httpx.ReadTimeout),
        (httpcore.WriteTimeout, httpx.WriteTimeout),
        (httpcore.ReadError, httpx.ReadError),
        (httpcore.WriteError, httpx.WriteError),
        (httpcore.RemoteProtocolError, httpx.RemoteProtocolError),
        (httpcore.LocalProtocolError, httpx.LocalProtocolError),
    )
    for source, target in mapping:
        if isinstance(error, source):
            return target(str(error))
    return httpx.HTTPError(str(error))


class ServiceClient:
    """Requests to the listener on 127.0.0.1:``port`` (the DGX Spark service's unless given) of a ``home``;
    ``transport`` replaces the network in tests."""

    def __init__(
        self,
        port: int | None = None,
        *,
        home: Home = "spark",
        timeout: float = TIMEOUT,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        self._port = places.PORT if port is None else port
        self.base_url = f"http://{LISTEN_HOST}:{self._port}"
        self.home: Home = home
        self._timeout = timeout
        self._transport = transport
        self._pinned = _PinnedTransport(LISTEN_HOST, self._port) if transport is None else None
        self._first: ServiceView | None = None  # What answered this client's first connect.

    def close(self) -> None:
        """Close any pinned loopback connection."""
        if self._pinned is not None:
            self._pinned.disconnect()

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *_ignored: object) -> None:
        self.close()

    def __del__(self) -> None:
        with suppress(Exception):
            self.close()

    @property
    def not_running(self) -> str:
        """What to do when nothing answers: on a Spark start the service, on a Mac a Studio."""
        if self.home == "spark":
            return NOT_RUNNING
        return f"No Voices Studio answers on {self.base_url}. Start one with `voices ui`, or give its --port."

    def service(self) -> ServiceView:
        """What the service says of itself and its queue."""
        return self._view(self.request("GET", "/api/service"))

    def release(self) -> ServiceView:
        """Identify the listener on one connection, then ask it to let the GPU go."""
        if self._first is None:
            self.connect()
        return self._view(self.request("POST", "/api/service/release"))

    def connect(self) -> ServiceView:
        """Identify the listener on one TCP connection and keep that connection bound for follow-up requests.

        Refuses a listener running other Voices source than this command; after this client's first connect, also one
        keeping another library or outputs folder. If the bound connection later closes, :meth:`request` re-identifies
        on a fresh connection before sending anything.
        """
        if self._pinned is not None:
            self._open_pinned(self._timeout)
        try:
            view = self._view(self._send("GET", "/api/service", timeout=self._timeout))
            self._verify_identity(view)
        except BaseException:
            self.close()
            raise
        self._first = self._first or view
        return view

    def request(self, method: Method, path: str, *, timeout: float | None = None, **sent: object) -> httpx.Response:
        """Send one request (``sent``: httpx's ``params``, ``json``, ``data``, ``files``); return a 2xx answer.

        Nothing reached the listener: :class:`ServiceNotRunningError`. It may have: :class:`LostConnection`, which
        is also a server error that is no Voices refusal (a listener stopping as its service restarts answers an
        open request so). The listener refused: the product error it names.
        """
        if self._pinned is None:
            return self._send(method, path, timeout=timeout, **sent)
        if self._first is None:
            if method != "GET":
                self.connect()
            else:
                self._open_pinned(self._timeout if timeout is None else timeout)
                try:
                    return self._send(method, path, timeout=timeout, **sent)
                finally:
                    self._pinned.disconnect()
        if not self._pinned.is_alive():
            self.connect()
            if not self._pinned.is_alive():
                self._pinned.disconnect()
                raise ServiceControlError(
                    f"The Voices listener on {self.base_url} closed the connection after identifying itself, so this "
                    "command sent it nothing."
                )
        return self._send(method, path, timeout=timeout, **sent)

    def _open_pinned(self, timeout: float) -> None:
        assert self._pinned is not None
        try:
            self._pinned.open(timeout)
        except (httpx.ConnectError, httpx.ConnectTimeout) as error:
            raise ServiceNotRunningError(self.not_running) from error
        except httpx.HTTPError as error:
            raise self._lost(str(error)) from error

    def _verify_identity(self, view: ServiceView) -> None:
        version, source = voices.__version__, source_sha256(Path(voices.__file__).parent)
        if (view.version, view.source_sha256) != (version, source):
            what = "The Voices service" if self.home == "spark" else f"The Voices Studio on {self.base_url}"
            raise ServiceVersionMismatchError(
                f"{what} runs Voices {view.version} (source {view.source_sha256[:12]}), but this command is Voices "
                f"{version} (source {source[:12]}). {RESTART[self.home]}"
            )
        first = self._first
        if first is not None and (view.library, view.outputs) != (first.library, first.outputs):
            raise ServiceControlError(
                f"Another Voices now answers on {self.base_url}: it keeps the library {view.library} and the outputs "
                f"{view.outputs}, not {first.library} and {first.outputs}, so this command sent it nothing."
            )

    def _send(self, method: Method, path: str, *, timeout: float | None = None, **sent: object) -> httpx.Response:
        transport = self._pinned if self._pinned is not None else self._transport
        try:
            with httpx.Client(
                base_url=self.base_url,
                timeout=self._timeout if timeout is None else timeout,
                trust_env=False,
                transport=transport,
            ) as client:
                response = client.request(method, path, **sent)  # pyright: ignore[reportArgumentType]
        except (httpx.ConnectError, httpx.ConnectTimeout) as error:
            raise ServiceNotRunningError(self.not_running) from error
        except httpx.HTTPError as error:
            raise self._lost(str(error)) from error
        if response.is_success:
            return response
        try:
            payload = EdgeErrorPayload.model_validate_json(response.content)
        except ValidationError:
            if response.is_server_error:
                self.close()
                raise self._lost(f"it answered {response.status_code}") from None
            answered = f"The Voices listener on {self.base_url} answered {response.status_code}."
            raise ServiceControlError(answered) from None
        raise reported_error(payload)

    def _lost(self, what: str) -> LostConnection:
        status = " `voices service status` says what it is doing." if self.home == "spark" else ""
        return LostConnection(f"The Voices listener on {self.base_url} did not answer ({what}).{status}")

    def _view(self, response: httpx.Response) -> ServiceView:
        try:
            view = ServiceView.model_validate_json(response.content)
        except ValidationError as error:
            raise ServiceControlError(f"What answers on {self.base_url} is not a Voices service.") from error
        if view.home != self.home:
            other = "a DGX Spark" if view.home == "spark" else "a Mac"
            raise ServiceControlError(f"What answers on {self.base_url} is a Voices Studio for {other}, not this home.")
        return view


@dataclass(frozen=True, slots=True)
class Listener:
    """Whether the service answers on its listener, which Voices it is and which public origin it admits, or what
    went wrong asking."""

    url: str
    answering: bool
    version: str | None
    problem: str | None
    public_origin: str | None = None


def probe(port: int | None = None, *, transport: httpx.BaseTransport | None = None) -> Listener:
    """Ask the listener once, briefly, what serves it; a listener that is not there is no problem, only absent."""
    client = ServiceClient(port, timeout=PROBE_TIMEOUT, transport=transport)
    try:
        view = client.service()
    except LostConnection as error:
        return Listener(client.base_url, False, None, str(error))
    except ServiceNotRunningError:
        return Listener(client.base_url, False, None, None)
    except VoicesError as error:
        return Listener(client.base_url, False, None, str(error))
    return Listener(client.base_url, True, view.version, None, view.public_origin)
