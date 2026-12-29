"""Pydantic contracts for the PDF form-filling + user-gated signing tools.

Part of the PDF core (isolation seam): no imports from ``models.gmail``.
Sources (Gmail attachment, upload, URL) and destinations (Gmail draft,
download) are discriminated unions on ``type``; adapters register per type
in ``services/pdf/ports.py``. Note for future extraction: the
Gmail-shaped variants (``GmailAttachmentSource``, ``GmailDraftDestination``)
live here as pure locator contracts, so pulling the PDF domain out as an
add-on means excising those two models as well as swapping the bridge.

Coordinates are PDF user space: origin at the page's bottom-left corner,
units are points (1/72 inch). All tools share this convention.
"""

from __future__ import annotations

from enum import StrEnum
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Discriminator, Field, Tag


class PdfDocStatus(StrEnum):
    """The document-session state machine's states (single source of truth).

    Transitions are owned by ``services/pdf/repo.py``:
    open -> awaiting_signature -> signed (terminal), with
    awaiting_signature -> open as the user-cancel path.
    """

    OPEN = "open"
    AWAITING_SIGNATURE = "awaiting_signature"
    SIGNED = "signed"


# AcroForm field kinds as surfaced to the LLM.
PdfFieldType = Literal["text", "checkbox", "radio", "choice", "signature", "unknown"]

# ---------------------------------------------------------------------------
# Sources (pdf_open) and destinations (pdf_export)
# ---------------------------------------------------------------------------


class GmailAttachmentSource(BaseModel):
    """Locator for a PDF arriving as a Gmail attachment.

    Resolved server-side by the Gmail bridge - the bytes never travel
    through the model's context.
    """

    type: Literal["gmail_attachment"] = "gmail_attachment"
    message_id: str = Field(
        description="Id of the message the attachment lives on (from gmail_get_thread)",
        min_length=1,
    )
    attachment_id: str = Field(
        description="attachment_id from a gmail_get_thread attachment entry",
        min_length=1,
    )


class UploadSource(BaseModel):
    """PDF bytes supplied directly (base64), e.g. by a CLI/API caller.

    Prefer a locator source in chat: these bytes pass through the model's
    context. Size is capped by pdf_forms.max_document_bytes after decoding.
    """

    type: Literal["upload"] = "upload"
    filename: str = Field(min_length=1, max_length=255, description="e.g. 'cert.pdf'")
    data_base64: str = Field(min_length=1, description="Standard base64 PDF bytes")


class UrlSource(BaseModel):
    """Fetch the PDF server-side from a public https URL.

    Private, loopback and link-local addresses are refused, as are
    redirects to them; the download is size- and time-capped.
    """

    type: Literal["url"] = "url"
    url: str = Field(min_length=9, max_length=2048, description="https:// URL")
    filename: str | None = Field(
        default=None, description="Override the filename taken from the URL"
    )


def _type_or(default: str):
    """Discriminate on ``type``, falling back to the Gmail variant.

    Before ``upload``/``url``/``download`` existed, ``type`` was optional and
    defaulted to Gmail, so a tagless ``{message_id, attachment_id}`` source or
    ``{draft_id}`` destination must still select Gmail.
    """

    def pick(value: Any) -> str:
        if isinstance(value, dict):
            return value.get("type", default)
        return getattr(value, "type", default)

    return Discriminator(pick)


PdfSource = Annotated[
    Annotated[GmailAttachmentSource, Tag("gmail_attachment")]
    | Annotated[UploadSource, Tag("upload")]
    | Annotated[UrlSource, Tag("url")],
    _type_or("gmail_attachment"),
]


class GmailDraftDestination(BaseModel):
    """Attach the exported PDF to an existing Gmail draft, server-side."""

    type: Literal["gmail_draft"] = "gmail_draft"
    draft_id: str = Field(min_length=1)
    replace_original: bool = Field(
        default=False,
        description=(
            "Remove the draft's attachments whose filename equals the opened "
            "document's, in the same update that attaches this one. Matching "
            "is by filename only: if none matches, the new file is added "
            "alongside the existing ones and the result carries a warning"
        ),
    )
    filename: str | None = Field(
        default=None,
        min_length=1,
        max_length=255,
        description=(
            "Attachment filename. Defaults to '{original-stem}-signed.pdf' for "
            "signed documents, '{original-stem}-filled.pdf' otherwise."
        ),
    )


class DownloadDestination(BaseModel):
    """Hand back a signed, expiring link to the PDF instead of delivering it.

    Link only: the bytes never enter a tool result (PRD FR-10), so a signed
    document cannot land in the conversation. The link expires after
    pdf_forms.download_url_ttl_minutes and only serves these exact bytes.
    Unknown keys (e.g. a ``mode: "bytes"`` request) are refused, not ignored.
    """

    model_config = ConfigDict(extra="forbid")

    type: Literal["download"] = "download"
    filename: str | None = Field(default=None, min_length=1, max_length=255)


PdfDestination = Annotated[
    Annotated[GmailDraftDestination, Tag("gmail_draft")]
    | Annotated[DownloadDestination, Tag("download")],
    _type_or("gmail_draft"),
]


