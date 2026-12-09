"""Load and validate batch voice-design prompt files."""

import json
from pathlib import Path
from typing import cast

from pydantic import TypeAdapter, ValidationError

from voices.domain.contracts import DesignPromptInput, is_unicode_text
from voices.domain.errors import InvalidPromptFileError
from voices.util.slug import voice_id_from_prompt

JSON_OBJECT_ADAPTER = TypeAdapter(dict[str, object])


def load_prompts(
    path: Path,
    default_text: str | None,
    default_language: str,
) -> list[DesignPromptInput]:
    """Load a JSONL or TXT prompt file into validated design prompts."""
    suffix = path.suffix.lower()
    if suffix == ".jsonl":
        return _load_jsonl(path, default_text, default_language)
    if suffix == ".txt":
        return _load_txt(path, default_text, default_language)
    raise InvalidPromptFileError(f"Unsupported prompt file format '{suffix}'. Use .jsonl or .txt.")


def _numbered_lines(path: Path) -> list[tuple[int, str]]:
    """Read the file's non-blank stripped lines with their numbers; a leading byte-order mark is not text.

    Messages leave out the path: in the studio it is a temporary copy the person never chose.
    """
    try:
        with path.open(encoding="utf-8-sig") as prompt_file:
            return [(number, line.strip()) for number, line in enumerate(prompt_file, start=1) if line.strip()]
    except UnicodeDecodeError as exc:
        reason = f"byte 0x{exc.object[exc.start]:02x}: {exc.reason}"
        raise InvalidPromptFileError(f"The prompt pack is not UTF-8 text ({reason}).") from exc
    except OSError as exc:
        raise InvalidPromptFileError(f"Unable to read the prompt pack: {exc.strerror or type(exc).__name__}.") from exc


def _holds_unpaired_surrogate(row: object) -> bool:
    """Return whether any key or string in a parsed row is not Unicode text, walking it without recursion."""
    pending: list[object] = [row]
    while pending:
        value = pending.pop()
        if isinstance(value, str) and not is_unicode_text(value):
            return True
        if isinstance(value, dict):
            mapping = cast("dict[object, object]", value)
            pending.extend(mapping.keys())
            pending.extend(mapping.values())
        elif isinstance(value, list):
            pending.extend(cast("list[object]", value))
    return False


def _row_object(line_number: int, line: str) -> dict[str, object]:
    """Parse one JSONL row into an object whose every string is Unicode text."""
    try:
        payload_object: object = json.loads(line)
    except json.JSONDecodeError as exc:
        raise InvalidPromptFileError(f"Malformed JSON on line {line_number}: {exc}") from exc
    except RecursionError as exc:
        raise InvalidPromptFileError(f"Malformed JSON on line {line_number}: nested too deeply.") from exc
    except ValueError as exc:
        # Such as an integer longer than Python converts (4300 digits by default); advice after ";" is for developers.
        reason = str(exc).split(";", 1)[0]
        message = f"Line {line_number} is valid JSON that Python declines to read: {reason}."
        raise InvalidPromptFileError(message) from exc
    try:
        payload = JSON_OBJECT_ADAPTER.validate_python(payload_object)
    except ValidationError as exc:
        raise InvalidPromptFileError(f"Line {line_number}: each JSONL row must be an object.") from exc
    if _holds_unpaired_surrogate(payload):
        raise InvalidPromptFileError(
            f"Line {line_number} holds an unpaired UTF-16 surrogate, a JSON escape such as \\ud800 without "
            "its pair, so it is not Unicode text."
        )
    return payload


def _load_jsonl(
    path: Path,
    default_text: str | None,
    default_language: str,
) -> list[DesignPromptInput]:
    """Load newline-delimited prompt objects from a JSONL file."""
    prompts: list[DesignPromptInput] = []
    first_lines: dict[str, int] = {}
    for line_number, line in _numbered_lines(path):
        payload = _row_object(line_number, line)
        voice_id = payload.get("id")
        if "name" not in payload and isinstance(voice_id, str):
            payload["name"] = voice_id.replace("_", " ").replace("-", " ").title()
        if "text" not in payload:
            payload["text"] = default_text
        if "language" not in payload:
            payload["language"] = default_language
        try:
            prompt = DesignPromptInput.model_validate(payload)
        except ValidationError as exc:
            raise InvalidPromptFileError(f"Line {line_number}: invalid prompt entry: {exc}") from exc
        first_line = first_lines.setdefault(prompt.id, line_number)
        if first_line != line_number:
            raise InvalidPromptFileError(
                f"Line {line_number} repeats the id '{prompt.id}' of line {first_line}: one id is one saved voice, "
                "so give each row its own."
            )
        prompts.append(prompt)
    return prompts


def _load_txt(
    path: Path,
    default_text: str | None,
    default_language: str,
) -> list[DesignPromptInput]:
    """Load one voice-design prompt per non-comment line from a TXT file."""
    if default_text is None or not default_text.strip():
        raise InvalidPromptFileError("A .txt prompt file needs --text: the reference line its rows share.")
    prompts: list[DesignPromptInput] = []
    first_lines: dict[str, int] = {}
    for line_number, line in _numbered_lines(path):
        if line.startswith("#"):
            continue
        voice_id = voice_id_from_prompt(line)
        first_line = first_lines.setdefault(voice_id, line_number)
        if first_line != line_number:
            raise InvalidPromptFileError(
                f"Line {line_number} repeats the description on line {first_line}: each line makes one voice, "
                "so write it once."
            )
        try:
            prompts.append(
                DesignPromptInput.model_validate(
                    {
                        "id": voice_id,
                        "instruct": line,
                        "name": voice_id.replace("-", " ").title(),
                        "text": default_text,
                        "language": default_language,
                    }
                )
            )
        except ValidationError as exc:
            raise InvalidPromptFileError(f"Line {line_number}: invalid prompt entry: {exc}") from exc
    return prompts
