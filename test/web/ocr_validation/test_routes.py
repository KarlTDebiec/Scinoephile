#  Copyright 2017-2026 Karl T Debiec. All rights reserved. This software may be modified
#  and distributed under the terms of the BSD license. See the LICENSE file for details.
"""Browser-facing OCR validation routes and edit semantics."""

from __future__ import annotations

from base64 import b64decode
from io import BytesIO
from pathlib import Path
from re import findall, search

from PIL import Image
from pytest import MonkeyPatch, mark

from scinoephile.image.bbox import Bbox
from scinoephile.image.ocr.validation.ocr_text import get_ocr_text
from scinoephile.web.ocr_validation.app import create_app
from scinoephile.web.ocr_validation.html_index import load_html_entries
from scinoephile.web.ocr_validation.session import OcrValidationSession
from test.helpers.ocr_validation import (
    clear_validation_data,
    make_ocr_html_dir,
    make_two_image_ocr_html_dir,
    patch_ocr_validation_bboxes,
    prepared_gap_session,
)

_HTMX = {"HX-Request": "true"}


def test_editor_matches_light_strokes_on_shadowed_subtitles(tmp_path: Path):
    """Use the same source colors for character detection and the editable text.

    Arguments:
        tmp_path: isolated image and validation data
    """
    images_path = make_ocr_html_dir(tmp_path, text="小")
    img = Image.new("LA", (12, 6), (255, 0))
    img.paste((16, 255), (0, 0, 9, 6))
    img.paste((33, 255), (1, 1, 8, 5))
    img.paste((218, 255), (3, 1, 6, 5))
    img.save(images_path / "0001.png")

    session = _session(images_path, tmp_path)
    page = create_app(session).test_client().get("/")

    assert session.subtitle_row(0).boxes == (Bbox(x1=3, x2=6, y1=1, y2=5),)
    assert b"--glyph-fill: rgb(218, 218, 218)" in page.data
    assert b"--glyph-edge: rgb(16, 16, 16)" in page.data


@mark.parametrize(
    ("new_index", "separate_block", "swap"),
    [
        (0, False, b"beforebegin:#subtitle-1"),
        (1, False, b"beforeend:#block-rows-1"),
        (0, True, b"beforebegin:#block-2"),
        (1, True, None),
    ],
    ids=["earlier-card", "later-card", "earlier-block", "later-page"],
)
def test_autosave_reconciles_newly_matching_subtitles(
    tmp_path: Path,
    monkeypatch: MonkeyPatch,
    new_index: int,
    separate_block: bool,
    swap: bytes | None,
):
    """Show a subtitle that enters the spacing filter after autosave learns a shape.

    Arguments:
        tmp_path: isolated image and validation data
        monkeypatch: deterministic bbox detection
        new_index: subtitle that will start matching
        separate_block: whether the subtitles are in separate blocks
        swap: insertion directive when the subtitle is within the loaded page
    """
    edited_index = 1 - new_index
    texts = ["BD", "BD"]
    texts[new_index] = "AD"
    images_path = make_two_image_ocr_html_dir(
        tmp_path, text_1=texts[0], text_2=texts[1]
    )
    if separate_block:
        index_path = images_path / "index.html"
        html = index_path.read_text(encoding="utf-8")
        index_path.write_text(
            html.replace("#2:3,000->4,000", "#2:10,000->11,000"), encoding="utf-8"
        )

    def boxes(image: Image.Image) -> list[Bbox]:
        """Give the edited subtitle a closer match to the known A dimensions.

        Arguments:
            image: fixture image identifying the subtitle by width
        Returns:
            measured boxes with a 4 px gap
        """
        width = 10 + 2 * (image.width - 2 == new_index)
        return [Bbox(0, width, 0, 20), Bbox(width + 4, width + 14, 0, 20)]

    monkeypatch.setattr("scinoephile.web.ocr_validation.session.get_bboxes", boxes)
    session = _session(images_path, tmp_path)
    session.manager.char_dims_by_n[1].update(
        {"A": {(8, 20)}, "B": {(10, 20)}, "D": {(10, 20)}}
    )
    session.manager.char_pair_gaps.update(
        {("B", "D"): (2, 6, 12, 20), ("A", "D"): (2, 6, 12, 20)}
    )
    client = create_app(session).test_client()
    page = client.get("/?status=spacing").data
    new_card = f'id="subtitle-{new_index}"'.encode()
    assert new_card not in page
    assert b"1 matching subtitles" in page
    assert b'aria-label="Load more blocks"' not in page

    through = 1 + separate_block * edited_index
    saved = client.post(
        f"/subtitles/{edited_index}/text?status=spacing",
        data={
            **_form_values(page),
            "text": "AD",
            "through": through,
            "loaded_rows": str(edited_index),
            "pager_has_more": "false",
        },
        headers=_HTMX,
    )
    assert saved.status_code == 200
    assert b"2 matching subtitles" in saved.data
    assert f'id="subtitle-{edited_index}"'.encode() not in saved.data
    if swap is None:
        assert new_card not in saved.data
        assert b'aria-label="Load more blocks"' in saved.data
        next_page = client.get(
            f"/?status=spacing&after={through}",
            headers={**_HTMX, "HX-Target": "load-more"},
        )
        assert new_card in next_page.data
    else:
        assert new_card in saved.data
        assert b'hx-swap-oob="' + swap + b'"' in saved.data
        assert b'id="load-more"' not in saved.data


