#  Copyright 2017-2026 Karl T Debiec. All rights reserved. This software may be modified
#  and distributed under the terms of the BSD license. See the LICENSE file for details.
"""Character cursor for OCR validation."""

from __future__ import annotations

from dataclasses import dataclass, field

from scinoephile.image.bbox import Bbox
from scinoephile.image.subtitles import ImageSubtitle

from .ocr_text import get_ocr_text

__all__ = ["CharCursor"]


@dataclass
class CharCursor:
    """Tracks cursor state while validating character bboxes.

    Arguments:
        sub: subtitle being validated
        sub_idx: subtitle index for logging
        char_idx: current character index
        bbox_idx: current bbox index
    """

    sub: ImageSubtitle
    """Subtitle being validated."""
    sub_idx: int
    """Subtitle index for logging."""
    char_idx: int = 0
    """Current character index."""
    bbox_idx: int = 0
    """Current bbox index."""
    group_sizes: dict[int, int] = field(default_factory=dict, init=False)
    """Character counts for grouped boxes, keyed by box position."""

    @property
    def bboxes(self) -> list[Bbox]:
        """Subtitle bboxes after OCR extraction."""
        bboxes = self.sub.bboxes
        assert bboxes is not None
        return bboxes

    @property
    def char(self) -> str:
        """Current character."""
        return self.text[self.char_idx]

    @property
    def intro_msg(self) -> str:
        """Message intro for the current character index."""
        text = self.text.replace(chr(10), "\\n")
        return f"Sub {self.sub_idx + 1:4d} | Char {self.char_idx + 1:2d} | {text}"

    @property
    def text(self) -> str:
        """Visible characters paired with the detected boxes."""
        return get_ocr_text(self.sub.text).plain

    def advance(self, *, n_chars: int, n_bboxes: int):
        """Advance cursor indices.

        Arguments:
            n_chars: number of characters to advance
            n_bboxes: number of bboxes to advance
        """
        if n_chars > 1 and n_bboxes == 1:
            self.group_sizes[self.bbox_idx] = n_chars
        self.char_idx += n_chars
        self.bbox_idx += n_bboxes

    def bbox_grp(self, n_bboxes: int) -> list[Bbox]:
        """Current bbox group.

        Arguments:
            n_bboxes: number of bboxes to include
        Returns:
            bbox group
        """
        return self.bboxes[self.bbox_idx : self.bbox_idx + n_bboxes]

    def char_grp(self, n_chars: int) -> str:
        """Current character group.

        Arguments:
            n_chars: number of characters to include
        Returns:
            character group
        """
        return self.text[self.char_idx : self.char_idx + n_chars]
