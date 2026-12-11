"""How ``voices service start`` watches the service come up, what ``service status`` calls each state, and the public
origin ``voices service install`` writes into the unit.

systemd and the listener are stand-ins whose looks after ``start`` follow a script, and the watch's clock moves only
when it pauses (``spark_cli_rig.py``), so a late listener, one that never comes and a port another program holds
are each a list of looks.
"""

from dataclasses import replace

import pytest
from spark_cli_rig import HOSTILE, ORIGIN, SERVING, SERVING_WORDS, STARTING, STOPPED, FakeSystemd, Shown, run, said

from voices.cli_service import START_WITHIN, WATCH_EVERY
from voices.spark import service
from voices.spark.service import PORT_TAKEN

SAYS_SERVING = f"serving: {SERVING_WORDS}"
SETTLING = f"settling: {service.SETTLING}"
TAKEN = f"stopping: Cannot listen on http://127.0.0.1:8765: Address already in use. {PORT_TAKEN}"


def started(spark: FakeSystemd, *looks: Shown) -> tuple[int, dict[str, object]]:
    assert run("service", "install")[0] == 0
    spark.after_start = list(looks)
    return run("service", "start")


def test_start_waits_for_a_studio_that_answers_late_so_the_next_command_finds_it(spark: FakeSystemd):
    late = Shown("active", "running", SAYS_SERVING)  # Said, but not answering yet.
    status, doc = started(spark, *[Shown("active", "running", STARTING)] * 3, late, late, SERVING)

    assert status == 0, doc
    assert doc["status"]["state"] == "serving" and doc["status"]["listener"]["answering"] is True
    assert spark.clock.pauses == [WATCH_EVERY] * 5
    assert run("service", "status")[1]["state"] == "serving"


@pytest.mark.parametrize(
    ("look", "first"),
    [
        (Shown("active", "running", STARTING), "voices.service: starting. Checking this machine"),
        (Shown("active", "running", SAYS_SERVING), f"voices.service: running but not answering. {SERVING_WORDS}"),
        (Shown("activating", "start", SETTLING), "voices.service: settling. Proving nothing of an earlier"),
    ],
)
def test_start_reports_a_studio_that_never_answers_by_the_end_of_its_watch(spark: FakeSystemd, look: Shown, first):
    status, doc = started(spark, look)

    assert status == 5 and doc["error"]["code"] == "service_control"
    message = doc["error"]["message"]
    assert message.startswith(f"voices.service started, but its Studio did not answer within {START_WITHIN:g} s. ")
    assert first in message and "`voices service status` says when it does." in message
    assert spark.clock.now == pytest.approx(START_WITHIN) and set(spark.clock.pauses) == {WATCH_EVERY}


def test_start_reports_a_port_another_program_holds_as_that_and_that_systemd_tries_again(spark: FakeSystemd):
    restarting = Shown("activating", "auto-restart", TAKEN, restarts=1, exit_status=5, result="exit-code")
    status, doc = started(spark, Shown("active", "running", STARTING), Shown("active", "running", TAKEN), restarting)

    assert status == 5 and doc["error"]["code"] == "service_control"
    message = doc["error"]["message"]
    assert "Address already in use. Another program, or another Voices service, holds that port" in message
    assert "It ended with exit status 5 (exit-code) and systemd starts it again in a few seconds." in message
    assert spark.clock.pauses == [WATCH_EVERY] * 2  # Reported as soon as it ended, not at the end of the watch.


@pytest.mark.parametrize(
    "look",
    [
        Shown("active", "running", STARTING, restarts=1),
        Shown("active", "running", SAYS_SERVING, answers=True, restarts=1),
    ],
    ids=["starting-after-restart", "serving-after-restart"],
)
def test_start_reports_a_service_that_ended_and_was_started_again_between_two_looks(spark: FakeSystemd, look: Shown):
    status, doc = started(spark, look)

    assert status == 5
    ended = "voices.service ended since it was started, and systemd started it again."
    assert doc["error"]["message"].startswith(ended)
    assert spark.clock.pauses == []


def test_inactive_disabled_unit_with_past_restarts_still_needs_a_fresh_baseline(spark):
    assert run("service", "install")[0] == 0
    spark.enabled, spark.now = "disabled", replace(STOPPED, restarts=3)
    spark.after_start = [replace(SERVING, restarts=1)]
    code, doc = run("service", "start")
    assert spark.actions()[-2:] == ["reset-failed", "start"]
    assert code == 5 and "started it again" in doc["error"]["message"]


def test_nonzero_count_after_reset_cannot_be_used_as_the_start_baseline(spark, monkeypatch):
    from voices.spark.systemctl import Ran

    assert run("service", "install")[0] == 0
    spark.now = replace(STOPPED, restarts=3)
    monkeypatch.setattr(
        "voices.spark.systemctl.run_systemctl",
        lambda args: Ran(0, "", "") if args[0] == "reset-failed" else spark.run(args),
    )
    code, doc = run("service", "start")
    assert code == 5 and "restart count" in doc["error"]["message"] and "start" not in spark.actions()


