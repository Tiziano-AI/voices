"""The audit entrypoint as the guide runs it: standard library only, one report, exit 0, 1 or 2."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
from voice_workbench.audit_imitation import imitation_diagnostic

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
WORKBENCH = SCRIPTS / "voice_prompt_workbench.py"
PROBES: list[dict[str, object]] = json.loads(Path(__file__).with_name("imitation_probes.json").read_text("utf-8"))
SITUATED = (
    "A lock keeper in his fifties talking a family on their first narrowboat trip through the lock from the "
    "towpath: unhurried, plain, one step at a time."
)
ITALIAN = (
    "Il custode del campeggio che la sera ricorda ai campeggiatori gli orari delle docce e del silenzio: "
    "calmo, cordiale, senza fretta, una cosa per volta."
)


def _macos_python() -> str | None:
    """Return macOS's own Python 3.9, which the guide's bare `python3` runs on a Mac without Homebrew.

    Without the developer tools /usr/bin/python3 is a stub that opens an install prompt, so it counts
    only when `xcode-select -p` finds them.
    """
    if not Path("/usr/bin/python3").is_file() or shutil.which("xcode-select") is None:
        return None
    tools = subprocess.run(["xcode-select", "-p"], capture_output=True, check=False)
    return "/usr/bin/python3" if tools.returncode == 0 else None


MACOS_PYTHON = _macos_python()
NO_MACOS_PYTHON = pytest.mark.skipif(MACOS_PYTHON is None, reason="no /usr/bin/python3 with developer tools")
INTERPRETERS = [
    pytest.param(sys.executable, id="project-python"),
    pytest.param(MACOS_PYTHON or "", id="macos-python", marks=NO_MACOS_PYTHON),
]


def _run(
    cwd: Path, *arguments: str, python: str = sys.executable, env: dict[str, str] | None = None
) -> subprocess.CompletedProcess[str]:
    """Run the entrypoint as the guide does: standard library only (-S), no PYTHON* settings (-E), no bytecode (-B)."""
    command = [python, "-B", "-E", "-S", str(WORKBENCH), *arguments]
    return subprocess.run(command, cwd=cwd, env=env, capture_output=True, text=True, encoding="utf-8", check=False)


@pytest.mark.parametrize("python", INTERPRETERS)
def test_guide_command_passes_a_situated_and_an_italian_row(tmp_path: Path, python: str) -> None:
    rows = [
        {"id": "lock_keeper", "instruct": SITUATED, "text": "Hold the rope, not the rail. The water drops slowly."},
        {"id": "custode", "instruct": ITALIAN, "language": "Italian", "text": "Le docce chiudono alle dieci."},
    ]
    (tmp_path / "voices.jsonl").write_text(
        "".join(json.dumps(row, ensure_ascii=False) + "\n" for row in rows), encoding="utf-8"
    )

    completed = _run(tmp_path, "audit", "./voices.jsonl", python=python)

    assert completed.returncode == 0, completed.stderr
    assert completed.stdout == (
        "input_kind: jsonl\nsummary: 0 error(s), 0 warning(s), 0 note(s)\n\n"
        "[line 1]\n- ok: no findings\n\n[line 2]\n- ok: no findings\n"
    )


@pytest.mark.parametrize("locale", ["inherited", "C"])
@pytest.mark.parametrize("python", INTERPRETERS)
def test_rows_the_product_rejects_still_get_one_report(tmp_path: Path, python: str, locale: str) -> None:
    """Lone surrogates, a row nested a million deep and a 5000-digit number are errors, never a traceback.

    Python 3.11 and later decline to read the number, as design-batch does; macOS's 3.9 reads it as a `name`
    that is not a string. Either way the row is refused.
    """
    rows = [
        json.dumps({"id": "\ud800", "instruct": "Warm narrator", "text": "One."}),
        json.dumps({"id": "two", "instruct": "Warm narrator", "text": "Two.", "\udc80": 1}),
        "[" * 1_000_000 + "]" * 1_000_000,
        json.dumps({"id": "four", "instruct": "Warm narrator", "text": "Four."})[:-1] + ', "name": ' + "9" * 5000 + "}",
    ]
    (tmp_path / "pack.jsonl").write_text("".join(f"{row}\n" for row in rows), encoding="ascii")
    env = None if locale == "inherited" else {**os.environ, "LC_ALL": locale}
    reads_long_numbers = python == MACOS_PYTHON

    text = _run(tmp_path, "audit", "pack.jsonl", python=python, env=env)
    report = _run(tmp_path, "audit", "pack.jsonl", "--json", python=python, env=env)
    payload = json.loads(report.stdout)

    assert (text.returncode, text.stderr, report.returncode, report.stderr) == (1, "", 1, "")
    assert text.stdout.count("error invalid_text: The row holds an unpaired UTF-16 surrogate") == 2
    assert "[line 3]\n- error invalid_row: Not valid JSON" in text.stdout
    assert payload["summary"] == {"errors": 4, "warnings": 0, "notes": 0}
    assert [[finding["code"] for finding in item["diagnostics"]] for item in payload["items"]] == [
        ["invalid_text"],
        ["invalid_text"],
        ["invalid_row"],
        ["invalid_field"] if reads_long_numbers else ["invalid_row"],
    ]
    if not reads_long_numbers:
        assert "[line 4]\n- error invalid_row: Valid JSON that Python declines to read" in text.stdout


@pytest.mark.parametrize("python", INTERPRETERS)
def test_reports_survive_an_ascii_stdout(tmp_path: Path, python: str) -> None:
    """The guide's command keeps PYTHON* settings, so PYTHONIOENCODING can leave stdout ASCII."""
    row = {"id": "caffè", "instruct": "Il barista che saluta i clienti del mattino.", "text": "Buongiorno."}
    (tmp_path / "pack.jsonl").write_text(json.dumps(row) + "\n", encoding="utf-8")
    env = {key: value for key, value in os.environ.items() if key != "PYTHONPATH"}
    command = [python, "-B", "-S", str(WORKBENCH), "audit", "pack.jsonl"]

    def run(*extra: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [*command, *extra],
            cwd=tmp_path,
            env={**env, "PYTHONIOENCODING": "ascii"},
            capture_output=True,
            text=True,
            encoding="ascii",
            check=False,
        )

    text, report = run(), run("--json")

    assert (text.returncode, report.returncode) == (1, 1), text.stderr + report.stderr
    assert "id 'caff\\xe8' must match" in text.stdout
    assert json.loads(report.stdout)["items"][0]["diagnostics"][0]["message"].startswith("id 'caffè' must match")


