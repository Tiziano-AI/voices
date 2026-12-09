"""The offline design-pack audit: what design-batch accepts, shared lines, duplicate ids, imitation."""

from __future__ import annotations

import json
import re
import time
from pathlib import Path

import pytest
from voice_workbench.audit_imitation import imitation_diagnostic
from voice_workbench.audit_packs import audit_jsonl, audit_txt
from voice_workbench.audit_rows import audit_row
from voice_workbench.contracts import AuditItem, WorkbenchError

PACKAGE = Path(__file__).resolve().parents[1]
GUIDE = PACKAGE / "references" / "voice-design-best-practices.md"
PROBES: list[dict[str, object]] = json.loads(Path(__file__).with_name("imitation_probes.json").read_text("utf-8"))
LINE = "Please keep your ticket until the end of the journey."
BOM = "﻿"


def _found(item: AuditItem) -> list[tuple[str, str]]:
    return [(diagnostic.level, diagnostic.code) for diagnostic in item.diagnostics]


def _row(changes: dict[str, object], default_text: str | None = None) -> list[tuple[str, str]]:
    row: dict[str, object] = {"id": "voice_01", "instruct": "Warm narrator", "text": LINE, **changes}
    return _found(
        audit_row("line 1", {key: value for key, value in row.items() if value != "<absent>"}, default_text, False)
    )


def _pack(tmp_path: Path, lines: list[str], name: str = "pack.jsonl") -> Path:
    path = tmp_path / name
    path.write_text("".join(f"{line}\n" for line in lines), encoding="utf-8")
    return path


def test_rows_without_text_need_a_shared_reference_line() -> None:
    assert _row({"text": "<absent>"}) == [("error", "missing_reference_line")]
    assert _row({"text": "<absent>"}, default_text=LINE) == []


@pytest.mark.parametrize(
    ("text", "default_text", "expected"),
    [
        ("  ", LINE, [("error", "missing_reference_line")]),
        (None, None, [("error", "missing_reference_line")]),
        (None, LINE, []),
        ("<absent>", "   ", [("error", "missing_reference_line")]),
        (4, LINE, [("error", "invalid_field")]),
    ],
    ids=["blank-even-with-shared", "null-alone", "null-takes-shared", "blank-shared", "not-a-string"],
)
def test_reference_line_rules_match_design_batch(
    text: object, default_text: str | None, expected: list[tuple[str, str]]
) -> None:
    assert _row({"text": text}, default_text) == expected


@pytest.mark.parametrize(
    ("language", "expected"),
    [
        ("english", []),
        (" Italian ", []),
        ("SPANISH", []),
        (None, []),
        ("en", [("error", "unsupported_language")]),
        ("Auto", [("error", "unsupported_language")]),
        ("", [("error", "unsupported_language")]),
        (1, [("error", "invalid_field")]),
    ],
)
def test_language_rules_match_design_batch(language: object, expected: list[tuple[str, str]]) -> None:
    assert _row({"language": language}) == expected


@pytest.mark.parametrize(
    ("changes", "expected"),
    [
        ({"name": ""}, []),
        ({"name": None}, [("error", "invalid_field")]),
        ({"name": 5}, [("error", "invalid_field")]),
        ({"id": " voice_01 "}, []),
        ({"id": "<absent>"}, [("error", "missing_field")]),
        ({"id": "  "}, [("error", "missing_field")]),
        ({"id": 5}, [("error", "invalid_field")]),
        ({"id": "Voice 01"}, [("error", "invalid_voice_id")]),
        ({"instruct": "<absent>"}, [("error", "missing_field")]),
        ({"instruct": " "}, [("error", "missing_field")]),
    ],
)
def test_id_instruct_and_name_rules_match_design_batch(
    changes: dict[str, object], expected: list[tuple[str, str]]
) -> None:
    assert _row(changes) == expected


def test_unknown_fields_are_errors_naming_each_field() -> None:
    item = audit_row("line 1", {"id": "a", "instruct": "x", "text": LINE, "voice": {}, "style": "x"}, None, False)

    assert _found(item) == [("error", "unknown_field")]
    assert item.diagnostics[0].message.startswith("design-batch rejects style, voice;")


def test_rows_that_are_not_json_objects_are_errors(tmp_path: Path) -> None:
    items = audit_jsonl(_pack(tmp_path, ["{not json}", '["voice_01"]']), None, False)

    assert [(item.label, _found(item)) for item in items] == [
        ("line 1", [("error", "invalid_row")]),
        ("line 2", [("error", "invalid_row")]),
    ]


