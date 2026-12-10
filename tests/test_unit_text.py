"""The DGX Spark service's systemd unit, exactly as ``voices service install`` writes it.

Each directive the service's design fixes appears with its value, and a reason comment above it that says which part
of the design it serves (``docs/spark-service.md`` lists them). Changing the unit means changing this text.
"""

from pathlib import Path

import pytest
from spark_cli_rig import HOSTILE, ORIGIN

from voices.domain.errors import EXIT_REFUSED, ServiceControlError, VoicesError
from voices.edge.local_admission import PublicOrigin, parse_public_origin
from voices.spark.custody.custody import Times
from voices.spark.custody.lane import END_WITHIN
from voices.spark.slot_cli import TIMEOUT
from voices.spark.unit import (
    SETTLE_WITHIN,
    START_WITHIN,
    STOP_WITHIN,
    WATCHDOG_WITHIN,
    directives,
    named_origin,
    unit_path,
    unit_text,
    write_unit,
)

VOICES = Path("/opt/voices/bin/voices")
GOLDEN = """\
# voices.service: the DGX Spark home's Voices service. Written by `voices service install`; edits are lost.

[Unit]
Description=Voices service: Studio, job queue and GPU lane on 127.0.0.1:8765
# At most 3 starts in 60 s; then the unit stays failed until `voices service start`, which resets it
# first.
StartLimitIntervalSec=60
StartLimitBurst=3

[Service]
# Started once its Studio answers: before that it settles what an earlier start left, checks this
# machine and recovers its queue, and `voices service status` says which.
Type=notify
# Only the service itself tells systemd it is ready, what it is doing and that it is alive.
NotifyAccess=main
ExecStart=/opt/voices/bin/voices serve
# A start has this long to answer, its settle's 25 s included; the watchdog runs only once it serves.
TimeoutStartSec=90
# While it serves, the service tells systemd it is alive after each pass that looks after its GPU
# grant, while it still reads the host's handover notice. Silence this long means it no longer can:
# systemd ends it, and the settle below gives the GPU back.
WatchdogSec=30
# Restarted after a crash, a watchdog end or an end on purpose (exit 70, when it can no longer tell
# who holds the GPU), each once the settle below ran.
Restart=on-failure
RestartSec=3
# A refusal no restart can cure (FFmpeg, the engine, a worker file or a checkpoint missing; an unsafe
# state folder; a start outside this unit) is not retried.
RestartPreventExitStatus=78
# The service runs each speech engine in a cgroup of its own below the unit, ends it there and proves
# it empty before it gives the GPU back.
Delegate=yes
# systemd starts the service in the unit's service cgroup, beside its engines' cgroups, never in the
# unit's own.
DelegateSubgroup=service
# A stop sends SIGTERM to the service alone, which exits at once; whatever is left, its speech engine
# included, is killed after it.
KillMode=mixed
# Stopping, and settling after it, each get this long before systemd kills what is left.
TimeoutStopSec=30
# After every stop or crash: kill what is left in the unit, prove it empty and give back exactly the
# GPU grant the service recorded, a release every quarter second for 25 s. A grant it cannot give back
# stays recorded, `voices service status` says why, and its failure does not fail the unit.
ExecStopPost=-/opt/voices/bin/voices service settle --after-stop --within 25
# When the kernel ends the speech engine for memory, the service carries on and its job runs again.
OOMPolicy=continue
# Nothing is downloaded: checkpoints are read by path from the DGX hub.
Environment=HF_HUB_OFFLINE=1

[Install]
# Started with this user's systemd manager, at boot once lingering is on.
WantedBy=default.target
"""
# With a public origin only ExecStart changes: one more plain argument, and the reason above it.
GOLDEN_WITH_ORIGIN = GOLDEN.replace(
    "ExecStart=/opt/voices/bin/voices serve\n",
    f"""\
# The Studio also admits browser requests from {ORIGIN}, whose tunnel on this
# machine forwards to it; it still listens only on 127.0.0.1:8765.
ExecStart=/opt/voices/bin/voices serve --public-origin {ORIGIN}
""",
)

