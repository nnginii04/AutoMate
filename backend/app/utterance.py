"""Utterance-level language rules shared by the rule-based NLU.

Pure functions only (no app imports), so any layer can use them without import
cycles. They handle the parts of Korean in-vehicle commands that a flat keyword
catalog cannot express on its own:

- filler words that break keyword adjacency ("볼륨 *좀* 낮춰")
- action direction: turning something *off* vs. on ("히터 꺼")
- prohibition: "에어컨은 틀지 마" must not run the air conditioner
- correction: "집으로 가지 말고 회사로 가자" keeps only the part after 말고
- compound commands: "히터 켜고 창문 닫아줘" -> two clauses
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import List

# Longest first, so "살짝만" is removed before "살짝".
_FILLERS: tuple[str, ...] = (
    "조금만", "살짝만", "약간만", "좀만", "조금", "살짝", "약간", "좀", "그냥", "한번", "제발",
)

# Chat-style "go" shorthand at the end of an utterance: "집 ㄱ", "회사 ㄱㄱ".
_GO_SLANG_RE = re.compile(r"ㄱ+$")

_OFF_RE = re.compile(r"(꺼|끄|끈다|끌래|멈춰|멈추|중지|정지|그만)")

_NEGATION_RE = re.compile(
    r"(지마|지말|그대로둬|그대로놔|그냥둬|놔둬|냅둬|건드리지|필요없|안[가-힣]{1,3}도(?:돼|되))"
)

_CORRECTION_RE = re.compile(r"말고")

# Clause boundary: a verb stem ending in 고 followed by a space, a comma, or 그리고.
_CLAUSE_SPLIT_RE = re.compile(r"\s*,\s*(?:그리고\s+)?|\s+그리고\s+|(?<=[가-힣])고\s+")


def normalize(text: str) -> str:
    """Trim, lower-case and single-space an utterance."""
    return " ".join(text.strip().lower().split())


def compact(text: str) -> str:
    """Normalized text with all whitespace removed (spacing-tolerant matching)."""
    return normalize(text).replace(" ", "")


def strip_fillers(compact_text: str) -> str:
    """Remove filler adverbs and expand trailing 'ㄱ' to '가자'."""
    stripped = compact_text
    for filler in _FILLERS:
        stripped = stripped.replace(filler, "")
    stripped = _GO_SLANG_RE.sub("가자", stripped)
    return stripped


def has_off_cue(compact_text: str) -> bool:
    return bool(_OFF_RE.search(compact_text))


def is_negated(compact_text: str) -> bool:
    return bool(_NEGATION_RE.search(compact_text))


def apply_correction(normalized_text: str) -> str:
    """'A 말고 B' -> 'B'. Returns the input unchanged when there is no B."""
    parts = _CORRECTION_RE.split(normalized_text)
    if len(parts) < 2:
        return normalized_text
    tail = parts[-1].strip(" ,")
    return tail or normalized_text


def split_clauses(normalized_text: str) -> List[str]:
    """Split a spaced utterance at connective boundaries. Empty parts dropped."""
    return [part.strip() for part in _CLAUSE_SPLIT_RE.split(normalized_text) if part.strip()]


@dataclass(frozen=True)
class Clause:
    """One command-sized piece of an utterance, with its language cues."""

    text: str
    compact: str
    match_text: str  # compact with fillers removed
    off: bool
    negated: bool

    @classmethod
    def from_text(cls, text: str) -> "Clause":
        c = compact(text)
        return cls(
            text=text,
            compact=c,
            match_text=strip_fillers(c),
            off=has_off_cue(c),
            negated=is_negated(c),
        )
