"""Pydantic contracts for the user-gated (multi-party) signing ceremony.

Part of the PDF core (isolation seam): no imports from ``models.gmail``.

A ceremony is an ordered list of signers who all sign on the same device,
one after another - e.g. a company director, then a witness who was
physically present (Companies Act 2006 s44(2)(b)). Each signer types their
own name; the assistant can never produce a signature. The document is
locked for the whole ceremony and sealed once, after the last signer.

Coordinates are PDF user space: origin bottom-left, points (1/72 inch).
"""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field, model_validator

from models.pdf_forms import PdfDocStatus

SignerRole = Literal["director", "witness", "signer"]

# Default display labels per role, used when a signer omits ``label``.
DEFAULT_ROLE_LABELS: dict[str, str] = {
    "director": "Director",
    "witness": "Witness",
    "signer": "Signer",
}

MAX_SIGNERS = 6


def witness_statement(attested_name: str) -> str:
    """The statement a witness confirms before signing (single source)."""
    return f"I confirm I was physically present when {attested_name} signed."


class SignaturePlacement(BaseModel):
    """Where a visible signature stamp goes.

    Either ``field_name`` (an AcroForm signature field from pdf_open's
    fields[]) or an explicit ``page``/``x``/``y`` anchor for flat PDFs -
    exactly one of the two forms.
    """

    field_name: str | None = Field(
        default=None,
        description="Name of a signature-type AcroForm field to sign into",
    )
    page: int | None = Field(
        default=None, ge=1, description="1-based page for flat-PDF placement"
    )
    x: float | None = Field(
        default=None,
        allow_inf_nan=False,
        description="Left edge of the stamp, PDF user space",
    )
    y: float | None = Field(
        default=None,
        allow_inf_nan=False,
        description="Baseline of the stamp, PDF user space (origin bottom-left)",
    )

    def is_field_based(self) -> bool:
        return self.field_name is not None

    @model_validator(mode="after")
    def _exactly_one_form(self) -> SignaturePlacement:
        coords = (self.page, self.x, self.y)
        if self.field_name is not None:
            if any(c is not None for c in coords):
                raise ValueError(
                    "placement takes either field_name or {page, x, y}, not both"
                )
        elif not all(c is not None for c in coords):
            raise ValueError(
                "placement needs either field_name (an AcroForm signature "
                "field) or all of page, x, y (flat-PDF anchor, PDF user space)"
            )
        return self


class SignerFields(BaseModel):
    """Text fields the ceremony fills from what the signer types."""

    name_field: str | None = Field(
        default=None,
        description="Text field that receives the signer's typed full name",
    )
    address_field: str | None = Field(
        default=None,
        description=(
            "Witness only: text field that receives the witness's address. "
            "Without it the address is stamped under the witness signature."
        ),
    )


class SignerSpec(BaseModel):
    """One signer in the ceremony, in signing order."""

    role: SignerRole = Field(
        description=(
            "director: signs for the company. witness: attests the nearest "
            "preceding non-witness signer's signature and must be physically "
            "present; also gives their name and address. signer: anyone else."
        )
    )
    label: str | None = Field(
        default=None,
        max_length=80,
        description="Display label, e.g. 'Director' (defaults from the role)",
    )
    placement: SignaturePlacement
    fields: SignerFields | None = None

    def display_label(self) -> str:
        return (self.label or "").strip() or DEFAULT_ROLE_LABELS[self.role]

    @model_validator(mode="after")
    def _address_only_for_witness(self) -> SignerSpec:
        if self.role != "witness" and self.fields and self.fields.address_field:
            raise ValueError("fields.address_field applies only to a witness")
        return self


