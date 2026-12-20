"""One page-geometry model for every coordinate the PDF tools accept.

``pdf_open`` reports each page's visible area (CropBox clipped to MediaBox)
with its origin, and add_text, add_field and signature placements are all
checked against that same area. Overlays keep the target page's own box, so
nothing drawn on a page whose box does not start at (0, 0) is clipped.
"""

import io

import pypdfium2 as pdfium
import pytest
from pypdf import PdfReader, PdfWriter
from pypdf.generic import NameObject, RectangleObject

from models.pdf_forms import AddFieldOp, AddTextOp
from services.pdf.edit_engine import PdfEditBatchError, apply_ops
from services.pdf.inspection import inspect_pdf
from tests.pdf_fixtures import make_flat_pdf

# MediaBox from (100, 100): the visible page runs to (712, 892).
_OFFSET: list[float] = [100, 100, 712, 892]


def _with_media_box(box: list[float]) -> bytes:
    writer = PdfWriter(clone_from=PdfReader(io.BytesIO(make_flat_pdf())))
    writer.pages[0][NameObject("/MediaBox")] = RectangleObject(box)
    buffer = io.BytesIO()
    writer.write(buffer)
    return buffer.getvalue()


def test_open_reports_the_visible_area_with_its_origin():
    area = inspect_pdf(_with_media_box(_OFFSET)).page_sizes[0]
    assert (area.left, area.bottom, area.width, area.height) == (100, 100, 612, 792)
    assert area.contains(650, 850) and not area.contains(50, 50)


def test_text_near_the_top_right_of_an_offset_page_is_drawn():
    data = apply_ops(
        _with_media_box(_OFFSET),
        [AddTextOp(page=1, x=650.0, y=850.0, text="HELLO", font_size=14)],
    )
    image = pdfium.PdfDocument(data)[0].render(scale=1).to_pil().convert("L")
    # Pixel x = PDF x - 100; pixel y = 892 - PDF y.
    assert image.crop((545, 25, 612, 50)).getextrema()[0] < 128, "text clipped"


def test_text_off_the_visible_area_is_rejected():
    with pytest.raises(PdfEditBatchError, match="outside page 1's visible area"):
        apply_ops(
            _with_media_box(_OFFSET),
            [AddTextOp(page=1, x=50.0, y=50.0, text="lost")],
        )


def test_add_field_is_checked_against_the_visible_area():
    data = _with_media_box(_OFFSET)
    on_page = AddFieldOp(
        kind="text", name="late", page=1, x=600.0, y=800.0, width=100, height=20
    )
    apply_ops(data, [on_page])  # inside (100, 100) to (712, 892)
    off_page = AddFieldOp(
        kind="text", name="early", page=1, x=10.0, y=10.0, width=100, height=20
    )
    with pytest.raises(PdfEditBatchError, match="visible area"):
        apply_ops(data, [off_page])


def test_reversed_box_corners_are_normalised():
    # pdf.js sorts each box's corners; [550, 700, 50, 100] shows (50,100)-(550,700).
    writer = PdfWriter(clone_from=PdfReader(io.BytesIO(make_flat_pdf())))
    writer.pages[0][NameObject("/MediaBox")] = RectangleObject([612, 792, 0, 0])
    writer.pages[0][NameObject("/CropBox")] = RectangleObject([550, 700, 50, 100])
    buffer = io.BytesIO()
    writer.write(buffer)
    data = buffer.getvalue()
    area = inspect_pdf(data).page_sizes[0]
    assert (area.left, area.bottom, area.width, area.height) == (50, 100, 500, 600)
    edited = apply_ops(data, [AddTextOp(page=1, x=100.0, y=200.0, text="ok")])
    assert edited.startswith(b"%PDF-")


def test_an_empty_visible_area_contains_no_point():
    from models.pdf_forms import PdfPageSize  # noqa: PLC0415 - local to this test

    empty = PdfPageSize(page=1, left=10, bottom=10, width=0, height=0)
    assert not empty.contains(10, 10)
