"""Checks for one JSONL row or one description, matching what design and design-batch accept."""

from __future__ import annotations

from .audit_imitation import imitation_diagnostic
from .contracts import (
    ROW_FIELDS,
    SUPPORTED_LANGUAGES,
    VOICE_ID_PATTERN,
    AuditItem,
    Diagnostic,
    holds_unpaired_surrogate,
    is_unicode_text,
)


def usable_line(value: object) -> str | None:
    """Return a reference line the product would speak, or None when it would refuse it."""
    if isinstance(value, str) and value.strip():
        return value.strip()
    return None


def reference_line(row: dict[str, object], default_text: str | None) -> str | None:
    """Return the line design-batch speaks for this row.

    The row's own string `text` always wins, even when blank; a missing or null `text`
    takes the shared --text line.
    """
    own = row.get("text")
    if own is None:
        return usable_line(default_text)
    return usable_line(own)


def audit_description(label: str, instruct: str, strict_imitation: bool) -> AuditItem:
    """Audit one description on its own, as design --instruct takes it."""
    if not instruct.strip():
        return AuditItem(label, (Diagnostic("error", "missing_field", "The description is blank."),))
    if not is_unicode_text(instruct):
        message = "The description is not Unicode text (its bytes were not UTF-8): design refuses it."
        return AuditItem(label, (Diagnostic("error", "invalid_text", message),))
    imitation = imitation_diagnostic(instruct, strict_imitation)
    return AuditItem(label, () if imitation is None else (imitation,))


def audit_row(label: str, row: dict[str, object], default_text: str | None, strict_imitation: bool) -> AuditItem:
    """Audit one JSONL row: whether design-batch will run it, and whether it names someone to imitate."""
    if holds_unpaired_surrogate(row):
        message = (
            "The row holds an unpaired UTF-16 surrogate, a JSON escape such as \\ud800 without its pair, "
            "so it is not Unicode text: design-batch refuses the whole row."
        )
        return AuditItem(label, (Diagnostic("error", "invalid_text", message),))
    diagnostics: list[Diagnostic] = []
    unknown = sorted(key for key in row if key not in ROW_FIELDS)
    if unknown:
        message = f"design-batch rejects {', '.join(unknown)}; a row takes only {', '.join(ROW_FIELDS)}."
        diagnostics.append(Diagnostic("error", "unknown_field", message))
    voice_id = _required_string(diagnostics, row, "id")
    if voice_id is not None and not VOICE_ID_PATTERN.fullmatch(voice_id):
        message = f"id '{voice_id}' must match {VOICE_ID_PATTERN.pattern}."
        diagnostics.append(Diagnostic("error", "invalid_voice_id", message))
    instruct = _required_string(diagnostics, row, "instruct")
    if "name" in row and not isinstance(row["name"], str):
        message = "`name` must be a string; leave it out to derive one from the id."
        diagnostics.append(Diagnostic("error", "invalid_field", message))
    _check_language(diagnostics, row.get("language"))
    _check_text(diagnostics, row.get("text"), default_text)
    if instruct is not None:
        imitation = imitation_diagnostic(instruct, strict_imitation)
        if imitation is not None:
            diagnostics.append(imitation)
    return AuditItem(label, tuple(diagnostics))


def _required_string(diagnostics: list[Diagnostic], row: dict[str, object], key: str) -> str | None:
    value = row.get(key)
    if value is None:
        diagnostics.append(Diagnostic("error", "missing_field", f"`{key}` is missing."))
    elif not isinstance(value, str):
        diagnostics.append(Diagnostic("error", "invalid_field", f"`{key}` must be a string."))
    elif not value.strip():
        diagnostics.append(Diagnostic("error", "missing_field", f"`{key}` is blank."))
    else:
        return value.strip()
    return None


def _check_language(diagnostics: list[Diagnostic], value: object) -> None:
    if value is None:
        return
    if not isinstance(value, str):
        diagnostics.append(Diagnostic("error", "invalid_field", "`language` must be a string."))
    elif not value.strip():
        message = "`language` is blank; leave it out to use design-batch --language."
        diagnostics.append(Diagnostic("error", "unsupported_language", message))
    elif value.strip().title() not in SUPPORTED_LANGUAGES:
        message = f"Language '{value.strip()}' is not one of {', '.join(SUPPORTED_LANGUAGES)}."
        diagnostics.append(Diagnostic("error", "unsupported_language", message))


def _check_text(diagnostics: list[Diagnostic], value: object, default_text: str | None) -> None:
    if value is not None and not isinstance(value, str):
        diagnostics.append(Diagnostic("error", "invalid_field", "`text` must be a string."))
    elif isinstance(value, str) and not value.strip():
        message = "`text` is blank, which design-batch rejects even with --text; write the line or leave the key out."
        diagnostics.append(Diagnostic("error", "missing_reference_line", message))
    elif value is None and usable_line(default_text) is None:
        message = (
            "No reference line: add `text` with a typical line of this voice's real text, "
            "or pass a shared one with --default-text, as design-batch --text."
        )
        diagnostics.append(Diagnostic("error", "missing_reference_line", message))