# The design's directives and values (docs/spark-service.md, "The unit"): ready once the Studio answers, alive while
# its lane says so; restart on failure, never after a refusal; the service in its own cgroup beside its workers', in
# a unit delegated to it; a stop that sends SIGTERM to the service alone and kills the rest; the stop-time settle
# after every stop, inside its own stop timeout; an offline start.
DESIGN = {
    ("Unit", "StartLimitIntervalSec"): "60",
    ("Unit", "StartLimitBurst"): "3",
    ("Service", "Type"): "notify",
    ("Service", "NotifyAccess"): "main",
    ("Service", "TimeoutStartSec"): "90",
    ("Service", "WatchdogSec"): "30",
    ("Service", "Restart"): "on-failure",
    ("Service", "RestartSec"): "3",
    ("Service", "RestartPreventExitStatus"): "78",
    ("Service", "Delegate"): "yes",
    ("Service", "DelegateSubgroup"): "service",
    ("Service", "KillMode"): "mixed",
    ("Service", "TimeoutStopSec"): "30",
    ("Service", "ExecStopPost"): "-/opt/voices/bin/voices service settle --after-stop --within 25",
    ("Service", "Environment"): "HF_HUB_OFFLINE=1",
}


def test_the_unit_text_is_exactly_the_golden_one_with_a_public_origin_or_without():
    assert unit_text(VOICES) == GOLDEN
    assert unit_text(VOICES, parse_public_origin(ORIGIN)) == GOLDEN_WITH_ORIGIN != GOLDEN
    assert (named_origin(GOLDEN), named_origin(GOLDEN_WITH_ORIGIN)) == (None, ORIGIN)
    shape = [[key for key, _, _ in entries] for _, entries in directives(VOICES)]
    assert [[key for key, _, _ in entries] for _, entries in directives(VOICES, parse_public_origin(ORIGIN))] == shape


@pytest.mark.parametrize("value", HOSTILE)
def test_a_public_origin_built_by_hand_is_parsed_again_and_cannot_add_a_directive_or_a_word(value):
    with pytest.raises(VoicesError):
        unit_text(VOICES, PublicOrigin(origin=value, host=value.removeprefix("https://")))


def test_every_design_directive_is_there_once_with_its_value_and_says_why():
    found = {(section, key): value for section, entries in directives(VOICES) for key, value, _ in entries}
    assert len(found) == sum(len(entries) for _, entries in directives(VOICES))  # No directive twice.
    assert {key: found[key] for key in DESIGN} == DESIGN
    assert int(found["Service", "RestartPreventExitStatus"]) == EXIT_REFUSED  # The service's one refusal status.
    assert SETTLE_WITHIN < STOP_WITHIN == int(found["Service", "TimeoutStopSec"])
    assert SETTLE_WITHIN < START_WITHIN == int(found["Service", "TimeoutStartSec"])  # A start settles first.
    assert "NoNewPrivileges" not in {key for _, key in found}  # The host's gpu-slot command runs through sudo.
    unexplained = [key for _, entries in directives(VOICES) for key, _, reason in entries if reason is None]
    assert unexplained == ["Description", "StartLimitBurst", "ExecStart", "RestartSec"]  # Each the one before's.


def test_the_watchdog_outlasts_the_longest_silence_of_a_healthy_lane():
    # The custodian pings after each pass. A healthy pass may wait for one slot command under the slot mutex and run
    # one of its own, each ended within its timeout and then seen ending, or the service ends itself; then the next
    # pass is due. A sentinel that stopped reading the notice stops the pings sooner than that.
    times = Times()
    longest = 2 * (TIMEOUT + END_WITHIN) + max(times.notice_every, times.kill_every)
    assert longest < WATCHDOG_WITHIN
    assert times.notice_stale < WATCHDOG_WITHIN


@pytest.mark.parametrize("path", ["/home/me/my voices/bin/voices", "/opt/100%/voices", "relative/voices"])
def test_a_command_path_the_unit_would_have_to_quote_or_escape_is_refused(path):
    with pytest.raises(ServiceControlError):
        unit_text(Path(path))


def test_the_unit_goes_where_this_users_systemd_reads_it_and_replaces_an_earlier_one_whole(tmp_path):
    assert unit_path({"XDG_CONFIG_HOME": str(tmp_path / "config")}) == tmp_path / "config/systemd/user/voices.service"
    assert unit_path({}) == Path("~/.config/systemd/user/voices.service").expanduser()
    path = tmp_path / "config/systemd/user/voices.service"
    write_unit(path, "old\n")
    write_unit(path, GOLDEN)
    assert path.read_text() == GOLDEN
    assert sorted(item.name for item in path.parent.iterdir()) == ["voices.service"]
