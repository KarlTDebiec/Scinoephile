#  Copyright 2017-2026 Karl T Debiec. All rights reserved. This software may be modified
#  and distributed under the terms of the BSD license. See the LICENSE file for details.
"""Gap cursor for OCR validation."""

from __future__ import annotations

from dataclasses import dataclass, field

from scinoephile.core.text import WHITESPACE_CHARS
from scinoephile.image.bbox import Bbox
from scinoephile.image.subtitles import ImageSubtitle

from .char_pair_gaps import get_expected_space, get_expected_tab
from .ocr_text import get_ocr_text

__all__ = ["GapCursor"]


@dataclass
class GapCursor:
    """Tracks state while validating a single gap.

    Arguments:
        sub: subtitle being validated
        sub_idx: subtitle index for logging
        char_1_idx: first character index
        char_2_idx: second character index
        bbox_1_idx: first bbox index
        bbox_2_idx: second bbox index
        char_1: first character
        char_2: second character
        gap: gap size
        gap_chars: observed gap characters
        pending_groups: character counts for grouped boxes still to visit
    """

    sub: ImageSubtitle
    """Subtitle being validated."""
    sub_idx: int
    """Subtitle index for logging."""
    char_1_idx: int = 0
    """First character index."""
    char_2_idx: int = 0
    """Second character index."""
    bbox_1_idx: int = 0
    """First bbox index."""
    bbox_2_idx: int = 0
    """Second bbox index."""
    char_1: str = ""
    """First character."""
    char_2: str = ""
    """Second character."""
    bbox_1: Bbox | None = None
    """First bbox."""
    bbox_2: Bbox | None = None
    """Second bbox."""
    gap: int = 0
    """Gap size."""
    gap_chars: str = ""
    """Observed gap characters."""
    pending_groups: dict[int, int] = field(default_factory=dict)
    """Remaining multi-character boxes from the character scan."""

    @property
    def bboxes(self) -> list[Bbox]:
        """Subtitle bboxes after OCR extraction."""
        bboxes = self.sub.bboxes
        assert bboxes is not None
        return bboxes

    @property
    def bbox_1_current(self) -> Bbox | None:
        """Get the current bbox_1.

        Returns:
            bbox_1 or None if out of range
        """
        if self.bbox_1_idx >= len(self.bboxes):
            return None
        return self.bboxes[self.bbox_1_idx]

    @property
    def bbox_2_current(self) -> Bbox | None:
        """Get the current bbox_2.

        Returns:
            bbox_2 or None if out of range
        """
        self.bbox_2_idx = self.bbox_1_idx + 1
        if self.bbox_2_idx >= len(self.bboxes):
            return None
        return self.bboxes[self.bbox_2_idx]

    @property
    def char_pair(self) -> tuple[str, str]:
        """Character pair for this gap."""
        return self.char_1, self.char_2

    @property
    def expected_space(self) -> str:
        """Expected space between characters."""
        return get_expected_space(self.char_1, self.char_2)

    @property
    def expected_tab(self) -> str:
        """Expected tab between characters."""
        return get_expected_tab(self.char_1, self.char_2)

    @property
    def gap_chars_escaped(self) -> str:
        """Gap chars with newlines escaped."""
        return self.gap_chars.replace(chr(10), "\\n")

    @property
    def gap_msg(self) -> str:
        """Gap text."""
        return f"'{self.char_1},{self.char_2}' -> {self.gap}"

    @property
    def gap_slice(self) -> str:
        """Gap substring between char_1 and char_2."""
        return self.text[self.char_1_idx + 1 : self.char_2_idx]

    @property
    def intro_msg(self) -> str:
        """Message intro for the first character index."""
        text = self.text.replace(chr(10), "\\n")
        return f"Sub {self.sub_idx + 1:4d} | Char {self.char_1_idx + 1:2d} | {text}"

    @property
    def text(self) -> str:
        """Visible characters on both sides of the gap."""
        return get_ocr_text(self.sub.text).plain

    def advance(self):
        """Advance to the next gap."""
        self.char_1_idx = self.char_2_idx
        self.bbox_1_idx = self.bbox_2_idx

    def bbox_grp(self, n_bboxes: int) -> list[Bbox]:
        """Current bbox group.

        Arguments:
            n_bboxes: number of bboxes to include
        Returns:
            bbox group
        """
        return self.bboxes[self.bbox_1_idx : self.bbox_1_idx + n_bboxes]

    def prepare_gap(self) -> tuple[Bbox, Bbox] | None:
        """Prepare gap by seeking characters and bboxes.

        Returns:
            bbox_1 and bbox_2, or None if not available
        """
        if not self.seek_char_1():
            return None
        if not self.seek_char_2():
            return None
        self.gap_chars = self.gap_slice
        self.bbox_1 = self.bbox_1_current
        if self.bbox_1 is None:
            return None
        self.bbox_2 = self.bbox_2_current
        if self.bbox_2 is None:
            return None
        return self.bbox_1, self.bbox_2

    def replace_gap(self, replacement: str):
        """Update the visible gap without dropping italic overrides.

        Arguments:
            replacement: spacing to insert between the two boxes
        """
        original = get_ocr_text(self.sub.text)
        start = self.char_1_idx + 1
        updated = (
            f"{original.plain[:start]}{replacement}{original.plain[self.char_2_idx :]}"
        )
        self.sub.text = original.edited(updated)
        self.char_2_idx = start + len(replacement)
        self.gap_chars = replacement

    def seek_char_1(self) -> bool:
        """Seek next non-whitespace character for char_1.

        Returns:
            whether a character was found
        """
        text = self.text
        while self.char_1_idx < len(text) and (
            text[self.char_1_idx] in WHITESPACE_CHARS or text[self.char_1_idx] == "\n"
        ):
            self.char_1_idx += 1
        # Apply each group's offset once, even when rechecking the same gap
        self.char_1_idx += self.pending_groups.pop(self.bbox_1_idx, 1) - 1
        if self.char_1_idx >= len(text) - 1:
            return False
        self.char_1 = text[self.char_1_idx]
        return True

    def seek_char_2(self) -> bool:
        """Seek next non-whitespace character for char_2.

        Returns:
            whether a character was found
        """
        text = self.text
        self.char_2_idx = self.char_1_idx + 1
        while self.char_2_idx < len(text) and (
            text[self.char_2_idx] in WHITESPACE_CHARS or text[self.char_2_idx] == "\n"
        ):
            self.char_2_idx += 1
        if self.char_2_idx >= len(text):
            return False
        self.char_2 = text[self.char_2_idx]
        return True
