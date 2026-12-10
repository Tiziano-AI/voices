"""The DGX Spark service's systemd user unit, ``voices.service``, as ``voices service install`` writes it.

Every directive comes with its reason, written into the file as a comment above it, so the installed unit explains
itself. systemd runs ``voices serve`` in this user's manager and restarts it after a crash, because a crash while it
holds the GPU slot would leave the DGX host's shared services down until someone acts; a refusal that no restart
can cure exits 78, which it does not retry. Stopping ends the whole control group, the speech engine with the
service, then settles any grant the service left. A public origin, when given, is one more argument of ``voices
serve``, made only of characters systemd reads literally. ``docs/spark-service.md`` owns this.
"""

import os
import re
import secrets
import stat
import sys
import textwrap
from collections.abc import Mapping
from contextlib import suppress
from pathlib import Path
from typing import Final

from voices.domain.errors import EXIT_REFUSED, ServiceControlError
from voices.edge.local_admission import PublicOrigin, parse_public_origin
from voices.spark.places import PORT
from voices.store import durable

UNIT: Final = "voices.service"
STOP_WITHIN: Final = 30  # Seconds systemd gives the stop, and then the settle after it, before it kills.
SETTLE_WITHIN: Final = 25  # The settle after a stop keeps a margin inside its own STOP_WITHIN.
_PLAIN_PATH: Final = re.compile(r"/[A-Za-z0-9/._+-]+")  # Needs no quoting or escaping in a unit file.
# One word systemd reads literally: no space, quote, backslash, `%` specifier, `$` variable or `;`.
_PLAIN_ORIGIN: Final = re.compile(r"https://[a-z0-9.-]+(?::[0-9]{1,5})?", re.ASCII)
_EXEC_START: Final = re.compile(r"ExecStart=\S+ serve(?: --public-origin (\S+))?")
_NEW: Final = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC


def voices_executable() -> Path:
    """The ``voices`` command of the environment running now: the one the unit runs."""
    return Path(sys.executable).parent / "voices"


def unit_path(environ: Mapping[str, str] = os.environ) -> Path:
    """Where this user's systemd manager reads the unit: ``$XDG_CONFIG_HOME/systemd/user``, ``~/.config`` by
    default."""
    config = environ.get("XDG_CONFIG_HOME") or "~/.config"
    return Path(config).expanduser() / "systemd" / "user" / UNIT


def directives(
    voices: Path, public_origin: PublicOrigin | None = None
) -> list[tuple[str, list[tuple[str, str, str | None]]]]:
    """The unit's sections, each a list of (directive, value, reason) in file order."""
    if _PLAIN_PATH.fullmatch(str(voices)) is None:
        raise ServiceControlError(
            f"The unit cannot name {voices}: use a Voices install whose path has only letters, digits and / . _ + -."
        )
    origin = _plain_origin(public_origin)
    settle = f"-{voices} service settle --within {SETTLE_WITHIN}"
    serve = f"{voices} serve" if origin is None else f"{voices} serve --public-origin {origin}"
    admits = None if origin is None else (
        f"The Studio also admits browser requests from {origin}, whose tunnel on this machine forwards to it; it "
        f"still listens only on 127.0.0.1:{PORT}."
    )  # fmt: skip
    return [
        ("Unit", [
            ("Description", f"Voices service: Studio, job queue and GPU lane on 127.0.0.1:{PORT}", None),
            ("StartLimitIntervalSec", "60", "At most 3 starts in 60 s; then the unit stays failed until "
                                            "`voices service start`, which resets it first."),
            ("StartLimitBurst", "3", None),
        ]),
        ("Service", [
            ("Type", "exec", "Started once `voices serve` runs; it settles and checks before it listens, and "
                             "`voices service status` says which."),
            ("ExecStart", serve, admits),
            ("Restart", "on-failure", "Restarted after a crash: one while it holds the GPU would leave the DGX "
                                      "host's shared services down until someone acts."),
            ("RestartSec", "3", None),
            ("RestartPreventExitStatus", str(EXIT_REFUSED), "A refusal no restart can cure (FFmpeg, the engine, a "
                                                            "worker file or a checkpoint missing; an unsafe state "
                                                            "folder) is not retried."),
            ("TimeoutStopSec", str(STOP_WITHIN), "Stopping, and settling after it, each get this long before "
                                                 "systemd kills what is left."),
            ("KillMode", "control-group", "A stop or a crash ends every process of the service, its speech "
                                          "engine included."),
            ("ExecStopPost", settle, "Once all of them are gone, give back a GPU grant the service left: a release "
                                     f"every quarter second for {SETTLE_WITHIN} s, else the next start does. Its "
                                     "failure does not fail the unit."),
            ("NotifyAccess", "main", "The service tells systemd what it is doing; `voices service status` shows "
                                     "it."),
            ("OOMPolicy", "continue", "When the kernel ends the speech engine for memory, the service carries on "
                                      "and its job waits to run again."),
            ("Environment", "HF_HUB_OFFLINE=1", "Nothing is downloaded: checkpoints are read by path from the DGX "
                                                "hub."),
        ]),
        ("Install", [
            ("WantedBy", "default.target", "Started with this user's systemd manager, at boot once lingering is "
                                           "on."),
        ]),
    ]  # fmt: skip


