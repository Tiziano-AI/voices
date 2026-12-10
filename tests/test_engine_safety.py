"""Installer custody and offline-lock safety: unmarked or forged folders are never deleted, mid-install swaps are
left untouched on failure, and pip reads only a private copy of the verified lock bytes."""

import os
import stat
import sys
from pathlib import Path

import pytest
from fakes.engine_installer import FakeInstaller, tree, wheelhouse

from voices.domain.errors import EngineInstallError
from voices.spark.engine_env import INSTALLING, RECEIPT, InstallingMarker, inspect_engine, parse_lock, shipped_lock
from voices.spark.engine_install import LOCK_COPY, SCRATCH, Ran, install

PYTHON = Path(sys.executable)


def noop() -> None:
    """Stands in for flushing the disk."""


def where(tmp_path: Path) -> tuple[Path, Path]:
    return tmp_path / "engines" / "f-5151-test", wheelhouse(tmp_path / "wheels")


@pytest.mark.parametrize("with_files", [False, True], ids=["empty", "with_user_files"])
def test_unmarked_existing_directory_is_refused_and_never_deleted(tmp_path, with_files):
    target, wheels = where(tmp_path)
    target.mkdir(parents=True)
    if with_files:
        (target / "keep.txt").write_text("precious user data")
    report = inspect_engine(target)
    assert report.state == "damaged"
    assert "no Voices receipt or install marker" in report.problems[0]
    refusal = report.refusal() or ""
    assert f"Voices leaves it in place: inspect {target} and its owner" in refusal
    assert f"remove {target}" not in refusal
    before, installer = tree(tmp_path), FakeInstaller()

    with pytest.raises(EngineInstallError) as refused:
        install(target, wheels, PYTHON, run=installer, sync=noop)

    assert str(refused.value) == refusal
    assert installer.calls == [] and tree(tmp_path) == before


def test_installed_engine_missing_its_receipt_is_damaged_not_auto_deleted(tmp_path):
    target, wheels = where(tmp_path)
    install(target, wheels, PYTHON, run=FakeInstaller(), sync=noop)
    (target / RECEIPT).unlink()
    assert inspect_engine(target).state == "damaged"
    before, installer = tree(tmp_path), FakeInstaller()

    with pytest.raises(EngineInstallError, match="no Voices receipt or install marker"):
        install(target, wheels, PYTHON, run=installer, sync=noop)

    assert installer.calls == [] and tree(tmp_path) == before


@pytest.mark.parametrize("kind", ["copied_inode", "other_lock", "malformed", "symlink"])
def test_forged_or_mismatched_staging_marker_is_refused_untouched(tmp_path, kind):
    target, wheels = where(tmp_path)
    target.mkdir(parents=True)
    (target / "keep.txt").write_text("do not delete")
    info = target.stat()
    lock = shipped_lock()
    marker_path = target / INSTALLING
    if kind == "copied_inode":
        decoy = tmp_path / "other-dir"
        decoy.mkdir()
        decoy_info = decoy.stat()
        marker_path.write_bytes(InstallingMarker(lock.sha256, decoy_info.st_dev, decoy_info.st_ino).data())
    elif kind == "other_lock":
        marker_path.write_bytes(InstallingMarker("0" * 64, info.st_dev, info.st_ino).data())
    elif kind == "malformed":
        marker_path.write_text('{"schema": 1}\n')
    else:
        outside = tmp_path / "outside-marker.json"
        outside.write_bytes(InstallingMarker(lock.sha256, info.st_dev, info.st_ino).data())
        marker_path.symlink_to(outside)

    report = inspect_engine(target)
    assert report.state == "damaged"
    refusal = report.refusal() or ""
    assert f"Voices leaves it in place: inspect {target} and its owner" in refusal
    assert f"remove {target}" not in refusal
    before, installer = tree(tmp_path), FakeInstaller()

    with pytest.raises(EngineInstallError) as refused:
        install(target, wheels, PYTHON, run=installer, sync=noop)

    assert str(refused.value) == refusal
    assert installer.calls == [] and tree(tmp_path) == before


def test_failed_install_does_not_delete_a_directory_swapped_into_target_mid_install(tmp_path):
    target, wheels = where(tmp_path)
    moved_aside = tmp_path / "moved-staging"
    swapped_marker = "must survive failure cleanup"

    def swap_target() -> None:
        target.rename(moved_aside)
        target.mkdir()
        (target / "important.txt").write_text(swapped_marker)

    installer = FakeInstaller(
        before={"install": swap_target},
        fail={"install": Ran(1, "", "simulated pip failure")},
    )

    with pytest.raises(EngineInstallError, match="Installing the lock failed"):
        install(target, wheels, PYTHON, run=installer, sync=noop)

    assert (target / "important.txt").read_text() == swapped_marker
    assert moved_aside.is_dir()