@mark.parametrize("other_width", [10, 12], ids=["exact", "within-tolerance"])
def test_character_approval_advances_then_reuses_learned_dimensions(
    tmp_path: Path, monkeypatch: MonkeyPatch, other_width: int
):
    """Verify a box approval advances one row and can resolve related rows.

    Arguments:
        tmp_path: isolated image and validation data
        monkeypatch: deterministic bbox detection
        other_width: width of the same character in the second subtitle
    """
    images_path = make_two_image_ocr_html_dir(tmp_path, text_1="AB", text_2="A")

    def character_boxes(image: Image.Image) -> list[Bbox]:
        """Return two boxes for AB and one matching box for A.

        Arguments:
            image: fixture image identifying its subtitle by width
        Returns:
            detected bounding boxes for that subtitle
        """
        if image.width == 2:
            return [Bbox(0, 10, 0, 20), Bbox(20, 30, 0, 20)]
        return [Bbox(0, other_width, 0, 20)]

    monkeypatch.setattr(
        "scinoephile.web.ocr_validation.session.get_bboxes", character_boxes
    )
    session = _session(images_path, tmp_path)
    client = create_app(session).test_client()
    page = client.get("/?status=character")
    assert b'aria-label="Character review"' in page.data
    assert b">Characters need review</p>" in page.data
    assert b'id="sub-2"' in page.data

    approved = client.post(
        "/subtitles/0/concern/char?status=character",
        data={**_form_values(page.data), "action": "accept"},
        headers=_HTMX,
    )
    assert approved.status_code == 200
    assert b"<strong>B</strong>" in approved.data
    assert b'x="20"' in approved.data
    assert b'id="preview-0"' in approved.data
    assert b'hx-swap-oob="outerHTML"' in approved.data
    assert b"data-ocr-related" in approved.data
    related = approved.data.split(b'id="validation-1"', 1)[1].split(b"</div>", 1)[0]
    assert b'data-visible="false"' in related
    assert b"1 of 2 validated" in approved.data

    stale = client.post(
        "/subtitles/1/concern/char?status=character",
        data={
            **_form_values(page.data.split(b'id="subtitle-1"', 1)[1]),
            "action": "accept",
        },
        headers=_HTMX,
    )
    assert stale.status_code == 409
    assert b'id="validation-1"' in stale.data
    assert b'data-visible="false"' in stale.data

    filtered = client.get("/?status=character", headers=_HTMX)
    assert b'id="sub-1"' in filtered.data
    assert b'id="sub-2"' not in filtered.data


def test_one_box_for_two_hanzi(tmp_path: Path, monkeypatch: MonkeyPatch):
    """Show pinyin and Cantonese Yale as the selected character group changes.

    Arguments:
        tmp_path: isolated subtitle and training data
        monkeypatch: deterministic box detection
    """
    images_path = make_ocr_html_dir(tmp_path, text="既然")
    patch_ocr_validation_bboxes(monkeypatch, [Bbox(0, 82, 0, 44)])
    client = create_app(_session(images_path, tmp_path)).test_client()
    endpoint = "/subtitles/0/concern/char"
    page = client.get("/")
    assert "<strong>既</strong>" in page.text
    assert "<small>jì</small>" in page.text
    assert "<small>gei</small>" in page.text

    preview = client.post(
        endpoint, data={**_form_values(page.data), "action": "add-char"}, headers=_HTMX
    )
    assert preview.status_code == 200
    assert "<strong>既然</strong>" in preview.text
    assert "<small>jì rán</small>" in preview.text
    assert "<small>geiyìhn</small>" in preview.text

    restored = client.post(
        endpoint,
        data={**_form_values(preview.data), "action": "remove-char"},
        headers=_HTMX,
    )
    assert restored.status_code == 200
    assert "<small>jì</small>" in restored.text
    assert "<small>gei</small>" in restored.text


def test_one_box_for_two_letters(tmp_path: Path, monkeypatch: MonkeyPatch):
    """Preview a shared box and save only the group on explicit approval.

    Arguments:
        tmp_path: isolated subtitle and training data
        monkeypatch: deterministic box detection
    """
    images_path = make_ocr_html_dir(tmp_path, text="ry C")
    patch_ocr_validation_bboxes(monkeypatch, [Bbox(0, 42, 0, 44), Bbox(61, 92, 0, 44)])
    session = _session(images_path, tmp_path)
    session.manager.char_dims_by_n[1]["C"] = {(31, 44)}
    client = create_app(session).test_client()
    endpoint = "/subtitles/0/concern/char"
    first = _form_values(client.get("/").data)
    preview = client.post(endpoint, data={**first, "action": "add-char"}, headers=_HTMX)
    assert preview.status_code == 200
    assert b"<strong>ry</strong>" in preview.data
    assert b"<small>" not in preview.data
    assert b'aria-label="Remove character"' in preview.data
    assert session.subtitle_row(0).boxes == (Bbox(0, 42, 0, 44),)
    assert session.manager.char_grp_dims_by_n == {}
    stale = client.post(endpoint, data={**first, "action": "accept"}, headers=_HTMX)
    assert stale.status_code == 409
    values = _form_values(preview.data)
    for action in ("add-char", "expand"):
        response = client.post(endpoint, data={**values, "action": action})
        assert response.status_code == 400
    assert not (tmp_path / "validation/char_grp_dims.csv").exists()

    accepted = client.post(endpoint, data={**values, "action": "accept"})
    assert accepted.status_code == 303
    assert (tmp_path / "validation/char_grp_dims.csv").read_text(encoding="utf-8") == (
        "ry,42,44\n"
    )
    assert "r" not in session.manager.char_dims_by_n[1]
    assert session.subtitle_row(0).status == "spacing"
    reopened = OcrValidationSession.from_dir_path(
        images_path, validation_data_dir_path=tmp_path / "validation"
    )
    assert reopened.manager.char_grp_dims_by_n[2]["ry"] == {(42, 44)}
    reopened.manager.char_dims_by_n[1]["C"] = {(31, 44)}
    reopened.manager.char_pair_gaps = {}
    assert reopened.subtitle_row(0).concern == session.subtitle_row(0).concern


