"""The kernel seam reads a cgroup record whole or says it cannot, never empty; it stays on the cgroup2 mount and never
follows a link; and the service's deliberate exit is a plain exit 70 (`voices.spark.custody.seam`).

This Mac has no cgroup2 mount or Linux /proc, so the records are files of a made-up tree (`custody_tree.Tree`).
"""

import errno
import os
import subprocess
import sys
from pathlib import Path

import pytest
from custody_tree import BOOT, UID, Tree

from voices.spark.custody import seam
from voices.spark.custody.seam import Absent, Kernel, Unreadable, place, worker_branch
from voices.spark.grant import new_grant


@pytest.fixture
def tree(tmp_path: Path) -> Tree:
    return Tree(tmp_path)


def test_c_is_the_one_place_of_the_users_voices_unit() -> None:
    assert place(1001) == "user.slice/user-1001.slice/user@1001.service/app.slice/voices.service"
    grant = new_grant()
    assert worker_branch(grant) == f"worker-{grant}"
    for bad in ("voices-1", "../service", "local-image-1"):
        with pytest.raises(ValueError):
            worker_branch(bad)


def test_members_and_population_read_as_the_kernel_writes_them(tree: Tree) -> None:
    tree.cgroup("service", 4100, 4101)
    tree.cgroup("worker-a/inner", 4200)
    kernel = tree.kernel
    assert kernel.members("service") == (4100, 4101)
    assert kernel.members("worker-a") == ()
    assert kernel.populated("worker-a") is True  # Recursive: a member below counts.
    assert kernel.populated() is True
    assert kernel.branches() == ("service", "worker-a")
    tree.cgroup("worker-a/inner")
    assert kernel.populated("worker-a") is False
    assert kernel.members("missing") == Absent(f"{tree.c}/missing")


@pytest.mark.parametrize(
    ("name", "data"),
    [
        ("cgroup.procs", b"4100\n41"),  # Cut short: no final newline.
        ("cgroup.procs", b"4100\nnot-a-pid\n"),
        ("cgroup.procs", b"0\n"),
        ("cgroup.events", b"populated 0\nfrozen"),
        ("cgroup.events", b"frozen 0\n"),
        ("cgroup.events", b"populated 0\npopulated 1\n"),
        ("cgroup.events", b"populated 2\n"),
    ],
)
def test_a_record_cut_short_or_malformed_is_unreadable_never_empty(tree: Tree, name: str, data: bytes) -> None:
    tree.cgroup("service")
    tree.write("service", name, data)
    read = tree.kernel.members("service") if name == "cgroup.procs" else tree.kernel.populated("service")
    assert isinstance(read, Unreadable)


def test_a_symlinked_or_missing_record_is_unreadable(tree: Tree) -> None:
    tree.cgroup("service", 4100)
    tree.link("service", "cgroup.procs")
    assert isinstance(tree.kernel.members("service"), Unreadable)
    (tree.path("service") / "cgroup.events").unlink()
    assert isinstance(tree.kernel.populated("service"), Unreadable)


def test_a_read_that_fails_part_way_is_unreadable(tree: Tree, monkeypatch: pytest.MonkeyPatch) -> None:
    tree.cgroup("service", 4100)
    real_read = os.read
    calls = []

    def failing(fd: int, size: int) -> bytes:
        calls.append(fd)
        if len(calls) > 1:
            raise OSError(errno.EIO, "Input/output error")
        return real_read(fd, 3)

    monkeypatch.setattr(seam.os, "read", failing)
    answer = tree.kernel.members("service")
    monkeypatch.undo()
    assert isinstance(answer, Unreadable) and "read whole" in answer.reason


def test_a_symlinked_branch_is_never_entered_or_listed_past(tree: Tree, tmp_path: Path) -> None:
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    (elsewhere / "cgroup.procs").write_text("")
    (tree.c / "worker-x").symlink_to(elsewhere)
    assert isinstance(tree.kernel.members("worker-x"), Unreadable)
    assert isinstance(tree.kernel.branches(), Unreadable)  # A link among C's branches is not listed past.
    assert isinstance(tree.kernel.kill("worker-x"), Unreadable)


def test_kill_writes_into_cgroup_kill_without_following_a_link(tree: Tree) -> None:
    tree.cgroup("service", 4100)
    assert tree.kernel.kill("service") is None
    assert (tree.path("service") / "cgroup.kill").read_text() == "1"
    tree.link("service", "cgroup.kill")
    assert isinstance(tree.kernel.kill("service"), Unreadable)
    assert (tree.path("service") / "cgroup.kill.real").read_text() == "1"  # Untouched through the link.
    assert tree.kernel.kill("gone") == Absent(f"{tree.c}/gone")


