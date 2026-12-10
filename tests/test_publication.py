"""Stop every publication at every filesystem effect: afterwards the root is exactly the old state or the new one.

Each scenario (a render, a new voice, an overwrite, a delete) runs once cleanly to learn its effects and the new
state, then once per effect from a fresh copy of the old state, stopped there. ``CrashingDisk`` lets nothing happen
after the stop, as a killed process would; every rename, link, flush and journal write is one of those effects.
"""

import itertools
from pathlib import Path

import pytest
from fakes.crashing_disk import Crash, CrashingDisk, disk_state
from publication_scenarios import (
    PUBLICATION_ID,
    RENDER_TIMESTAMP,
    SCENARIOS,
    VOICE_ID,
    Scenario,
    prepared_generation,
    render_draft,
)

from voices.store import publication, publication_render


@pytest.fixture(autouse=True)
def fixed_render_time(monkeypatch):
    monkeypatch.setattr(publication_render, "utc_now_compact", lambda: RENDER_TIMESTAMP)


@pytest.fixture(params=SCENARIOS, ids=lambda scenario: scenario.name)
def run(request, tmp_path):
    return Run(request.param, tmp_path)


def summary(result: object) -> object:
    """Compare results across copies: a render by its file names, anything else as it is."""
    if isinstance(result, publication.RenderPublication):
        return result.wav_path.name, result.sidecar_path.name
    return result


class Run:
    """One scenario's old state, its clean publication's new state, and fresh copies to crash."""

    def __init__(self, scenario: Scenario, tmp_path: Path) -> None:
        self.scenario = scenario
        self._tmp = tmp_path
        self._labels = itertools.count()
        self.template = tmp_path / "template"
        scenario.prepare(self.template)
        self.old = disk_state(scenario.root(self.template))
        self.old_view = scenario.view(scenario.root(self.template))
        clean = self.copy()
        with pytest.MonkeyPatch.context() as patch:
            disk = CrashingDisk(patch)
            self.result = summary(scenario.act(clean, False))
        self.trace = disk.trace
        self.new = disk_state(scenario.root(clean))
        self.new_view = scenario.view(scenario.root(clean))
        assert self.old != self.new and self.old_view != self.new_view

    @property
    def effects(self) -> range:
        """Every effect number a crash can stop before, from the first to the last."""
        return range(1, len(self.trace) + 1)

    def root(self, base: Path) -> Path:
        return self.scenario.root(base)

    def copy(self) -> Path:
        return self.scenario.fresh_copy(self.template, self._tmp / f"run-{next(self._labels)}")

    def crashed(self, crash_at: int, *, keep_receipt: bool = False) -> Path:
        """A fresh copy of the old state with the publication killed before effect ``crash_at``."""
        base = self.copy()
        with pytest.MonkeyPatch.context() as patch:
            CrashingDisk(patch, crash_at)
            with pytest.raises(Crash):
                self.scenario.act(base, keep_receipt)
        return base

    def commit_effect(self) -> int:
        """The effect after which the publication is committed: the rename that installs its committing entry."""
        write = next(i for i, effect in enumerate(self.trace, start=1) if effect[-1] == "committing")
        assert self.trace[write : write + 2][1][:2] == ("rename", ".publications")
        return write + 2


def test_a_crash_at_any_effect_recovers_to_exactly_the_old_or_the_new_state(run):
    recovered_new = []
    for crash_at in run.effects:
        base = run.crashed(crash_at)
        publication.recover(run.root(base))
        state = disk_state(run.root(base))
        assert state in (run.old, run.new), f"crash before effect {crash_at}: {run.trace[crash_at - 1]}"
        recovered_new.append(state == run.new)
    # One commit point, the durable committing entry: crashes before it recover the old state, after it the new.
    assert recovered_new == [crash_at > run.commit_effect() for crash_at in run.effects]