@mark.parametrize(("left", "right"), [("ry", "a"), ("y", "ab"), ("rry", "ab")])
def test_spacing_labels_show_complete_boxes(
    tmp_path: Path, monkeypatch: MonkeyPatch, left: str, right: str
):
    """Label grouped boxes and train only the characters facing the gap.

    Arguments:
        tmp_path: isolated subtitle and training data
        monkeypatch: deterministic box measurements
        left: text in the first box
        right: text in the second box
    """
    images_path = make_ocr_html_dir(tmp_path, text=f"{left} {right}")
    patch_ocr_validation_bboxes(monkeypatch, [Bbox(0, 42, 0, 44), Bbox(60, 90, 0, 32)])
    session = _session(images_path, tmp_path)
    for label, dims in ((left, (42, 44)), (right, (30, 32))):
        if len(label) == 1:
            session.manager.char_dims_by_n[1][label] = {dims}
        else:
            session.manager.update_char_grp_dims(label, dims)
    client = create_app(session).test_client()
    page = client.get("/?status=spacing")
    html = page.get_data(as_text=True)
    assert f'class="number-line-start" aria-hidden="true">{left}</span>' in html
    assert f'class="number-line-end" aria-hidden="true">{right}</span>' in html
    assert f'alt="Gap of 18 pixels between “{left}” and “{right}”"' in html
    response = client.post(
        "/subtitles/0/concern/gap?status=spacing",
        data={**_form_values(page.data), "action": "space"},
        headers=_HTMX,
    )
    assert response.status_code == 200
    assert session.manager.char_pair_gaps == {("y", "a"): (8, 18, 90, 200)}
    assert load_html_entries(images_path)[0].text == f"{left} {right}"


def test_character_selection_survives_paging_and_rejects_stale_approval(
    tmp_path: Path, monkeypatch: MonkeyPatch
):
    """Preserve selection while filtering and reject a decision for an older selection.

    Arguments:
        tmp_path: isolated image and validation data
        monkeypatch: deterministic bbox detection
    """
    images_path = make_ocr_html_dir(tmp_path, text="A")
    patch_ocr_validation_bboxes(monkeypatch, [Bbox(0, 5, 0, 20), Bbox(5, 10, 0, 20)])
    session = _session(images_path, tmp_path)
    session.manager.char_dims_by_n[2]["A"] = {
        (10, 20, 3, 5, 20),
        (20, 30, 6, 8, 22),
        (5, 20, 4, 5, 20),
    }
    client = create_app(session).test_client()
    first_page = client.get("/")
    initial = _form_values(first_page.data)
    endpoint = "/subtitles/0/concern/char"
    expanded = client.post(
        endpoint, data={**initial, "action": "expand"}, headers=_HTMX
    )
    assert expanded.status_code == 200
    gap_label = b'alt="Gap between boxes 1 and 2: 0 pixels"'
    assert expanded.data.index(b"Box 1 size map") < expanded.data.index(gap_label)
    assert expanded.data.index(gap_label) < expanded.data.index(b"Box 2 size map")
    assert b'<source media="(prefers-color-scheme: dark)"' in expanded.data
    maps = findall(rb'src="data:image/png;base64,([^"]+)"', expanded.data)
    assert len(maps) == 3
    with (
        Image.open(BytesIO(b64decode(maps[0]))) as first,
        Image.open(BytesIO(b64decode(maps[1]))) as gap_image,
        Image.open(BytesIO(b64decode(maps[2]))) as second,
    ):
        assert gap_image.size == (10, 1)
        assert gap_image.getpixel((0, 0)) == (255, 0, 0)
        assert gap_image.getpixel((1, 0)) == (0, 255, 0)
        assert gap_image.getpixel((3, 0)) == (0, 128, 255)
        assert gap_image.getpixel((9, 0)) == (0, 0, 0)
        # The two square crops start at (1, 14) and (1, 16) in measurement space.
        assert first.size == (24, 24)
        assert second.size == (12, 12)
        assert first.getpixel((9, 6)) == (0, 128, 255)
        assert first.getpixel((11, 8)) == (0, 255, 0)
        assert first.getpixel((12, 8)) == (0, 0, 0)
        assert first.getpixel((19, 16)) == (0, 128, 255)
        assert first.getpixel((18, 15)) == (0, 255, 0)
        assert second.getpixel((5, 3)) == (0, 255, 0)
        assert first.getpixel((4, 6)) == second.getpixel((4, 4)) == (255, 0, 0)

    filtered = client.get("/?status=character&q=1", headers=_HTMX)
    assert gap_label in filtered.data
    assert not (tmp_path / "validation/char_dims_2.csv").exists()

    stale = client.post(endpoint, data={**initial, "action": "accept"}, headers=_HTMX)
    assert stale.status_code == 409
    assert b"The concern changed. Review the updated subtitle." in stale.data

    approved = client.post(
        endpoint, data={**_form_values(filtered.data), "action": "accept"}
    )
    assert approved.status_code == 303
    assert client.get(approved.location).status_code == 200
    assert (tmp_path / "validation/char_dims_2.csv").read_text(encoding="utf-8") == (
        "A,5,20,0,5,20\n"
    )