# ---------------------------------------------------------------------------
# Shared document shapes
# ---------------------------------------------------------------------------


class PdfFormField(BaseModel):
    """One AcroForm field, flattened for the LLM to reason about."""

    name: str = Field(description="Fully-qualified field name (use in set_field)")
    field_type: PdfFieldType
    value: str | None = Field(default=None, description="Current value, if any")
    page: int | None = Field(
        default=None, description="1-based page the field's widget sits on"
    )
    rect: list[float] | None = Field(
        default=None,
        description="Widget rectangle [x0, y0, x1, y1] in PDF user space",
    )
    options: list[str] | None = Field(
        default=None,
        description=(
            "Allowed values: export options for choice fields, appearance "
            "states (e.g. ['/Off', '/Yes']) for checkboxes and radios"
        ),
    )
    required: bool = False
    read_only: bool = False


class PdfTextLine(BaseModel):
    """A line of existing text with its anchor position, for flat-PDF overlays."""

    page: int = Field(description="1-based page number")
    x: float = Field(description="Left edge of the line, PDF user space")
    y: float = Field(description="Baseline of the line, PDF user space")
    text: str


class PdfPageSize(BaseModel):
    """A page's visible area: its CropBox clipped to its MediaBox.

    Coordinates for add_text, add_field and signature placements are absolute
    PDF points, so a page whose box does not start at (0, 0) needs
    ``left``/``bottom``: (left, bottom) is the visible bottom-left corner.
    """

    page: int = Field(description="1-based page number")
    width: float = Field(description="Visible width in points (right - left)")
    height: float = Field(description="Visible height in points (top - bottom)")
    left: float = Field(default=0.0, description="x of the visible area's left edge")
    bottom: float = Field(
        default=0.0, description="y of the visible area's bottom edge"
    )

    @property
    def right(self) -> float:
        return self.left + self.width

    @property
    def top(self) -> float:
        return self.bottom + self.height

    def contains(self, x: float, y: float) -> bool:
        """Whether the point (x, y) lies on the visible area.

        An empty area (boxes that do not overlap) contains no point at all,
        not even its own corner.
        """
        if self.width <= 0 or self.height <= 0:
            return False
        return self.left <= x <= self.right and self.bottom <= y <= self.top

    def describe(self) -> str:
        """The area for error messages, e.g. '(0, 0) to (612, 792)'."""
        return f"({self.left:g}, {self.bottom:g}) to ({self.right:g}, {self.top:g})"


class PdfPageImage(BaseModel):
    """A rasterized page (PNG) for visual verification of edits."""

    page: int = Field(description="1-based page number")
    mime_type: str = "image/png"
    data_base64: str


# ---------------------------------------------------------------------------
# pdf_open
# ---------------------------------------------------------------------------


class PdfOpenInput(BaseModel):
    user_id: str = ""
    source: PdfSource = Field(description="Where to fetch the PDF from")
    render_pages: list[int] = Field(
        default_factory=list,
        description=(
            "1-based page numbers to rasterize into the response as PNG images "
            "for visual inspection (capped by pdf_forms.render_max_pages)"
        ),
    )


class PdfOpenResult(BaseModel):
    doc_id: str = Field(description="Session handle for all subsequent pdf_* calls")
    filename: str
    status: PdfDocStatus
    page_count: int
    page_sizes: list[PdfPageSize] = Field(default_factory=list)
    has_acroform: bool = Field(
        description="True if the PDF has fillable form fields (use set_field); "
        "false means a flat PDF (use add_text overlays anchored on text_layout)"
    )
    fields: list[PdfFormField] = Field(default_factory=list)
    text_layout: list[PdfTextLine] = Field(
        default_factory=list,
        description="Existing text lines with coordinates (flat PDFs only), "
        "for anchoring add_text overlays",
    )
    text_layout_truncated: bool = Field(
        default=False,
        description="True if text_layout was cut at pdf_forms.text_layout_max_lines",
    )
    page_images: list[PdfPageImage] = Field(default_factory=list)
    existing_signatures: list[str] = Field(
        default_factory=list,
        description=(
            "Signature fields that already hold a digital signature. Editing "
            "such a document cryptographically invalidates them - pdf_edit "
            "requires acknowledge_signature_invalidation=true, and the user "
            "must be told before proceeding."
        ),
    )
    warnings: list[str] = Field(
        default_factory=list,
        description=(
            "Non-fatal caveats about this document (existing digital "
            "signatures, XFA forms). Relay these to the user before planning "
            "edits."
        ),
    )


# ---------------------------------------------------------------------------
# pdf_edit
# ---------------------------------------------------------------------------


class SetFieldOp(BaseModel):
    """Set an AcroForm field's value (text, checkbox, radio, choice)."""

    op: Literal["set_field"] = "set_field"
    name: str = Field(description="Field name from pdf_open's fields[]")
    value: str = Field(
        description=(
            "New value. Text fields: any string. Checkboxes/radios: one of the "
            "field's options (e.g. '/Yes'; '/Off' clears). Choice fields: one "
            "of the listed options."
        )
    )


