"""Summary, text and JSON output for one audit."""

from __future__ import annotations

import json
from dataclasses import asdict

from .contracts import AuditItem

_SUMMARY_KEYS = {"error": "errors", "warn": "warnings", "note": "notes"}


def summarize(items: list[AuditItem]) -> dict[str, int]:
    """Count findings by level."""
    summary = {"errors": 0, "warnings": 0, "notes": 0}
    for item in items:
        for diagnostic in item.diagnostics:
            summary[_SUMMARY_KEYS[diagnostic.level]] += 1
    return summary


def text_report(input_kind: str, summary: dict[str, int], items: list[AuditItem]) -> str:
    """Render the human-readable report."""
    lines = [
        f"input_kind: {input_kind}",
        f"summary: {summary['errors']} error(s), {summary['warnings']} warning(s), {summary['notes']} note(s)",
    ]
    for item in items:
        lines.extend(("", f"[{item.label}]"))
        if not item.diagnostics:
            lines.append("- ok: no findings")
        lines.extend(f"- {diagnostic.level} {diagnostic.code}: {diagnostic.message}" for diagnostic in item.diagnostics)
    return "\n".join(lines)


def json_report(input_kind: str, strict_imitation: bool, summary: dict[str, int], items: list[AuditItem]) -> str:
    """Render one JSON document, ASCII-escaped so any stdout can carry it."""
    payload = {
        "input_kind": input_kind,
        "strict_imitation": strict_imitation,
        "summary": summary,
        "items": [asdict(item) for item in items],
    }
    return json.dumps(payload, indent=2)
