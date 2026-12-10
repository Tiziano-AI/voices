"""Putting the unit file in place: a new file of an unguessable name beside it, made exclusively without following a
link, flushed and renamed over the earlier unit; a link or anything but this user's regular file at either name is
refused and left as it was.
"""

import os
import stat
from pathlib import Path

import pytest

from voices.domain.errors import ServiceControlError
from voices.spark import unit
from voices.spark.unit import write_unit

TEXT = "[Unit]\nDescription=Voices\n"


class Os:
    """``os`` as ``voices.spark.unit`` alone sees it, with the calls a test replaces."""

    def __init__(self, **replaced: object) -> None:
        self.__dict__.update(replaced)

    def __getattr__(self, name: str) -> object:
        return getattr(os, name)


@pytest.fixture
def path(tmp_path: Path) -> Path:
    return tmp_path / "config" / "systemd" / "user" / "voices.service"


def names(folder: Path) -> list[str]:
    return sorted(entry.name for entry in folder.iterdir())


def test_the_unit_is_written_whole_under_a_name_nobody_could_guess_and_renamed_into_place(path, monkeypatch):
    made: list[str] = []

    def watch(name: object, flags: int, mode: int = 0o777, *, dir_fd: int | None = None) -> int:
        if dir_fd is not None and str(name).startswith(".voices.service."):
            made.append(str(name))
            exclusive = os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
            assert flags & exclusive == exclusive, "the temporary file must be created exclusively, never followed"
        return os.open(name, flags, mode, dir_fd=dir_fd)  # type: ignore[arg-type]

    monkeypatch.setattr(unit, "os", Os(open=watch))
    write_unit(path, "old\n")
    write_unit(path, TEXT)
    monkeypatch.undo()

    assert path.read_text() == TEXT and names(path.parent) == ["voices.service"]
    assert stat.S_ISREG(path.lstat().st_mode) and path.stat().st_mode & 0o022 == 0
    assert len(made) == 2 and made[0] != made[1]  # Each install picks a fresh random name.
    assert all(len(name) >= len(".voices.service..new") + 16 for name in made)


@pytest.mark.parametrize("planted", ["link to a file", "dangling link", "directory", "fifo"])
def test_a_link_or_other_object_planted_at_the_units_name_is_refused_and_left(path, tmp_path, planted):
    path.parent.mkdir(parents=True)
    victim = tmp_path / "victim.txt"
    victim.write_text("keep me\n")
    if planted == "link to a file":
        path.symlink_to(victim)
    elif planted == "dangling link":
        path.symlink_to(tmp_path / "nowhere")
    elif planted == "directory":
        path.mkdir()
    else:
        os.mkfifo(path)

    with pytest.raises(ServiceControlError) as refused:
        write_unit(path, TEXT)

    assert str(path) in str(refused.value)
    assert victim.read_text() == "keep me\n" and not (tmp_path / "nowhere").exists()
    assert names(path.parent) == ["voices.service"]  # The planted object stays, and no temporary is left.
    assert path.is_symlink() == ("link" in planted)


@pytest.mark.parametrize("planted", ["link", "file"])
def test_anything_already_at_the_temporary_name_is_refused_and_left(path, tmp_path, monkeypatch, planted):
    path.parent.mkdir(parents=True)
    path.write_text("old\n")
    victim = tmp_path / "victim.txt"
    victim.write_text("keep me\n")
    monkeypatch.setattr(unit, "_token", lambda: "f" * 32)  # A test can guess it; nobody else can.
    temporary = path.parent / f".voices.service.{'f' * 32}.new"
    if planted == "link":
        temporary.symlink_to(victim)
    else:
        temporary.write_text("planted\n")

    with pytest.raises(ServiceControlError):
        write_unit(path, TEXT)

    assert victim.read_text() == "keep me\n" and path.read_text() == "old\n"
    assert temporary.is_symlink() if planted == "link" else temporary.read_text() == "planted\n"
    assert names(path.parent) == sorted(["voices.service", temporary.name])


def test_a_write_that_fails_leaves_the_earlier_unit_and_no_temporary(path, monkeypatch):
    write_unit(path, "old\n")

    def no_space(_fd: int, _data: object) -> int:
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(unit, "os", Os(write=no_space))
    with pytest.raises(ServiceControlError, match="No space left on device"):
        write_unit(path, TEXT)
    monkeypatch.undo()
    assert path.read_text() == "old\n" and names(path.parent) == ["voices.service"]


def test_a_link_at_the_old_predictable_name_is_never_written_through(path, tmp_path):
    path.parent.mkdir(parents=True)
    victim = tmp_path / "victim.txt"
    victim.write_text("keep me\n")
    (path.parent / ".voices.service.new").symlink_to(victim)
    write_unit(path, TEXT)
    assert victim.read_text() == "keep me\n" and path.read_text() == TEXT