class PdfRequestSignatureInput(BaseModel):
    user_id: str = ""
    doc_id: str = Field(min_length=1)
    placement: SignaturePlacement | None = Field(
        default=None,
        description=(
            "Single-signer shorthand: where the user's stamp goes (a signature "
            "field's name, or {page, x, y}). Use signers instead for several "
            "signers or a witness."
        ),
    )
    signers: list[SignerSpec] | None = Field(
        default=None,
        min_length=1,
        max_length=MAX_SIGNERS,
        description=(
            "Ordered signers who sign one after another on the same device, "
            "e.g. [{role:'director', placement}, {role:'witness', placement, "
            "fields:{name_field, address_field}}]. Each types their own name."
        ),
    )

    @model_validator(mode="after")
    def _placement_xor_signers(self) -> PdfRequestSignatureInput:
        if (self.placement is None) == (self.signers is None):
            raise ValueError("pass exactly one of placement or signers")
        return self

    def signer_plan(self) -> list[SignerSpec]:
        """The ceremony as a signer list; ``placement`` is one plain signer."""
        if self.signers is not None:
            return self.signers
        assert self.placement is not None  # guaranteed by the validator
        return [SignerSpec(role="signer", placement=self.placement)]


class SignerProgress(BaseModel):
    """Where one signer stands in the ceremony (no bytes, no secrets)."""

    index: int = Field(description="0-based position in signing order")
    role: SignerRole
    label: str
    status: Literal["signed", "awaiting", "pending"]
    signed_by: str | None = None
    signed_at_utc: str | None = None


class PdfRequestSignatureResult(BaseModel):
    doc_id: str
    status: Literal[
        "awaiting_user_signature",
        "signed",
        "signing_declined",
        "signing_unavailable",
    ]
    guidance: str = Field(
        description="What happens next; relay this to the user verbatim"
    )
    signers: list[SignerProgress] = Field(default_factory=list)


# ---------------------------------------------------------------------------
# App-only tool payloads (pdf_signer.* - iframe only, never LLM-visible)
# ---------------------------------------------------------------------------


class SignerStamp(SignerProgress):
    """A signer plus the exact footprint their stamp occupies."""

    stamp_page: int
    stamp_rect: list[float] = Field(description="[x0, y0, x1, y1], PDF user space")
    witness_statement: str | None = Field(
        default=None,
        description="Witness only: the presence statement they must confirm",
    )


class PdfSignerDocument(BaseModel):
    """Full document payload for the signing iframe's pdf.js viewer.

    Contains the raw PDF bytes (base64) - returned ONLY by the app-only
    ``pdf_signer.get_document`` tool, never by an LLM-visible one (FR-10).
    """

    doc_id: str
    filename: str
    status: PdfDocStatus
    page_count: int
    # The CURRENT signer's stamp footprint (kept flat for older app builds);
    # stamp geometry has one owner (services/pdf_signing.py).
    stamp_page: int | None = None
    stamp_rect: list[float] | None = Field(
        default=None,
        description="Stamp footprint [x0, y0, x1, y1] in PDF user space",
    )
    signers: list[SignerStamp] = Field(default_factory=list)
    current_signer: int | None = Field(
        default=None, description="Index of the signer whose turn it is"
    )
    data_base64: str


class PdfSignResult(BaseModel):
    """Outcome of one ceremony step, rendered by the signing app."""

    doc_id: str
    status: Literal["signed", "step_signed", "declined"]
    signed_by: str | None = None
    signed_at_utc: str | None = None
    next_signer: int | None = Field(
        default=None, description="Index of the next signer (step_signed only)"
    )
    message: str


class PdfSignerCancelResult(BaseModel):
    """User cancelled from the signing UI; the document is editable again."""

    doc_id: str
    status: Literal["open"]


# ---------------------------------------------------------------------------
# pdf_list_sessions
# ---------------------------------------------------------------------------


class PdfListSessionsInput(BaseModel):
    user_id: str = ""
    status: PdfDocStatus | None = Field(
        default=None, description="Only sessions in this status"
    )
    limit: int = Field(default=20, ge=1, le=100)


class PdfSessionSummary(BaseModel):
    doc_id: str
    filename: str
    status: PdfDocStatus
    status_detail: str = Field(
        description="e.g. 'open', 'awaiting signature from Witness', 'signed'"
    )
    source_type: str | None = None
    source: str | None = Field(
        default=None, description="Where the PDF came from, in words"
    )
    signers: list[SignerProgress] = Field(default_factory=list)
    page_count: int
    last_exported: str | None = Field(
        default=None, description="Filename of the latest pdf_export, if any"
    )
    created_at: str
    updated_at: str


class PdfListSessionsResult(BaseModel):
    sessions: list[PdfSessionSummary] = Field(default_factory=list)
