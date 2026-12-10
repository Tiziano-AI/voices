"""Decide whether one request addresses the studio listener, before any route, lookup or body read.

The listener binds 127.0.0.1. A local request names it as ``127.0.0.1:<port>`` or ``localhost:<port>``; a
request through a public hostname names that host, and only when one exact ``https://`` origin is configured.
Forwarding headers are never read. Every ``/api`` route is private: refused when the browser marks it as
coming from another site. ``voices.edge.listener_gate`` applies these rules ahead of the app.
"""

import re
from collections.abc import Sequence
from dataclasses import dataclass

from starlette.datastructures import Headers
from starlette.types import Scope

from voices.domain.errors import InvalidInputError

LISTEN_HOST = "127.0.0.1"
SAFE_METHODS = frozenset(("GET", "HEAD"))
PRIVATE_PREFIX = "/api"
ADMITTED_FETCH_SITES = frozenset(("same-origin", "none"))
_LOCAL_AUTHORITY = re.compile(r"(localhost|127\.0\.0\.1)(?::([1-9][0-9]{0,4}))?", re.ASCII | re.IGNORECASE)
_LABEL = r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?"
_PUBLIC_ORIGIN = re.compile(rf"https://((?:{_LABEL}\.)+{_LABEL})(?::([1-9][0-9]{{0,4}}))?", re.ASCII)


@dataclass(frozen=True, slots=True)
class PublicOrigin:
    """The one exact browser origin of a public hostname that forwards to this listener."""

    origin: str
    host: str


@dataclass(frozen=True, slots=True)
class Refusal:
    """Why one request is not admitted: 400 when it does not address this listener, else 403 unless stated."""

    status: int
    detail: str
    error_code: str = "RequestNotAdmitted"


def parse_public_origin(value: str) -> PublicOrigin:
    """Accept exactly ``https://<lowercase hostname>[:port]``, as a browser serializes it, or refuse to start."""
    problem = _public_origin_problem(value)
    if problem is not None:
        raise InvalidInputError(f"--public-origin {value!r} {problem}.")
    authority = value.removeprefix("https://")
    return PublicOrigin(origin=value, host=authority)


def parse_public_origins(values: Sequence[str] | None) -> PublicOrigin | None:
    """The one public origin a command was given, parsed; none is None, and a second one is refused."""
    if not values:
        return None
    if len(values) > 1:
        raise InvalidInputError(f"--public-origin names one origin, but it was given {len(values)} times.")
    return parse_public_origin(values[0])


def _public_origin_problem(value: str) -> str | None:
    """Name the first reason one public-origin value is not a single exact HTTPS origin."""
    if any(ord(character) < 0x21 or ord(character) == 0x7F for character in value):
        return "contains a space or control character"
    if not value.startswith("https://"):
        return "must start with https://"
    authority = value.removeprefix("https://")
    for marker, label in (("@", "credentials"), ("/", "a path"), ("?", "a query"), ("#", "a fragment")):
        if marker in authority:
            return f"must not contain {label}"
    if "*" in authority:
        return "must name one hostname, not a wildcard"
    match = _PUBLIC_ORIGIN.fullmatch(value)
    if match is None or len(match[1]) > 253 or not re.search(r"[a-z]", match[1].rsplit(".", 1)[-1]):
        return "must be https:// followed by one lowercase DNS hostname and an optional port"
    if match[1] == "localhost" or match[1].endswith(".localhost"):
        return "must be a public hostname, not localhost"
    if match[2] is not None and (int(match[2]) > 65535 or match[2] == "443"):
        return "must omit :443 and use a port from 1 to 65535"
    return None


def _local_authority(value: str) -> tuple[str, int] | None:
    """Parse one exact local authority; an absent port means 80, as in HTTP."""
    match = _LOCAL_AUTHORITY.fullmatch(value)
    if match is None:
        return None
    port = int(match[2] or "80")
    return (match[1].lower(), port) if port <= 65535 else None


def is_private_path(path: str) -> bool:
    """Return whether one request path belongs to the private API."""
    return path == PRIVATE_PREFIX or path.startswith(f"{PRIVATE_PREFIX}/")


def admission_refusal(scope: Scope, public: PublicOrigin | None) -> Refusal | None:
    """Apply the authority, origin and fetch-metadata rules to one HTTP request's raw headers."""
    server = scope.get("server")
    if server is None or server[0] != LISTEN_HOST or scope.get("scheme") != "http":
        return Refusal(400, f"The studio answers only on its own http://{LISTEN_HOST} listener.")
    headers = Headers(scope=scope)
    hosts = headers.getlist("host")
    if len(hosts) != 1:
        return Refusal(400, "Send exactly one Host header.")
    local = _local_authority(hosts[0])
    is_public = public is not None and local is None and hosts[0].lower() == public.host
    if not is_public and (local is None or local[1] != server[1]):
        return Refusal(400, f"Address the studio as 127.0.0.1:{server[1]} or localhost:{server[1]}.")
    origins = headers.getlist("origin")
    if len(origins) > 1:
        return Refusal(400, "Send at most one Origin header.")
    origin = origins[0] if origins else None
    if is_public and public is not None:
        if origin != public.origin and (origin is not None or scope["method"] not in SAFE_METHODS):
            return Refusal(403, f"Requests through the public hostname must come from {public.origin}.")
    elif origin is not None and (not origin.startswith("http://") or _local_authority(origin[7:]) != local):
        return Refusal(403, f"Browser requests must come from the studio page at http://{hosts[0]}.")
    if is_private_path(scope["path"]):
        sites = headers.getlist("sec-fetch-site")
        if len(sites) > 1:
            return Refusal(400, "Send at most one Sec-Fetch-Site header.")
        if sites and sites[0] not in ADMITTED_FETCH_SITES:
            return Refusal(403, "Studio data is not served to other sites.")
    return None