def test_editors_on_separate_ports_keep_both_sessions(
    tmp_path: Path, monkeypatch: MonkeyPatch
):
    """Save in both editors after opening them with one browser cookie jar.

    Arguments:
        tmp_path: isolated track data for both editors
        monkeypatch: deterministic bbox detection
    """
    patch_ocr_validation_bboxes(monkeypatch, [Bbox(0, 10, 0, 20)])
    editors = []
    for port in (5131, 5132):
        track_path = tmp_path / str(port)
        track_path.mkdir()
        images_path = make_ocr_html_dir(track_path, text="A")
        editors.append((create_app(_session(images_path, track_path)), images_path))

    client = editors[0][0].test_client()
    forms = []
    for port, (app, _) in zip((5131, 5132), editors, strict=True):
        client.application = app
        url = f"http://127.0.0.1:{port}"
        forms.append((url, _form_values(client.get("/", base_url=url).data)))

    for (app, images_path), (url, form) in zip(editors, forms, strict=True):
        client.application = app
        response = client.post(
            "/subtitles/0/text", base_url=url, data={**form, "text": "B"}
        )
        assert response.status_code == 303
        assert load_html_entries(images_path)[0].text == "B"


def test_filters_and_pages_include_automatically_validated_rows(
    tmp_path: Path, monkeypatch: MonkeyPatch
):
    """Verify the default queue, All subtitles, text search, and page cursors.

    Arguments:
        tmp_path: isolated image and validation data
        monkeypatch: deterministic bbox detection
    """
    images_path = make_ocr_html_dir(tmp_path, text="A")
    index_path = images_path / "index.html"
    original = index_path.read_text(encoding="utf-8")
    line = next(line for line in original.splitlines() if line.startswith("#1:"))
    rows = []
    for number in range(1, 13):
        start = 1 + 7 * ((number - 1) // 2) + (number - 1) % 2
        rows.append(
            line.replace("#1:1,000->2,000", f"#{number}:{start},000->{start + 1},000")
        )
    index_path.write_text(original.replace(line, "\n".join(rows)), encoding="utf-8")
    patch_ocr_validation_bboxes(monkeypatch, [Bbox(0, 10, 0, 20)])
    session = _session(images_path, tmp_path)
    session.manager.char_dims_by_n[1]["A"] = {(10, 20)}
    client = create_app(session).test_client()

    review = client.get("/")
    assert b"No subtitles match these filters." in review.data
    assert b"12 of 12 validated" in review.data
    assert b'id="sub-1"' not in review.data
    first = client.get("/?status=all")
    assert b'id="block-1" class="subtitle-block"' in first.data
    assert b'id="sub-1"' in first.data
    assert b'id="sub-10"' in first.data
    assert b'id="sub-11"' not in first.data
    assert b'aria-label="Load more blocks"' in first.data
    next_page = client.get(
        "/?status=all&after=5", headers={**_HTMX, "HX-Target": "load-more"}
    )
    assert b'id="sub-10"' not in next_page.data
    assert b'id="sub-11"' in next_page.data
    assert b'id="sub-12"' in next_page.data
    assert b'aria-label="Load more blocks"' not in next_page.data
    assert b"<!DOCTYPE html>" not in next_page.data
    history = client.get(
        "/?status=all&after=5", headers={**_HTMX, "HX-History-Restore-Request": "true"}
    )
    assert b"<!DOCTYPE html>" in history.data
    assert b'id="sub-1"' in history.data
    assert b'id="sub-12"' in history.data
    found = client.get("/", query_string={"status": "all", "q": " BLOCK #6 "})
    assert b'id="sub-11"' in found.data
    assert b'id="sub-12"' in found.data
    assert b'id="sub-10"' not in found.data
    assert b"2 matching" in found.data


def test_native_text_save_preserves_the_filter_after_validation(
    tmp_path: Path, monkeypatch: MonkeyPatch
):
    """Keep the active filter when a saved subtitle leaves the review queue.

    Arguments:
        tmp_path: isolated images and validation output
        monkeypatch: deterministic bbox detection
    """
    images_path = make_ocr_html_dir(tmp_path, text="A")
    patch_ocr_validation_bboxes(monkeypatch, [Bbox(0, 10, 0, 20)])
    session = _session(images_path, tmp_path)
    session.manager.char_dims_by_n[1]["B"] = {(10, 20)}
    client = create_app(session).test_client()
    page = client.get("/?status=character")
    saved = client.post(
        "/subtitles/0/text?status=character",
        data={**_form_values(page.data), "text": "B"},
    )
    assert saved.status_code == 303
    assert saved.location == "/?status=character&q="
    assert b"No subtitles match these filters." in client.get(saved.location).data
    all_subtitles = client.get("/?status=all").data
    assert b"\nB</textarea>" in all_subtitles
    assert b">Validated</p>" in all_subtitles


def test_ocr_page_serves_shared_assets_and_original_preview(tmp_path: Path):
    """Serve the shared shell and keep source pixels separate from SVG boxes.

    Arguments:
        tmp_path: isolated image and validation data
    """
    images_path = make_ocr_html_dir(tmp_path, text="A")
    client = create_app(
        _session(images_path, tmp_path), title="Film & Track"
    ).test_client()
    page = client.get("/?status=all")
    assert search(rb"<title>\s*Film &amp; Track\s*</title>", page.data)
    assert b"<h1>Film &amp; Track</h1>" in page.data
    assert b"<h1>Film &amp; Track</h1>" in client.get("/", headers=_HTMX).data
    assert b"/static/editor.css" in page.data
    assert b"/static/editor.js" in page.data
    assert b"/static/htmx.min.js" in page.data
    assert b"/ocr-validation-assets/ocr-validation.css" in page.data
    assert b"/ocr-validation-assets/ocr-validation.js" in page.data
    for asset in (
        "/static/editor.css",
        "/static/editor.js",
        "/static/icons/sync.svg",
        "/static/htmx.min.js",
        "/ocr-validation-assets/ocr-validation.css",
        "/ocr-validation-assets/ocr-validation.js",
    ):
        assert client.get(asset).status_code == 200

    preview = client.get("/subtitles/0/image.png")
    assert preview.mimetype == "image/png"
    with Image.open(BytesIO(preview.data)) as rendered:
        with Image.open(images_path / "0001.png") as source:
            assert rendered.tobytes() == source.tobytes()
    assert client.get("/subtitles/1/image.png").status_code == 404


def test_opening_editor_saves_output_without_edits(tmp_path: Path):
    """Verify startup exports the SRT before serving the editor.

    Arguments:
        tmp_path: isolated image and validation data
    """
    images_path = make_ocr_html_dir(tmp_path, text="A")
    session = _session(images_path, tmp_path)
    session.prepare()
    assert "A" in (tmp_path / "validated.srt").read_text(encoding="utf-8")
    page = create_app(session).test_client().get("/")
    assert page.status_code == 200
    assert b"Exit Validation" not in page.data


@mark.parametrize(
    ("boxes", "status", "message"),
    [
        ([Bbox(0, 10, 0, 20)], "boxes", b"Ran out of bboxes"),
        ([Bbox(0, 10, 0, 20), Bbox(0, 10, 24, 44)], "spacing", b"expected"),
    ],
)
def test_review_filters_distinguish_missing_boxes_and_line_breaks(
    tmp_path: Path,
    monkeypatch: MonkeyPatch,
    boxes: list[Bbox],
    status: str,
    message: bytes,
):
    """Keep box count and line break errors in their respective review queues.

    Arguments:
        tmp_path: isolated image and validation data
        monkeypatch: deterministic bbox detection
        boxes: detected bounding boxes
        status: filter that includes the concern
        message: message shown for the concern
    """
    images_path = make_ocr_html_dir(tmp_path, text="AB")
    patch_ocr_validation_bboxes(monkeypatch, boxes)
    client = create_app(prepared_gap_session(images_path, tmp_path)).test_client()

    assert message in client.get(f"/?status={status}").data
    for other_status in {"boxes", "character", "spacing"} - {status}:
        assert b'id="sub-1"' not in client.get(f"/?status={other_status}").data
    assert b'id="sub-1"' in client.get("/?status=needs-review").data


@mark.parametrize(
    ("gap", "labels", "cutoffs"),
    [
        (4, ("Auto adjacent <span>2 → 4", "Auto space <span>5 → 4"), (2, 4, 12, 20)),
        (15, ("Auto space <span>12 → 15", "Auto tab <span>19 → 15"), (2, 6, 15, 20)),
    ],
)
def test_spacing_choice_updates_text_and_hides_resolved_concern(
    tmp_path: Path,
    monkeypatch: MonkeyPatch,
    gap: int,
    labels: tuple[str, str],
    cutoffs: tuple[int, int, int, int],
):
    """Preview the boundary changes and expand automatic spacing to the selected gap.

    Arguments:
        tmp_path: isolated image and validation data
        monkeypatch: deterministic bbox detection
        gap: measured gap in pixels
        labels: expected labels for the two gap choices
        cutoffs: expected cutoffs after choosing automatic space
    """
    images_path = make_ocr_html_dir(tmp_path, text="AB")
    patch_ocr_validation_bboxes(
        monkeypatch, [Bbox(0, 10, 0, 20), Bbox(10 + gap, 20 + gap, 0, 20)]
    )
    session = prepared_gap_session(images_path, tmp_path)
    client = create_app(session).test_client()
    page = client.get("/?status=spacing")
    assert b"<table" not in page.data
    assert b"Check spacing" not in page.data
    assert b">Spacing needs review</p>" in page.data
    assert b'id="sub-1"' not in client.get("/?status=character").data
    page_text = page.get_data(as_text=True)
    assert f'alt="Gap of {gap} pixels between “A” and “B”"' in page_text
    assert b'aria-describedby="spacing-key-0"' in page.data
    assert f'style="--column: {gap + 0.5}">{gap} px' in page_text
    (scale,) = findall(rb'src="data:image/png;base64,([^"]+)"', page.data)
    with Image.open(BytesIO(b64decode(scale))) as image:
        assert image.size == (200, 1)
        assert image.getpixel((2, 0)) == (117, 131, 149)
        assert image.getpixel((3, 0)) == image.getpixel((5, 0)) == (173, 112, 0)
        assert image.getpixel((6, 0)) == (53, 106, 195)
        assert image.getpixel((13, 0)) == (175, 80, 65)
        assert image.getpixel((20, 0)) == (38, 119, 99)
    legend = page_text.split('id="spacing-key-0">', 1)[1]
    after_legend = legend.split("</ul>", 1)[1]
    for label in labels:
        assert label in after_legend

    response = client.post(
        "/subtitles/0/concern/gap?status=spacing",
        data={**_form_values(page.data), "action": "space"},
        headers=_HTMX,
    )
    assert response.status_code == 200
    assert b'data-visible="false"' in response.data
    assert b"1 of 1 validated" in response.data
    assert b">Validated</p>" in response.data
    assert load_html_entries(images_path)[0].text == "A B"
    assert session.manager.char_pair_gaps[("A", "B")] == cutoffs


def test_spacing_rejects_stale_approval_after_learning_on_another_row(
    tmp_path: Path, monkeypatch: MonkeyPatch
):
    """Reject a spacing choice when another subtitle already decided its range.

    Arguments:
        tmp_path: isolated images and validation output
        monkeypatch: deterministic bbox detection
    """
    images_path = make_two_image_ocr_html_dir(tmp_path, text_1="AB", text_2="AB")

    def gap_boxes(image: Image.Image) -> list[Bbox]:
        """Return a pair with a 4 px or 5 px gap according to the fixture image width.

        Arguments:
            image: first or second subtitle image
        Returns:
            pair of bounding boxes
        """
        offset = image.width + 12
        return [Bbox(0, 10, 0, 20), Bbox(offset, offset + 10, 0, 20)]

    monkeypatch.setattr("scinoephile.web.ocr_validation.session.get_bboxes", gap_boxes)
    session = prepared_gap_session(images_path, tmp_path, cutoffs=(2, 8, 12, 20))
    client = create_app(session).test_client()
    page = client.get("/?status=spacing").data
    first = _form_values(page.split(b'id="subtitle-0"', 1)[1])
    second = _form_values(page.split(b'id="subtitle-1"', 1)[1])
    learned = client.post(
        "/subtitles/1/concern/gap?status=spacing",
        data={**second, "action": "adjacent"},
        headers=_HTMX,
    )
    stale = client.post(
        "/subtitles/0/concern/gap?status=spacing",
        data={**first, "action": "space"},
        headers=_HTMX,
    )
    assert learned.status_code == 200
    assert stale.status_code == 409
    assert b'id="validation-0"' in stale.data
    assert b'data-visible="false"' in stale.data
    assert session.manager.char_pair_gaps[("A", "B")] == (5, 8, 12, 20)
    assert [entry.text for entry in load_html_entries(images_path)] == ["AB", "AB"]


def test_startup_rechecks_earlier_rows_with_newly_learned_dimensions(
    tmp_path: Path, monkeypatch: MonkeyPatch
):
    """Resolve a row made eligible by a later row in the startup scan.

    Arguments:
        tmp_path: isolated images and validation output
        monkeypatch: deterministic bbox detection
    """
    images_path = make_two_image_ocr_html_dir(tmp_path, text_1="A", text_2="A")
    monkeypatch.setattr(
        "scinoephile.web.ocr_validation.session.get_bboxes",
        lambda image: [Bbox(0, 18 - 2 * image.width, 0, 20)],
    )
    session = _session(images_path, tmp_path)
    session.manager.char_dims_by_n[1]["A"] = {(10, 20)}
    session.prepare()
    client = create_app(session).test_client()

    assert session.manager.char_dims_by_n[1]["A"] == {(10, 20), (12, 20), (14, 20)}
    assert b"2 of 2 validated" in client.get("/?status=character").data
    assert b'id="subtitle-0"' not in client.get("/?status=character").data


@mark.parametrize("initially_validated", [False, True], ids=["blocked", "validated"])
def test_new_box_shape_rechecks_an_earlier_box_assignment(
    tmp_path: Path, monkeypatch: MonkeyPatch, initially_validated: bool
):
    """Recheck an earlier subtitle when a learned shape changes its grouping.

    Arguments:
        tmp_path: isolated image and validation data
        monkeypatch: deterministic bbox detection
        initially_validated: whether the first subtitle is valid before learning
    """
    text = "A"
    if not initially_validated:
        text = "AB"
    images_path = make_two_image_ocr_html_dir(tmp_path, text_1=text, text_2="A")
    detected = []

    def boxes(image: Image.Image) -> list[Bbox]:
        """Return two boxes for the earlier subtitle and one for the later one.

        Arguments:
            image: fixture image identifying the subtitle by width
        Returns:
            measured boxes before grouping
        """
        detected.append(image.width)
        first = Bbox(0, 10, 0, 20)
        if image.width == 2:
            return [first, Bbox(20, 30, 0, 20)]
        return [first]

    monkeypatch.setattr("scinoephile.web.ocr_validation.session.get_bboxes", boxes)
    session = _session(images_path, tmp_path)
    session.manager.char_dims_by_n[2]["A"] = {(10, 20, 10, 10, 20)}
    session.manager.char_dims_by_n[1]["B"] = {(10, 20)}
    session.manager.char_pair_gaps[("A", "B")] = (2, 8, 90, 200)
    client = create_app(session).test_client()
    page = client.get("/?status=all").data
    before = b"1 of 2 validated"
    after = b"1 leftover bboxes"
    if not initially_validated:
        before = b"Ran out of bboxes"
        after = b"2 of 2 validated"
    assert before in page

    approved = client.post(
        "/subtitles/1/concern/char?status=all",
        data={
            **_form_values(page.split(b'id="subtitle-1"', 1)[1]),
            "action": "accept",
            "loaded_rows": "0,1",
            "through": 1,
        },
        headers=_HTMX,
    )
    assert approved.status_code == 200
    assert b'id="validation-0"' in approved.data
    assert after in approved.data
    assert after in client.get("/?status=all").data
    assert detected == [2, 3]


def test_text_edit_persists_newline_and_rejects_old_concern(
    tmp_path: Path, monkeypatch: MonkeyPatch
):
    """Persist a multiline edit and prevent approval of the concern it replaced.

    Arguments:
        tmp_path: isolated image and validation data
        monkeypatch: deterministic bbox detection
    """
    images_path = make_ocr_html_dir(tmp_path, text="AB")
    patch_ocr_validation_bboxes(monkeypatch, [Bbox(0, 10, 0, 20), Bbox(0, 10, 24, 44)])
    session = _session(images_path, tmp_path)
    client = create_app(session).test_client()
    page = client.get("/")
    original = _form_values(page.data)
    saved = client.post(
        "/subtitles/0/text", data={**original, "text": "C\r\nB"}, headers=_HTMX
    )
    assert saved.status_code == 200
    assert b"<strong>C</strong>" in saved.data
    assert load_html_entries(images_path)[0].text == "C\\NB"
    assert "C\nB" in (tmp_path / "validated.srt").read_text(encoding="utf-8")

    stale = client.post(
        "/subtitles/0/concern/char",
        data={**original, "action": "accept"},
        headers=_HTMX,
    )
    assert stale.status_code == 409
    assert not (tmp_path / "validation/char_dims_1.csv").exists()

    assert (
        client.post(
            "/subtitles/0/text", data={**original, "text": "stale"}, headers=_HTMX
        ).status_code
        == 409
    )
    assert load_html_entries(images_path)[0].text == "C\\NB"


def test_spacing_history_restores_related_rows_and_files(
    tmp_path: Path, monkeypatch: MonkeyPatch
):
    """Undo a spacing mistake, redo it and branch to a corrected decision.

    Arguments:
        tmp_path: isolated image and validation data
        monkeypatch: deterministic gap measurement
    """
    images_path = make_two_image_ocr_html_dir(tmp_path, text_1="甲 乙", text_2="甲 乙")
    patch_ocr_validation_bboxes(monkeypatch, [Bbox(0, 10, 0, 20), Bbox(87, 97, 0, 20)])
    session = _session(images_path, tmp_path)
    manager = session.manager
    manager.char_dims_by_n[1].update({"甲": {(10, 20)}, "乙": {(10, 20)}})
    pair = ("甲", "乙")
    manager.char_pair_gaps[pair] = (25, 88, 90, 200)
    client = create_app(session).test_client()
    page = client.get("/?status=spacing").data
    assert page.index(b"undo.svg") < page.index(b"redo.svg") < page.index(b"Font size")
    form = _form_values(page)
    gap = "/subtitles/0/concern/gap?status=spacing"
    history = "/history?status=spacing"
    response = client.post(gap, data={**form, "action": "adjacent"}, headers=_HTMX)
    assert response.status_code == 200
    assert b"Undo edit to subtitle 1" in response.data
    assert b"0 matching subtitles" in response.data
    assert manager.char_pair_gaps[pair] == (77, 88, 90, 200)
    assert [s.text for s in load_html_entries(images_path)] == ["甲乙"] * 2
    gaps_path = tmp_path / "validation/char_pair_gaps.csv"
    output_path = tmp_path / "validated.srt"
    saved = (gaps_path.read_bytes(), output_path.read_bytes())
    undo = {"csrf": form["csrf"], "history_version": "1", "action": "undo"}
    restored = client.post(history, data=undo, headers=_HTMX)
    assert restored.status_code == 200
    assert b"2 matching subtitles" in restored.data
    assert b'data-restored-subtitle="1"' in restored.data
    assert b"Redo edit to subtitle 1" in restored.data
    assert manager.char_pair_gaps[pair] == (25, 88, 90, 200)
    assert pair not in manager.user_char_pair_gaps
    assert not gaps_path.read_bytes()
    assert output_path.read_text(encoding="utf-8").count("甲 乙") == 2
    assert [s.text for s in load_html_entries(images_path)] == ["甲 乙"] * 2
    assert client.post(history, data=undo).status_code == 409
    redo = {**undo, "action": "redo", "history_version": "2"}
    assert client.post(history, data=redo).status_code == 303
    assert (gaps_path.read_bytes(), output_path.read_bytes()) == saved
    assert (
        client.post(history, data={**undo, "history_version": "3"}).status_code == 303
    )
    assert client.post(gap, data={**form, "action": "space"}).status_code == 303
    assert manager.char_pair_gaps[pair] == (25, 77, 90, 200)
    assert [s.text for s in load_html_entries(images_path)] == ["甲　乙"] * 2
    assert session.redo_number is None
    assert (
        client.post(history, data={**redo, "history_version": "5"}).status_code == 400
    )


@mark.parametrize("dev", [False, True])
@mark.parametrize("shared", [False, True])
def test_character_history_restores_box_selection(
    tmp_path: Path, monkeypatch: MonkeyPatch, shared: bool, dev: bool
):
    """Undo and redo both kinds of learned dimensions, retaining the preview.

    Arguments:
        tmp_path: isolated validation data
        monkeypatch: deterministic boxes
        shared: whether two letters share one box
        dev: whether to use an isolated stand-in for packaged training data
    """
    text = "X"
    name = "char_dims_1.csv"
    if shared:
        text = "XY"
        name = "char_grp_dims.csv"
    images_path = make_ocr_html_dir(tmp_path, text=text)
    patch_ocr_validation_bboxes(monkeypatch, [Bbox(0, 42, 0, 44)])
    session = _session(images_path, tmp_path)
    data_dir_path = tmp_path / "validation"
    if dev:
        data_dir_path = tmp_path / "data/ocr"
        data_dir_path.mkdir(parents=True)
        monkeypatch.setattr(
            "scinoephile.image.ocr.validation.validation_manager.package_root", tmp_path
        )
        session.manager.dev = True
    client = create_app(session).test_client()
    url = "/subtitles/0/concern/char"
    form = _form_values(client.get("/").data)
    if shared:
        preview = client.post(url, data={**form, "action": "add-char"}, headers=_HTMX)
        form = _form_values(preview.data)
        assert session.undo_number is None
    assert client.post(url, data={**form, "action": "accept"}).status_code == 303
    path = data_dir_path / name
    assert path.read_text(encoding="utf-8") == f"{text},42,44\n"
    assert session.subtitle_row(0).status == "done"
    session.restore_edit(action="undo")
    assert session.subtitle_row(0).version == form["version"]
    assert not path.read_bytes()
    session.restore_edit(action="redo")
    assert session.subtitle_row(0).status == "done"
    assert path.read_text(encoding="utf-8") == f"{text},42,44\n"


def test_text_history_with_multiple_edits(tmp_path: Path):
    """Check successive text saves, undos, and redos.

    Arguments:
        tmp_path: isolated image and validation data
    """
    images_path = make_ocr_html_dir(tmp_path, text="A")
    session = _session(images_path, tmp_path)
    client = create_app(session).test_client()
    for text in ("B", "C"):
        fields = _form_values(client.get("/?status=all").data)
        response = client.post("/subtitles/0/text", data={**fields, "text": text})
        assert response.status_code == 303
    for action, expected in (
        ("undo", "B"),
        ("undo", "A"),
        ("redo", "B"),
        ("redo", "C"),
    ):
        session.restore_edit(action=action)
        assert session.subtitle_row(0).text == expected
        assert load_html_entries(images_path)[0].text == expected


def test_italic_edit_persists_visible_letters(tmp_path: Path, monkeypatch: MonkeyPatch):
    """Only letters enter the field and box review, and edits retain styling.

    Arguments:
        tmp_path: isolated image, training and subtitle files
        monkeypatch: deterministic boxes
    """
    images = make_ocr_html_dir(tmp_path, text=r"{\i1}Sun{\i0}")
    patch_ocr_validation_bboxes(monkeypatch, [Bbox(0, 42, 0, 44)])
    session = _session(images, tmp_path)
    client = create_app(session).test_client()
    page = client.get("/")
    assert b"<strong>S</strong>" in page.data
    assert b'class="ocr-italic"' in page.data
    assert b"\nSun</textarea>" in page.data
    assert b"{\\i" not in page.data
    assert b"Sun</textarea>" not in client.get(r"/?q=%5Ci1").data
    form = _form_values(page.data)
    result = client.post(
        "/subtitles/0/text", data={**form, "text": "Sunset\r\nMoon"}, headers=_HTMX
    )
    assert result.status_code == 200
    assert b"data-italic" in result.data
    assert b"{\\i" not in result.data
    assert load_html_entries(images)[0].text == r"{\i1}Sunset\NMoon{\i0}"
    assert session.subtitle_row(0).editable_text == "Sunset\nMoon"
    assert "<i>Sunset\nMoon</i>" in (tmp_path / "validated.srt").read_text(
        encoding="utf-8"
    )
    session.restore_edit(action="undo")
    assert session.subtitle_row(0).text == r"{\i1}Sun{\i0}"
    session.restore_edit(action="redo")
    assert session.subtitle_row(0).ocr_text.all_italic


@mark.parametrize(
    ("original", "spaced"),
    [
        (r"{\i1}AB{\i0}", r"{\i1}A B{\i0}"),
        (r"{\i1}A{\i0}B", r"{\i1}A{\i0} B"),
        (r"A{\i1}B{\i0}", r"A {\i1}B{\i0}"),
    ],
)
def test_italic_gap_labels_and_spacing(
    tmp_path: Path, monkeypatch: MonkeyPatch, original: str, spaced: str
):
    """Measure the real pair and preserve the style on both sides of a gap.

    Arguments:
        tmp_path: isolated validation files
        monkeypatch: deterministic boxes
        original: styled text without a space
        spaced: expected styled text after inserting a space
    """
    images = make_ocr_html_dir(tmp_path, text=original)
    patch_ocr_validation_bboxes(monkeypatch, [Bbox(0, 10, 0, 20), Bbox(14, 24, 0, 20)])
    session = prepared_gap_session(images, tmp_path)
    client = create_app(session).test_client()
    page = client.get("/")
    assert session.subtitle_row(0).spacing_labels == ("A", "B")
    assert b"\nAB</textarea>" in page.data
    assert b"{\\i" not in page.data
    if not get_ocr_text(original).all_italic:
        assert b"data-runs=" in page.data
    result = client.post(
        "/subtitles/0/concern/gap",
        data={**_form_values(page.data), "action": "space"},
        headers=_HTMX,
    )
    assert result.status_code == 200
    assert load_html_entries(images)[0].text == spaced
    assert session.subtitle_row(0).editable_text == "A B"
    assert set(session.manager.user_char_pair_gaps) == {("A", "B")}


def test_italic_runs_survive_edits():
    """Preserve partial italics, line boundaries and literal punctuation."""
    source = get_ocr_text(r"Read <i>thiz</i> {x}\N3 < 5")
    assert source.plain == "Read thiz {x}\n3 < 5"
    assert source.edited("Read this {x}\n3 < 5") == r"Read {\i1}this{\i0} {x}\N3 < 5"
    assert get_ocr_text(r"{\i1}One{\i0}\N{\i1}two{\i0}").all_italic


def _form_values(html: bytes) -> dict[str, str]:
    """Read the first rendered mutation form's security and revision fields.

    Arguments:
        html: OCR document or concern fragment
    Returns:
        CSRF token and subtitle version
    """
    values = {}
    for name in ("csrf", "version"):
        match = search(rf'name="{name}"\s+value="([^"]+)"', html.decode())
        assert match is not None, name
        values[name] = match[1]
    return values


def _session(images_path: Path, tmp_path: Path) -> OcrValidationSession:
    """Load an OCR session with isolated output and no preapproved dimensions.

    Arguments:
        images_path: subtitle image directory
        tmp_path: directory for new validation data and output
    Returns:
        isolated validation session
    """
    session = OcrValidationSession.from_dir_path(
        images_path,
        validation_data_dir_path=tmp_path / "validation",
        outfile_path=tmp_path / "validated.srt",
    )
    clear_validation_data(session)
    return session
