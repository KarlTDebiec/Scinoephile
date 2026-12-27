#  Copyright 2017-2026 Karl T Debiec. All rights reserved. This software may be modified
#  and distributed under the terms of the BSD license. See the LICENSE file for details.
"""Match an adjacent Scinoephile image directory to a subtitle transcription."""

from __future__ import annotations

from pathlib import Path

from scinoephile.core import ScinoephileError
from scinoephile.core.subtitles import Series
from scinoephile.image.subtitles import ImageSeries

from .rows import AuditRow

__all__ = ["SourceImages"]


class SourceImages:
    """Numbered source PNGs and an optional matching OCR editor index."""

    def __init__(self, infile_path: Path, source: Series):
        """Discover existing PNGs, checking cue identities against available timings.

        Arguments:
            infile_path: original subtitle file
            source: subtitles in original order
        """
        self.index_path: Path | None = None
        self.paths: dict[int, Path] = {}
        image_dir_path = infile_path.parent / "image"
        if (
            not image_dir_path.is_dir()
            or image_dir_path.resolve() != image_dir_path.absolute()
        ):
            return
        index_path = image_dir_path / "index.html"
        if index_path.exists():
            if index_path.is_symlink():
                return
            try:
                events = ImageSeries.parse_html_events(
                    index_path.read_text(encoding="utf-8"), image_dir_path
                )
            except (OSError, ValueError, ScinoephileError):
                return
            if len(events) != len(source):
                return
            for i, (event, cue) in enumerate(zip(events, source, strict=True), 1):
                if (event["index"], event["start"], event["end"], event["path"]) != (
                    i,
                    cue.start,
                    cue.end,
                    image_dir_path / f"{i:04d}.png",
                ):
                    return
            if all(
                event["text"] == cue.text
                for event, cue in zip(events, source, strict=True)
            ):
                self.index_path = index_path
        for i in range(1, len(source) + 1):
            image_path = image_dir_path / f"{i:04d}.png"
            if image_path.is_file() and not image_path.is_symlink():
                self.paths[i] = image_path

    def edited_index(self, current: AuditRow, draft: AuditRow) -> str:
        """Replace only the old cue in the matching OCR index, leaving PNGs alone.

        Arguments:
            current: source row before editing
            draft: validated source correction
        Returns:
            updated index for the coordinated project write
        Raises:
            ValueError: if the expected OCR entry is missing or ambiguous
        """
        assert self.index_path is not None
        html = self.index_path.read_text(encoding="utf-8")
        entries = [
            ImageSeries.format_html_entry(
                index=row.index,
                start=row.start,
                end=row.end,
                image_name=f"{row.index:04d}.png",
                text=row.original,
            )
            for row in (current, draft)
        ]
        if html.count(entries[0]) != 1:
            raise ValueError("The original subtitle no longer matches the OCR index.")
        return html.replace(entries[0], entries[1])
