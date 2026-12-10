"""The census proves a dead instance gone from `C`, reading the old launcher's branch before any worker branch, and
proves nothing from a record it cannot read whole (`voices.spark.custody.census`)."""

from pathlib import Path

import pytest
from custody_tree import Tree

from voices.spark.custody.census import ProvedEmpty, Survivors, census
from voices.spark.custody.seam import Unreadable

PID = 4100
WORKER = "worker-voices-2b7e0c7a-1d2f-4b8e-9a51-6f0c3d4e5a6b"


@pytest.fixture
def tree(tmp_path: Path) -> Tree:
    """`C` as the stop-time settle finds it after its kills: itself alone in `.control`, every other branch empty."""
    tree = Tree(tmp_path)
    tree.cgroup(".control", PID)
    tree.cgroup("service")
    tree.cgroup(WORKER)
    return tree


def test_an_emptied_place_is_proved_from_inside(tree: Tree) -> None:
    assert census(tree.kernel, (".control", PID)) == ProvedEmpty()


def test_the_next_start_is_proved_alone_in_service(tmp_path: Path) -> None:
    tree = Tree(tmp_path)
    tree.cgroup("service", PID)
    tree.cgroup(WORKER)
    assert census(tree.kernel, ("service", PID)) == ProvedEmpty()
    tree.cgroup("service", PID, 4101)  # An old helper beside it.
    assert census(tree.kernel, ("service", PID)) == Survivors((("service", (4101,)),))


def test_the_old_launchers_branch_is_read_before_any_worker_branch(tree: Tree) -> None:
    tree.cgroup("aaa-unexpected")  # Sorts before service: still read after it.
    census(tree.kernel, (".control", PID))
    reads = [branch for kind, branch in tree.kernel.events if kind == "populated"]
    assert reads[0] == "service"
    assert reads.index("service") < reads.index(WORKER)
    assert reads.index("service") < reads.index("aaa-unexpected")
    own = [index for index, (_, branch) in enumerate(tree.kernel.events) if branch == ".control"]
    assert own and max(own) < tree.kernel.events.index(("populated", WORKER))


def test_a_survivor_in_an_unexpected_branch_or_deep_below_is_found(tree: Tree) -> None:
    tree.cgroup("strays/deeper", 4300)
    answer = census(tree.kernel, (".control", PID))
    assert answer == Survivors((("strays", ()),))
    assert "C/strays" in answer.reason


def test_a_survivor_in_a_worker_branch_or_the_old_service_is_found(tree: Tree) -> None:
    tree.cgroup(WORKER, 4200, 4201)
    tree.cgroup("service", 4000)
    answer = census(tree.kernel, (".control", PID))
    assert answer == Survivors((("service", (4000,)), (WORKER, (4200, 4201))))


def test_a_process_directly_in_c_survives(tree: Tree) -> None:
    tree.cgroup("", 4400)
    assert census(tree.kernel, (".control", PID)) == Survivors((("", (4400,)),))


def test_the_callers_own_branch_must_hold_it_alone_with_nothing_below(tree: Tree) -> None:
    tree.cgroup(".control", PID, 4500)
    assert census(tree.kernel, (".control", PID)) == Survivors(((".control", (4500,)),))
    tree.cgroup(".control", PID)
    tree.cgroup(".control/inner", 4501)
    assert census(tree.kernel, (".control", PID)) == Survivors(((".control/inner", (4501,)),))
    tree.cgroup(".control/inner")
    tree.cgroup(".control", 4600)  # The kernel's own list no longer has the caller in it.
    assert isinstance(census(tree.kernel, (".control", PID)), Unreadable)


@pytest.mark.parametrize(
    ("branch", "name", "data"),
    [
        (WORKER, "cgroup.events", b"populated 0\nfro"),
        ("service", "cgroup.events", b""),
        ("", "cgroup.procs", b"4400"),
        (".control", "cgroup.procs", b"4100\n41"),
    ],
)
def test_a_branch_read_in_part_proves_nothing(tree: Tree, branch: str, name: str, data: bytes) -> None:
    tree.write(branch, name, data)
    assert isinstance(census(tree.kernel, (".control", PID)), Unreadable)


def test_an_unreadable_or_symlinked_branch_proves_nothing(tree: Tree) -> None:
    tree.link(WORKER, "cgroup.events")
    assert isinstance(census(tree.kernel, (".control", PID)), Unreadable)


def test_inside_the_unit_c_cannot_be_absent(tree: Tree) -> None:
    for path in sorted(tree.c.rglob("*"), reverse=True):
        path.rmdir() if path.is_dir() else path.unlink()
    tree.c.rmdir()
    assert isinstance(census(tree.kernel, (".control", PID)), Unreadable)


def test_a_wrong_mount_proves_nothing_from_anywhere(tree: Tree) -> None:
    tree.mount(kind="tmpfs")
    assert isinstance(census(tree.kernel, (".control", PID)), Unreadable)
    assert isinstance(census(tree.kernel), Unreadable)


def test_from_outside_c_empty_or_absent_is_proved(tmp_path: Path) -> None:
    tree = Tree(tmp_path)
    tree.cgroup(WORKER)
    assert census(tree.kernel) == ProvedEmpty()
    for path in sorted(tree.c.rglob("*"), reverse=True):
        path.rmdir() if path.is_dir() else path.unlink()
    tree.c.rmdir()
    assert census(tree.kernel) == ProvedEmpty()


def test_from_outside_a_population_names_where_it_is(tmp_path: Path) -> None:
    tree = Tree(tmp_path)
    tree.cgroup(WORKER, 4200)
    tree.cgroup("service")
    assert census(tree.kernel) == Survivors(((WORKER, (4200,)),))


def test_from_outside_a_permission_error_or_a_missing_parent_is_not_absence(tmp_path: Path) -> None:
    tree = Tree(tmp_path)
    for path in sorted(tree.c.rglob("*"), reverse=True):
        path.rmdir() if path.is_dir() else path.unlink()
    tree.c.rmdir()
    parent = tree.c.parent
    parent.chmod(0o000)
    try:
        assert isinstance(census(tree.kernel), Unreadable)
    finally:
        parent.chmod(0o755)
    parent.rmdir()
    assert isinstance(census(tree.kernel), Unreadable)