@pytest.mark.parametrize("bad", [None, "?", "-1"])
def test_unreadable_restart_count_is_null_and_cannot_confirm_start(spark, bad):
    assert run("service", "install")[0] == 0
    spark.now = replace(STOPPED, restarts=bad)
    assert run("service", "status")[1]["systemd"]["restarts"] is None
    code, doc = run("service", "start")
    assert code == 5 and "restart count" in doc["error"]["message"]
    assert "Could not confirm" not in doc["error"]["message"]
    assert "start" not in spark.actions()

    spark.now, spark.after_start = STOPPED, [replace(SERVING, restarts=bad)]
    code, doc = run("service", "start")
    assert "start" in spark.actions()
    message = doc["error"]["message"]
    assert code == 5 and message.startswith("Could not confirm voices.service started without restarts")
    assert "restart count" in message and "GPU grant" in message
    status_code, lines = said("service", "status")
    assert status_code == 0 and " ".join(lines[:2]) in message


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("LoadState", None), ("LoadState", ""), ("ActiveState", None), ("ActiveState", "reloading"),
        *(("LoadState", load) for load in ("masked", "bad-setting", "error", "stub", "merged", "unexpected")),
    ],
)  # fmt: skip
def test_unreadable_unit_state_reports_unknown_not_stopped(spark, monkeypatch, key, value):
    from voices.spark import systemctl

    def show(arguments):
        ran = spark.run(arguments)
        lines = [line for line in ran.out.splitlines() if not line.startswith(f"{key}=")]
        if value is not None:
            lines.append(f"{key}={value}")
        return replace(ran, out="\n".join(lines))

    assert run("service", "install")[0] == 0
    spark.now = replace(STOPPED, answers=True)  # Listener evidence is independent.
    monkeypatch.setattr(systemctl, "run_systemctl", show)
    code, doc = run("service", "status")
    assert code == 0 and doc["state"] == "unknown" and doc["stopped"] is None
    assert doc["listener"]["answering"] is True
    assert (value or key) in doc["systemd_problem"]
    assert doc["systemd_problem"] in said("service", "status")[1]
    if not value:
        assert doc["systemd"] is None


@pytest.mark.parametrize(("look", "state"), [(SERVING, "serving"), (Shown("failed", "failed", ""), "failed")])
def test_missing_unit_file_does_not_hide_the_manager_state(spark, look, state):
    spark.now = look
    code, doc = run("service", "status")
    assert code == 0 and doc["systemd"]["load"] == "not-found" and doc["state"] == state
    assert f"Unit file: none found at {spark.unit_file}." in said("service", "status")[1]


@pytest.mark.parametrize("answering", [False, True])
def test_unreadable_unit_after_start_reports_unknown_with_listener_visible_and_never_succeeds(
    spark, monkeypatch, answering
):
    from voices.spark import systemctl

    assert run("service", "install")[0] == 0
    spark.after_start = [SERVING]
    real_run = spark.run
    started_once = [False]

    def fail_show_after_start(arguments):
        if arguments and arguments[0] == "start":
            started_once[0] = True
            return real_run(arguments)
        if started_once[0] and arguments and arguments[0] == "show":
            spark.now = replace(SERVING, answers=answering)
            return systemctl.Ran(1, "", "Failed to connect to bus")
        return real_run(arguments)

    monkeypatch.setattr(systemctl, "run_systemctl", fail_show_after_start)
    status, doc = run("service", "start")
    assert status == 5 and doc["error"]["code"] == "service_control"
    message = doc["error"]["message"]
    assert "Could not confirm voices.service was active and serving" in message and "did not answer" not in message
    assert "Failed to connect to bus" in message

    st_code, st_doc = run("service", "status")
    assert st_code == 0 and st_doc["state"] == "unknown"
    assert st_doc["listener"]["answering"] is answering
    assert "Failed to connect to bus" in (st_doc["systemd_problem"] or "")


def test_answering_listener_alone_cannot_confirm_an_activating_unit_at_deadline(spark):
    code, doc = started(spark, Shown("activating", "start", STARTING, answers=True))
    assert code == 5 and doc["error"]["code"] == "service_control"
    message = doc["error"]["message"]
    assert "Could not confirm voices.service was active and serving" in message and "did not answer" not in message


@pytest.mark.parametrize(
    ("look", "state"),
    [
        (Shown("active", "running", SAYS_SERVING), "not_answering"),
        (Shown("active", "running", ""), "starting"),
        (Shown("active", "running", STARTING, answers=True), "serving"),
        (Shown("activating", "start", SETTLING), "settling"),
        (Shown("activating", "start", STARTING), "starting"),
        (Shown("activating", "auto-restart", TAKEN, restarts=1, exit_status=5, result="exit-code"), "restarting"),
        (Shown("activating", "auto-restart-queued", "", restarts=1), "restarting"),
    ],
)
def test_status_says_serving_only_while_the_studio_answers_and_otherwise_what_is_true(spark, look, state):
    assert run("service", "install")[0] == 0
    spark.after_start = [look]
    spark.run(["start"])

    assert run("service", "status")[1]["state"] == state


