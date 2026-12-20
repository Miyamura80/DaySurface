"""pypdf edit engine: apply a validated batch of ops to PDF bytes.

Part of the PDF core (isolation seam): no Gmail imports, no session
awareness - pure ``(bytes, ops) -> bytes``.

Atomicity: every op is validated against the document before anything is
applied; any invalid op fails the whole batch with a per-op error report
(:class:`PdfEditBatchError`) and the input bytes are never touched.

``add_text`` stamps the text into the page's content stream (merged overlay
page) rather than as a FreeText annotation: content-stream text renders
identically in every viewer/rasterizer and survives flattening, whereas
annotation appearances are viewer-dependent.
"""

from __future__ import annotations

import io
from typing import Any

from pypdf import PdfReader, PdfWriter
from pypdf.generic import (
    ArrayObject,
    DictionaryObject,
    FloatObject,
    NameObject,
    NumberObject,
    RectangleObject,
    TextStringObject,
)

from models.pdf_forms import (
    AddFieldOp,
    AddTextOp,
    PdfEditOp,
    PdfFormField,
    PdfPageSize,
    SetFieldOp,
)
from services import ModelFacingError
from services.pdf.inspection import _qualified_name, inspect_pdf
from services.pdf.overlay import (
    build_text_overlay_page,
    escape_pdf_text,
    unencodable_pdf_text,
)

_FIELD_DA = "/Helv 10 Tf 0 g"


class PdfEditBatchError(ModelFacingError):
    """The batch was rejected; ``errors`` lists every invalid op."""

    def __init__(self, errors: list[dict]) -> None:
        self.errors = errors
        lines = "; ".join(f"ops[{e['index']}]: {e['error']}" for e in errors)
        super().__init__(
            f"pdf_edit batch rejected, document unchanged. Invalid ops: {lines}"
        )


def _normalize_state(value: str) -> str:
    return value if value.startswith("/") else f"/{value}"


def _validate_set_field(
    op: SetFieldOp, fields_by_name: dict[str, PdfFormField]
) -> str | None:
    field = fields_by_name.get(op.name)
    if field is None:
        known = ", ".join(sorted(fields_by_name)) or "none"
        return f"unknown field {op.name!r} (document fields: {known})"
    if field.read_only:
        return f"field {op.name!r} is read-only"
    if field.field_type == "signature":
        return (
            f"field {op.name!r} is a signature field; signatures are applied "
            "only by the user via pdf_request_signature, never by set_field"
        )
    if field.field_type not in ("text", "checkbox", "radio", "choice"):
        # Pushbuttons and unrecognized widget types hold no fillable value.
        return (
            f"field {op.name!r} is a {field.field_type} widget and cannot "
            "hold a value; only text, checkbox, radio and choice fields are "
            "editable"
        )
    if field.field_type in ("checkbox", "radio", "choice"):
        options = field.options or []
        if field.field_type == "choice":
            if op.value not in options:
                return f"invalid value {op.value!r} for {op.name!r}; options: {options}"
        elif _normalize_state(op.value) not in options:
            return (
                f"invalid state {op.value!r} for {op.name!r}; "
                f"appearance states: {options}"
            )
    return None


def _validate_add_field(
    op: AddFieldOp, taken: set[str], page_sizes: list[PdfPageSize]
) -> str | None:
    if op.name in taken:
        return f"a field named {op.name!r} already exists"
    if op.page > len(page_sizes):
        return f"page {op.page} out of range (document has {len(page_sizes)} pages)"
    area = page_sizes[op.page - 1]
    if not (
        area.contains(op.x, op.y) and area.contains(op.x + op.width, op.y + op.height)
    ):
        return (
            f"field rectangle ({op.x}, {op.y}, {op.width} x {op.height}) is not "
            f"inside page {op.page}'s visible area {area.describe()}"
        )
    return None


def _with_new_fields(
    ops: list[PdfEditOp], fields_by_name: dict[str, PdfFormField]
) -> dict[str, PdfFormField]:
    """Field inventory as set_field will see it once add_field ops apply."""
    out = dict(fields_by_name)
    for op in ops:
        if isinstance(op, AddFieldOp) and op.name not in out:
            out[op.name] = PdfFormField(
                name=op.name,
                field_type="signature" if op.kind == "signature" else "text",
                page=op.page,
            )
    return out


def _validate_ops(
    ops: list[PdfEditOp],
    fields_by_name: dict[str, PdfFormField],
    page_sizes: list[PdfPageSize],
) -> list[dict]:
    errors: list[dict] = []
    page_count = len(page_sizes)
    taken = set(fields_by_name)
    after_adds = _with_new_fields(ops, fields_by_name)
    for index, op in enumerate(ops):
        if isinstance(op, SetFieldOp):
            problem = _validate_set_field(op, after_adds)
        elif isinstance(op, AddFieldOp):
            problem = _validate_add_field(op, taken, page_sizes)
            taken.add(op.name)
        elif op.page > page_count:
            problem = f"page {op.page} out of range (document has {page_count} pages)"
        elif not (area := page_sizes[op.page - 1]).contains(op.x, op.y):
            # Off the visible area the text would be clipped or never shown.
            problem = (
                f"text anchor ({op.x}, {op.y}) is outside page {op.page}'s "
                f"visible area {area.describe()}"
            )
        elif bad := unencodable_pdf_text(op.text):
            # Overlays draw with standard-14 Helvetica (Latin-1 only);
            # letting these through would silently render '?' on the page.
            problem = (
                f"text contains characters the overlay font cannot render: "
                f"{bad!r}. add_text uses a Latin-1 (standard-14) font; "
                "transliterate the text or restrict it to Latin script. "
                "(AcroForm set_field values are not affected.)"
            )
        else:
            problem = None
        if problem is not None:
            errors.append({"index": index, "op": op.op, "error": problem})
    return errors