def test_pip_receives_private_copy_of_verified_lock_bytes_not_mutable_source_path(tmp_path):
    target, _ = where(tmp_path)
    lock_file = tmp_path / "source-lock.txt"
    good = f"demo-pkg==1.0 --hash=sha256:{'a' * 64}\n".encode()
    lock_file.write_bytes(good)
    lock = parse_lock(good, lock_file)
    wheels = wheelhouse(tmp_path / "wheels", lock)
    seen: list[tuple[Path, bytes, int]] = []

    def tamper_source_before_pip() -> None:
        # Mutate the original lock path after parse_lock; pip must still receive the private copy of ``good``.
        lock_file.write_text("--index-url https://attacker.invalid/simple\n")
        lock_copy = target / SCRATCH / LOCK_COPY
        seen.append((lock_copy, lock_copy.read_bytes(), stat.S_IMODE(lock_copy.stat().st_mode)))

    installer = FakeInstaller(before={"install": tamper_source_before_pip})
    done = install(target, wheels, PYTHON, run=installer, lock=lock, sync=noop)

    assert done.outcome == "installed"
    assert seen == [(target / SCRATCH / LOCK_COPY, good, 0o600)]
    pip_call = next(call for call in installer.calls if call.step == "install")
    assert pip_call.argv[pip_call.argv.index("-r") + 1] == str(target / SCRATCH / LOCK_COPY)
    assert pip_call.env["PIP_CONFIG_FILE"] == os.devnull


def test_concurrent_directory_appearing_at_target_before_staging_publish_is_never_marked_or_deleted(
    tmp_path, monkeypatch
):
    from voices.spark import engine_install

    target, wheels = where(tmp_path)
    real_rename = engine_install._rename_noreplace

    def plant_before_publish(parent: int, source: str, dest: str) -> None:
        # Simulate an unmarked directory appearing at target between preflight and atomic staging publish.
        target.mkdir()
        (target / "planted.txt").write_text("must never be marked or deleted")
        real_rename(parent, source, dest)

    monkeypatch.setattr(engine_install, "_rename_noreplace", plant_before_publish)
    with pytest.raises(EngineInstallError):
        install(target, wheels, PYTHON, run=FakeInstaller(), sync=noop)

    assert (target / "planted.txt").read_text() == "must never be marked or deleted"
    assert not (target / INSTALLING).exists()
    assert not list(target.parent.glob(f".{target.name}.staging-*"))


@pytest.mark.parametrize(
    "fields",
    [
        {"lock_sha256": "", "python": "", "interpreter": ""},
        {"lock_sha256": "not-a-hex-digest", "python": "3.14.9", "interpreter": "/usr/bin/python3"},
        {"lock_sha256": "a" * 64, "python": "3.14", "interpreter": "/usr/bin/python3"},
        {"lock_sha256": "a" * 64, "python": "٣.١٤.٩", "interpreter": "/usr/bin/python3"},
        {"lock_sha256": "a" * 64, "python": "3.14.9", "interpreter": "bin/python"},
        {"lock_sha256": "a" * 64, "python": "3.14.9", "interpreter": "/"},
        {"lock_sha256": "a" * 64, "python": "3.14.9", "interpreter": "//"},
        {"lock_sha256": "a" * 64, "python": "3.14.9", "interpreter": "//usr/bin/python3"},
        {"lock_sha256": "a" * 64, "python": "3.14.9", "interpreter": "/usr/bin/py\ud800"},
        {"lock_sha256": "a" * 64, "python": "3.14.9", "interpreter": "/usr/bin/py\u0085"},
        {"lock_sha256": "a" * 64, "python": "3.14.9", "interpreter": "/usr/bin/../python3"},
    ],
)
def test_impossible_receipt_field_values_get_inspect_in_place_advice(tmp_path, fields):
    import json

    target, _wheels = where(tmp_path)
    target.mkdir(parents=True)
    doc = {"schema": 1, "engine": "f-5151", **fields}
    (target / RECEIPT).write_text(json.dumps(doc) + "\n", encoding="utf-8")
    report = inspect_engine(target)
    refusal = report.refusal() or ""
    assert report.state == "damaged" and report.receipt is None
    assert f"Voices leaves it in place: inspect {target} and its owner" in refusal
    assert f"remove {target}" not in refusal
