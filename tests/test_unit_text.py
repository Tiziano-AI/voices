"""The DGX Spark service's systemd unit, exactly as ``voices service install`` writes it.

Each directive the service's design fixes appears with its value, and a reason comment above it that says which part
of the design it serves (``docs/spark-service.md`` lists them). Changing the unit means changing this text.
"""

from pathlib import Path

import pytest
from spark_cli_rig import HOSTILE, ORIGIN

from voices.domain.errors import EXIT_REFUSED, ServiceControlError, VoicesError
from voices.edge.local_admission import PublicOrigin, parse_public_origin
from voices.spark.unit import (
    SETTLE_WITHIN,
    STOP_WITHIN,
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
# Started once `voices serve` runs; it settles and checks before it listens, and `voices service
# status` says which.
Type=exec
ExecStart=/opt/voices/bin/voices serve
# Restarted after a crash: one while it holds the GPU would leave the DGX host's shared services down
# until someone acts.
Restart=on-failure
RestartSec=3
# A refusal no restart can cure (FFmpeg, the engine, a worker file or a checkpoint missing; an unsafe
# state folder) is not retried.
RestartPreventExitStatus=78
# Stopping, and settling after it, each get this long before systemd kills what is left.
TimeoutStopSec=30
# A stop or a crash ends every process of the service, its speech engine included.
KillMode=control-group
# Once all of them are gone, give back a GPU grant the service left: a release every quarter second
# for 25 s, else the next start does. Its failure does not fail the unit.
ExecStopPost=-/opt/voices/bin/voices service settle --within 25
# The service tells systemd what it is doing; `voices service status` shows it.
NotifyAccess=main
# When the kernel ends the speech engine for memory, the service carries on and its job waits to run
# again.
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

# The design's directives and values (docs/spark-service.md, "The unit"): restart on failure with the host
# design's values, never after a refusal; a bounded stop that ends the whole control group; a settle after it,
# inside its own stop timeout; an offline start.
DESIGN = {
    ("Unit", "StartLimitIntervalSec"): "60",
    ("Unit", "StartLimitBurst"): "3",
    ("Service", "Restart"): "on-failure",
    ("Service", "RestartSec"): "3",
    ("Service", "RestartPreventExitStatus"): "78",
    ("Service", "TimeoutStopSec"): "30",
    ("Service", "KillMode"): "control-group",
    ("Service", "ExecStopPost"): "-/opt/voices/bin/voices service settle --within 25",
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
    unexplained = [key for _, entries in directives(VOICES) for key, _, reason in entries if reason is None]
    assert unexplained == ["Description", "StartLimitBurst", "ExecStart", "RestartSec"]  # Each the one before's.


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