def _overlay_page(box: RectangleObject, items: list[AddTextOp]):
    """Build a single page whose content stream draws the given text items."""
    chunks = [
        b"BT /PdfEditF1 %.2f Tf %.2f %.2f Td (%s) Tj ET\n"
        % (item.font_size, item.x, item.y, escape_pdf_text(item.text))
        for item in items
    ]
    return build_text_overlay_page(box, {"/PdfEditF1": "/Helvetica"}, b"".join(chunks))


def _apply_field_values(
    writer: PdfWriter,
    ops: list[PdfEditOp],
    fields_by_name: dict[str, PdfFormField],
) -> None:
    """Write set_field values onto EVERY page carrying a widget for the field.

    A field can repeat its widget across pages (e.g. "sign each page"
    initials), and with appearance regeneration off, pages the update never
    visits would keep their stale appearance.
    """
    values_by_name: dict[str, str] = {}
    for op in ops:
        if not isinstance(op, SetFieldOp):
            continue
        field = fields_by_name[op.name]
        value = op.value
        if field.field_type in ("checkbox", "radio"):
            value = _normalize_state(value)
        values_by_name[op.name] = value
    if not values_by_name:
        return
    for page in writer.pages:
        on_page = {
            name
            for ref in page.get("/Annots") or []
            if (name := _qualified_name(ref.get_object())) in values_by_name
        }
        if on_page:
            writer.update_page_form_field_values(
                page,
                {n: values_by_name[n] for n in on_page},
                auto_regenerate=False,
            )


def _dict_child(parent: DictionaryObject, key: str) -> DictionaryObject:
    """``parent[key]`` as a dictionary, created empty when absent."""
    value = parent.get(key)
    child = value.get_object() if value is not None else None
    if not isinstance(child, DictionaryObject):
        child = DictionaryObject()
        parent[NameObject(key)] = child
    return child


def _acroform(writer: PdfWriter) -> tuple[DictionaryObject, ArrayObject]:
    """The AcroForm (created with a Helvetica default if absent) + its /Fields."""
    form = _dict_child(writer.root_object, "/AcroForm")
    fields = form.get("/Fields")
    fields = fields.get_object() if fields is not None else None
    if not isinstance(fields, ArrayObject):
        fields = ArrayObject()
        form[NameObject("/Fields")] = fields
    if "/DA" not in form:
        form[NameObject("/DA")] = TextStringObject(_FIELD_DA)
    fonts = _dict_child(_dict_child(form, "/DR"), "/Font")
    if "/Helv" not in fonts:
        fonts[NameObject("/Helv")] = DictionaryObject(
            {
                NameObject("/Type"): NameObject("/Font"),
                NameObject("/Subtype"): NameObject("/Type1"),
                NameObject("/BaseFont"): NameObject("/Helvetica"),
                NameObject("/Encoding"): NameObject("/WinAnsiEncoding"),
            }
        )
    return form, fields


def _add_fields(writer: PdfWriter, ops: list[PdfEditOp]) -> None:
    """Create each add_field op as a widget annotation + AcroForm field."""
    adds = [op for op in ops if isinstance(op, AddFieldOp)]
    if not adds:
        return
    _, fields = _acroform(writer)
    for op in adds:
        rect = [op.x, op.y, op.x + op.width, op.y + op.height]
        widget: dict[str, Any] = {
            "/Type": NameObject("/Annot"),
            "/Subtype": NameObject("/Widget"),
            "/FT": NameObject("/Sig" if op.kind == "signature" else "/Tx"),
            "/T": TextStringObject(op.name),
            "/Rect": ArrayObject([FloatObject(v) for v in rect]),
            "/F": NumberObject(4),  # print
        }
        if op.kind != "signature":
            widget["/DA"] = TextStringObject(_FIELD_DA)
        if op.kind == "date":
            widget["/TU"] = TextStringObject("Date")
        annot = writer.add_annotation(op.page - 1, widget)
        page = writer.pages[op.page - 1]
        if page.indirect_reference is not None:
            annot[NameObject("/P")] = page.indirect_reference
        if annot.indirect_reference is not None:
            fields.append(annot.indirect_reference)
    # Viewers render the new (appearance-less) text fields themselves.
    writer.set_need_appearances_writer(True)


def apply_ops(data: bytes, ops: list[PdfEditOp]) -> bytes:
    """Validate the whole batch, then apply it; returns the new bytes.

    add_field ops apply first, so a set_field in the same batch can fill a
    field the batch creates.
    """
    inspection = inspect_pdf(data, include_text_layout=False)
    fields_by_name = {f.name: f for f in inspection.fields}
    errors = _validate_ops(ops, fields_by_name, inspection.page_sizes)
    if errors:
        raise PdfEditBatchError(errors)

    reader = PdfReader(io.BytesIO(data))
    writer = PdfWriter(clone_from=reader)

    _add_fields(writer, ops)
    _apply_field_values(writer, ops, _with_new_fields(ops, fields_by_name))

    # Text overlays, grouped per page into one merged content stream each.
    overlays: dict[int, list[AddTextOp]] = {}
    for op in ops:
        if isinstance(op, AddTextOp):
            overlays.setdefault(op.page, []).append(op)
    for page_no, items in overlays.items():
        target = writer.pages[page_no - 1]
        overlay = _overlay_page(target.mediabox, items)
        target.merge_page(overlay)

    buffer = io.BytesIO()
    writer.write(buffer)
    return buffer.getvalue()
