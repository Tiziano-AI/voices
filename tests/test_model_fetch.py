"""``voices model fetch``: each home's pinned checkpoints as found in the hub folder it reads, nothing changed unless
``--download``, which fetches only the missing ones at exactly their pinned commits into that folder.

The download is a stand-in that lays out a snapshot as the Hugging Face client does; the last tests hold
:func:`voices.adapter.model_snapshot.download_snapshot` to what it asks of that client.
"""

from dataclasses import replace
from pathlib import Path

import huggingface_hub.constants
import pytest
from fakes.engine_installer import tree
from spark_cli_rig import run, said

from voices import cli_engine
from voices.adapter import model_snapshot
from voices.catalog import MAC, SPARK
from voices.checkpoints import snapshot_folder
from voices.domain.errors import InvalidInputError, ModelFetchError
from voices.spark.places import SparkPlaces, check

DESIGN = "Qwen/Qwen3-TTS-12Hz-1.7B-VoiceDesign"
DESIGN_AT = "5ecdb67327fd37bb2e042aab12ff7391903235d3"


class Downloads:
    """The checkpoint download: records each call and lays out ``models--<org>--<name>/snapshots/<revision>/``
    with a ``config.json`` in the hub folder it is handed, or lands where a test says."""

    def __init__(self, landing: Path | None = None, config: bool = True) -> None:
        self.calls: list[tuple[str, str, Path]] = []
        self.landing, self.config = landing, config

    def __call__(self, model_id: str, revision: str, hub: Path) -> Path:
        self.calls.append((model_id, revision, hub))
        snapshot = self.landing or hub / f"models--{model_id.replace('/', '--')}" / "snapshots" / revision
        snapshot.mkdir(parents=True, exist_ok=True)  # A partial snapshot may already be there.
        if self.config:
            (snapshot / "config.json").write_text("{}")
        return snapshot


