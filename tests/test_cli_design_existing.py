"""Design dry runs say what the real run will do with an id that is already saved, and refusals stay clean."""

import json
from unittest.mock import patch

import pytest
from helpers import seed_voice
from rich.text import Text
from typer.testing import CliRunner

from voices.cli import app

runner = CliRunner()
TERMINAL_80 = {"COLUMNS": "80"}
REFUSED = "already exists: pass --overwrite to replace it, or use another id"
REPLACED = "replaces the saved voice with this id"


def _plain(output: str) -> str:
    """Join a rendered table's text into one line, so a wrapped note reads whole."""
    cells = [
        cell.strip() for line in Text.from_ansi(output).plain.splitlines() for cell in line.strip("│┃ ").split("│")
    ]
    return " ".join(cell for cell in cells if cell)


@pytest.mark.parametrize(("overwrite", "save"), [([], "refuse"), (["--overwrite"], "replace")])
@patch("voices.workflow.design_voice.design_reference_audio")
def test_design_dry_run_reports_a_saved_id(mock_design_audio, tmp_path, overwrite, save):
    lib = tmp_path / "voices"
    seed_voice(lib, "harbour_pilot")
    before = sorted(path.name for path in lib.rglob("*"))
    arguments = ["design", "--id", "harbour_pilot", "--instruct", "A pilot.", "--text", "Red buoys.", "--library"]

    machine = runner.invoke(app, ["--json", *arguments, str(lib), *overwrite, "--dry-run"])
    human = runner.invoke(app, [*arguments, str(lib), *overwrite, "--dry-run"], env=TERMINAL_80)

    assert (machine.exit_code, human.exit_code) == (0, 0), machine.output + human.output
    assert json.loads(machine.stdout)["save"] == save
    assert (REFUSED if save == "refuse" else REPLACED) in _plain(human.stdout)
    assert sorted(path.name for path in lib.rglob("*")) == before
    mock_design_audio.assert_not_called()


@patch("voices.workflow.design_voice.design_reference_audio")
def test_design_batch_dry_run_marks_only_the_rows_whose_id_is_saved(mock_design_audio, tmp_path):
    lib = tmp_path / "voices"
    seed_voice(lib, "night_porter")
    prompts = tmp_path / "prompts.jsonl"
    rows = [{"id": "harbour_pilot", "instruct": "A pilot."}, {"id": "night_porter", "instruct": "A porter."}]
    prompts.write_text("".join(f"{json.dumps(row)}\n" for row in rows), encoding="utf-8")
    arguments = ["design-batch", str(prompts), "--text", "Mind the step.", "--library", str(lib), "--dry-run"]

    refused = runner.invoke(app, ["--json", *arguments])
    replaced = runner.invoke(app, ["--json", *arguments, "--overwrite"])
    table = runner.invoke(app, arguments, env=TERMINAL_80)

    assert (refused.exit_code, replaced.exit_code, table.exit_code) == (0, 0, 0)
    assert [(item["id"], item["save"]) for item in json.loads(refused.stdout)["items"]] == [
        ("harbour_pilot", "create"),
        ("night_porter", "refuse"),
    ]
    assert [item["save"] for item in json.loads(replaced.stdout)["items"]] == ["create", "replace"]
    plain = _plain(table.stdout)
    assert plain.count(REFUSED) == 1
    assert plain.index("harbour_pilot") < plain.index("night_porter") < plain.index(REFUSED)
    assert not (lib / "harbour_pilot").exists()
    mock_design_audio.assert_not_called()


@patch("voices.workflow.design_voice.design_reference_audio")
def test_the_cli_adds_its_flag_to_an_existing_voice_error(mock_design_audio, tmp_path):
    """The error's own text names no surface; the CLI adds --overwrite in human, JSON and batch-row output."""
    lib = tmp_path / "voices"
    seed_voice(lib, "harbour_pilot")
    prompts = tmp_path / "prompts.jsonl"
    prompts.write_text('{"id":"harbour_pilot","instruct":"A pilot.","text":"Red buoys."}\n', encoding="utf-8")
    message = "Voice 'harbour_pilot' already exists. Use --overwrite to replace."
    design = ["design", "--id", "harbour_pilot", "--instruct", "A pilot.", "--text", "Red buoys.", "--library"]

    human = runner.invoke(app, [*design, str(lib)])
    machine = runner.invoke(app, ["--json", *design, str(lib)])
    batch = runner.invoke(app, ["--json", "design-batch", str(prompts), "--library", str(lib)])

    assert human.exit_code == 2 and message in " ".join(human.output.split())
    assert machine.exit_code == 2
    assert json.loads(machine.stdout)["error"] == {"code": "voice_already_exists", "message": message, "exit_code": 2}
    assert batch.exit_code == 4
    assert json.loads(batch.stdout)["items"] == [{"status": "error", "id": "harbour_pilot", "message": message}]
    mock_design_audio.assert_not_called()


@pytest.mark.parametrize("dry_run", [[], ["--dry-run"]], ids=["real", "dry-run"])
@pytest.mark.parametrize(
    ("row", "shared"),
    [
        ('{"id":"a","instruct":"Warm \\ud800 narrator","text":"Hello."}', []),
        ('{"id":"a","instruct":"x","text":"One \\udc80 two"}', []),
        ('{"id":"a","instruct":"x"}', ["--text", "Hello \udcff."]),
    ],
    ids=["surrogate escape in instruct", "surrogate escape in text", "shared line not UTF-8"],
)
@patch("voices.workflow.design_voice.design_reference_audio")
def test_text_that_is_not_unicode_is_one_clean_json_refusal(mock_design_audio, tmp_path, row, shared, dry_run):
    """A row or --text holding an unpaired surrogate would crash, or print bytes that are not UTF-8."""
    prompts = tmp_path / "prompts.jsonl"
    prompts.write_text(row + "\n", encoding="utf-8")
    lib = tmp_path / "voices"

    result = runner.invoke(app, ["--json", "design-batch", str(prompts), *shared, "--library", str(lib), *dry_run])

    assert result.exit_code == 2, result.output
    error = json.loads(result.stdout_bytes.decode("utf-8"))["error"]
    assert error["code"] in {"invalid_prompt_file", "invalid_input"}
    assert "not Unicode text" in error["message"] or "must be valid Unicode text" in error["message"]
    assert not lib.exists()
    mock_design_audio.assert_not_called()


@pytest.mark.parametrize("extra", [["--dry-run"], [], ["--overwrite"]])
@patch("voices.workflow.design_voice.design_reference_audio")
def test_design_batch_refuses_a_pack_that_repeats_an_id_before_any_row(mock_design_audio, tmp_path, extra):
    """The preview and the real run agree: neither can say which of two rows one id would keep."""
    pack = tmp_path / "pack.jsonl"
    rows = [{"id": "dup_one", "instruct": "x", "text": "One."}, {"id": "dup_one", "instruct": "y", "text": "Two."}]
    pack.write_text("".join(f"{json.dumps(row)}\n" for row in rows), encoding="utf-8")
    lib = tmp_path / "voices"

    result = runner.invoke(app, ["--json", "design-batch", str(pack), "--library", str(lib), *extra])

    assert result.exit_code == 2, result.output
    assert json.loads(result.stdout)["error"]["message"].startswith("Line 2 repeats the id 'dup_one' of line 1: ")
    assert not lib.exists()
    mock_design_audio.assert_not_called()
