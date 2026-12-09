import json
from unittest.mock import patch

import pytest
from helpers import MOCK_AUDIO
from rich.text import Text
from typer.testing import CliRunner

from voices.cli import app
from voices.cli_create import MISSING_REFERENCE_LINE

runner = CliRunner()
TERMINAL_80 = {"COLUMNS": "80"}
FLOOR_BRIEF = (
    "A shift supervisor in her forties reading the day's safety notes to the forklift drivers "
    "before they start. Mid-low and level, plain words in short phrases with a breath between them."
)
FLOOR_LINE = (
    "Aisle four [north side] stays closed until the racking is checked. Keep your speed down past the dock doors."
)
REFUGE_BRIEF = (
    "The keeper of a mountain refuge, a man in his sixties, telling callers the morning's conditions "
    "the way he would across the counter."
)
SHARED_LINE = "Il sentiero del passo è aperto. Più in alto la neve è dura fino a mezzogiorno: partite presto."


def table_rows(output: str) -> list[list[list[str]]]:
    """Split a rendered table into rows of columns, each column holding its wrapped line fragments."""
    rows: list[list[list[str]]] = []
    current: list[list[str]] | None = None
    for line in Text.from_ansi(output).plain.splitlines():
        if not line.startswith(("┃", "│")):
            current = None
            continue
        cells = [cell.strip() for cell in line[1:-1].split(line[0])]
        if current is None:
            current = [[] for _ in cells]
            rows.append(current)
        for fragments, cell in zip(current, cells, strict=True):
            if cell:
                fragments.append(cell)
    return rows


def assert_fits_80_columns_without_cutting(output: str) -> None:
    """A long dry run fills an 80-column terminal exactly and hides no text behind an ellipsis."""
    assert max(len(line) for line in Text.from_ansi(output).plain.splitlines()) == 80
    assert "…" not in output


@patch("voices.workflow.design_voice.design_reference_audio", return_value=(MOCK_AUDIO, 24000))
def test_design_creates_voice(mock_design_audio, tmp_path):
    lib = tmp_path / "voices"
    result = runner.invoke(
        app,
        [
            "design",
            "--id",
            "v1",
            "--instruct",
            "Low narrator",
            "--text",
            "Hello world.",
            "--library",
            str(lib),
        ],
    )
    assert result.exit_code == 0, result.output
    assert (lib / "v1" / "reference.wav").exists()
    assert (lib / "v1" / "reference.txt").exists()
    assert (lib / "v1" / "voice.json").exists()
    mock_design_audio.assert_called_once_with(
        text="Hello world.",
        instruct="Low narrator",
        language="English",
    )


@patch("voices.workflow.design_voice.design_reference_audio", return_value=(MOCK_AUDIO, 24000))
def test_design_duplicate_exits_2(mock_design_audio, tmp_path):
    lib = tmp_path / "voices"
    runner.invoke(
        app,
        ["design", "--id", "v1", "--instruct", "x", "--text", "y", "--library", str(lib)],
    )
    result = runner.invoke(
        app,
        ["design", "--id", "v1", "--instruct", "x", "--text", "y", "--library", str(lib)],
    )
    assert result.exit_code == 2
    assert mock_design_audio.call_count == 1


@patch("voices.workflow.design_voice.design_reference_audio", return_value=(MOCK_AUDIO, 24000))
def test_design_rejects_invalid_voice_id_before_generation(mock_design_audio, tmp_path):
    lib = tmp_path / "voices"
    result = runner.invoke(
        app,
        [
            "design",
            "--id",
            ".",
            "--instruct",
            "Low narrator",
            "--text",
            "Hello world.",
            "--library",
            str(lib),
        ],
    )
    assert result.exit_code == 2
    assert "voice id must match" in result.output
    mock_design_audio.assert_not_called()


def test_design_rejects_unsupported_language(tmp_path):
    result = runner.invoke(
        app,
        [
            "design",
            "--id",
            "v1",
            "--instruct",
            "Low narrator",
            "--text",
            "Hello world.",
            "--language",
            "Auto",
            "--library",
            str(tmp_path / "voices"),
        ],
    )
    assert result.exit_code == 2
    assert "language must be one of" in result.output


