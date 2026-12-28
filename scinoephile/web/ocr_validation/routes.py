#  Copyright 2017-2026 Karl T Debiec. All rights reserved. This software may be modified
#  and distributed under the terms of the BSD license. See the LICENSE file for details.
"""Flask routes for the OCR validation editor."""

from __future__ import annotations

from collections.abc import Generator
from contextlib import contextmanager
from hashlib import sha256
from io import BytesIO
from typing import TYPE_CHECKING

from scinoephile.core.dependencies.web import import_flask
from scinoephile.web.blocks import get_block_insertions, get_block_page
from scinoephile.web.htmx import get_editor_page_template, is_htmx_request

from .concerns import FILTER_OPTIONS, CharDimsConcern, SubtitleRowView
from .session import OcrValidationSession
from .workspace import get_filtered_blocks

__all__ = ["register_routes"]

if TYPE_CHECKING:
    from scinoephile.core.dependencies.web import FlaskApp, FlaskResponse

flask = import_flask()
request = flask.request
_FILTER_CHOICES = tuple((key, *option) for key, option in FILTER_OPTIONS.items())


def register_routes(app: FlaskApp, session: OcrValidationSession):
    """Register the OCR editor and its subtitle actions.

    Arguments:
        app: Flask application
        session: validation state for this subtitle track
    """
    app.register_error_handler(IndexError, _handle_index_error)
    app.register_error_handler(ValueError, _handle_value_error)

    @contextmanager
    def locked_session() -> Generator[None]:
        """Serialize edits and scans across editors sharing training data.

        Yields:
            control to one view that accesses the mutable validation state
        """
        with session.manager.lock:
            yield

    @app.get("/")
    @locked_session()
    def index() -> str:
        """Render a filtered page of subtitles.

        Returns:
            complete document or workspace fragment
        """
        return _render_workspace(session)

    @app.post("/history")
    @locked_session()
    def history() -> str | FlaskResponse | tuple[str, int, dict[str, str]]:
        """Undo or redo the latest edit while preserving the current filters.

        Returns:
            refreshed workspace, native redirect, or stale history warning
        """
        if request.form.get("history_version", type=int) != session.history_version:
            return (
                "Validation history changed. Refresh before trying again.",
                409,
                {"HX-Retarget": "#messages", "HX-Reswap": "innerHTML"},
            )
        number = session.restore_edit(action=request.form["action"])
        if is_htmx_request(request.headers):
            return _render_workspace(session, restored=number)
        status, query, _, through = _filters()
        return flask.redirect(
            flask.url_for(
                "index",
                status=status,
                q=query,
                through=through,
                _anchor=f"sub-{number}",
            ),
            code=303,
        )

    @app.get("/subtitles/<int:sub_idx>/image.png")
    def source_image(sub_idx: int) -> FlaskResponse:
        """Serve the source subtitle pixels used by the box overlay.

        Arguments:
            sub_idx: zero-based subtitle index
        Returns:
            original subtitle image as PNG
        """
        image = session.source_image(sub_idx)
        output = BytesIO()
        image.save(output, format="PNG")
        return flask.Response(output.getvalue(), mimetype="image/png")

    @app.post("/subtitles/<int:sub_idx>/text", defaults={"operation": "text"})
    @app.post("/subtitles/<int:sub_idx>/concern/char", defaults={"operation": "char"})
    @app.post("/subtitles/<int:sub_idx>/concern/gap", defaults={"operation": "gap"})
    @locked_session()
    def update_subtitle(
        sub_idx: int, operation: str
    ) -> str | FlaskResponse | tuple[str, int] | tuple[str, int, dict[str, str]]:
        """Save text or apply an action to the concern shown in the submitted row.

        Arguments:
            sub_idx: zero-based subtitle index
            operation: text, character, or spacing action selected by the route
        Raises:
            ValueError: if a character action has no active character concern
        Returns:
            updated fragments or a redirect to the current view
        """
        loaded_rows: dict[int, int] = {}
        if is_htmx_request(request.headers):
            loaded_rows = _loaded_rows(session)
        affected: set[int] = set()
        if operation != "text":
            affected = session.refresh_concerns()
        current = session.subtitle_row(sub_idx)
        if request.form.get("version") != current.version:
            if operation != "text":
                return _render_update(
                    session, current, loaded_rows, affected, stale=True
                )
            message = "This subtitle changed. Reload it before submitting again."
            if is_htmx_request(request.headers):
                return (
                    message,
                    409,
                    {"HX-Retarget": "#messages", "HX-Reswap": "innerHTML"},
                )
            return message, 409

        with session.record_edit(sub_idx):
            if operation == "text":
                text = request.form["text"].replace("\r\n", "\n").replace("\r", "\n")
                row = session.update_text(sub_idx, text.replace("\n", "\\N"))
            elif operation == "char":
                if not isinstance(current.concern, CharDimsConcern):
                    raise ValueError("This subtitle has no character box concern.")
                row = session.resolve_char_concern(
                    sub_idx,
                    action=request.form["action"],
                    n_bboxes=current.concern.n_bboxes,
                )
            else:
                row = session.resolve_gap_concern(
                    sub_idx, action=request.form["action"]
                )
            affected.update(session.refresh_concerns())
        if sub_idx in affected:
            row = session.subtitle_row(sub_idx)
        return _render_update(session, row, loaded_rows, affected)


def _filters() -> tuple[str, str, int, int | None]:
    """Read the status filter, search text, and loaded block cursors.

    Returns:
        selected status, trimmed query, and cursors for new and loaded blocks
    """
    default = "needs-review"
    status = request.args.get("status", default)
    if status != "all" and status not in FILTER_OPTIONS:
        status = default
    through = request.form.get("through", type=int)
    if through is None:
        through = request.args.get("through", type=int)
    if through is not None:
        through = max(0, through)
    return (
        status,
        request.args.get("q", "").strip(),
        max(0, request.args.get("after", 0, type=int)),
        through,
    )