def test_a_service_that_says_it_serves_but_does_not_answer_is_told_as_such_with_what_to_do(spark: FakeSystemd):
    assert run("service", "install")[0] == 0
    spark.after_start = [Shown("active", "running", SAYS_SERVING)]
    spark.run(["start"])

    status, lines = said("service", "status")

    assert status == 0
    assert lines[0] == f"voices.service: running but not answering. {SERVING_WORDS}"
    assert lines[1].startswith("It says it serves, but its Studio does not answer.")
    assert "`voices service stop`, then `voices service start`" in lines[1]


def test_install_writes_the_public_origin_into_the_unit_and_a_reinstall_without_it_removes_it(spark, tmp_path):
    voices = tmp_path / "tool/bin/voices"

    status, doc = run("service", "install", "--public-origin", ORIGIN)
    assert status == 0, doc
    assert f"\nExecStart={voices} serve --public-origin {ORIGIN}\n" in spark.unit_file.read_text()
    assert doc["exec_start"] == f"{voices} serve --public-origin {ORIGIN}"
    assert (doc["public_origin"], doc["previous_public_origin"]) == (ORIGIN, None)
    assert doc["status"]["public_origin"] == {"admitted": None, "unit": ORIGIN}

    status, doc = run("service", "install")
    assert status == 0, doc
    assert f"\nExecStart={voices} serve\n" in spark.unit_file.read_text() and "--public-origin" not in doc["exec_start"]
    assert (doc["public_origin"], doc["previous_public_origin"]) == (None, ORIGIN)
    assert doc["status"]["public_origin"] == {"admitted": None, "unit": None}

    assert said("service", "install", "--public-origin", ORIGIN)[1][1] == (
        f"From its next start the Studio also admits {ORIGIN}, besides http://127.0.0.1:8765 and "
        "http://localhost:8765; it still listens only on 127.0.0.1."
    )
    assert said("service", "install")[1][1] == (
        f"The unit no longer names the public origin {ORIGIN}: from its next start the Studio admits only "
        "http://127.0.0.1:8765 and http://localhost:8765."
    )


def test_status_and_doctor_say_which_origin_the_running_studio_admits_and_which_the_unit_names(spark, monkeypatch):
    assert run("service", "install", "--public-origin", ORIGIN)[0] == 0
    spark.after_start = [Shown("active", "running", SAYS_SERVING, answers=True, admits=ORIGIN)]
    assert run("service", "start")[0] == 0
    assert run("service", "status")[1]["public_origin"] == {"admitted": ORIGIN, "unit": ORIGIN}
    assert f"Public origin: {ORIGIN}; besides 127.0.0.1 and localhost." in said("service", "status")[1]

    # Reinstalling while active is refused so the unit cannot change while the service can create grants.
    status, doc = run("service", "install")
    assert status == 2 and doc["error"]["code"] == "service_running"
    assert "`voices service stop`" in doc["error"]["message"]

    # If the unit file differs from what the running Studio admits, status and doctor show both.
    spark.unit_file.write_text(spark.unit_file.read_text().replace(f" --public-origin {ORIGIN}", ""))
    lines = said("service", "status")[1]
    restart = "`voices service stop`, then `voices service start`, applies it."
    assert f"From its next start the unit names none: {restart}" in lines
    monkeypatch.setattr("voices.cli_diagnostics.current_home", lambda: "spark")
    status, doc = run("doctor")
    assert status == 0, doc
    assert doc["service"]["public_origin"] == {"admitted": ORIGIN, "unit": None}


@pytest.mark.parametrize("value", HOSTILE)
def test_a_public_origin_that_is_not_one_exact_https_origin_is_refused_and_the_unit_left_as_it_was(spark, value):
    assert run("service", "install", "--public-origin", ORIGIN)[0] == 0
    before, actions = spark.unit_file.read_bytes(), spark.actions()

    status, doc = run("service", "install", "--public-origin", value)

    assert status == 2 and doc["error"]["code"] == "invalid_input", doc
    assert spark.unit_file.read_bytes() == before and spark.actions() == actions


def test_a_second_public_origin_is_refused_by_install_and_by_serve(spark: FakeSystemd, monkeypatch):
    status, doc = run("service", "install", "--public-origin", ORIGIN, "--public-origin", "https://other.example.com")
    assert status == 2 and "given 2 times" in doc["error"]["message"]
    assert not spark.unit_file.exists() and spark.actions() == []

    monkeypatch.setattr(service.signal, "signal", lambda _signum, _handler: None)
    monkeypatch.setattr(service, "run_service", lambda *_args: pytest.fail("the service started"))
    for values in (["http://studio.example.com"], [ORIGIN, "https://other.example.com"]):
        arguments = [word for value in values for word in ("--public-origin", value)]
        assert said("serve", *arguments)[0] == 78  # What the unit names cannot change by a restart: not retried.