@patch("voices.workflow.design_voice.design_reference_audio", return_value=(MOCK_AUDIO, 24000))
def test_design_rejects_blank_prompt_before_generation(mock_design_audio, tmp_path):
    lib = tmp_path / "voices"
    result = runner.invoke(
        app,
        [
            "design",
            "--id",
            "v1",
            "--instruct",
            "   ",
            "--text",
            "Hello world.",
            "--library",
            str(lib),
        ],
    )

    assert result.exit_code == 2
    mock_design_audio.assert_not_called()


@patch("voices.workflow.design_voice.design_reference_audio", return_value=(MOCK_AUDIO, 24000))
def test_design_rejects_blank_name_before_generation(mock_design_audio, tmp_path):
    lib = tmp_path / "voices"
    result = runner.invoke(
        app,
        [
            "design",
            "--id",
            "v1",
            "--name",
            "   ",
            "--instruct",
            "Low narrator",
            "--text",
            "Hello world.",
            "--library",
            str(lib),
        ],
    )

    assert result.exit_code == 2
    assert "voice name must not be empty" in result.output
    mock_design_audio.assert_not_called()


@patch("voices.workflow.design_voice.design_reference_audio")
def test_design_json_dry_run_does_not_generate(mock_design_audio, tmp_path):
    lib = tmp_path / "voices"
    result = runner.invoke(
        app,
        [
            "--json",
            "design",
            "--id",
            "v1",
            "--instruct",
            "Low narrator",
            "--text",
            "Hello world.",
            "--library",
            str(lib),
            "--dry-run",
        ],
    )

    assert result.exit_code == 0, result.output
    payload = json.loads(result.output)
    assert set(payload) == {"voice", "dry_run", "save", "paths"}
    assert payload["dry_run"] is True
    assert payload["save"] == "create"
    assert payload["voice"] == {
        "id": "v1",
        "name": "V1",
        "language": "English",
        "source_kind": "design",
        "description": "Low narrator",
        "reference_text": "Hello world.",
    }
    assert not (lib / "v1").exists()
    mock_design_audio.assert_not_called()


@patch("voices.workflow.design_voice.design_reference_audio")
def test_design_dry_run_table_shows_reference_line_beside_description(mock_design_audio, tmp_path):
    lib = tmp_path / "voices"
    result = runner.invoke(
        app,
        [
            "design",
            "--id",
            "floor_supervisor",
            "--instruct",
            FLOOR_BRIEF,
            "--text",
            FLOOR_LINE,
            "--library",
            str(lib),
            "--dry-run",
        ],
        env=TERMINAL_80,
    )

    assert result.exit_code == 0, result.output
    header, row = table_rows(result.stdout)
    assert header == [["Voice"], ["Description"], ["Reference line"]]
    voice, description, reference_line = row
    assert voice == ["floor_supervisor", "Floor Supervisor", "English"]
    assert " ".join(description) == FLOOR_BRIEF
    assert " ".join(reference_line) == FLOOR_LINE
    assert_fits_80_columns_without_cutting(result.stdout)
    assert not lib.exists()
    mock_design_audio.assert_not_called()


@patch("voices.workflow.design_voice.design_reference_audio", return_value=(MOCK_AUDIO, 24000))
def test_design_batch_jsonl(mock_design_audio, tmp_path):
    lib = tmp_path / "voices"
    prompts = tmp_path / "prompts.jsonl"
    prompts.write_text('{"id":"a","instruct":"x"}\n{"id":"b","instruct":"y"}\n', encoding="utf-8")
    result = runner.invoke(
        app,
        ["design-batch", str(prompts), "--text", "Hello.", "--library", str(lib)],
    )
    assert result.exit_code == 0, result.output
    assert (lib / "a" / "voice.json").exists()
    assert (lib / "b" / "voice.json").exists()
    assert mock_design_audio.call_count == 2


