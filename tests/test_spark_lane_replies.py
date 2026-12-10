"""Lane contract cases 17 to 20: a lost or malformed reply never grants and never settles. The lane keeps its grant
recorded, asks again with the same grant after the cadence, and starts no worker until a validated ``admit``."""

import json

import pytest
from fakes import slot_host
from fakes.slot_host import WAIT_REASONS
from spark_lane_rig import Reports, Rig, attempt, eventually

GRANT_OF_ANOTHER = "voices-00000000-0000-4000-8000-000000000000"


def grants_asked(rig: Rig) -> list[str]:
    return [call["args"][call["args"].index("--grant") + 1] for call in rig.calls("reserve")]


def test_a_lost_reserve_reply_starts_no_worker_and_the_same_grant_is_admitted_once(rig: Rig):
    rig.host.inject("reserve", slot_host.hang(after_effect=True))
    reports = Reports()
    lane = rig.lane()

    lane.ensure_worker(attempt("design", reports=reports))

    first, second = grants_asked(rig)
    assert first == second == json.loads((rig.state.spark / "grant.json").read_text())["grant"]
    assert len(rig.host.acquired) == 1
    assert [call["operation"] for call in rig.calls()] == ["reserve", "reserve", "bind", "status"]
    assert reports.codes[0] == "slot_wait" and "no clear answer" in reports.seen[0][1]
    assert rig.asks_after == [(10.0, 20.0)]


def test_a_lost_release_reply_keeps_the_record_until_a_release_is_confirmed(rig: Rig):
    rig.host.inject("release", slot_host.hang(after_effect=True))
    lane = rig.lane()
    lane.ensure_worker(attempt("design"))

    lane.idle()
    eventually(lambda: lane.phase == "idle")

    first, second = rig.calls("release")
    assert first["fault"] == "hang" and second["fault"] is None
    assert [outcome["outcome"] for outcome in rig.host.released] == ["returned", "acknowledged"]
    assert ("voices-lane-keeper", 10.0) in rig.clock.waits
    assert not rig.recorded()


@pytest.mark.parametrize(
    "fault",
    [slot_host.hang(), slot_host.four_key_status(), slot_host.error(2, "invalid_arguments", "bad --owner")],
    ids=["lost", "four_keys", "exit_2"],
)
def test_a_status_without_a_valid_answer_changes_nothing(rig: Rig, fault):
    rig.host.claim("local-image")
    rig.host.inject("status", fault)
    reports = Reports()
    lane = rig.lane()
    job = attempt("design", reports=reports)

    def vacate(call: dict[str, object]) -> None:
        if call["operation"] == "status":
            rig.host.vacate()

    rig.host.after_call = vacate
    lane.ensure_worker(job)

    code, text, holder = reports.seen[0]
    assert (code, holder) == ("slot_wait", None)
    assert text.startswith("Waiting for the GPU, which another program on this DGX Spark is using.")
    assert [call["operation"] for call in rig.calls()] == ["reserve", "status", "reserve", "bind", "status"]


def test_a_valid_status_names_the_studio_holding_the_gpu(rig: Rig):
    rig.host.claim("local-image")
    reports = Reports()
    lane = rig.lane()
    job = attempt("design", reports=reports)
    rig.host.after_call = lambda call: rig.host.vacate() if call["operation"] == "status" else None

    lane.ensure_worker(job)

    held = WAIT_REASONS["held_by_other"][1]
    said = f"Waiting for the GPU, which local-image is using. The DGX host says: {held}"
    assert reports.seen[0] == ("slot_wait", said, "local-image")


def reply(**doc: object) -> str:
    return json.dumps(doc) + "\n"


MALFORMED = {
    "exit_1": slot_host.error(1, "dgx_lane_error", "probe failed"),
    "exit_2": slot_host.error(2, "invalid_arguments", "bad arguments"),
    "not_json": slot_host.output("admit\n"),
    "two_lines": slot_host.output(reply(decision="admit") + reply(decision="admit")),
    "duplicate_key": slot_host.output('{"decision":"admit","decision":"admit","owner":"voices","grant":"g"}\n'),
    "other_grant": slot_host.output(reply(decision="admit", owner="voices", grant=GRANT_OF_ANOTHER)),
    "other_owner": slot_host.output(reply(decision="released", owner="local-image", grant=GRANT_OF_ANOTHER)),
    "status_shape": slot_host.output(reply(decision="status", state="vacant", grant=None, reason="Vacant.")),
}


@pytest.mark.parametrize("bad", sorted(MALFORMED))
def test_a_malformed_reserve_reply_never_grants(rig: Rig, bad: str):
    rig.host.inject("reserve", MALFORMED[bad])
    lane = rig.lane()

    lane.ensure_worker(attempt("design"))

    first, second = grants_asked(rig)
    assert first == second
    assert [call["operation"] for call in rig.calls()] == ["reserve", "reserve", "bind", "status"]


@pytest.mark.parametrize("bad", sorted(MALFORMED))
def test_a_malformed_release_reply_never_confirms(rig: Rig, bad: str):
    lane = rig.lane()
    lane.ensure_worker(attempt("design"))
    rig.host.inject("release", MALFORMED[bad])

    lane.idle()
    eventually(lambda: lane.phase == "idle")

    first, second = rig.calls("release")
    assert first["fault"] == "output" and second["fault"] is None
    assert len(rig.host.released) == 1 and not rig.recorded()
