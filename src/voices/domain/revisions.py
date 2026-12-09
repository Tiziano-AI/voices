"""Immutable model revision identity, shared by every home and engine."""

import re

from voices.domain.errors import InvalidInputError


def require_model_revision(revision: str) -> str:
    """Accept only a complete commit SHA, never a mutable branch or tag."""
    if re.fullmatch(r"[0-9a-fA-F]{40}", revision) is None:
        raise InvalidInputError("model revision must be a full 40-character hexadecimal commit SHA.")
    return revision.lower()
