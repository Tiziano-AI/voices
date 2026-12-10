"""``voices model fetch`` as a command: the hub folder each home reads, what is refused before anything is fetched,
and what it asks of the Hugging Face client. What makes a snapshot whole, and completing one in place, is
``test_checkpoint_snapshots.py``'s.

The download is a stand-in that lays out a whole snapshot as the client does (:mod:`fakes.hub`); the last tests hold
:func:`voices.adapter.model_snapshot.download_snapshot` to what it asks of that client.
"""

from pathlib import Path

import huggingface_hub.constants
import pytest
from fakes import hub as fake
from spark_cli_rig import run

from voices import cli_engine
from voices.adapter import model_snapshot
from voices.catalog import MAC, SPARK
from voices.domain.errors import InvalidInputError, ModelFetchError

DESIGN = "Qwen/Qwen3-TTS-12Hz-1.7B-VoiceDesign"
DESIGN_AT = "5ecdb67327fd37bb2e042aab12ff7391903235d3"
PINS = {(pin.model_id, pin.revision): pin for pin in (*MAC.pins.values(), *SPARK.pins.values())}


class Downloads:
    """The checkpoint download: records each call and lays out the pinned snapshot whole in the hub folder it is
    handed, or lands where a test says."""

    def __init__(self, landing: Path | None = None) -> None:
        self.calls: list[tuple[str, str, Path]] = []
        self.landing = landing

    def __call__(self, model_id: str, revision: str, hub: Path) -> Path:
        self.calls.append((model_id, revision, hub))
        if self.landing is not None:
            self.landing.mkdir(parents=True, exist_ok=True)
            return self.landing
        return fake.whole(hub, PINS[model_id, revision])


@pytest.fixture
def spark(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    """A DGX Spark home under ``tmp_path/home`` with DGX's hub holding the design and speech snapshots whole and
    neither recognition nor alignment; returns the hub."""
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setattr(cli_engine, "current_home", lambda: "spark")
    monkeypatch.setattr(huggingface_hub.constants, "HF_HUB_OFFLINE", False)
    hub = tmp_path / "home/.local/share/dgx/models/hub"
    for role in ("design", "base"):
        fake.whole(hub, SPARK.pins[role])
    return hub


def test_download_asks_for_each_pin_that_is_not_whole_at_its_full_commit_into_dgxs_hub(spark, monkeypatch):
    download = Downloads()
    monkeypatch.setattr(cli_engine, "_download", download)
    status, doc = run("model", "fetch", "--download")
    assert status == 0 and (doc["fetched"], doc["missing"]) == (["asr", "align"], [])
    assert download.calls == [
        ("Qwen/Qwen3-ASR-1.7B-hf", "bcd2b5b7f32b480ab5790554cfa8347f246a14f3", spark),
        ("Qwen/Qwen3-ForcedAligner-0.6B-hf", "c07281df297b9905d24a508279258cccf987a064", spark),
    ]


def test_a_fetch_that_lands_outside_its_pinned_snapshot_fails(spark, monkeypatch):
    elsewhere = spark / "models--Qwen--Qwen3-ASR-1.7B-hf" / "snapshots" / ("f" * 40)
    download = Downloads(elsewhere)
    monkeypatch.setattr(cli_engine, "_download", download)
    status, doc = run("model", "fetch", "--download")
    assert status == 5 and doc["error"]["code"] == "model_fetch_failed"
    assert doc["error"]["message"] == (
        f"Fetching Qwen/Qwen3-ASR-1.7B-hf at bcd2b5b7f32b480ab5790554cfa8347f246a14f3 ended in {elsewhere}, not in its "
        f"pinned snapshot {spark}/models--Qwen--Qwen3-ASR-1.7B-hf/snapshots/bcd2b5b7f32b480ab5790554cfa8347f246a14f3."
    )
    assert len(download.calls) == 1


def test_on_a_spark_without_dgxs_hub_download_is_refused_and_creates_nothing(monkeypatch, tmp_path):
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setattr(cli_engine, "current_home", lambda: "spark")
    monkeypatch.setattr(huggingface_hub.constants, "HF_HUB_OFFLINE", False)
    download = Downloads()
    monkeypatch.setattr(cli_engine, "_download", download)
    status, doc = run("model", "fetch")
    assert status == 0 and doc["missing"] == ["design", "base", "asr", "align"]
    assert {pin["state"] for pin in doc["checkpoints"].values()} == {"missing"}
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
