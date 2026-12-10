"""A pinned checkpoint counts as present only when its snapshot holds whole every file the hub records for that
revision (`trees/<revision>.json`), and `voices model fetch --download` completes an interrupted one in place.

The hub folders are `fakes/hub.py`'s. No test reaches the network: the Hugging Face client's two network calls are
replaced by ones that fail the test, and the download is either a stand-in that acts as the client does (it records
the revision, then fetches only the files not already in the snapshot) or the real client with its network refused.
"""

import os
from dataclasses import replace
from pathlib import Path

import httpx2
import huggingface_hub.constants
import huggingface_hub.file_download
import pytest
from fakes import hub as fake
from spark_cli_rig import run, said

from voices import cli_engine
from voices.catalog import SPARK
from voices.checkpoints import find_checkpoints, snapshot_folder
from voices.domain.errors import ModelFetchError
from voices.spark.places import SparkPlaces, check

DESIGN, BASE, ASR, ALIGN = (SPARK.pins[role] for role in ("design", "base", "asr", "align"))
CONFIG = "config.json"
FIRST, SECOND = "model-00001-of-00002.safetensors", "model-00002-of-00002.safetensors"


@pytest.fixture(autouse=True)
def no_network(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Every request the Hugging Face client could send, refused; returns the files it asked the Hub about."""
    asked: list[str] = []

    def metadata(**call: object) -> None:
        asked.append(str(call["filename"]))
        raise OSError("no network in tests")

    def send(*_args: object, **_kwargs: object) -> None:
        raise AssertionError("the Hugging Face client sent a request")

    monkeypatch.setattr(huggingface_hub.file_download, "_get_metadata_or_catch_error", metadata)
    monkeypatch.setattr(httpx2.Client, "send", send)
    monkeypatch.setattr(huggingface_hub.constants, "HF_HUB_OFFLINE", False)
    return asked


@pytest.fixture
def hub(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    """DGX's hub on a Spark home: design whole, base fetched as far as its config, recognition with one of its two
    weight files and the other's blob never finished, alignment's folder there but its revision never recorded."""
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setattr(cli_engine, "current_home", lambda: "spark")
    folder = tmp_path / "home/.local/share/dgx/models/hub"
    fake.whole(folder, DESIGN)
    fake.record(folder, BASE)
    fake.place(folder, BASE, [CONFIG])
    fake.record(folder, ASR)
    fake.place(folder, ASR, [CONFIG, FIRST])
    (fake.repository(folder, ASR) / "blobs" / "unfinished.incomplete").write_bytes(b"second half")
    fake.place(folder, ALIGN, [CONFIG])
    return folder


class Client:
    """The download, acting as the client does with a full commit: record the revision, then fetch each file the
    snapshot does not already hold, never touching one it holds. ``stop_after`` files, it fails, as a cut does."""

    def __init__(self, stop_after: int | None = None) -> None:
        self.fetched: list[tuple[str, str]] = []
        self.stop_after = stop_after

    def __call__(self, model_id: str, revision: str, folder: Path) -> Path:
        (pin,) = [pin for pin in SPARK.pins.values() if (pin.model_id, pin.revision) == (model_id, revision)]
        if not (fake.repository(folder, pin) / "trees" / f"{revision}.json").exists():
            fake.record(folder, pin)
        snapshot = snapshot_folder(folder, pin)
        for name in fake.FILES:
            if not (snapshot / name).exists():
                if self.stop_after is not None and len(self.fetched) == self.stop_after:
                    raise ModelFetchError(f"Cannot fetch {model_id}: the connection was cut.")
                if (snapshot / name).is_symlink():
                    (snapshot / name).unlink()  # The client links again a file whose blob it has just finished.
                fake.place(folder, pin, [name])
                self.fetched.append((pin.model_id, name))
        return snapshot


def test_each_snapshot_is_present_only_when_it_holds_every_file_its_revision_records(hub):
    found = {checkpoint.role: checkpoint for checkpoint in find_checkpoints(SPARK, hub)}
    assert {role: (pin.state, pin.present) for role, pin in found.items()} == {
        "design": ("complete", True), "base": ("incomplete", False), "asr": ("incomplete", False),
        "align": ("unrecorded", False),
    }  # fmt: skip
    assert (found["base"].missing_files, found["asr"].missing_files) == ((FIRST, SECOND), (SECOND,))
    assert found["design"].missing_files == () and found["align"].missing_files is None


def test_a_file_of_another_size_than_recorded_or_a_link_to_no_blob_is_not_whole(hub):
    weights = snapshot_folder(hub, DESIGN) / FIRST
    weights.resolve().write_bytes(b"cut short")
    (design,) = [pin for pin in find_checkpoints(SPARK, hub) if pin.role == "design"]
    assert (design.state, design.missing_files) == ("incomplete", (FIRST,))
    weights.resolve().unlink()
    (design,) = [pin for pin in find_checkpoints(SPARK, hub) if pin.role == "design"]
    assert (design.state, design.missing_files) == ("incomplete", (FIRST,))


def test_a_hub_without_the_snapshot_says_missing(tmp_path):
    (design, *_) = find_checkpoints(SPARK, tmp_path / "hub")
    assert (design.state, design.present, design.missing_files) == ("missing", False, None)


def test_doctor_and_the_service_say_in_words_what_each_snapshot_lacks_and_how_to_complete_it(hub):
    refusals = check(replace(SparkPlaces.default(), hub=hub)).refusals()
    words = {role: next(line for line in refusals if pin.model_id in line) for role, pin in SPARK.pins.items()
             if role != "design"}  # fmt: skip
    assert words["base"] == (
        f"The speech checkpoint {BASE.model_id} at revision {BASE.revision} is incomplete in {hub}: "
        f"{snapshot_folder(hub, BASE)} lacks 2 of the 3 files the hub records for that revision ({FIRST}, {SECOND}). "
        "`voices model fetch --download` completes it in place."
    )
    assert words["asr"].endswith(f"lacks 1 of the 3 files the hub records for that revision ({SECOND}). "
                                 "`voices model fetch --download` completes it in place.")  # fmt: skip
    assert words["align"] == (
        f"The word alignment checkpoint {ALIGN.model_id} at revision {ALIGN.revision} cannot be checked in {hub}: "
        f"{snapshot_folder(hub, ALIGN)} is there, but the hub holds no usable record of the files that revision has. "
        "`voices model fetch --download` records it and fetches what it lacks."
    )
    assert not any(DESIGN.model_id in line for line in refusals)


def test_model_fetch_reports_each_state_and_changes_nothing(hub):
    before = fake.tree(hub)
    status, doc = run("model", "fetch")
    assert status == 0 and (doc["home"], doc["download"], doc["hub"]) == ("spark", False, str(hub))
    assert doc["missing"] == ["base", "asr", "align"] and doc["fetched"] == []
    assert doc["checkpoints"]["base"] == {
        "model_id": BASE.model_id, "revision": BASE.revision, "snapshot": str(snapshot_folder(hub, BASE)),
        "present": False, "state": "incomplete", "missing_files": [FIRST, SECOND],
    }  # fmt: skip
    assert {role: (pin["present"], pin["state"], pin["missing_files"]) for role, pin in doc["checkpoints"].items()} == {
        "design": (True, "complete", []), "base": (False, "incomplete", [FIRST, SECOND]),
        "asr": (False, "incomplete", [SECOND]), "align": (False, "unrecorded", None),
    }  # fmt: skip
    status, lines = said("model", "fetch")
    assert lines[0] == f"voice design: {DESIGN.model_id} at {DESIGN.revision}, complete."
    assert lines[1] == f"speech: {BASE.model_id} at {BASE.revision}, incomplete: lacks 2 of 3 files."
    assert lines[3] == f"word alignment: {ALIGN.model_id} at {ALIGN.revision}, not recorded: cannot be checked."
    assert lines[-1] == (
        f"3 of 4 pinned checkpoints are not whole in {hub}: `voices model fetch --download` fetches what they lack."
    )
    assert fake.tree(hub) == before


def test_download_completes_each_pin_in_place_fetching_only_what_it_lacks(hub, monkeypatch):
    client = Client()
    monkeypatch.setattr(cli_engine, "_download", client)
    kept = {name: value for name, value in fake.tree(hub).items() if not (hub / name).is_dir()}

    status, doc = run("model", "fetch", "--download")

    assert status == 0 and (doc["fetched"], doc["missing"]) == (["base", "asr", "align"], [])
    assert all(pin["state"] == "complete" for pin in doc["checkpoints"].values())
    assert client.fetched == [(BASE.model_id, FIRST), (BASE.model_id, SECOND), (ASR.model_id, SECOND),
                              (ALIGN.model_id, FIRST), (ALIGN.model_id, SECOND)]  # fmt: skip
    after = fake.tree(hub)
    assert {name: after.get(name) for name in kept} == kept  # Every file and link already there, as it was.
    assert run("model", "fetch", "--download")[1]["fetched"] == [] and len(client.fetched) == 5
    assert said("model", "fetch")[1][-1] == f"Every pinned checkpoint is whole in {hub}."


def test_a_download_cut_part_way_keeps_what_arrived_and_says_what_is_still_lacking(hub, monkeypatch):
    monkeypatch.setattr(cli_engine, "_download", Client(stop_after=1))
    status, doc = run("model", "fetch", "--download")
    assert status == 5 and doc["error"]["code"] == "model_fetch_failed"
    assert "the connection was cut" in doc["error"]["message"]
    (base, *_) = [pin for pin in find_checkpoints(SPARK, hub) if pin.role == "base"]
    assert (base.state, base.missing_files) == ("incomplete", (SECOND,))  # FIRST arrived and stays.


def test_a_download_that_lands_incomplete_fails_naming_what_it_lacks(hub, monkeypatch):
    monkeypatch.setattr(cli_engine, "_download", lambda _model, _revision, folder: snapshot_folder(folder, BASE))
    status, doc = run("model", "fetch", "--download")
    assert status == 5 and doc["error"]["code"] == "model_fetch_failed"
    assert doc["error"]["message"] == (
        f"Fetching {BASE.model_id} at {BASE.revision} ended with {snapshot_folder(hub, BASE)} still lacking 2 of the "
        f"3 files the hub records for that revision ({FIRST}, {SECOND})."
    )


def test_a_file_there_but_not_the_recorded_size_is_named_since_the_client_keeps_what_it_holds(hub, monkeypatch):
    (snapshot_folder(hub, DESIGN) / FIRST).resolve().write_bytes(b"cut short")
    monkeypatch.setattr(cli_engine, "_download", Client())
    status, doc = run("model", "fetch", "--download")
    assert status == 5 and doc["error"]["message"] == (
        f"Fetching {DESIGN.model_id} at {DESIGN.revision} ended with {snapshot_folder(hub, DESIGN)} still lacking 1 of "
        f"the 3 files the hub records for that revision ({FIRST}); {FIRST} is there but not the size the hub records, "
        "and the client does not fetch again a file the snapshot holds."
    )


def test_the_real_client_asks_the_hub_only_for_the_files_the_snapshot_lacks_and_deletes_nothing(hub, no_network):
    config = snapshot_folder(hub, BASE) / CONFIG
    before = (os.readlink(config), config.resolve().stat().st_ino, config.read_bytes())
    status, doc = run("model", "fetch", "--download")
    assert status == 5 and doc["error"]["code"] == "model_fetch_failed"
    # Only base's weight files, which it lacks; the client stops at the first refusal, so maybe only one of them.
    assert no_network and set(no_network) <= {FIRST, SECOND}
    assert (os.readlink(config), config.resolve().stat().st_ino, config.read_bytes()) == before
    assert (snapshot_folder(hub, DESIGN) / FIRST).is_file()


def test_reading_never_downloads_even_where_the_hub_could_be_reached(hub, monkeypatch, no_network):
    def refuse(*_args: object) -> Path:
        raise AssertionError("only --download fetches")

    monkeypatch.setattr(cli_engine, "_download", refuse)
    assert run("model", "fetch")[0] == 0
    check(replace(SparkPlaces.default(), hub=hub)).refusals()
    assert no_network == []


def test_malformed_tree_json_list_is_reported_as_unrecorded_not_attribute_error(hub):
    trees = hub / f"models--{DESIGN.model_id.replace('/', '--')}" / "trees"
    (trees / f"{DESIGN.revision}.json").write_text("[]", encoding="utf-8")
    (design,) = [pin for pin in find_checkpoints(SPARK, hub) if pin.role == "design"]
    assert design.state == "unrecorded" and not design.present


def test_tree_cache_is_read_once_and_transient_io_error_propagates(hub, monkeypatch):
    import errno

    from voices.checkpoints import find_checkpoint

    reads: list[Path] = []
    real_read_bytes = Path.read_bytes

    def counting_read(self: Path) -> bytes:
        if self.parent.name == "trees" and self.suffix == ".json":
            reads.append(self)
        return real_read_bytes(self)

    monkeypatch.setattr(Path, "read_bytes", counting_read)
    design = find_checkpoint("design", DESIGN, hub)
    assert design.state == "complete"
    assert reads == [hub / f"models--{DESIGN.model_id.replace('/', '--')}" / "trees" / f"{DESIGN.revision}.json"]

    def failing_read(self: Path) -> bytes:
        if self.parent.name == "trees" and self.suffix == ".json":
            raise OSError(errno.EIO, os.strerror(errno.EIO))
        return real_read_bytes(self)

    monkeypatch.setattr(Path, "read_bytes", failing_read)
    with pytest.raises(OSError, match="Input/output error"):
        find_checkpoints(SPARK, hub)


@pytest.mark.parametrize(
    "raw",
    [
        '{"format_version": 1, "files": {"bad\\ud800.json": {"blob_id": "abc", "size": 1}}}',
        '{"format_version": 1, "files": {"' + "a" * 256 + '": {"blob_id": "abc", "size": 1}}}',
    ],
    ids=["unpaired-surrogate", "overlong-component"],
)
def test_unusable_tree_entry_names_classify_as_unrecorded(hub, raw):
    from voices.checkpoints import find_checkpoint

    trees = hub / f"models--{DESIGN.model_id.replace('/', '--')}" / "trees"
    (trees / f"{DESIGN.revision}.json").write_text(raw, encoding="utf-8")
    design = find_checkpoint("design", DESIGN, hub)
    assert design.state == "unrecorded" and not design.present


def test_enametoolong_on_tree_entry_stat_classifies_as_unrecorded(hub, monkeypatch):
    import errno

    from voices import checkpoints
    from voices.checkpoints import find_checkpoint

    real_stat = os.stat

    def too_long(path: object, *args: object, **kwargs: object) -> os.stat_result:
        if str(path).endswith(FIRST):
            raise OSError(errno.ENAMETOOLONG, os.strerror(errno.ENAMETOOLONG))
        return real_stat(path, *args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(checkpoints.os, "stat", too_long)
    design = find_checkpoint("design", DESIGN, hub)
    assert design.state == "unrecorded" and not design.present
