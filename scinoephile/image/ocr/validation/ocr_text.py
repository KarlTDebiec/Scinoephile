#  Copyright 2017-2026 Karl T Debiec. All rights reserved. This software may be modified
#  and distributed under the terms of the BSD license. See the LICENSE file for details.
"""Separate visible OCR characters from their italic styling."""

from __future__ import annotations

import re
from dataclasses import dataclass
from difflib import SequenceMatcher
from functools import lru_cache
from itertools import groupby

from scinoephile.core.text import normalize_srt_italics

__all__ = ["OcrText", "get_ocr_text"]

_ITALIC_TAG = re.compile(r"\{\\i([01])\}")


@dataclass(frozen=True)
class OcrText:
    """Visible text indexed consistently for character, spacing and text edits."""

    plain: str
    """Displayed characters, including literal line breaks."""
    italic: tuple[bool, ...]
    """Italic state at each visible character, empty for unstyled text."""

    @property
    def all_italic(self) -> bool:
        """Whether the editor can style the entire field in italics."""
        return bool(self.italic) and all(
            style or char.isspace() for char, style in zip(self.plain, self.italic)
        )

    @property
    def runs(self) -> list[tuple[str, bool]]:
        """Text and styling for each consecutive run in a mixed subtitle."""
        return [
            ("".join(char for char, _ in run), style)
            for style, run in groupby(
                zip(self.plain, self.italic), key=lambda pair: pair[1]
            )
        ]

    def edited(self, text: str) -> str:
        """Retain styling when visible characters change.

        Arguments:
            text: replacement text with literal line breaks
        Returns:
            subtitle text with ASS line breaks and italic overrides
        """
        if not self.italic or not text:
            return text.replace("\n", r"\N")
        if self.all_italic:
            return rf"{{\i1}}{text}{{\i0}}".replace("\n", r"\N")

        # Retain unchanged spans and inherit style within a word, not across its edge
        styles: list[bool] = []
        for op, start, end, left, right in SequenceMatcher(
            None, self.plain, text, autojunk=False
        ).get_opcodes():
            if op == "equal":
                styles.extend(self.italic[start:end])
            elif op == "replace":
                styles.extend([all(self.italic[start:end])] * (right - left))
            elif op == "insert":
                before = start > 0 and self.italic[start - 1]
                after = start < len(self.italic) and self.italic[start]
                styles.extend([before and after] * (right - left))

        parts = []
        for value, italic in OcrText(text, tuple(styles)).runs:
            if italic:
                parts.append(rf"{{\i1}}{value}{{\i0}}")
            else:
                parts.append(value)
        return "".join(parts).replace("\n", r"\N")


@lru_cache(maxsize=4096)
def get_ocr_text(text: str) -> OcrText:
    """Read italic switches without discarding literal braces or angle brackets.

    Arguments:
        text: subtitle text containing ASS overrides or SRT italics
    Returns:
        visible text and style indexed by visible character
    """
    text = normalize_srt_italics(text).replace(r"\N", "\n")
    if r"{\i" not in text:
        return OcrText(text, ())
    start = 0
    italic = False
    parts = []
    styles = []
    for match in _ITALIC_TAG.finditer(text):
        parts.append(text[start : match.start()])
        styles.extend([italic] * (match.start() - start))
        italic = match[1] == "1"
        start = match.end()
    parts.append(text[start:])
    styles.extend([italic] * (len(text) - start))
    if not any(styles):
        return OcrText("".join(parts), ())
    return OcrText("".join(parts), tuple(styles))