@NO_MACOS_PYTHON
def test_every_probe_scores_the_same_on_the_macos_python() -> None:
    """basedpyright checks the skill's 3.9 syntax but not its regular expressions, so score them there too."""
    texts = [str(probe["text"]) for probe in PROBES]
    script = (
        "import json, sys\nfrom voice_workbench.audit_imitation import imitation_diagnostic\n"
        "print(json.dumps([imitation_diagnostic(text, False) is not None for text in json.load(sys.stdin)]))"
    )

    completed = subprocess.run(
        [MACOS_PYTHON or "", "-B", "-E", "-S", "-c", script],
        cwd=SCRIPTS,
        input=json.dumps(texts),
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )

    assert completed.returncode == 0, completed.stderr
    assert json.loads(completed.stdout) == [imitation_diagnostic(text, False) is not None for text in texts]


def test_json_report_counts_findings_and_exits_one_on_errors(tmp_path: Path) -> None:
    row = {"id": "voice_01", "instruct": "Sound like Morgan Freeman.", "listener": "x"}
    (tmp_path / "pack.jsonl").write_text(json.dumps(row) + "\n", encoding="utf-8")

    completed = _run(tmp_path, "audit", "pack.jsonl", "--json")
    payload = json.loads(completed.stdout)

    assert completed.returncode == 1
    assert payload["input_kind"] == "jsonl" and payload["strict_imitation"] is False
    assert payload["summary"] == {"errors": 2, "warnings": 1, "notes": 0}
    assert [finding["code"] for finding in payload["items"][0]["diagnostics"]] == [
        "unknown_field",
        "missing_reference_line",
        "imitation_risk",
    ]


def test_one_description_audits_without_a_pack(tmp_path: Path) -> None:
    clean = _run(tmp_path, "audit", "--instruct", SITUATED)
    blank = _run(tmp_path, "audit", "--instruct", " ")
    not_utf8 = _run(tmp_path, "audit", "--instruct", "Warm \udcff narrator")

    assert (clean.returncode, clean.stdout) == (
        0,
        "input_kind: inline\nsummary: 0 error(s), 0 warning(s), 0 note(s)\n\n[inline]\n- ok: no findings\n",
    )
    assert blank.returncode == 1 and "error missing_field" in blank.stdout
    assert not_utf8.returncode == 1 and "error invalid_text: The description is not Unicode text" in not_utf8.stdout


@pytest.mark.parametrize(
    ("arguments", "message"),
    [
        (("scaffold", "--single"), "invalid choice: 'scaffold'"),
        (("compose", "spec.json"), "invalid choice: 'compose'"),
        (("audit", "spec.json"), "Unsupported audit input '.json'"),
        (("audit", "missing.jsonl"), "Unable to read 'missing.jsonl'"),
        (("audit", "latin1.jsonl"), "'latin1.jsonl' is not UTF-8 text"),
        (("audit", "latin1.jsonl", "--json"), "'latin1.jsonl' is not UTF-8 text"),
        (("audit",), "one of the arguments pack --instruct is required"),
        (("audit", "pack.jsonl", "--instruct", "x"), "not allowed with argument"),
        (("audit", "--instruct", "x", "--default-text", "y"), "--default-text applies to a pack"),
        (("audit", "pack.jsonl", "--default-text", "   "), "--default-text is blank"),
        (("audit", "pack.jsonl", "--default-text", ""), "--default-text is blank"),
        (("audit", "pack.jsonl", "--default-text", "Hi \udcff."), "--default-text is not Unicode text"),
    ],
)
def test_usage_and_input_errors_exit_two(tmp_path: Path, arguments: tuple[str, ...], message: str) -> None:
    (tmp_path / "spec.json").write_text("{}", encoding="utf-8")
    (tmp_path / "latin1.jsonl").write_bytes('{"id": "café"}\n'.encode("latin-1"))
    (tmp_path / "pack.jsonl").write_text('{"id": "a", "instruct": "x", "text": "y"}\n', encoding="utf-8")

    completed = _run(tmp_path, *arguments)

    assert completed.returncode == 2
    assert message in completed.stderr
    assert completed.stdout == ""
