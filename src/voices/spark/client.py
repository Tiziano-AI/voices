"""The command line's side of the DGX Spark service: requests to its loopback listener, never a model of its own.

``voices release`` asks the service through it, and ``voices service status`` and doctor look whether it answers.
A listener that is not there is :class:`ServiceNotRunningError`, whose words name the command that starts it;
anything answering there that is not this home's Voices service is refused.
"""

from dataclasses import dataclass
from typing import Final, Literal

import httpx
from pydantic import ValidationError

from voices.domain.errors import ServiceControlError, ServiceNotRunningError, VoicesError
from voices.edge.contracts import ServiceView
from voices.edge.local_admission import LISTEN_HOST
from voices.spark.places import PORT

TIMEOUT: Final = 5.0
PROBE_TIMEOUT: Final = 2.0
NOT_RUNNING: Final = "The Voices service is not running on this DGX Spark. Start it with `voices service start`."


class ServiceClient:
    """Requests to the service on 127.0.0.1:``port``; ``transport`` replaces the network in tests."""

    def __init__(
        self, port: int = PORT, *, timeout: float = TIMEOUT, transport: httpx.BaseTransport | None = None
    ) -> None:
        self.base_url = f"http://{LISTEN_HOST}:{port}"
        self._timeout = timeout
        self._transport = transport

    def service(self) -> ServiceView:
        """What the service says of itself and its queue."""
        return self._send("GET", "/api/service")

    def release(self) -> ServiceView:
        """Ask the service to let the GPU go: an idle speech engine at once, a busy one once its queue is empty."""
        return self._send("POST", "/api/service/release")

    def _send(self, method: Literal["GET", "POST"], path: str) -> ServiceView:
        try:
            with httpx.Client(
                base_url=self.base_url, timeout=self._timeout, trust_env=False, transport=self._transport
            ) as client:
                response = client.request(method, path)
        except httpx.ConnectError as error:
            raise ServiceNotRunningError(NOT_RUNNING) from error
        except httpx.HTTPError as error:
            raise ServiceNotRunningError(
                f"The Voices service on {self.base_url} did not answer ({error}). "
                "`voices service status` says what it is doing."
            ) from error
        if response.status_code != 200:
            raise ServiceControlError(f"The Voices service on {self.base_url} answered {response.status_code}.")
        try:
            view = ServiceView.model_validate_json(response.content)
        except ValidationError as error:
            raise ServiceControlError(f"What answers on {self.base_url} is not a Voices service.") from error
        if view.home != "spark":
            raise ServiceControlError(f"What answers on {self.base_url} is a Voices Studio for a Mac, not this home.")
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


def probe(port: int = PORT, *, transport: httpx.BaseTransport | None = None) -> Listener:
    """Ask the listener once, briefly, what serves it; a listener that is not there is no problem, only absent."""
    client = ServiceClient(port, timeout=PROBE_TIMEOUT, transport=transport)
    try:
        view = client.service()
    except ServiceNotRunningError as error:
        problem = None if error.args[0] == NOT_RUNNING else str(error)
        return Listener(client.base_url, False, None, problem)
    except VoicesError as error:
        return Listener(client.base_url, False, None, str(error))
    return Listener(client.base_url, True, view.version, None, view.public_origin)
