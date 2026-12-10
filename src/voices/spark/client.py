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

from dataclasses import dataclass
from pathlib import Path
from typing import Final, Literal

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
        self.base_url = f"http://{LISTEN_HOST}:{places.PORT if port is None else port}"
        self.home: Home = home
        self._timeout = timeout
        self._transport = transport
        self._first: ServiceView | None = None  # What answered this client's first connect.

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
        """Ask the service to let the GPU go: an idle speech engine at once, a busy one once its queue is empty."""
        return self._view(self.request("POST", "/api/service/release"))

    def connect(self) -> ServiceView:
        """Read the service and refuse one that runs other Voices source than this command; after this client's
        first connect, also one that keeps another library or outputs folder: the listener changed, and a request
        meant for the first one must not reach it."""
        view = self.service()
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
        self._first = first or view
        return view

    def request(self, method: Method, path: str, *, timeout: float | None = None, **sent: object) -> httpx.Response:
        """Send one request (``sent``: httpx's ``params``, ``json``, ``data``, ``files``); return a 2xx answer.

        Nothing reached the listener: :class:`ServiceNotRunningError`. It may have: :class:`LostConnection`, which
        is also a server error that is no Voices refusal (a listener stopping as its service restarts answers an
        open request so). The listener refused: the product error it names.
        """
        try:
            with httpx.Client(
                base_url=self.base_url,
                timeout=self._timeout if timeout is None else timeout,
                trust_env=False,
                transport=self._transport,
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