def unit_text(voices: Path, public_origin: PublicOrigin | None = None) -> str:
    """The unit file for the ``voices`` command at ``voices``, admitting ``public_origin`` too when given."""
    lines = [f"# {UNIT}: the DGX Spark home's Voices service. Written by `voices service install`; edits are lost."]
    for section, entries in directives(voices, public_origin):
        lines += ["", f"[{section}]"]
        for key, value, reason in entries:
            if reason is not None:
                lines += [f"# {line}" for line in textwrap.wrap(reason, 100)]
            lines.append(f"{key}={value}")
    return "\n".join(lines) + "\n"


def named_origin(text: str) -> str | None:
    """The public origin the ``ExecStart`` of a unit Voices wrote names, or None."""
    for line in text.splitlines():
        match = _EXEC_START.fullmatch(line)
        if match is not None:
            return match[1]
    return None


def _plain_origin(public_origin: PublicOrigin | None) -> str | None:
    """The origin to write, checked again by the one parser and kept to characters systemd reads literally."""
    if public_origin is None:
        return None
    origin = parse_public_origin(public_origin.origin).origin
    if _PLAIN_ORIGIN.fullmatch(origin) is None:
        raise ServiceControlError(f"The unit cannot name the public origin {origin!r} as one plain argument.")
    return origin


def write_unit(path: Path, text: str) -> None:
    """Put the unit in place whole: a new file of an unguessable name beside it, created exclusively and never
    through a link, flushed, renamed over the earlier unit, and the folder flushed. A link or anything but this
    user's regular file at the unit's name, or anything at all at the new name, is refused and left as it is."""
    try:
        durable.make_directories(path.parent)
        folder = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
    except OSError as error:
        raise ServiceControlError(f"Cannot make {path.parent}: {error.strerror or error}.") from error
    try:
        _replaceable(folder, path)
        temporary = f".{path.name}.{_token()}.new"
        try:
            fd = os.open(temporary, _NEW, 0o644, dir_fd=folder)
        except FileExistsError as error:
            raise ServiceControlError(f"Something is already at {path.parent / temporary}; it is left.") from error
        try:
            try:
                view = memoryview(text.encode("utf-8"))
                while view:
                    view = view[os.write(fd, view) :]
            finally:
                os.close(fd)
            durable.sync_file(folder, temporary)
            _replaceable(folder, path)
            durable.rename(folder, temporary, path.name)
        except BaseException:
            with suppress(OSError):
                os.unlink(temporary, dir_fd=folder)
            raise
        durable.sync_directory(folder)
    except OSError as error:
        raise ServiceControlError(f"Cannot write the unit {path}: {error.strerror or error}.") from error
    finally:
        os.close(folder)


def _token() -> str:
    return secrets.token_hex(16)


def _replaceable(folder: int, path: Path) -> None:
    """Refuse to replace anything at the unit's name but a regular file of this user's: an earlier unit."""
    found = durable.entry(folder, path.name)
    if found is None or (stat.S_ISREG(found.st_mode) and found.st_uid == os.getuid()):
        return
    kind = "a link" if stat.S_ISLNK(found.st_mode) else "a directory" if stat.S_ISDIR(found.st_mode) else (
        "another user's file" if stat.S_ISREG(found.st_mode) else "not a regular file")  # fmt: skip
    raise ServiceControlError(f"{path} is {kind}, not a unit file of this user's; Voices leaves it and writes nothing.")