class AddTextOp(BaseModel):
    """Stamp a text overlay onto a page (for flat PDFs without form fields)."""

    op: Literal["add_text"] = "add_text"
    page: int = Field(ge=1, description="1-based page number")
    # allow_inf_nan=False throughout: a NaN/inf coordinate would serialize
    # into the content stream as 'nan'/'inf', producing a broken PDF.
    x: float = Field(
        allow_inf_nan=False,
        description="Left edge of the text, PDF user space (points)",
    )
    y: float = Field(
        allow_inf_nan=False,
        description="Baseline of the text, PDF user space (origin bottom-left)",
    )
    text: str = Field(min_length=1)
    font_size: float = Field(default=10.0, gt=0, le=72, allow_inf_nan=False)


class AddFieldOp(BaseModel):
    """Create an empty form field on a (flat) PDF.

    kind 'signature' makes a signature field to target with
    pdf_request_signature; 'text' and 'date' make fillable text fields
    ('date' is a text field labelled as a date). Never fills a value.
    """

    op: Literal["add_field"] = "add_field"
    kind: Literal["text", "signature", "date"]
    name: str = Field(
        min_length=1,
        max_length=100,
        pattern=r"^[A-Za-z0-9_\- ]+$",
        description="New unique field name (letters, digits, _ - and spaces)",
    )
    page: int = Field(ge=1, description="1-based page number")
    x: float = Field(allow_inf_nan=False, description="Left edge, PDF user space")
    y: float = Field(allow_inf_nan=False, description="Bottom edge, PDF user space")
    width: float = Field(gt=0, le=2000, allow_inf_nan=False)
    height: float = Field(gt=0, le=2000, allow_inf_nan=False)


PdfEditOp = Annotated[SetFieldOp | AddTextOp | AddFieldOp, Field(discriminator="op")]


class PdfEditInput(BaseModel):
    user_id: str = ""
    doc_id: str = Field(min_length=1)
    ops: list[PdfEditOp] = Field(
        min_length=1,
        description="Batch of edits, applied atomically: if any op is invalid "
        "the whole batch is rejected and the document is unchanged",
    )
    render_pages: list[int] = Field(
        default_factory=list,
        description=(
            "1-based page numbers to rasterize into the response as PNG images "
            "to verify placement (capped by pdf_forms.render_max_pages)"
        ),
    )
    acknowledge_signature_invalidation: bool = Field(
        default=False,
        description=(
            "Must be true to edit a document that already carries digital "
            "signatures (pdf_open's existing_signatures) - editing "
            "cryptographically invalidates them. Set only after the user has "
            "explicitly confirmed they accept that."
        ),
    )


class PdfEditResult(BaseModel):
    doc_id: str
    status: PdfDocStatus
    applied_ops: int
    fields: list[PdfFormField] = Field(
        default_factory=list, description="Field inventory after the edit"
    )
    page_images: list[PdfPageImage] = Field(default_factory=list)


# ---------------------------------------------------------------------------
# pdf_export
# ---------------------------------------------------------------------------


class PdfExportInput(BaseModel):
    user_id: str = ""
    doc_id: str = Field(min_length=1)
    destination: PdfDestination = Field(
        description="Where to deliver the PDF (attached server-side; the "
        "bytes never enter this conversation)"
    )


class PdfExportedAttachment(BaseModel):
    """Metadata of one attachment on the destination after export (no bytes)."""

    filename: str | None = None
    mime_type: str | None = None
    size: int | None = None
    attachment_id: str | None = None


class PdfDownload(BaseModel):
    """What a ``download`` export hands back: a signed, expiring link."""

    url: str = Field(description="Signed link to the exported PDF")
    expires_at_utc: str = Field(description="When the link stops working")


class PdfDelivery(BaseModel):
    """What a destination adapter reports back after delivering the PDF.

    ``ref_id``, ``attachments`` and ``replaced_attachments`` are a draft
    destination's report (``ref_id`` is the draft id); ``download`` is a
    download destination's. Destination-neutral by design so the port
    contract stays Gmail-free.
    """

    ref_id: str | None = None
    attachments: list[PdfExportedAttachment] = Field(default_factory=list)
    replaced_attachments: list[str] = Field(default_factory=list)
    download: PdfDownload | None = None
    warnings: list[str] = Field(default_factory=list)


class PdfExportResult(BaseModel):
    doc_id: str
    status: Literal["open", "signed"]
    filename: str = Field(description="Filename the PDF was delivered under")
    destination_type: str
    draft_id: str | None = Field(
        default=None, description="Gmail draft id (gmail_draft destinations)"
    )
    attachments: list[PdfExportedAttachment] = Field(
        default_factory=list,
        description="The destination draft's resulting attachment list",
    )
    replaced_attachments: list[str] = Field(
        default_factory=list,
        description="Filenames removed from the draft (replace_original)",
    )
    download: PdfDownload | None = Field(
        default=None,
        description="The expiring download link (download destinations only)",
    )
    warnings: list[str] = Field(default_factory=list)
