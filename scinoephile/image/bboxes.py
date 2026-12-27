#  Copyright 2017-2026 Karl T Debiec. All rights reserved. This software may be modified
#  and distributed under the terms of the BSD license. See the LICENSE file for details.
"""Bounding box utilities."""

from __future__ import annotations

import numpy as np
from PIL import Image

from .bbox import Bbox
from .colors import (
    get_fill_and_outline_colors,
    get_fill_color_mask_arr,
    get_grayscale_and_alpha_arrs,
)

__all__ = ["get_bboxes", "get_merged_bbox"]


def get_bboxes(img: Image.Image) -> list[Bbox]:  # noqa: PLR0912, PLR0915
    """Get bboxes surrounding the fill color interiors of characters in an image.

    First attempts to split the image into multiple lines of text, if applicable.
    Then splits each line into bboxes horizontally, and fits the top and bottom.
    Note that characters with vertical gaps such as ":" have one bbox.

    Arguments:
        img: subtitle image to analyze
    Returns:
        bboxes
    """
    grayscale, alpha = get_grayscale_and_alpha_arrs(img)
    fill_color, outline_color = get_fill_and_outline_colors(grayscale, alpha)
    white_mask = get_fill_color_mask_arr(grayscale, alpha, fill_color)

    # Determine top and bottom of each line separated by whitespace
    lines = []
    line = None
    for i, white_pixels in enumerate(np.sum(white_mask, axis=1)):
        if white_pixels > 0:
            if line is None:
                line = [i, i + 1]
            else:
                line[1] = i + 1
        elif line is not None:
            lines.append(line)
            line = None
    if line is not None:
        lines.append(line)

    min_line_gap = 5
    min_line_height = 30
    min_total_line_height = 50
    final_lines = lines
    if lines:
        total_height = lines[-1][1] - lines[0][0]
        if total_height < min_total_line_height:
            final_lines = [[lines[0][0], lines[-1][1]]]
        else:
            merge_dirs: list[str | None] = [None] * len(lines)
            merged_line_candidates: list[list[int] | None] = [
                line.copy() for line in lines
            ]
            for idx, (y1, y2) in enumerate(lines):
                if (y2 - y1) >= min_line_height:
                    continue
                prev_gap = y1 - lines[idx - 1][1] if idx > 0 else None
                next_gap = lines[idx + 1][0] - y2 if idx + 1 < len(lines) else None
                if prev_gap is None and next_gap is None:
                    continue
                if prev_gap is None:
                    merge_dirs[idx] = "down"
                elif next_gap is None:
                    merge_dirs[idx] = "up"
                elif next_gap <= prev_gap:
                    merge_dirs[idx] = "down"
                else:
                    merge_dirs[idx] = "up"

            for idx, direction in enumerate(merge_dirs):
                current_line = merged_line_candidates[idx]
                if current_line is None:
                    continue
                if direction == "up" and idx > 0:
                    previous_line = merged_line_candidates[idx - 1]
                    if previous_line is None:
                        continue
                    previous_line[0] = min(previous_line[0], current_line[0])
                    previous_line[1] = max(previous_line[1], current_line[1])
                    merged_line_candidates[idx] = None
                elif direction == "down" and idx + 1 < len(lines):
                    next_line = merged_line_candidates[idx + 1]
                    if next_line is None:
                        continue
                    next_line[0] = min(next_line[0], current_line[0])
                    next_line[1] = max(next_line[1], current_line[1])
                    merged_line_candidates[idx] = None

            merged_lines: list[list[int]] = []
            for line in merged_line_candidates:
                if line is None:
                    continue
                if not merged_lines:
                    merged_lines.append(line)
                    continue
                gap = line[0] - merged_lines[-1][1]
                previous_line_height = merged_lines[-1][1] - merged_lines[-1][0]
                line_height = line[1] - line[0]
                merge_at_minimum_gap = gap == min_line_gap and (
                    previous_line_height < min_line_height
                    or line_height < min_line_height
                )
                if gap < min_line_gap or merge_at_minimum_gap:
                    merged_lines[-1][1] = max(merged_lines[-1][1], line[1])
                else:
                    merged_lines.append(line)
            final_lines = merged_lines

    # Determine left and right of each section per line to get final bbox
    bboxes: list[Bbox] = []
    for y1, y2 in final_lines:
        line_mask = white_mask[y1:y2]
        if fill_color > outline_color:
            midpoint = (fill_color + outline_color) / 2
            light_mask = (alpha[y1:y2] > 0) & (grayscale[y1:y2] > midpoint)
            _recover_faint_horizontal_strokes(line_mask, light_mask)
        sections = []
        section = None
        for i, white_pixels in enumerate(np.sum(line_mask, axis=0)):
            if white_pixels > 0:
                if section is None:
                    section = [i, i + 1]
                else:
                    section[1] = i + 1
            elif section is not None:
                sections.append(section)
                section = None
        if section is not None:
            sections.append(section)

        for x1, x2 in sections:
            section_mask = line_mask[:, x1:x2]
            white_pixels = np.sum(section_mask, axis=1)
            if np.max(white_pixels) == 0:
                continue
            section_y1 = int(np.argmax(white_pixels > 0))
            section_y2 = (
                int(len(white_pixels) - np.argmax(white_pixels[::-1] > 0) - 1) + 1
            )
            bboxes.append(Bbox(x1=x1, x2=x2, y1=y1 + section_y1, y2=y1 + section_y2))

    return bboxes


def get_merged_bbox(bboxes: list[Bbox]) -> Bbox:
    """Get merged bbox from a list of bboxes.

    Arguments:
        bboxes: bboxes to merge
    Returns:
        merged bbox
    """
    return Bbox(
        x1=min(bbox.x1 for bbox in bboxes),
        x2=max(bbox.x2 for bbox in bboxes),
        y1=min(bbox.y1 for bbox in bboxes),
        y2=max(bbox.y2 for bbox in bboxes),
    )


def _recover_faint_horizontal_strokes(fill: np.ndarray, light: np.ndarray):
    """Recover a thin stroke such as 一 when only its tip matches the fill.

    Arguments:
        fill: single-line fill mask to extend in place
        light: visible pixels closer to the fill than to the outline
    """
    edges = np.flatnonzero(np.diff(light.any(axis=0), prepend=False, append=False))
    for start, stop in edges.reshape(-1, 2):
        width = stop - start
        core = np.flatnonzero(fill[:, start:stop].any(axis=0))
        # Keep separate components and ordinary antialiased edges unchanged
        if (
            not core.size
            or core.size * 2 >= width
            or core[-1] - core[0] + 1 != core.size
        ):
            continue

        # Require one continuous stroke across a wide, shallow region
        stroke = light[:, start:stop]
        rows = np.flatnonzero(stroke.any(axis=1))
        if width >= 4 * (rows[-1] - rows[0] + 1) and stroke.all(axis=1).any():
            fill[:, start:stop] |= stroke