def test_rows_sharing_a_reference_line_get_one_pack_note(tmp_path: Path) -> None:
    rows = [
        {"id": "first", "instruct": "x", "text": "Doors close at nine."},
        {"id": "second", "instruct": "x", "text": "doors  close at NINE. "},
        {"id": "third", "instruct": "x", "text": LINE},
        {"id": "fourth", "instruct": "x"},
        {"id": "fifth", "instruct": "x", "text": None},
    ]
    path = _pack(tmp_path, [json.dumps(row) for row in rows])

    items = audit_jsonl(path, "A shared line for the rest.", False)

    assert items[0].label == str(path)
    assert _found(items[0]) == [("note", "shared_reference_line"), ("note", "shared_reference_line")]
    assert items[0].diagnostics[0].message.startswith("line 1 and line 2 share one reference line.")
    assert items[0].diagnostics[1].message.startswith("line 4 and line 5 share one reference line.")
    assert all(not item.diagnostics for item in items[1:])


def test_rows_repeating_an_id_are_errors(tmp_path: Path) -> None:
    rows = [{"id": " voice_01 ", "instruct": "x", "text": "One."}, {"id": "voice_01", "instruct": "y", "text": "Two."}]
    path = _pack(tmp_path, [json.dumps(row) for row in rows])

    items = audit_jsonl(path, None, False)

    assert _found(items[0]) == [("error", "duplicate_id")]
    assert items[0].diagnostics[0].message.startswith("line 1 and line 2 use one id")


@pytest.mark.parametrize("default_text", [None, "   "])
def test_txt_pack_needs_a_shared_reference_line(tmp_path: Path, default_text: str | None) -> None:
    path = _pack(tmp_path, ["First description."], name="pack.txt")

    items = audit_txt(path, default_text, False)

    assert [(item.label, _found(item)) for item in items] == [
        (str(path), [("error", "missing_reference_line")]),
        ("line 1", []),
    ]


def test_txt_pack_skips_comments_and_notes_its_one_shared_line(tmp_path: Path) -> None:
    path = _pack(tmp_path, ["# heading", "First description.", "", "Second description."], name="pack.txt")

    items = audit_txt(path, LINE, False)

    assert [(item.label, _found(item)) for item in items] == [
        (str(path), [("note", "shared_reference_line")]),
        ("line 2", []),
        ("line 4", []),
    ]
    note = items[0].diagnostics[0].message
    assert note.startswith("All 2 descriptions share one reference line.")
    assert note.endswith('write a JSONL pack with a "text" on each row.')


def test_txt_pack_repeating_a_description_repeats_its_derived_id(tmp_path: Path) -> None:
    path = _pack(tmp_path, ["Same description.", "Same description."], name="pack.txt")

    items = audit_txt(path, LINE, False)

    assert _found(items[0]) == [("error", "duplicate_id"), ("note", "shared_reference_line")]


def test_a_byte_order_mark_is_not_part_of_the_first_line(tmp_path: Path) -> None:
    txt = _pack(tmp_path, [f"{BOM}# heading", "First description."], name="pack.txt")
    jsonl = _pack(tmp_path, [BOM + json.dumps({"id": "voice_01", "instruct": "x", "text": LINE})])

    assert [(item.label, _found(item)) for item in audit_txt(txt, LINE, False)] == [("line 2", [])]
    assert [(item.label, _found(item)) for item in audit_jsonl(jsonl, None, False)] == [("line 1", [])]


@pytest.mark.parametrize("name", ["pack.jsonl", "pack.txt"])
def test_a_pack_that_is_not_utf8_cannot_be_read(tmp_path: Path, name: str) -> None:
    path = tmp_path / name
    path.write_bytes('{"id": "café", "instruct": "x", "text": "y"}\n'.encode("latin-1"))

    with pytest.raises(WorkbenchError, match="is not UTF-8 text"):
        (audit_jsonl if name.endswith(".jsonl") else audit_txt)(path, LINE, False)


@pytest.mark.parametrize(
    "probe",
    [
        pytest.param(probe, marks=pytest.mark.xfail(strict=True, reason=str(probe["known"])))
        if "known" in probe
        else probe
        for probe in PROBES
    ],
    ids=[str(probe["text"])[:48] for probe in PROBES],
)
def test_imitation_check_on_the_merged_probe_set(probe: dict[str, object]) -> None:
    """Known misses and false alarms are strict expected failures: fixing one must update the probe set."""
    assert (imitation_diagnostic(str(probe["text"]), strict_imitation=False) is not None) is probe["names_person"]


