"""Advisory check for a description that names someone to imitate.

A word check cannot know who is a real person. Any imitate, impersonate or mimic
word warns, whether or not a name follows ("mimics bird calls"). Otherwise it
reads capitalized words in set places: after comparison wording (like, think,
sound like, voice, style or manner of, as ... would, does or did), two before
voice, tone, sound or style, one before -style, and a possessive before voice,
tone, sound, style, cadence, delivery or accent. Outside a possessive, the
product's ten language names never count as a name word. Any capitalized word
in those places that is not a person therefore warns: roles, Title Case
descriptions, places, nationalities, acronyms, holidays and the like. It misses
a lowercase name, a name with other wording ("reminiscent of", "narrated by", a
name and then a verb), a single surname before "voice", a name word that is one
of the ten language names ("Dawn French", "French Stewart"), and descriptions
in another language. Representative misses and false alarms are pinned in the
skill's tests/imitation_probes.json; a clean result does not show that no one
is named.
"""

from __future__ import annotations

import re

from .contracts import SUPPORTED_LANGUAGES, Diagnostic

# The re module has no Unicode uppercase class, so build one; names such as "Björk" count.
_UPPER = "[" + "".join(char for char in map(chr, range(0x10000)) if char.isupper()) + "]"
_LETTER = r"[^\W\d_]"
# Any capitalized word ("Freeman", "DiCaprio", "O'Brien"), never "I" or "A".
_CAPITAL = rf"\b{_UPPER}(?:{_LETTER}+|['’]{_UPPER}{_LETTER}+)"
# A capitalized word read as a name: the product's language names ("Warm Italian voice") are not.
_WORD = rf"(?!(?:{'|'.join(SUPPORTED_LANGUAGES)})\b){_CAPITAL}"
# Initials ("J.", "J.K.", "J.R.R."); spaced initials are separate names. Name patterns repeat a
# bounded number of times, so a long run of capitals or initials is read in linear time.
_INITIALS = rf"\b{_UPPER}\.(?:{_UPPER}\.){{0,3}}"
_NAME = rf"(?:{_INITIALS}|{_WORD})"
# Up to two words between the wording and the name ("a young"). A comma separates words and is
# never part of one, so each split is unique and a run of commas cannot backtrack.
_GAP = r"(?:[^\s.,;:!?]+[\s,]+){0,2}"
_VOICE_NOUN = r"(?i:voice|tone|sound|style)"
_TRAIT_NOUN = r"(?i:voice|tone|sound|style|cadence|delivery|accent)"

_TRIGGERS = (
    # Word stems at a word start, so "factory" and "contractor" pass.
    re.compile(r"\b(?i:imitat|impersonat|mimic)\w*"),
    # "sound like Morgan Freeman", "sounds like a young Morgan Freeman".
    re.compile(rf"\b(?i:sound(?:s|ing)?\s+like)\s+{_GAP}{_NAME}"),
    re.compile(rf"\b(?:[Ll]ike|[Tt]hink)\s+{_NAME}"),
    # "Morgan Freeman's voice", "James Earl Jones' voice".
    re.compile(rf"{_CAPITAL}(?:['’]s|(?<=s)['’])\s+{_TRAIT_NOUN}\b"),
    re.compile(rf"{_WORD}-(?i:style)\b"),
    # Two capitalized words before a bare noun, so "Warm voice" and "Female voice" pass.
    re.compile(rf"{_NAME}\s+{_WORD}\s+{_VOICE_NOUN}\b"),
    # "in the style of Morgan Freeman", "the voice of a young Morgan Freeman".
    re.compile(rf"\b(?i:voice|style|manner)\s+of\s+{_GAP}{_NAME}"),
    # "as David Attenborough would", "As J.K. Rowling would".
    re.compile(rf"\b[Aa]s\s+{_NAME}(?:\s+{_NAME}){{0,3}}\s+(?:would|does|did)\b"),
)


def imitation_diagnostic(text: str, strict_imitation: bool) -> Diagnostic | None:
    """Warn, or fail under strict mode, when the description seems to name someone to imitate."""
    for trigger in _TRIGGERS:
        match = trigger.search(text)
        if match is not None:
            return Diagnostic(
                level="error" if strict_imitation else "warn",
                code="imitation_risk",
                message=(
                    f'"{match.group(0)}" may name a person to imitate; '
                    "describe an original voice with the qualities wanted instead."
                ),
            )
    return None