@patch("voices.workflow.design_voice.design_reference_audio")
def test_design_batch_continues_on_error(mock_design_audio, tmp_path):
    from voices.domain.errors import GenerationError

    mock_design_audio.side_effect = [
        (MOCK_AUDIO, 24000),
        GenerationError("boom"),
        (MOCK_AUDIO, 24000),
    ]
    lib = tmp_path / "voices"
    prompts = tmp_path / "prompts.jsonl"
    prompts.write_text(
        '{"id":"a","instruct":"x"}\n{"id":"b","instruct":"y"}\n{"id":"c","instruct":"z"}\n',
        encoding="utf-8",
    )
    result = runner.invoke(
        app,
        ["design-batch", str(prompts), "--text", "Hello.", "--library", str(lib)],
    )
    assert result.exit_code == 4
    assert (lib / "a" / "voice.json").exists()
    assert not (lib / "b").exists()
    assert (lib / "c" / "voice.json").exists()
    assert "boom" in result.output


def test_design_batch_invalid_prompt_exits_2(tmp_path):
    prompt_file = tmp_path / "prompts.jsonl"
    prompt_file.write_text('{"id":"v1"}\n', encoding="utf-8")

    result = runner.invoke(app, ["design-batch", str(prompt_file), "--text", "Hello."])

    assert result.exit_code == 2
    assert "invalid prompt entry" in result.output


def test_design_batch_json_dry_run(tmp_path):
    prompts = tmp_path / "prompts.jsonl"
    prompts.write_text('{"id":"a","instruct":"x","text":"Own line."}\n{"id":"b","instruct":"y"}\n', encoding="utf-8")
    lib = tmp_path / "voices"

    result = runner.invoke(
        app,
        ["--json", "design-batch", str(prompts), "--text", "Hello.", "--library", str(lib), "--dry-run"],
    )

    assert result.exit_code == 0, result.output
    payload = json.loads(result.output)
    assert payload["count"] == 2
    assert payload["items"] == [
        {"id": "a", "name": "A", "language": "English", "instruct": "x", "text": "Own line.", "save": "create"},
        {"id": "b", "name": "B", "language": "English", "instruct": "y", "text": "Hello.", "save": "create"},
    ]
    assert not lib.exists()


@patch("voices.workflow.design_voice.design_reference_audio")
def test_design_batch_dry_run_table_shows_the_line_each_row_will_use(mock_design_audio, tmp_path):
    lib = tmp_path / "voices"
    prompts = tmp_path / "prompts.jsonl"
    rows = [
        {"id": "warehouse_floor_safety_supervisor", "instruct": FLOOR_BRIEF, "text": FLOOR_LINE},
        {"id": "refuge_keeper", "name": "Keeper", "language": "Italian", "instruct": REFUGE_BRIEF},
        {"id": "refuge_night_keeper", "language": "Italian", "instruct": REFUGE_BRIEF, "text": None},
    ]
    prompts.write_text("".join(f"{json.dumps(row)}\n" for row in rows), encoding="utf-8")

    result = runner.invoke(
        app,
        ["design-batch", str(prompts), "--text", SHARED_LINE, "--library", str(lib), "--dry-run"],
        env=TERMINAL_80,
    )

    assert result.exit_code == 0, result.output
    header, floor, refuge, night = table_rows(result.stdout)
    assert header == [["Voice"], ["Description"], ["Reference line"]]
    assert "warehouse_floor_safety_supervisor" in "".join(floor[0])
    assert " ".join(floor[1]) == FLOOR_BRIEF
    assert " ".join(floor[2]) == FLOOR_LINE
    assert refuge[0] == ["refuge_keeper", "Keeper", "Italian"]
    assert " ".join(refuge[1]) == REFUGE_BRIEF
    assert " ".join(refuge[2]) == SHARED_LINE
    assert "refuge_night_keeper" in "".join(night[0])
    assert " ".join(night[2]) == SHARED_LINE
    assert_fits_80_columns_without_cutting(result.stdout)
    assert not lib.exists()
    mock_design_audio.assert_not_called()