def test_imitation_warns_by_default_and_fails_only_when_strict() -> None:
    default = imitation_diagnostic("Sound like Morgan Freeman.", strict_imitation=False)
    strict = imitation_diagnostic("Sound like Morgan Freeman.", strict_imitation=True)

    assert default is not None and (default.level, default.code) == ("warn", "imitation_risk")
    assert strict is not None and (strict.level, strict.code) == ("error", "imitation_risk")
    assert default.message.startswith('"Sound like Morgan Freeman" may name a person to imitate;')


@pytest.mark.parametrize(
    "text",
    ["sound like " + "," * 400, "the voice of " + "," * 400, "As " * 20000, "as " + "J." * 20000],
    ids=["commas after sound like", "commas after voice of", "a run of As", "a run of initials"],
)
def test_imitation_check_reads_long_runs_promptly(text: str) -> None:
    """Each text splits into words one way and names repeat a bounded number of times, so nothing backtracks."""
    started = time.perf_counter()
    imitation_diagnostic(text, strict_imitation=False)

    assert time.perf_counter() - started < 1.0


def test_the_guide_examples_are_clean_rows(tmp_path: Path) -> None:
    rows: list[dict[str, str]] = []
    # One flag per indented line, as the worked examples are written; a one-line command template is not a row.
    example_flag = re.compile(r'^\s+--(instruct|text|language) (?:"([^"]*)"|(\w+))$', re.M)
    for flag, quoted, bare in example_flag.findall(GUIDE.read_text("utf-8")):
        value = quoted or bare
        if flag == "instruct":
            rows.append({"id": f"example_{len(rows) + 1}"})
        rows[-1][flag] = value

    items = audit_jsonl(_pack(tmp_path, [json.dumps(row, ensure_ascii=False) for row in rows]), None, True)

    assert len(rows) >= 2 and all({"instruct", "text"} <= set(row) for row in rows)
    assert [_found(item) for item in items] == [[] for _ in rows]


def test_generated_artifact_guard_reports_nested_project_files(tmp_path: Path) -> None:
    from check_generated_artifacts import generated_artifacts

    (tmp_path / "pyproject.toml").write_text("", encoding="utf-8")
    (tmp_path / "uv.lock").write_text("", encoding="utf-8")

    assert generated_artifacts(tmp_path) == ["pyproject.toml", "uv.lock"]


def test_generated_artifact_guard_ignores_exact_finder_files(tmp_path: Path) -> None:
    from check_generated_artifacts import generated_artifacts

    for relative in [".DS_Store", "scripts/.DS_Store", "assets/nested/.DS_Store"]:
        metadata = tmp_path / relative
        metadata.parent.mkdir(parents=True, exist_ok=True)
        metadata.write_bytes(b"Finder metadata")
        metadata.chmod(0o755)

    assert generated_artifacts(tmp_path) == []


@pytest.mark.parametrize(
    "relative",
    [
        "nested/.pytest_cache",
        "nested/.ruff_cache",
        "nested/.venv",
        "nested/__pycache__",
        "nested/pyproject.toml",
        "nested/uv.lock",
        "nested/compiled.pyc",
        "nested/compiled.pyo",
        "nested/.DS_Store.pyc",
        ".DS_Store/uv.lock",
    ],
)
def test_generated_artifact_guard_keeps_other_artifacts_forbidden(tmp_path: Path, relative: str) -> None:
    from check_generated_artifacts import generated_artifacts

    artifact = tmp_path / relative
    artifact.parent.mkdir(parents=True, exist_ok=True)
    if artifact.name in {".pytest_cache", ".ruff_cache", ".venv", "__pycache__"}:
        artifact.mkdir()
    else:
        artifact.write_bytes(b"forbidden")

    assert relative in generated_artifacts(tmp_path)


@pytest.mark.parametrize("destination_exists", [True, False])
def test_generated_artifact_guard_rejects_finder_named_symlinks(tmp_path: Path, destination_exists: bool) -> None:
    from check_generated_artifacts import generated_artifacts

    destination = tmp_path / "linked.txt"
    if destination_exists:
        destination.write_bytes(b"not metadata")
    (tmp_path / ".DS_Store").symlink_to(destination)

    assert generated_artifacts(tmp_path) == [".DS_Store"]
