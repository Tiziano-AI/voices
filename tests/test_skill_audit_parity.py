"""The operator skill's offline pack audit accepts exactly the packs design-batch can run, voice for voice."""

import json
import subprocess
import sys
from pathlib import Path
from unittest.mock import patch

import pytest
from helpers import MOCK_AUDIO
from typer.testing import CliRunner

from voices.cli import app

WORKBENCH = Path(__file__).resolve().parents[1] / "skills/voices-local-studio/scripts/voice_prompt_workbench.py"
LINE = "Please keep your ticket until the end of the journey."
ROW = {"id": "voice_01", "instruct": "Warm narrator", "text": LINE}
BOM = "﻿"
CASES: list[tuple[str, object, str | None, bool]] = [
    ("complete", ROW, None, True),
    ("padded id", {**ROW, "id": " voice_01 "}, None, True),
    ("id grammar", {**ROW, "id": "Voice 01"}, None, False),
    ("id not a string", {**ROW, "id": 5}, None, False),
    ("no instruct", {"id": "voice_01", "text": LINE}, None, False),
    ("blank instruct", {**ROW, "instruct": " "}, None, False),
    ("blank name", {**ROW, "name": ""}, None, True),
    ("null name", {**ROW, "name": None}, None, False),
    ("lowercase language", {**ROW, "language": "english"}, None, True),
    ("padded language", {**ROW, "language": " Italian "}, None, True),
    ("null language", {**ROW, "language": None}, None, True),
    ("language code", {**ROW, "language": "en"}, None, False),
    ("blank language", {**ROW, "language": ""}, None, False),
    ("no text alone", {"id": "voice_01", "instruct": "x"}, None, False),
    ("no text, shared line", {"id": "voice_01", "instruct": "x"}, LINE, True),
    ("no text, blank shared line", {"id": "voice_01", "instruct": "x"}, "   ", False),
    ("no text, shared line not UTF-8", {"id": "voice_01", "instruct": "x"}, "Hello \udcff.", False),
    ("complete, blank shared line", ROW, "   ", False),
    ("complete, empty shared line", ROW, "", False),
    ("surrogate in instruct", {**ROW, "instruct": "Warm \ud800 narrator"}, None, False),
    ("surrogate in text", {**ROW, "text": "One \udc80 two"}, None, False),
    ("surrogate in a key", {**ROW, "\ud83d": "x"}, None, False),
    ("null text alone", {**ROW, "text": None}, None, False),
    ("null text, shared line", {**ROW, "text": None}, LINE, True),
    ("null text, blank shared line", {**ROW, "text": None}, "   ", False),
    ("blank text, shared line", {**ROW, "text": "  "}, LINE, False),
    ("text not a string", {**ROW, "text": 4}, LINE, False),
    ("extra field", {**ROW, "listener": "visitors"}, None, False),
    ("not an object", ["voice_01"], None, False),
]
TWO_ROWS_ONE_ID = [
    json.dumps({**ROW, "id": " voice_01 "}),
    json.dumps({**ROW, "instruct": "Bright host", "text": "Two."}),
]
PACKS: list[tuple[str, str, str, str | None, int | None]] = [
    ("two rows, one id", "pack.jsonl", "\n".join(TWO_ROWS_ONE_ID), None, None),
    ("byte-order mark, jsonl", "pack.jsonl", BOM + json.dumps(ROW), None, 1),
    ("comments and blanks", "pack.txt", "# heading\nFirst description.\n\nSecond description.", LINE, 2),
    ("no shared line", "pack.txt", "First description.", None, None),
    ("empty shared line", "pack.txt", "First description.", "", None),
    ("blank shared line", "pack.txt", "First description.", "   ", None),
    ("only comments, blank shared line", "pack.txt", "# heading", "   ", None),
    ("only comments, shared line", "pack.txt", "# heading", LINE, 0),
    ("one line twice", "pack.txt", "Same description.\nSame description.", LINE, None),
    ("one line in two cases", "pack.txt", "Same description.\nsame description.", LINE, 2),
    ("byte-order mark, txt", "pack.txt", f"{BOM}# heading\nFirst description.", LINE, 1),
    ("nested id, no name", "pack.jsonl", '{"id": ' + "[" * 100_000 + "]" * 100_000 + ', "instruct": "x"}', LINE, None),
    ("number over 4300 digits", "pack.jsonl", json.dumps(ROW)[:-1] + ', "name": ' + "9" * 5000 + "}", None, None),
]


def _design_batch_voices(pack: Path, default_text: str | None) -> int | None:
    """Run `voices --json design-batch` with generation stubbed: the voices made, or None when it refuses any row.

    A refusal must be clean: one JSON document on stdout and an input (2) or row-failure (4) exit, never a traceback.
    """
    shared = [] if default_text is None else ["--text", default_text]
    library = ["--library", str(pack.parent / "library")]
    with patch("voices.workflow.design_voice.design_reference_audio", return_value=(MOCK_AUDIO, 24000)):
        result = CliRunner().invoke(app, ["--json", "design-batch", str(pack), *shared, *library])
    assert result.exit_code in (0, 2, 4), result.output
    payload = json.loads(result.stdout_bytes.decode("utf-8"))
    if result.exit_code:
        return None
    return sum(1 for item in payload["items"] if item["status"] == "ok")


def _audit_voices(pack: Path, default_text: str | None) -> int | None:
    """Run the skill's entrypoint with the standard library only, as its guide does: the rows it passes, or None."""
    command = [sys.executable, "-B", "-E", "-S", str(WORKBENCH), "audit", "--json", str(pack)]
    if default_text is not None:
        command.extend(("--default-text", default_text))
    completed = subprocess.run(command, capture_output=True, text=True, encoding="utf-8", check=False)
    if completed.returncode == 2:
        assert completed.stdout == "" and "error: " in completed.stderr
        return None
    assert completed.returncode in (0, 1), completed.stderr
    payload = json.loads(completed.stdout)
    rows = [item for item in payload["items"] if item["label"].startswith("line ")]
    return None if payload["summary"]["errors"] else len(rows)


@pytest.mark.parametrize(("row", "default_text", "runs"), [case[1:] for case in CASES], ids=[c[0] for c in CASES])
def test_audit_and_design_batch_agree_on_each_row(
    tmp_path: Path, row: object, default_text: str | None, runs: bool
) -> None:
    pack = tmp_path / "pack.jsonl"
    pack.write_text(json.dumps(row) + "\n", encoding="utf-8")
    expected = 1 if runs else None

    assert (_design_batch_voices(pack, default_text), _audit_voices(pack, default_text)) == (expected, expected)


@pytest.mark.parametrize(
    ("name", "content", "default_text", "voices"), [p[1:] for p in PACKS], ids=[p[0] for p in PACKS]
)
def test_audit_and_design_batch_agree_on_each_pack(
    tmp_path: Path, name: str, content: str, default_text: str | None, voices: int | None
) -> None:
    pack = tmp_path / name
    pack.write_text(content + "\n", encoding="utf-8")

    assert (_design_batch_voices(pack, default_text), _audit_voices(pack, default_text)) == (voices, voices)


@pytest.mark.parametrize("name", ["pack.jsonl", "pack.txt"])
def test_audit_and_design_batch_both_refuse_a_pack_that_is_not_utf8(tmp_path: Path, name: str) -> None:
    pack = tmp_path / name
    pack.write_bytes(json.dumps({**ROW, "instruct": "Café owner"}, ensure_ascii=False).encode("latin-1") + b"\n")

    assert (_design_batch_voices(pack, LINE), _audit_voices(pack, LINE)) == (None, None)
