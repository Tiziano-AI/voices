"""Every reply the gpu-slot contract defines becomes its typed answer; every other reply is ``SlotUncertain``.

A command seam hands the client exactly these bytes with exit status 0, so each case isolates the reading: a wrong
reading here is an admit the host never gave, or a release it never confirmed.
"""

import json
from pathlib import Path

import pytest

from voices.spark.slot_cli import (
    MAX_REPLY_BYTES,
    Admit,
    CommandResult,
    Refuse,
    Released,
    SlotCli,
    SlotStatus,
    SlotUncertain,
    Wait,
)

GRANT = "voices-0f1e2d3c-4b5a-4968-8778-695a4b3c2d1e"
OTHER = "voices-11111111-2222-4333-8444-555555555555"
WORKER = 4242
ME = {"owner": "voices", "grant": GRANT}
CODES = ("gpu_in_use", "host_changing", "dgx_custody_unresolved")


def line(**doc: object) -> bytes:
    return (json.dumps(doc, ensure_ascii=False) + "\n").encode()


def ask(tmp_path: Path, operation: str, stdout: bytes) -> object:
    serve_py = tmp_path / "serve.py"
    serve_py.touch()
    cli = SlotCli(serve_py, Path("/usr/bin/python3"), run=lambda argv, timeout: CommandResult(0, stdout))
    if operation == "reserve":
        return cli.reserve(GRANT)
    if operation == "bind":
        return cli.bind(GRANT, WORKER)
    if operation == "release":
        return cli.release(GRANT)
    return cli.status()


ANSWERS = [
    *[(op, line(decision="admit", **ME), Admit(GRANT)) for op in ("reserve", "bind")],
    *[
        (op, line(decision="wait", **ME, code=code, reason="Not now « ici »."), Wait(GRANT, code, "Not now « ici »."))
        for op in ("reserve", "bind", "release")
        for code in CODES
    ],
    *[
        (op, line(decision="refuse", **ME, code="unsupported_request", reason="No."), Refuse(GRANT, "No."))
        for op in ("reserve", "bind")
    ],
    ("release", line(decision="released", **ME), Released(GRANT)),
    ("release", line(decision="released", **ME).removesuffix(b"\n"), Released(GRANT)),
    (
        "release",
        b'  {"grant": "' + GRANT.encode() + b'", "owner": "voices", "decision": "released"}\r\n',
        Released(GRANT),
    ),
    (
        "status",
        line(decision="status", state="vacant", grant=None, owner=None, waiting_owners=[], reason="Vacant."),
        SlotStatus("vacant", None, None, (), "Vacant."),
    ),
    (
        "status",
        line(decision="status", state="busy", grant=None, owner=None, waiting_owners=[], reason="LLM serving."),
        SlotStatus("busy", None, None, (), "LLM serving."),
    ),
    (
        "status",
        line(decision="status", state="busy", grant=None, owner="local-image", waiting_owners=["voices"], reason="L"),
        SlotStatus("busy", None, "local-image", ("voices",), "L"),
    ),
    (
        "status",
        line(decision="status", state="held", grant=GRANT, owner="voices", waiting_owners=["local-image"], reason="H"),
        SlotStatus("held", GRANT, "voices", ("local-image",), "H"),
    ),
    (
        "status",
        line(decision="status", state="held", grant=OTHER, owner="voices", waiting_owners=[], reason="H"),
        SlotStatus("held", OTHER, "voices", (), "H"),
    ),
    (
        "status",
        line(decision="status", state="unresolved", grant=None, owner=None, waiting_owners=[], reason="Recover."),
        SlotStatus("unresolved", None, None, (), "Recover."),
    ),
]


@pytest.mark.parametrize(("operation", "stdout", "expected"), ANSWERS)
def test_each_contract_reply_is_its_typed_answer(tmp_path, operation, stdout, expected):
    assert ask(tmp_path, operation, stdout) == expected


def _not_lines() -> list[bytes]:
    admit = line(decision="admit", **ME)
    wait = line(decision="wait", **ME, code="gpu_in_use", reason="R")
    return [
        b"",
        b"\n",
        b"   \n",
        b"admit\n",
        b"[]\n",
        b"{}\n",
        b'"admit"\n',
        b"null\n",
        admit + admit,
        admit.strip() + admit,
        b"\n" + admit,
        b"\xef\xbb\xbf" + admit,
        b"\xff" + admit,
        wait.replace(b'"R"', b"NaN"),
        wait.replace(b'"R"', b"Infinity"),
        b"[" * 60_000,
        wait.replace(b'"R"', b"9" * 5000),
        admit.strip() + b" " * MAX_REPLY_BYTES + b"\n",
    ]