@pytest.fixture
def spark(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    """A DGX Spark home under ``tmp_path/home`` with DGX's hub holding the design and speech snapshots whole and
    the recognition one without its ``config.json``; returns the hub."""
    home = tmp_path / "home"
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setattr(cli_engine, "current_home", lambda: "spark")
    monkeypatch.setattr(huggingface_hub.constants, "HF_HUB_OFFLINE", False)
    hub = home / ".local/share/dgx/models/hub"
    for role in ("design", "base", "asr"):
        snapshot_folder(hub, SPARK.pins[role]).mkdir(parents=True)
    for role in ("design", "base"):
        (snapshot_folder(hub, SPARK.pins[role]) / "config.json").write_text("{}")
    return hub


def test_without_download_it_reports_each_pin_and_whether_its_snapshot_is_there_and_changes_nothing(spark, monkeypatch):
    download = Downloads()
    monkeypatch.setattr(cli_engine, "_download", download)
    before = tree(spark)

    status, doc = run("model", "fetch")

    assert status == 0 and (doc["home"], doc["download"], doc["hub"]) == ("spark", False, str(spark))
    assert doc["checkpoints"]["design"] == {
        "model_id": DESIGN, "revision": DESIGN_AT, "present": True,
        "snapshot": str(spark / f"models--Qwen--Qwen3-TTS-12Hz-1.7B-VoiceDesign/snapshots/{DESIGN_AT}"),
    }  # fmt: skip
    assert {role: pin["present"] for role, pin in doc["checkpoints"].items()} == {
        "design": True, "base": True, "asr": False, "align": False,
    }  # fmt: skip
    assert {role: pin["revision"] for role, pin in doc["checkpoints"].items()} == {
        role: pin.revision for role, pin in SPARK.pins.items()
    }
    assert (doc["fetched"], doc["missing"]) == ([], ["asr", "align"])
    assert download.calls == [] and tree(spark) == before
    status, lines = said("model", "fetch")
    assert lines[0] == f"voice design: {DESIGN} at {DESIGN_AT}, present."
    assert (
        lines[-1]
        == f"2 of 4 pinned checkpoints are not in {spark}: `voices model fetch --download` fetches them there."
    )


def test_download_fetches_only_the_missing_ones_at_their_full_pinned_commits_into_dgxs_hub(spark, monkeypatch):
    download = Downloads()
    monkeypatch.setattr(cli_engine, "_download", download)
    before = tree(spark)

    status, doc = run("model", "fetch", "--download")

    assert status == 0 and (doc["fetched"], doc["missing"]) == (["asr", "align"], [])
    assert download.calls == [
        ("Qwen/Qwen3-ASR-1.7B-hf", "bcd2b5b7f32b480ab5790554cfa8347f246a14f3", spark),
        ("Qwen/Qwen3-ForcedAligner-0.6B-hf", "c07281df297b9905d24a508279258cccf987a064", spark),
    ]
    assert all(pin["present"] for pin in doc["checkpoints"].values())
    added = set(tree(spark)) - set(before)
    assert all(
        name.startswith(("models--Qwen--Qwen3-ASR-1.7B-hf", "models--Qwen--Qwen3-ForcedAligner")) for name in added
    )
    assert {key: value for key, value in tree(spark).items() if key in before} == before  # The rest is untouched.
    status, lines = said("model", "fetch", "--download")
    assert status == 0 and lines[-1] == f"Every pinned checkpoint is in {spark}."
    assert len(download.calls) == 2  # Nothing is fetched again.


@pytest.mark.parametrize("landing", ["elsewhere", "no config"])
def test_a_fetch_that_does_not_land_as_its_pinned_snapshot_fails(spark, monkeypatch, tmp_path, landing):
    elsewhere = spark / "models--Qwen--Qwen3-ASR-1.7B-hf" / "snapshots" / ("f" * 40)
    download = Downloads(elsewhere) if landing == "elsewhere" else Downloads(config=False)
    monkeypatch.setattr(cli_engine, "_download", download)
    status, doc = run("model", "fetch", "--download")
    assert status == 5 and doc["error"]["code"] == "model_fetch_failed"
    assert "not in its pinned snapshot" in doc["error"]["message"] and len(download.calls) == 1


def test_on_a_spark_without_dgxs_hub_download_is_refused_and_creates_nothing(monkeypatch, tmp_path):
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setattr(cli_engine, "current_home", lambda: "spark")
    monkeypatch.setattr(huggingface_hub.constants, "HF_HUB_OFFLINE", False)
    download = Downloads()
    monkeypatch.setattr(cli_engine, "_download", download)
    status, doc = run("model", "fetch")
    assert status == 0 and doc["missing"] == ["design", "base", "asr", "align"]
    status, doc = run("model", "fetch", "--download")
    hub = tmp_path / "home/.local/share/dgx/models/hub"
    assert status == 2 and doc["error"]["message"] == (
        f"The model hub {hub} is not on this machine. Voices fetches into it, never elsewhere, and does not create "
        "it: it is DGX's."
    )
    assert download.calls == [] and not (tmp_path / "home").exists()


def test_download_is_refused_in_words_while_the_hugging_face_client_is_kept_offline(spark, monkeypatch):
    download = Downloads()
    monkeypatch.setattr(cli_engine, "_download", download)
    monkeypatch.setattr(huggingface_hub.constants, "HF_HUB_OFFLINE", True)
    status, doc = run("model", "fetch", "--download")
    assert status == 2 and doc["error"]["message"].startswith("HF_HUB_OFFLINE is set for this command")
    assert download.calls == []
    assert run("model", "fetch")[0] == 0  # Reporting needs no network.


def test_on_the_mac_it_reports_and_fetches_the_mac_pins_in_the_shared_hugging_face_cache(monkeypatch, tmp_path):
    hub = tmp_path / "cache/huggingface/hub"
    monkeypatch.setattr(cli_engine, "current_home", lambda: "mac")
    monkeypatch.setattr(huggingface_hub.constants, "HF_HUB_CACHE", str(hub))
    monkeypatch.setattr(huggingface_hub.constants, "HF_HUB_OFFLINE", False)
    download = Downloads()
    monkeypatch.setattr(cli_engine, "_download", download)

    status, doc = run("model", "fetch")
    assert status == 0 and (doc["home"], doc["hub"], doc["missing"]) == ("mac", str(hub), list(MAC.pins))
    assert not hub.exists() and download.calls == []

    status, doc = run("model", "fetch", "--download")
    assert status == 0 and doc["fetched"] == list(MAC.pins) and doc["missing"] == []
    assert download.calls == [(pin.model_id, pin.revision, hub) for pin in MAC.pins.values()]


def test_the_service_names_the_fetch_for_a_missing_checkpoint(spark):
    places = replace(SparkPlaces.default(), hub=spark)
    (asr,) = [refusal for refusal in check(places).refusals() if "speech recognition checkpoint" in refusal]
    assert asr.endswith("holds no config.json. `voices model fetch --download` fetches it.")


def test_the_real_fetch_asks_the_client_for_exactly_the_commit_into_exactly_the_hub(monkeypatch, tmp_path):
    asked: list[dict[str, object]] = []

    def snapshot_download(**kwargs: object) -> str:
        asked.append(kwargs)
        return str(tmp_path / "landed")

    monkeypatch.setattr(model_snapshot._hub, "snapshot_download", snapshot_download)
    assert model_snapshot.download_snapshot(DESIGN, DESIGN_AT.upper(), tmp_path) == tmp_path / "landed"
    assert asked == [{"repo_id": DESIGN, "revision": DESIGN_AT, "cache_dir": tmp_path}]
    for revision in ("main", "refs/main", DESIGN_AT[:39]):
        with pytest.raises(InvalidInputError, match="40-character"):
            model_snapshot.download_snapshot(DESIGN, revision, tmp_path)
    assert len(asked) == 1


def test_a_client_failure_is_a_fetch_failure_naming_the_checkpoint(monkeypatch, tmp_path):
    def snapshot_download(**_kwargs: object) -> str:
        raise OSError("connection refused")

    monkeypatch.setattr(model_snapshot._hub, "snapshot_download", snapshot_download)
    with pytest.raises(ModelFetchError) as failed:
        model_snapshot.download_snapshot(DESIGN, DESIGN_AT, tmp_path)
    assert str(failed.value) == f"Cannot fetch {DESIGN} at revision {DESIGN_AT} into {tmp_path}: connection refused"
