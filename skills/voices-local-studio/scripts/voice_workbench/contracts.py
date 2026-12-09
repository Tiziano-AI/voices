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