def test_absence_is_only_the_kernels_enoent_under_a_parent_on_the_mount(tree: Tree) -> None:
    kernel = tree.kernel
    for folder in sorted(tree.c.rglob("*"), reverse=True):
        folder.unlink() if not folder.is_dir() else folder.rmdir()
    tree.c.rmdir()
    assert kernel.populated() == Absent(str(tree.c))
    tree.c.parent.rename(tree.c.parent.with_name("other.slice"))
    assert isinstance(kernel.populated(), Unreadable)  # Its parent is missing too: nothing says C is not there.


def test_a_parent_that_cannot_be_read_is_not_absence(tree: Tree) -> None:
    parent = tree.c.parent
    parent.chmod(0o000)
    try:
        answer = tree.kernel.populated()
    finally:
        parent.chmod(0o755)
    assert isinstance(answer, Unreadable)


def test_the_mount_must_be_the_whole_cgroup2_hierarchy_on_its_own_device(tree: Tree) -> None:
    kernel = tree.kernel
    assert kernel.mounted() is None
    for change in ({"kind": "tmpfs"}, {"view": "/user.slice"}, {"device": os.makedev(250, 7)}):
        tree.mount(**change)
        assert isinstance(kernel.mounted(), Unreadable), change
    (tree.proc / "self/mountinfo").write_text("22 1 0:21 / /proc rw - proc proc rw\n")
    assert isinstance(kernel.mounted(), Unreadable)


def test_make_open_and_remove_a_branch(tree: Tree) -> None:
    kernel = Kernel(UID, cgroup_root=tree.root, proc=tree.proc)  # The seam alone: the test plays the kernel's part.
    kernel.make("worker-a")
    with pytest.raises(FileExistsError):
        kernel.make("worker-a")
    (tree.path("worker-a") / "cgroup.procs").touch()
    fd = kernel.open_procs("worker-a")
    try:
        assert not os.get_inheritable(fd)
        os.write(fd, b"4321")
    finally:
        os.close(fd)
    assert (tree.path("worker-a") / "cgroup.procs").read_text() == "4321"
    (tree.path("worker-a") / "cgroup.procs").unlink()
    kernel.remove("worker-a")
    assert not tree.path("worker-a").exists()
    with pytest.raises(ValueError):
        kernel.make("../escape")


def test_open_procs_closes_the_descriptor_when_checking_its_mount_raises(tree, monkeypatch):
    tree.cgroup("worker-a")
    checking = []

    def cannot_check(fd, *_args):
        checking.append(fd)
        raise OSError(errno.ENOMEM, os.strerror(errno.ENOMEM))

    monkeypatch.setattr(seam, "_on_mount", cannot_check)
    with pytest.raises(OSError) as raised:
        tree.kernel.open_procs("worker-a")
    assert raised.value.errno == errno.ENOMEM
    (fd,) = checking
    try:
        os.fstat(fd)
    except OSError as error:
        assert error.errno == errno.EBADF
    else:
        os.close(fd)
        pytest.fail("open_procs leaked the unverified descriptor")


def test_process_records_name_one_cgroup_and_the_no_new_privs_flag(tree: Tree) -> None:
    kernel = tree.kernel
    tree.process(4100, "worker-a")
    tree.process(4101, "service", no_new_privs=False)
    tree.process("self", "/user.slice/user-1001.slice/session-3.scope")
    assert kernel.cgroup_of(4100) == kernel.path("worker-a")
    assert kernel.no_new_privs(4100) is True
    assert kernel.no_new_privs(4101) is False
    assert kernel.cgroup_of() == "/user.slice/user-1001.slice/session-3.scope"
    (tree.proc / "4101" / "cgroup").write_text("12:pids:/x\n0::/y\n")  # A hybrid hierarchy is not cgroup2-only.
    assert isinstance(kernel.cgroup_of(4101), Unreadable)
    assert isinstance(kernel.cgroup_of(4999), Unreadable)
    assert isinstance(kernel.no_new_privs(4999), Unreadable)


def test_boot_id_and_boot_clock(tree: Tree) -> None:
    assert tree.kernel.boot_id() == BOOT
    tree.boot("not-a-boot-id")
    assert isinstance(tree.kernel.boot_id(), Unreadable)
    assert Kernel(UID, proc=tree.proc / "nowhere").boot_id() == Unreadable(
        "the kernel's boot id cannot be read: No such file or directory"
    )
    first = seam.boottime()
    assert seam.boottime() >= first


def test_dying_on_purpose_is_exit_70_with_the_reason_and_no_exception_handler_runs() -> None:
    script = (
        "import atexit, sys\n"
        "from voices.spark.custody.seam import die\n"
        "atexit.register(lambda: print('cleanup ran'))\n"
        "try:\n    die('custody invariant broken')\nexcept BaseException:\n    print('caught')\n"
    )
    done = subprocess.run([sys.executable, "-c", script], capture_output=True, text=True, check=False)
    assert done.returncode == 70
    assert done.stdout == ""
    assert "custody invariant broken" in done.stderr
