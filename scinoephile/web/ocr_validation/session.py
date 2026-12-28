#  Copyright 2017-2026 Karl T Debiec. All rights reserved. This software may be modified
#  and distributed under the terms of the BSD license. See the LICENSE file for details.
"""Stateful OCR validation workflow for the web UI."""

from __future__ import annotations

from collections import deque
from collections.abc import Generator
from contextlib import contextmanager
from copy import deepcopy
from dataclasses import dataclass, field
from pathlib import Path
from typing import Self

from PIL import Image

from scinoephile.common.file import open_atomic_text_file
from scinoephile.common.validation import val_output_path
from scinoephile.core import ScinoephileError
from scinoephile.core.subtitles import Series
from scinoephile.core.text import RE_HANZI, RE_LATIN_WORD, WHITESPACE_CHARS
from scinoephile.image.bbox import Bbox
from scinoephile.image.bboxes import get_bboxes, get_merged_bbox
from scinoephile.image.ocr.validation import ValidationManager
from scinoephile.image.ocr.validation.char_cursor import CharCursor
from scinoephile.image.ocr.validation.char_dims import get_dims_tuple
from scinoephile.image.ocr.validation.char_pair_gaps import (
    get_default_char_pair_cutoffs,
)
from scinoephile.image.ocr.validation.gap_cursor import GapCursor
from scinoephile.image.ocr.validation.validation_manager import TrainingChanges
from scinoephile.image.subtitles import ImageSeries

from .concerns import (
    CharDimsConcern,
    ConcernKind,
    ErrorConcern,
    GapConcern,
    OcrConcern,
    SubtitleRowView,
)
from .html_index import (
    HtmlSubtitleEntry,
    load_html_entries,
    update_html_entry_text,
    write_html_entries,
)

__all__ = ["OcrValidationSession"]

_LATIN_FONT_SIZE_MULTIPLIER = 1.36
"""Convert representative Latin glyph height to the editor font size."""


@dataclass
class _SubtitleValidationState:
    """Validation state for one subtitle row."""

    sub_idx: int
    """Zero-based subtitle index."""
    phase: str = "chars"
    """Validation phase."""
    char_cursor: CharCursor | None = None
    """Character bbox validation cursor."""
    gap_cursor: GapCursor | None = None
    """Gap validation cursor."""
    char_n_bboxes: int = 1
    """Number of bboxes selected for the current character concern."""
    n_chars: int = 1
    """Number of adjacent characters selected for one box."""
    concern: OcrConcern | None = None
    """Current validation concern."""


@dataclass
class _RowSnapshot:
    """One row's progress, without copying its source image."""

    entry: HtmlSubtitleEntry
    """Saved text and timing."""
    boxes: list[Bbox]
    """Box grouping at this point in validation."""
    state: _SubtitleValidationState
    """Cursors and selected characters at this point in validation."""


@dataclass
class _Edit:
    """A saved action and the automatic changes it caused."""

    sub_idx: int
    """Subtitle on which the user acted."""
    training: TrainingChanges
    """Learned dimensions and spacing rules."""
    rows: dict[int, _RowSnapshot] = field(default_factory=dict)
    """Original state of each touched row."""


