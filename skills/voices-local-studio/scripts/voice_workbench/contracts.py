"""Shared contracts for the offline design-pack audit."""

from __future__ import annotations

import re
from dataclasses import dataclass

# The product's language labels; design and design-batch accept them in any case, padded or not.
SUPPORTED_LANGUAGES = (
    "Chinese",
    "English",
    "French",
    "German",
    "Italian",
    "Japanese",
    "Korean",
    "Portuguese",
    "Russian",
    "Spanish",
)
VOICE_ID_PATTERN = re.compile(r"^[a-z0-9]+(?:[-_][a-z0-9]+)*$")
# design-batch rejects a JSONL row carrying any other field.
ROW_FIELDS = ("id", "instruct", "name", "language", "text")


def is_unicode_text(value: str) -> bool:
    """Return whether a string is Unicode text; design and design-batch refuse one holding an unpaired surrogate."""
    try:
        value.encode("utf-8")
    except UnicodeEncodeError:
        return False
    return True


def holds_unpaired_surrogate(row: object) -> bool:
    """Return whether any key or string in a parsed JSONL row is not Unicode text, walking it without recursion."""
    pending = [row]
    while pending:
        value = pending.pop()
        if isinstance(value, str) and not is_unicode_text(value):
            return True
        if isinstance(value, dict):
            pending.extend(value.keys())
            pending.extend(value.values())
        elif isinstance(value, list):
            pending.extend(value)
    return False


class WorkbenchError(Exception):
    """Raised when the audit cannot read its input."""


@dataclass(frozen=True)
class Diagnostic:
    """One finding: level is error, warn or note."""

    level: str
    code: str
    message: str


@dataclass(frozen=True)
class AuditItem:
    """Findings for one row, one description or the pack as a whole."""

    label: str
    diagnostics: tuple[Diagnostic, ...] = ()