def test_design_batch_dry_run_table_marks_a_row_without_a_reference_line(tmp_path):
    prompts = tmp_path / "prompts.jsonl"
    prompts.write_text('{"id":"a","instruct":"x"}\n', encoding="utf-8")

    result = runner.invoke(
        app,
        ["design-batch", str(prompts), "--library", str(tmp_path / "voices"), "--dry-run"],
        env=TERMINAL_80,
    )

    assert result.exit_code == 0, result.output
    _header, row = table_rows(result.stdout)
    assert " ".join(row[2]) == MISSING_REFERENCE_LINE


@pytest.mark.parametrize("shared", ["", "   "])
@pytest.mark.parametrize("mode", [[], ["--dry-run"], ["--json"], ["--json", "--dry-run"]], ids=str)
@patch("voices.workflow.design_voice.design_reference_audio")
def test_design_batch_rejects_a_blank_shared_line_up_front(mock_design_audio, tmp_path, mode, shared):
    prompts = tmp_path / "prompts.jsonl"
    prompts.write_text('{"id":"a","instruct":"x","text":"Own line."}\n{"id":"b","instruct":"y","text":null}\n')
    lib = tmp_path / "voices"
    json_mode = ["--json"] if "--json" in mode else []
    dry_run = ["--dry-run"] if "--dry-run" in mode else []

    result = runner.invoke(
        app, [*json_mode, "design-batch", str(prompts), "--text", shared, "--library", str(lib), *dry_run]
    )

    assert result.exit_code == 2
    assert "--text must not be empty" in result.output
    if json_mode:
        assert json.loads(result.stdout)["error"]["code"] == "invalid_input"
    assert not lib.exists()
    mock_design_audio.assert_not_called()


@patch("voices.workflow.design_voice.design_reference_audio", return_value=(MOCK_AUDIO, 24000))
def test_design_batch_previews_and_designs_with_the_same_line_row_by_row(mock_design_audio, tmp_path):
    """Each row's own text wins over the trimmed shared line, in both previews and in what generation receives."""
    prompts = tmp_path / "prompts.jsonl"
    rows = [
        {"id": "absent", "instruct": "x"},
        {"id": "own", "instruct": "z", "text": " Own line. ", "language": "Italian"},
    ]
    rows.insert(1, {"id": "null", "instruct": "y", "text": None})
    prompts.write_text("".join(f"{json.dumps(row)}\n" for row in rows))
    lib = tmp_path / "voices"
    arguments = ["design-batch", str(prompts), "--text", "  Doors close at nine.  ", "--library", str(lib)]
    expected = ["Doors close at nine.", "Doors close at nine.", "Own line."]

    preview = runner.invoke(app, ["--json", *arguments, "--dry-run"])
    table = runner.invoke(app, [*arguments, "--dry-run"], env=TERMINAL_80)
    designed = runner.invoke(app, ["--json", *arguments])

    items = json.loads(preview.stdout)["items"]
    previewed = [(item["text"], item["language"]) for item in items]
    assert [item["id"] for item in items] == ["absent", "null", "own"]
    assert previewed == list(zip(expected, ["English", "English", "Italian"], strict=True))
    assert [" ".join(row[2]) for row in table_rows(table.stdout)[1:]] == expected
    assert designed.exit_code == 0, designed.output
    generated = [(call.kwargs["text"], call.kwargs["language"]) for call in mock_design_audio.call_args_list]
    assert generated == previewed


def test_design_batch_json_reports_a_pack_that_is_not_utf8(tmp_path):
    prompts = tmp_path / "prompts.jsonl"
    prompts.write_bytes('{"id":"a","instruct":"Café owner","text":"Hello."}\n'.encode("latin-1"))

    result = runner.invoke(app, ["--json", "design-batch", str(prompts), "--library", str(tmp_path / "v"), "--dry-run"])

    assert result.exit_code == 2
    assert json.loads(result.stdout)["error"]["code"] == "invalid_prompt_file"
