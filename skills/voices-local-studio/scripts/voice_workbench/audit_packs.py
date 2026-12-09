"""Audit a JSONL or TXT pack: each row, then what several rows share."""

from __future__ import annotations

import json
from pathlib import Path

from .audit_rows import audit_description, audit_row, reference_line, usable_line
from .contracts import AuditItem, Diagnostic, WorkbenchError

_SHARED_LINE = "share one reference line. Each voice keeps how its line was said, so these will speak alike"


def audit_jsonl(path: Path, default_text: str | None, strict_imitation: bool) -> list[AuditItem]:
    """Audit a JSONL pack row by row, then the ids and reference lines rows share."""
    rows: list[AuditItem] = []
    ids: dict[str, list[str]] = {}
    lines: dict[str, list[str]] = {}
    for number, raw in _numbered_lines(path):
        label = f"line {number}"
        try:
            payload: object = json.loads(raw)
        except json.JSONDecodeError as exc:
            rows.append(AuditItem(label, (Diagnostic("error", "invalid_row", f"Not valid JSON: {exc.msg}."),)))
            continue
        except RecursionError:
            rows.append(AuditItem(label, (Diagnostic("error", "invalid_row", "Not valid JSON: nested too deeply."),)))
            continue
        except ValueError as exc:
            # Such as an integer longer than Python 3.11 and later convert (4300 digits by default).
            reason = str(exc).split(";", 1)[0]
            message = f"Valid JSON that Python declines to read: {reason}; design-batch refuses it too."
            rows.append(AuditItem(label, (Diagnostic("error", "invalid_row", message),)))
            continue
        if not isinstance(payload, dict):
            rows.append(AuditItem(label, (Diagnostic("error", "invalid_row", "A row must be a JSON object."),)))
            continue
        row: dict[str, object] = payload
        rows.append(audit_row(label, row, default_text, strict_imitation))
        voice_id = row.get("id")
        _collect(ids, voice_id.strip() if isinstance(voice_id, str) and voice_id.strip() else None, label)
        _collect(lines, _comparable(reference_line(row, default_text)), label)
    pack = [
        Diagnostic(
            "error",
            "duplicate_id",
            f"{_join(labels)} use one id: one id is one saved voice, so design-batch refuses the pack.",
        )
        for labels in _groups(ids)
    ]
    pack.extend(
        Diagnostic(
            "note",
            "shared_reference_line",
            f"{_join(labels)} {_SHARED_LINE}; give each voice a typical line of its own text.",
        )
        for labels in _groups(lines)
    )
    return _with_pack_item(path, pack, rows)


def audit_txt(path: Path, default_text: str | None, strict_imitation: bool) -> list[AuditItem]:
    """Audit a TXT pack: one description per line, all speaking the one shared line."""
    rows: list[AuditItem] = []
    descriptions: dict[str, list[str]] = {}
    for number, raw in _numbered_lines(path):
        if raw.startswith("#"):
            continue
        label = f"line {number}"
        rows.append(audit_description(label, raw, strict_imitation))
        _collect(descriptions, raw, label)
    pack: list[Diagnostic] = []
    if usable_line(default_text) is None:
        message = "A TXT pack speaks one shared reference line: pass it as --default-text, as design-batch --text."
        pack.append(Diagnostic("error", "missing_reference_line", message))
    pack.extend(
        Diagnostic(
            "error",
            "duplicate_id",
            f"{_join(labels)} repeat one description, so design-batch derives one id and refuses the pack.",
        )
        for labels in _groups(descriptions)
    )
    if usable_line(default_text) is not None and len(rows) > 1:
        message = (
            f"All {len(rows)} descriptions {_SHARED_LINE}. A TXT pack has only the one line: to give each voice "
            'its own, write a JSONL pack with a "text" on each row.'
        )
        pack.append(Diagnostic("note", "shared_reference_line", message))
    return _with_pack_item(path, pack, rows)


def _numbered_lines(path: Path) -> list[tuple[int, str]]:
    """Read non-blank stripped lines with their numbers, decoding and splitting them as design-batch does."""
    try:
        with path.open(encoding="utf-8-sig") as pack_file:
            return [(number, line.strip()) for number, line in enumerate(pack_file, start=1) if line.strip()]
    except UnicodeDecodeError as exc:
        raise WorkbenchError(f"'{path}' is not UTF-8 text: {exc}") from exc
    except OSError as exc:
        raise WorkbenchError(f"Unable to read '{path}': {exc.strerror or exc}") from exc


def _comparable(line: str | None) -> str | None:
    return None if line is None else " ".join(line.split()).casefold()


def _collect(groups: dict[str, list[str]], key: str | None, label: str) -> None:
    if key is not None:
        groups.setdefault(key, []).append(label)


def _groups(groups: dict[str, list[str]]) -> list[list[str]]:
    return [labels for labels in groups.values() if len(labels) > 1]


def _join(labels: list[str]) -> str:
    return labels[0] if len(labels) == 1 else f"{', '.join(labels[:-1])} and {labels[-1]}"


def _with_pack_item(path: Path, pack: list[Diagnostic], rows: list[AuditItem]) -> list[AuditItem]:
    return ([AuditItem(str(path), tuple(pack))] if pack else []) + rows