def _identity_breaks(decision: str, **rest: object) -> list[bytes]:
    return [
        line(decision=decision, owner="voices", **rest),
        line(decision=decision, grant=GRANT, **rest),
        line(decision=decision, owner="local-image", grant=GRANT, **rest),
        line(decision=decision, owner="voices", grant=OTHER, **rest),
        line(decision=decision, owner="voices", grant=GRANT.upper(), **rest),
        line(decision=decision, owner="voices", grant=None, **rest),
        line(decision=decision, owner=["voices"], grant=GRANT, **rest),
        line(decision=decision, **ME, **rest, error="unresolved"),
        line(decision=decision, **ME, **rest).replace(b'"decision"', b'"decision": "wait", "decision"', 1),
    ]


WAIT_BREAKS = [
    *_identity_breaks("wait", code="gpu_in_use", reason="Busy."),
    line(decision="wait", **ME, code="busy", reason="Busy."),
    line(decision="wait", **ME, code="GPU_IN_USE", reason="Busy."),
    line(decision="wait", **ME, code=None, reason="Busy."),
    line(decision="wait", **ME, code=["gpu_in_use"], reason="Busy."),
    line(decision="wait", **ME, code="unsupported_request", reason="Busy."),
    line(decision="wait", **ME, code="gpu_in_use", reason=""),
    line(decision="wait", **ME, code="gpu_in_use", reason="  "),
    line(decision="wait", **ME, code="gpu_in_use", reason=5),
    line(decision="wait", **ME, code="gpu_in_use"),
    line(decision="Wait", **ME, code="gpu_in_use", reason="Busy."),
]
RESERVE_BREAKS = [
    *_not_lines(),
    *_identity_breaks("admit"),
    *WAIT_BREAKS,
    line(decision="refuse", **ME, code="gpu_in_use", reason="No."),
    line(decision="refuse", **ME, code="unsupported_request", reason=""),
    line(decision="refuse", **ME, code="unsupported_request"),
    line(decision="released", **ME),
    line(decision="error", code="dgx_lane_error", reason="Exit 0 is not an error."),
    line(decision="status", state="held", grant=GRANT, owner="voices", waiting_owners=[], reason="H"),
    line(decision="admitted", **ME),
    line(decision=True, **ME),
]
RELEASE_BREAKS = [
    *_not_lines(),
    *_identity_breaks("released"),
    *WAIT_BREAKS,
    line(decision="admit", **ME),
    line(decision="refuse", **ME, code="unsupported_request", reason="No."),
    line(decision="release", **ME),
    line(decision="error", code="invalid_arguments", reason="Exit 0 is not an error."),
]


def status(**changes: object) -> bytes:
    doc: dict[str, object] = {
        "decision": "status",
        "state": "held",
        "grant": GRANT,
        "owner": "voices",
        "waiting_owners": ["local-image"],
        "reason": "Held.",
    }
    doc.update(changes)
    return line(**{key: value for key, value in doc.items() if value != "-"})


STATUS_BREAKS = [
    *_not_lines(),
    line(decision="status", state="vacant", grant=None, reason="Before revision 3."),
    status(extra=1),
    status(owner="-"),
    status(waiting_owners="-"),
    status(reason="-"),
    status(decision="statu"),
    status(decision="admit"),
    status(state="free"),
    status(state=None),
    status(reason=""),
    status(reason=7),
    status(grant=None),
    status(grant="local-image-1"),
    status(grant=7),
    status(owner="local-image"),
    status(owner=None, waiting_owners=[]),
    status(owner="smoothoperator"),
    status(state="vacant", owner=None, waiting_owners=[]),
    status(state="busy", owner="local-image", waiting_owners=[]),
    status(state="vacant", grant=None, owner="local-image", waiting_owners=[]),
    status(state="unresolved", grant=None, owner="voices", waiting_owners=[]),
    status(state="busy", grant=None, owner="voices", waiting_owners=[]),
    status(state="vacant", grant=None, owner=None, waiting_owners=["local-image"]),
    status(waiting_owners="local-image"),
    status(waiting_owners=["voices"]),
    status(waiting_owners=["local-image", "local-image"]),
    status(state="busy", grant=None, owner="local-image", waiting_owners=["voices", "smoothoperator"]),
    status(waiting_owners=[1]),
    status(waiting_owners=None),
]
BREAKS = [
    *[("reserve", stdout) for stdout in RESERVE_BREAKS],
    *[("bind", stdout) for stdout in RESERVE_BREAKS],
    *[("release", stdout) for stdout in RELEASE_BREAKS],
    *[("status", stdout) for stdout in STATUS_BREAKS],
]


@pytest.mark.parametrize(("operation", "stdout"), BREAKS)
def test_every_other_reply_is_uncertain_never_an_admit_or_a_release(tmp_path, operation, stdout):
    answer = ask(tmp_path, operation, stdout)
    assert isinstance(answer, SlotUncertain), answer
    assert answer.operation == operation and answer.exit_status == 0
    assert answer.grant == (None if operation == "status" else GRANT)
    assert answer.reason.startswith("DGX gpu-slot ") and len(answer.reason) < 400