def test_a_crash_while_recovering_still_ends_where_one_recovery_would(run):
    for crash_at in run.effects:
        base = run.crashed(crash_at)
        with pytest.MonkeyPatch.context() as patch:
            recovery = CrashingDisk(patch)
            publication.recover(run.root(base))
        expected = disk_state(run.root(base))
        for recovery_crash_at in range(1, len(recovery.trace) + 1):
            base = run.crashed(crash_at)
            with pytest.MonkeyPatch.context() as patch:
                CrashingDisk(patch, recovery_crash_at)
                with pytest.raises(Crash):
                    publication.recover(run.root(base))
            publication.recover(run.root(base))
            assert disk_state(run.root(base)) == expected, (crash_at, recovery_crash_at)


def test_repeating_a_publication_after_a_crash_publishes_it_exactly_once(run):
    receipt_run = run.copy()
    with pytest.MonkeyPatch.context() as patch:
        disk = CrashingDisk(patch)
        expected = summary(run.scenario.act(receipt_run, True))
    assert expected == run.result
    for crash_at in range(1, len(disk.trace) + 1):
        base = run.crashed(crash_at, keep_receipt=True)
        assert summary(run.scenario.act(base, True)) == expected, f"repeat after crash before effect {crash_at}"
        with pytest.MonkeyPatch.context() as patch:
            again = CrashingDisk(patch)
            assert summary(run.scenario.act(base, True)) == expected
        assert again.trace == [], "a receipt answers a repeat without touching the disk"
        publication.forget(run.root(base), PUBLICATION_ID)
        assert disk_state(run.root(base)) == run.new


def test_a_failure_at_any_effect_leaves_the_old_state_and_reports_it_or_finishes(run):
    for fail_at in run.effects:
        base = run.copy()
        with pytest.MonkeyPatch.context() as patch:
            CrashingDisk(patch, fail_at, fail_once=True)
            try:
                run.scenario.act(base, False)
                returned = True
            except OSError:
                returned = False
        state = disk_state(run.root(base))
        assert state in (run.old, run.new), f"failure at effect {fail_at}: {run.trace[fail_at - 1]}"
        assert not returned or state == run.new, "success is reported only for a published state"
        # After committing it finishes; only the very last flush, once its entry is gone, can still be reported.
        assert returned or state == run.old or fail_at == len(run.trace), f"failure at effect {fail_at}"
        assert publication.recover(run.root(base)) == []


def test_readers_never_see_a_partial_publication_even_before_recovery(run):
    gap = [line for line in run.old_view if not line.startswith(f"{VOICE_ID}:")]
    gaps = []
    for crash_at in run.effects:
        view = run.scenario.view(run.root(run.crashed(crash_at)))  # A reader of any Voices version never fails.
        if view not in (run.old_view, run.new_view):
            assert run.scenario.name == "overwrite" and view == gap, f"crash before effect {crash_at}: {view}"
            gaps.append(run.trace[crash_at - 2])
    # Only an overwrite shows a gap: after the saved voice is renamed aside and before its replacement moves in.
    expected_gap = [("rename", "library", VOICE_ID, f".{PUBLICATION_ID}.retired")]
    assert gaps == (expected_gap if run.scenario.name == "overwrite" else [])


def test_the_next_publication_in_a_root_finishes_or_undoes_a_crashed_one(run):
    for crash_at in run.effects:
        base = run.crashed(crash_at)
        if run.scenario.root_name == "outputs":
            draft = render_draft("The next take.")
            nxt = publication.publish_render(run.root(base), draft, b"RIFF-next", publication_id="next")
            extra = {f"{VOICE_ID}/{nxt.wav_path.name}", f"{VOICE_ID}/{nxt.sidecar_path.name}"}
        else:
            other = prepared_generation("other_voice")
            publication.delete_voice(run.root(base), "other_voice", generation=other, publication_id="next")
            extra = set()
        state = {name: data for name, data in disk_state(run.root(base)).items() if name not in extra}
        if run.scenario.root_name == "library":
            old = {name: data for name, data in run.old.items() if not name.startswith("other_voice/")}
            new = {name: data for name, data in run.new.items() if not name.startswith("other_voice/")}
        else:
            old, new = run.old, run.new
        assert state in (old, new), f"crash before effect {crash_at}"
        assert publication.recover(run.root(base)) == []