class OcrValidationSession:
    """Stateful OCR validation session for the local web UI."""

    def __init__(
        self,
        *,
        dir_path: Path,
        entries: list[HtmlSubtitleEntry],
        series: ImageSeries,
        manager: ValidationManager,
        outfile_path: Path | None = None,
    ):
        """Initialize.

        Arguments:
            dir_path: OCR image HTML directory path
            entries: HTML subtitle entries
            series: image subtitle series
            manager: OCR validation manager
            outfile_path: optional subtitle output file path
        """
        self.dir_path = dir_path
        self.entries = entries
        self.series = series
        self.block_ranges = Series.get_block_indexes_by_pause(series)
        self.manager = manager
        self.outfile_path = outfile_path
        self.text_color_css = (
            f"rgb({self.series.fill_color}, {self.series.fill_color}, "
            f"{self.series.fill_color})"
        )
        self.text_shadow_color_css = (
            f"rgb({self.series.outline_color}, {self.series.outline_color}, "
            f"{self.series.outline_color})"
        )
        self.text_font_size_px = self.series.text_font_size
        text = "".join(entry.text for entry in self.entries)
        if RE_HANZI.search(text):
            self.text_letter_spacing_px = 10
        else:
            self.text_letter_spacing_px = 0
            if RE_LATIN_WORD.search(text):
                self.text_font_size_px = round(
                    self.text_font_size_px * _LATIN_FONT_SIZE_MULTIPLIER
                )
        self._detected_bboxes: dict[int, list[Bbox]] = {}
        self._states: dict[int, _SubtitleValidationState] = {}
        self._checked_training_revision = self.manager.training_revision
        self._undo: deque[_Edit] = deque(maxlen=100)
        self._redo: list[_Edit] = []
        self._recording: _Edit | None = None
        self.history_version = 0

    @property
    def redo_number(self) -> int | None:
        """One-based subtitle number of the next redo, if available."""
        if self._redo:
            return self._redo[-1].sub_idx + 1
        return None

    @property
    def undo_number(self) -> int | None:
        """One-based subtitle number of the next undo, if available."""
        if self._undo:
            return self._undo[-1].sub_idx + 1
        return None

    def prepare(self):
        """Scan subtitles and save the initial output before serving the editor."""
        with self.manager.lock:
            self.refresh_concerns()
            self._save_outfile()

    @contextmanager
    def record_edit(self, sub_idx: int) -> Generator[None]:
        """Keep the saved edit and all dependent rescans in one undo step.

        Arguments:
            sub_idx: subtitle receiving the action
        Yields:
            control to the validation action
        """
        with self.manager.record_training() as training:
            edit = _Edit(sub_idx, training)
            self._recording = edit
            try:
                self._remember_row(sub_idx)
                yield
            finally:
                self._recording = None
        if (
            training.dimensions
            or training.gaps
            or self.entries[sub_idx] != edit.rows[sub_idx].entry
        ):
            self._undo.append(edit)
            self._redo.clear()
            self.history_version += 1

    def refresh_concerns(self) -> set[int]:
        """Recheck rows affected by training while retaining unchanged selections.

        Returns:
            subtitle indexes whose review information may have changed
        """
        if len(self._states) < len(self.entries):
            for sub_idx in range(len(self.entries)):
                self._state(sub_idx)
        affected = set()
        # Later rows can teach rules that resolve a concern already visited in this pass
        while self._checked_training_revision != self.manager.training_revision:
            characters, pairs = self.manager.training_changes_since(
                self._checked_training_revision
            )
            self._checked_training_revision = self.manager.training_revision
            for sub_idx, sub in enumerate(self.series.events):
                state = self._states[sub_idx]
                previous = state.concern
                previous_text = sub.text
                previous_boxes = sub.bboxes
                if not characters.isdisjoint(sub.text_with_newline):
                    # A new shape can change how earlier boxes are grouped
                    self._remember_row(sub_idx)
                    del self._states[sub_idx]
                    state = self._state(sub_idx)
                elif (
                    isinstance(previous, GapConcern)
                    and (previous.char_1, previous.char_2) in pairs
                ):
                    self._remember_row(sub_idx)
                    self._scan_state(state)
                else:
                    continue
                current = state.concern
                if (
                    isinstance(previous, CharDimsConcern)
                    and isinstance(current, CharDimsConcern)
                    and previous.char[0] == current.char[0]
                    and previous.char_idx == current.char_idx
                    and previous.bbox_idx == current.bbox_idx
                ):
                    state.char_n_bboxes = previous.n_bboxes
                    state.n_chars = len(previous.char)
                    selection = self._char_dims_concern(state)
                    if (
                        selection.dims == previous.dims
                        and selection.char == previous.char
                    ):
                        state.concern = selection
                    else:
                        state.char_n_bboxes = current.n_bboxes
                        state.n_chars = 1
                if (
                    previous != state.concern
                    or previous_text != sub.text
                    or previous_boxes != sub.bboxes
                    or isinstance(previous, CharDimsConcern)
                    and previous.char[0] in characters
                ):
                    affected.add(sub_idx)
        return affected

    def resolve_char_concern(
        self, sub_idx: int, *, action: str, n_bboxes: int
    ) -> SubtitleRowView:
        """Resolve the current character bbox concern for one subtitle.

        Arguments:
            sub_idx: zero-based subtitle index
            action: user action to apply
            n_bboxes: number of selected bboxes
        Returns:
            updated subtitle row view model
        Raises:
            ValueError: if a value is invalid
        """
        state = self._state(sub_idx)
        if not isinstance(state.concern, CharDimsConcern):
            raise ValueError(f"Subtitle {sub_idx} has no character concern.")

        if n_bboxes != state.concern.n_bboxes:
            raise ValueError("The box selection has changed.")
        if action == "accept":
            self._accept_char_dims(state, n_bboxes)
            return self.subtitle_row(sub_idx)
        if action == "expand" and state.concern.can_expand:
            state.char_n_bboxes += 1
        elif action == "contract" and state.concern.can_contract:
            state.char_n_bboxes -= 1
        elif action == "add-char" and state.concern.can_add_char:
            state.n_chars += 1
        elif action == "remove-char" and state.n_chars > 1:
            state.n_chars -= 1
        else:
            raise ValueError(f"Invalid character concern action: {action}")
        state.concern = self._char_dims_concern(state)
        return self.subtitle_row(sub_idx)

    def resolve_gap_concern(self, sub_idx: int, *, action: str) -> SubtitleRowView:
        """Resolve the current spacing concern for one subtitle.

        Arguments:
            sub_idx: zero-based subtitle index
            action: user action to apply
        Returns:
            updated subtitle row view model
        Raises:
            ValueError: if a value is invalid
        """
        state = self._state(sub_idx)
        if not isinstance(state.concern, GapConcern):
            raise ValueError(f"Subtitle {sub_idx} has no gap concern.")

        cursor = self._gap_cursor(state)
        cutoffs = self._gap_cutoffs(cursor)
        if state.concern.kind == ConcernKind.SPACE_GAP:
            expected_gap_chars = self._resolve_space_gap_action(cursor, cutoffs, action)
        else:
            expected_gap_chars = self._resolve_tab_gap_action(cursor, cutoffs, action)

        self._replace_gap_text(cursor, expected_gap_chars, reset_state=True)
        return self.subtitle_row(sub_idx)

    def restore_edit(self, *, action: str) -> int:
        """Exchange the current rows and rules with an undo or redo entry.

        Arguments:
            action: undo or redo
        Raises:
            ValueError: if the requested action is unavailable
        Returns:
            one-based number of the restored subtitle
        """
        if action == "undo" and self._undo:
            edit = self._undo[-1]
        elif action == "redo" and self._redo:
            edit = self._redo[-1]
        else:
            raise ValueError("No matching validation edit is available.")

        # Restore the actual cursors. Rescanning here could relearn the undone rule.
        self.manager.restore_training(edit.training, undo=action == "undo")
        self._checked_training_revision = self.manager.training_revision
        text_changed = False
        for index, saved in edit.rows.items():
            sub = self.series.events[index]
            current = self.entries[index]
            edit.rows[index] = _RowSnapshot(
                current, sub.bboxes or [], self._states[index]
            )
            self._states[index] = saved.state
            sub.bboxes = saved.boxes
            if current != saved.entry:
                self.entries[index] = saved.entry
                sub.text = saved.entry.text
                text_changed = True
        if text_changed:
            write_html_entries(self.dir_path, self.entries)
            self._save_outfile()
        if action == "undo":
            self._redo.append(self._undo.pop())
        else:
            self._undo.append(self._redo.pop())
        self.history_version += 1
        return edit.sub_idx + 1

    def source_image(self, sub_idx: int) -> Image.Image:
        """Get the original subtitle image for an editor preview.

        Arguments:
            sub_idx: zero-based subtitle index
        Returns:
            original subtitle image
        """
        self._validate_sub_idx(sub_idx)
        return self.series.events[sub_idx].img

    def subtitle_concerns(self) -> list[OcrConcern | None]:
        """Return concerns in subtitle order for filtering and counts.

        Returns:
            current concern for each subtitle
        """
        return [self._state(sub_idx).concern for sub_idx in range(len(self.entries))]

    def subtitle_row(self, sub_idx: int) -> SubtitleRowView:
        """Return one subtitle row view model.

        Arguments:
            sub_idx: zero-based subtitle index
        Returns:
            subtitle row view model
        """
        self._validate_sub_idx(sub_idx)
        state = self._state(sub_idx)
        entry = self.entries[sub_idx]
        subtitle = self.series.events[sub_idx]
        boxes = subtitle.bboxes or []
        concern = state.concern
        known_char_dims = ()
        spacing_labels = None
        if isinstance(concern, CharDimsConcern):
            boxes = self._char_cursor(state).bbox_grp(concern.n_bboxes)
            if len(concern.char) > 1:
                sizes = self.manager.char_grp_dims_by_n.get(len(concern.char), {})
            else:
                sizes = self.manager.char_dims_by_n.get(concern.n_bboxes, {})
            known_char_dims = tuple(sizes.get(concern.char, ()))
        elif isinstance(concern, GapConcern):
            gap = self._gap_cursor(state)
            boxes = gap.bbox_grp(2)
            # Show whole boxes while training only their facing characters
            groups = self._char_cursor(state).group_sizes
            text = subtitle.text_with_newline
            left_end = concern.char_1_idx + 1
            right_start = concern.char_2_idx
            spacing_labels = (
                text[left_end - groups.get(gap.bbox_1_idx, 1) : left_end],
                text[right_start : right_start + groups.get(gap.bbox_2_idx, 1)],
            )
        return SubtitleRowView(
            sub_idx=sub_idx,
            number=entry.index,
            start=entry.start,
            end=entry.end,
            image_width=subtitle.img.width,
            image_height=subtitle.img.height,
            text=entry.text,
            concern=concern,
            boxes=tuple(boxes),
            text_color_css=self.text_color_css,
            text_shadow_color_css=self.text_shadow_color_css,
            text_font_size_px=self.text_font_size_px,
            text_letter_spacing_px=self.text_letter_spacing_px,
            known_char_dims=known_char_dims,
            spacing_labels=spacing_labels,
        )

    def update_text(self, sub_idx: int, text: str) -> SubtitleRowView:
        """Persist corrected OCR text and rebuild the subtitle state.

        Arguments:
            sub_idx: zero-based subtitle index
            text: replacement subtitle text using ASS newline escapes
        Returns:
            updated subtitle row view model
        """
        self._validate_sub_idx(sub_idx)
        if text != self.entries[sub_idx].text:
            self._set_text(sub_idx, text, reset_state=True)
        return self.subtitle_row(sub_idx)

    @classmethod
    def from_dir_path(
        cls,
        dir_path: Path,
        *,
        outfile_path: Path | None = None,
        validation_data_dir_path: Path | str | None = None,
        dev: bool = False,
    ) -> Self:
        """Create a session from an OCR image directory.

        Arguments:
            dir_path: OCR image HTML directory path
            outfile_path: optional subtitle output file path
            validation_data_dir_path: local OCR validation data directory
            dev: whether validation data updates should write to repo data
        Returns:
            OCR validation session
        Raises:
            ScinoephileError: if the operation fails
        """
        dir_path = Path(dir_path).resolve()
        if not dir_path.is_dir():
            raise ScinoephileError(f"Expected {dir_path} to be a directory.")
        if not (dir_path / "index.html").is_file():
            raise ScinoephileError(f"Expected {dir_path / 'index.html'} to be a file.")

        try:
            entries = load_html_entries(dir_path)
            series = ImageSeries.load(dir_path)
            manager = ValidationManager(
                validation_data_dir_path=validation_data_dir_path, dev=dev
            )
            session = cls(
                dir_path=dir_path,
                entries=entries,
                series=series,
                manager=manager,
                outfile_path=outfile_path,
            )
            return session
        except (OSError, ValueError) as exc:
            raise ScinoephileError(
                f"Unable to initialize OCR validation session from {dir_path}: {exc}"
            ) from exc

    def _accept_char_dims(self, state: _SubtitleValidationState, n_bboxes: int):
        """Accept selected bbox dimensions for the current character.

        Arguments:
            state: subtitle validation state
            n_bboxes: number of selected bboxes
        """
        cursor = self._char_cursor(state)
        bbox_grp = cursor.bbox_grp(n_bboxes)
        dims = get_dims_tuple(bbox_grp)
        if state.n_chars > 1:
            self.manager.update_char_grp_dims(cursor.char_grp(state.n_chars), dims)
        else:
            merged_bbox = get_merged_bbox(bbox_grp)
            cursor.bboxes[cursor.bbox_idx : cursor.bbox_idx + n_bboxes] = [merged_bbox]
            self.manager.update_char_dims(cursor.char, dims)
        cursor.advance(n_chars=state.n_chars, n_bboxes=1)
        state.n_chars = 1
        state.char_n_bboxes = 1
        state.concern = None
        self._scan_state(state)
        self._save_outfile()

    def _char_cursor(self, state: _SubtitleValidationState) -> CharCursor:
        """Get the state's character cursor.

        Arguments:
            state: subtitle validation state
        Returns:
            character cursor
        Raises:
            ValueError: if a value is invalid
        """
        if state.char_cursor is None:
            raise ValueError("Character cursor is not initialized.")
        return state.char_cursor

    def _char_dims_concern(self, state: _SubtitleValidationState) -> CharDimsConcern:
        """Build the current character dimension concern.

        Arguments:
            state: subtitle validation state
        Returns:
            character dimension concern
        """
        cursor = self._char_cursor(state)
        max_n_bboxes = self._max_n_bboxes(state)
        state.char_n_bboxes = min(state.char_n_bboxes, max_n_bboxes)
        dims = get_dims_tuple(cursor.bbox_grp(state.char_n_bboxes))
        text = cursor.sub.text_with_newline
        following = cursor.char_idx + state.n_chars
        return CharDimsConcern(
            sub_idx=state.sub_idx,
            char_idx=cursor.char_idx,
            bbox_idx=cursor.bbox_idx,
            n_bboxes=state.char_n_bboxes,
            max_n_bboxes=max_n_bboxes,
            char=cursor.char_grp(state.n_chars),
            dims=dims,
            can_add_char=(
                state.char_n_bboxes == 1
                and following < len(text)
                and not text[following].isspace()
            ),
        )

    def _gap_cursor(self, state: _SubtitleValidationState) -> GapCursor:
        """Get the state's gap cursor.

        Arguments:
            state: subtitle validation state
        Returns:
            gap cursor
        Raises:
            ValueError: if a value is invalid
        """
        if state.gap_cursor is None:
            raise ValueError("Gap cursor is not initialized.")
        return state.gap_cursor

    def _gap_cutoffs(self, cursor: GapCursor) -> tuple[int, int, int, int]:
        """Get existing or default cutoffs for the current gap.

        Arguments:
            cursor: gap cursor
        Returns:
            gap cutoff tuple
        """
        cutoffs = self.manager.char_pair_gaps.get(cursor.char_pair)
        if cutoffs is None:
            cutoffs = get_default_char_pair_cutoffs(cursor.char_1, cursor.char_2)
            self.manager.update_pair_gaps(cursor.char_pair, cutoffs)
        return cutoffs

    def _gap_concern(
        self,
        cursor: GapCursor,
        cutoffs: tuple[int, int, int, int],
        *,
        kind: ConcernKind,
    ) -> GapConcern:
        """Build a gap concern for the current cursor position.

        Arguments:
            cursor: gap cursor
            cutoffs: gap cutoff tuple
            kind: gap concern kind
        Returns:
            gap concern
        Raises:
            ValueError: if a value is invalid
        """
        if kind == ConcernKind.SPACE_GAP:
            expected = cursor.expected_space
        elif kind == ConcernKind.TAB_GAP:
            expected = cursor.expected_tab
        else:
            raise ValueError(f"Invalid gap concern kind: {kind}")

        return GapConcern(
            sub_idx=cursor.sub_idx,
            char_1_idx=cursor.char_1_idx,
            char_2_idx=cursor.char_2_idx,
            char_1=cursor.char_1,
            char_2=cursor.char_2,
            gap=cursor.gap,
            space_prompt=(cutoffs[0], cutoffs[1]),
            tab_prompt=(cutoffs[2], cutoffs[3]),
            observed=cursor.gap_chars,
            expected=expected,
            kind=kind,
        )

    def _state(self, sub_idx: int) -> _SubtitleValidationState:
        """Get or initialize validation state for one subtitle.

        Arguments:
            sub_idx: zero-based subtitle index
        Returns:
            validation state
        """
        self._validate_sub_idx(sub_idx)
        state = self._states.get(sub_idx)
        if state is None:
            sub = self.series.events[sub_idx]
            if sub_idx not in self._detected_bboxes:
                self._detected_bboxes[sub_idx] = get_bboxes(sub.img)
            sub.bboxes = self._detected_bboxes[sub_idx].copy()
            state = _SubtitleValidationState(
                sub_idx=sub_idx, char_cursor=CharCursor(sub=sub, sub_idx=sub_idx)
            )
            self._states[sub_idx] = state
            self._scan_state(state)
        return state

    def _max_n_bboxes(self, state: _SubtitleValidationState) -> int:
        """Maximum bbox selection for the current character concern.

        Arguments:
            state: subtitle validation state
        Returns:
            maximum selectable bbox count
        """
        cursor = self._char_cursor(state)
        available = len(cursor.bboxes) - cursor.bbox_idx
        configured = max(self.manager.char_dims_by_n.keys(), default=1)
        return max(1, min(available, configured))

    def _remember_row(self, sub_idx: int):
        """Save each affected row once, retaining the original image reference.

        Arguments:
            sub_idx: row about to change
        """
        edit = self._recording
        if edit is None or sub_idx in edit.rows:
            return
        sub = self.series.events[sub_idx]
        edit.rows[sub_idx] = _RowSnapshot(
            self.entries[sub_idx],
            (sub.bboxes or []).copy(),
            deepcopy(self._states[sub_idx], {id(sub): sub}),
        )

    def _scan_state(self, state: _SubtitleValidationState):
        """Scan a subtitle until the next unresolved concern.

        Arguments:
            state: subtitle validation state
        """
        if state.phase == "chars":
            char_concern = self._scan_chars(state)
            if char_concern is not None:
                state.concern = char_concern
                return
            state.phase = "gaps"
            cursor = self._char_cursor(state)
            state.gap_cursor = GapCursor(
                sub=cursor.sub,
                sub_idx=state.sub_idx,
                pending_groups=cursor.group_sizes.copy(),
            )

        if state.phase == "gaps":
            gap_concern = self._scan_gaps(state)
            if gap_concern is not None:
                state.concern = gap_concern
                return

        state.concern = None

    def _scan_chars(self, state: _SubtitleValidationState) -> OcrConcern | None:
        """Scan character bboxes until a concern is found or chars complete.

        Arguments:
            state: subtitle validation state
        Returns:
            next concern, or None when character validation is complete
        """
        cursor = self._char_cursor(state)
        while cursor.char_idx < len(cursor.sub.text_with_newline):
            if cursor.char in WHITESPACE_CHARS or cursor.char == "\n":
                cursor.advance(n_chars=1, n_bboxes=0)
                continue

            if cursor.bbox_idx >= len(cursor.bboxes):
                return ErrorConcern(
                    message=f"Ran out of bboxes at '{cursor.char}'.",
                    bbox_count_mismatch=True,
                )

            if self.manager.match_grouped_chars(cursor):
                continue
            if self.manager.match_char_dims(cursor):
                continue

            state.char_n_bboxes = self.manager.suggest_char_n_bboxes(cursor)
            return self._char_dims_concern(state)

        if cursor.bbox_idx != len(cursor.bboxes):
            leftover = len(cursor.bboxes) - cursor.bbox_idx
            return ErrorConcern(
                message=f"{leftover} leftover bboxes.", bbox_count_mismatch=True
            )
        return None

    def _scan_gaps(self, state: _SubtitleValidationState) -> OcrConcern | None:
        """Scan character gaps until a concern is found or gaps complete.

        Arguments:
            state: subtitle validation state
        Returns:
            next concern, or None when gap validation is complete
        """
        cursor = self._gap_cursor(state)
        while cursor.char_1_idx < len(cursor.sub.text_with_newline) - 1:
            prepared = cursor.prepare_gap()
            if prepared is None:
                return None
            bbox_1, bbox_2 = prepared

            cursor.gap = bbox_2.x1 - bbox_1.x2
            if cursor.gap < 0:
                if cursor.gap_chars != "\n":
                    return ErrorConcern(
                        message=(
                            f"{cursor.gap_msg} expected '\\n' "
                            f"observed '{cursor.gap_chars_escaped}'."
                        )
                    )
                cursor.advance()
                continue

            cutoffs = self._gap_cutoffs(cursor)
            concern = self._scan_gap_with_cutoffs(cursor, cutoffs)
            if concern is not None:
                return concern
            cursor.advance()
        return None

    def _save_outfile(self):
        """Persist the session's current subtitle text to the output file."""
        if self.outfile_path is None:
            return
        outfile_path = val_output_path(self.outfile_path, exist_ok=True)
        with open_atomic_text_file(outfile_path) as outfile:
            self.series.to_file(outfile, format_="srt")

    def _set_text(self, sub_idx: int, text: str, *, reset_state: bool):
        """Persist OCR text for one subtitle.

        Arguments:
            sub_idx: zero-based subtitle index
            text: replacement subtitle text using ASS newline escapes
            reset_state: whether to rebuild this subtitle's validation state
        """
        self._validate_sub_idx(sub_idx)
        update_html_entry_text(self.dir_path, sub_idx, text)
        self.entries = load_html_entries(self.dir_path)
        self.series.events[sub_idx].text = text
        if reset_state:
            self._states.pop(sub_idx, None)
        self._save_outfile()

    def _scan_gap_with_cutoffs(  # noqa: PLR0911
        self, cursor: GapCursor, cutoffs: tuple[int, int, int, int]
    ) -> OcrConcern | None:
        """Scan one prepared gap using its cutoff tuple.

        Arguments:
            cursor: gap cursor
            cutoffs: gap cutoff tuple
        Returns:
            gap concern, error concern, or None when the gap is valid
        """
        if cursor.gap <= cutoffs[0]:
            if cursor.gap_chars != "":
                self._replace_gap_text(cursor, "")
            return None

        if cutoffs[0] < cursor.gap < cutoffs[1]:
            if cursor.gap == cutoffs[0] + 1 and cursor.gap_chars == "":
                self.manager.update_pair_gaps(
                    cursor.char_pair, (cursor.gap, cutoffs[1], cutoffs[2], cutoffs[3])
                )
                return None
            if (
                cursor.gap == cutoffs[1] - 1
                and cursor.gap_chars == cursor.expected_space
            ):
                self.manager.update_pair_gaps(
                    cursor.char_pair, (cutoffs[0], cursor.gap, cutoffs[2], cutoffs[3])
                )
                return None
            return self._gap_concern(cursor, cutoffs, kind=ConcernKind.SPACE_GAP)

        if cutoffs[1] <= cursor.gap <= cutoffs[2]:
            if cursor.gap_chars != cursor.expected_space:
                self._replace_gap_text(cursor, cursor.expected_space)
            return None

        if cutoffs[2] < cursor.gap < cutoffs[3]:
            if (
                cursor.gap == cutoffs[2] + 1
                and cursor.gap_chars == cursor.expected_space
            ):
                self.manager.update_pair_gaps(
                    cursor.char_pair, (cutoffs[0], cutoffs[1], cursor.gap, cutoffs[3])
                )
                return None
            if cursor.gap == cutoffs[3] - 1 and cursor.gap_chars == cursor.expected_tab:
                self.manager.update_pair_gaps(
                    cursor.char_pair, (cutoffs[0], cutoffs[1], cutoffs[2], cursor.gap)
                )
                return None
            return self._gap_concern(cursor, cutoffs, kind=ConcernKind.TAB_GAP)

        if cursor.gap_chars != cursor.expected_tab:
            self._replace_gap_text(cursor, cursor.expected_tab)
        return None

    def _replace_gap_text(
        self, cursor: GapCursor, replacement: str, *, reset_state: bool = False
    ):
        """Replace the current gap text.

        Arguments:
            cursor: prepared gap cursor
            replacement: replacement gap text
            reset_state: whether to rebuild this subtitle's validation state
        """
        text = cursor.sub.text_with_newline
        start_idx = cursor.char_1_idx + 1
        end_idx = cursor.char_2_idx
        updated_text = f"{text[:start_idx]}{replacement}{text[end_idx:]}"
        cursor.sub.text = updated_text.replace("\n", "\\N")
        cursor.char_2_idx = start_idx + len(replacement)
        cursor.gap_chars = replacement
        self._set_text(cursor.sub_idx, cursor.sub.text, reset_state=reset_state)

    def _resolve_adjacent_gap_action(
        self, cursor: GapCursor, cutoffs: tuple[int, int, int, int]
    ):
        """Update cutoffs after choosing adjacent spacing.

        Arguments:
            cursor: gap cursor
            cutoffs: current gap cutoffs
        """
        if cursor.gap <= cutoffs[0]:
            return
        if cursor.gap < cutoffs[1]:
            updated_cutoffs = (cursor.gap, cutoffs[1], cutoffs[2], cutoffs[3])
        else:
            updated_cutoffs = (cursor.gap, cursor.gap, cutoffs[2], cutoffs[3])
        self.manager.update_pair_gaps(cursor.char_pair, updated_cutoffs)

    def _resolve_space_gap_action(
        self, cursor: GapCursor, cutoffs: tuple[int, int, int, int], action: str
    ) -> str:
        """Resolve one adjacent-or-space gap action.

        Arguments:
            cursor: gap cursor
            cutoffs: current gap cutoffs
            action: selected action
        Returns:
            replacement gap text
        Raises:
            ValueError: if a value is invalid
        """
        if action == "space":
            if cutoffs[0] < cursor.gap < cutoffs[1]:
                self.manager.update_pair_gaps(
                    cursor.char_pair, (cutoffs[0], cursor.gap, cutoffs[2], cutoffs[3])
                )
            return cursor.expected_space
        if action == "adjacent":
            self._resolve_adjacent_gap_action(cursor, cutoffs)
            return ""
        raise ValueError(f"Unrecognized space gap action: {action}")

    def _resolve_tab_gap_action(
        self, cursor: GapCursor, cutoffs: tuple[int, int, int, int], action: str
    ) -> str:
        """Resolve one space-or-tab gap action.

        Arguments:
            cursor: gap cursor
            cutoffs: current gap cutoffs
            action: selected action
        Returns:
            replacement gap text
        Raises:
            ValueError: if a value is invalid
        """
        if action == "tab":
            if cutoffs[2] < cursor.gap < cutoffs[3]:
                self.manager.update_pair_gaps(
                    cursor.char_pair, (cutoffs[0], cutoffs[1], cutoffs[2], cursor.gap)
                )
            return cursor.expected_tab
        if action == "space":
            if cutoffs[2] < cursor.gap < cutoffs[3]:
                self.manager.update_pair_gaps(
                    cursor.char_pair, (cutoffs[0], cutoffs[1], cursor.gap, cutoffs[3])
                )
            return cursor.expected_space
        raise ValueError(f"Unrecognized tab gap action: {action}")

    def _validate_sub_idx(self, sub_idx: int):
        """Validate a subtitle index.

        Arguments:
            sub_idx: zero-based subtitle index
        Raises:
            IndexError: if an index is outside the valid range
        """
        if sub_idx < 0 or sub_idx >= len(self.entries):
            raise IndexError(f"Subtitle index {sub_idx} out of range.")