def _handle_index_error(exc: IndexError) -> tuple[str, int]:
    """Return a 404 for an out-of-range subtitle.

    Arguments:
        exc: index error
    Returns:
        error message and HTTP status
    """
    return str(exc), 404


def _handle_value_error(exc: ValueError) -> tuple[str, int]:
    """Return a 400 for an invalid subtitle action.

    Arguments:
        exc: validation error
    Returns:
        error message and HTTP status
    """
    return str(exc), 400


def _loaded_rows(session: OcrValidationSession) -> dict[int, int]:
    """Find the cards already in the editor, including retained drafts.

    Arguments:
        session: current validation state
    Returns:
        loaded subtitle indexes and their block numbers
    """
    loaded = request.form.get("loaded_rows")
    if loaded is not None:
        indexes = {int(index) for index in loaded.split(",") if index}
        return {
            index: number
            for number, (first, last) in enumerate(session.block_ranges, 1)
            for index in range(first, last)
            if index in indexes
        }
    status, query, _, through = _filters()
    matching, _, _ = get_filtered_blocks(session, status, query)
    blocks, _, _ = get_block_page(matching, through=through)
    return {index: block.number for block in blocks for index in block.rows}


def _render_update(
    session: OcrValidationSession,
    row: SubtitleRowView,
    loaded_rows: dict[int, int],
    affected: set[int],
    *,
    stale: bool = False,
) -> str | FlaskResponse:
    """Update affected cards and counts, or redirect a native submission.

    Arguments:
        session: current validation state
        row: updated subtitle
        loaded_rows: subtitle indexes and block numbers in the submitted view
        affected: subtitle indexes rechecked after learning new rules
        stale: whether the submitted concern was superseded
    Returns:
        fragments or a redirect back to the current page
    """
    status, query, _, through = _filters()
    blocks, counts, validated = get_filtered_blocks(session, status, query)
    block = next(
        (
            candidate
            for candidate in blocks
            if candidate.first_index <= row.sub_idx + 1 <= candidate.last_index
        ),
        None,
    )
    visible = block is not None and row.sub_idx in block.rows
    if not is_htmx_request(request.headers):
        anchor = None
        if visible:
            anchor = f"sub-{row.number}"
        return flask.redirect(
            flask.url_for(
                "index", status=status, q=query, through=through, _anchor=anchor
            ),
            code=303,
        )
    matching_rows = {index for item in blocks for index in item.rows}
    related_indexes = sorted(
        ((affected & loaded_rows.keys()) | (loaded_rows.keys() - matching_rows))
        - {row.sub_idx}
    )
    affected_blocks = {loaded_rows[index] for index in related_indexes}
    if block is not None:
        affected_blocks.add(block.number)
    if through is None:
        through = max(loaded_rows.values(), default=0)
    visible_blocks, _, has_more = get_block_page(blocks, through=through)
    pager_has_more = request.form.get("pager_has_more")
    update_pager = pager_has_more is None or (pager_has_more == "true") != has_more
    # The submitted card is already present if its block is loaded
    if block is not None and block.number in loaded_rows.values():
        loaded_rows = loaded_rows | {row.sub_idx: block.number}
    added_blocks, added_rows = get_block_insertions(
        visible_blocks,
        loaded_rows,
        row_key=lambda index: index,
        row_id_prefix="subtitle-",
    )
    affected_blocks.update(added_rows)
    message = ""
    if stale and visible and row.concern is not None:
        message = "The concern changed. Review the updated subtitle."
    fragments = flask.render_template(
        "_updated.html",
        history=session,
        row=row,
        blocks=[item for item in blocks if item.number in affected_blocks],
        related_rows=[
            (session.subtitle_row(index), index in matching_rows)
            for index in related_indexes
        ],
        added_blocks=added_blocks,
        added_rows=[
            (session.subtitle_row(index), swap)
            for additions in added_rows.values()
            for index, swap in additions
        ],
        subtitle_row=session.subtitle_row,
        has_more=has_more,
        update_pager=update_pager,
        through=through,
        query=query,
        status=status,
        visible=visible,
        counts=counts,
        filter_options=_FILTER_CHOICES,
        matched=counts[status],
        total=len(session.entries),
        validated=validated,
        message=message,
    )
    if stale:
        return flask.make_response(fragments, 409)
    return fragments


def _render_workspace(
    session: OcrValidationSession, *, restored: int | None = None
) -> str:
    """Render the current view including the available history actions.

    Arguments:
        session: current validation session
        restored: one-based subtitle number to reveal after undo or redo
    Returns:
        complete page, workspace, or appended rows
    """
    template, append = get_editor_page_template(request.headers)
    if not append:
        session.refresh_concerns()
    status, query, after, through = _filters()
    matching, counts, validated = get_filtered_blocks(session, status, query)
    if restored is not None:
        for block in matching:
            if restored - 1 in block.rows:
                through = max(through or 0, block.number)
                break
    blocks, last_block, has_more = get_block_page(
        matching, after=after, through=through, append=append
    )
    return flask.render_template(
        template,
        blocks=blocks,
        counts=counts,
        filter_options=_FILTER_CHOICES,
        font_size_px=session.text_font_size_px,
        font_size_key=sha256(str(session.dir_path).encode()).hexdigest(),
        history=session,
        restored=restored,
        has_more=has_more,
        matched=counts[status],
        query=query,
        status=status,
        subtitle_row=session.subtitle_row,
        through=last_block,
        total=len(session.entries),
        validated=validated,
    )
