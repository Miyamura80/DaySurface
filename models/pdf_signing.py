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

from typing import Any, Literal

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


class WitnessInput(BaseModel):
    """What a witness gives at their step, besides their typed name.

    Checked against the plan by the ceremony (non-empty, length, renderable,
    stamped-line budget), since those rules depend on the document.
    """

    address: str = ""
    present: bool = Field(
        default=False,
        description="Confirmed the witness statement (physically present)",
    )


class WitnessAttestation(BaseModel):
    """What a witness step adds to the audit: who they attest, and how."""

    attests_signer_index: int
    attests_name: str
    statement: str = Field(description="The presence statement the witness confirmed")
    present_confirmed: Literal[True] = True
    address: str


class SignerAudit(BaseModel):
    """One signer's audit record: stamped, embedded in the PDF, kept in the trail.

    Field order is the serialized order. A one-signer legacy ceremony (see
    :attr:`CeremonyPlan.legacy`) leaves ``role``/``label``/
    ``signer_index`` unset, which keeps its record byte-for-byte the
    pre-multi-party format. ``witness`` is set on witness steps only.
    """

    typed_name: str
    signed_at_utc: str
    document_sha256: str = Field(description="SHA-256 of the bytes before this step")
    consent: bool = True
    channel: str
    confirmed_via_elicitation: bool
    filename: str
    role: SignerRole | None = None
    label: str | None = None
    signer_index: int | None = None
    witness: WitnessAttestation | None = None

    def record(self) -> dict:
        """The stored / embedded form: unset fields are left out."""
        return self.model_dump(exclude_none=True)


class PlanEntry(BaseModel):
    """One signer in a stored ceremony plan."""

    role: SignerRole
    label: str
    placement: SignaturePlacement
    fields: SignerFields | None = None
    signed: SignerAudit | None = None

    @property
    def stamps_address(self) -> bool:
        """A witness without an address field gets the address in their stamp."""
        return self.role == "witness" and not (
            self.fields and self.fields.address_field
        )


class CeremonyPlan(BaseModel):
    """The ordered signer plan stored on a document session (``signers``).

    The single owner of every "who signs, in what order, what does a step
    look like" decision; transports and services ask it instead of
    re-deriving from the raw list.
    """

    entries: list[PlanEntry] = Field(min_length=1)

    legacy: bool = Field(
        default=False,
        description=(
            "Created by a placement-only request (or before multi-party "
            "signing existed): the stamp and embedded audit keep the "
            "pre-multi-party format - no label in the stamp, no role, label "
            "or index in the audit record."
        ),
    )

    earlier: dict[str, Any] | None = Field(
        default=None,
        description=(
            "The audit a previous signing here sealed into the document, "
            "verified once when the ceremony opened. Embedded under its own "
            "key so countersigning does not erase the earlier evidence."
        ),
    )

    @model_validator(mode="after")
    def _legacy_is_one_plain_signer(self) -> CeremonyPlan:
        if self.legacy and (self.count != 1 or self.entries[0].role != "signer"):
            raise ValueError("a legacy plan is exactly one plain signer")
        return self

    @classmethod
    def from_request(cls, request: PdfRequestSignatureInput) -> CeremonyPlan:
        """The plan a signature request asks for (validated separately)."""
        return cls(
            legacy=request.signers is None,
            entries=[
                PlanEntry(
                    role=spec.role,
                    label=spec.display_label(),
                    placement=spec.placement,
                    fields=spec.fields,
                )
                for spec in request.signer_plan()
            ],
        )

    @classmethod
    def load(cls, stored: dict) -> CeremonyPlan:
        return cls.model_validate(stored)

    def dump(self) -> dict:
        """The JSON stored in the ``signers`` column."""
        return self.model_dump(mode="json", exclude_none=True)

    @property
    def count(self) -> int:
        return len(self.entries)

    @property
    def is_single(self) -> bool:
        """One signer: no hand-over, the only step also seals."""
        return self.count == 1

    @property
    def has_witness(self) -> bool:
        return any(e.role == "witness" for e in self.entries)

    def current(self, completed: int) -> int | None:
        """Index of the signer whose turn it is (None once all have signed)."""
        return completed if completed < self.count else None

    def is_last(self, index: int) -> bool:
        return index == self.count - 1

    def attested(self, index: int) -> int | None:
        """The signer a witness at ``index`` attests: nearest earlier non-witness."""
        for i in range(index - 1, -1, -1):
            if self.entries[i].role != "witness":
                return i
        return None

    def witness_statement_for(self, index: int) -> str | None:
        """The presence statement for a witness step (names the attested signer).

        Before the attested signer has signed, their label stands in for the name.
        """
        if self.entries[index].role != "witness":
            return None
        target = self.attested(index)
        if target is None:
            return None
        attested = self.entries[target]
        name = attested.signed.typed_name if attested.signed else attested.label
        return witness_statement(name)

    def progress(self, completed: int) -> list[SignerProgress]:
        out = []
        for i, entry in enumerate(self.entries):
            status = (
                "signed"
                if i < completed
                else "awaiting"
                if i == completed
                else "pending"
            )
            out.append(
                SignerProgress(
                    index=i,
                    role=entry.role,
                    label=entry.label,
                    status=status,
                    signed_by=entry.signed.typed_name if entry.signed else None,
                    signed_at_utc=entry.signed.signed_at_utc if entry.signed else None,
                )
            )
        return out

    def with_signed(self, index: int, audit: SignerAudit) -> CeremonyPlan:
        """A copy of the plan with signer ``index``'s signature recorded."""
        entries = list(self.entries)
        entries[index] = entries[index].model_copy(update={"signed": audit})
        return self.model_copy(update={"entries": entries})

    def reset(self) -> CeremonyPlan:
        """The same plan with every signature discarded (cancel path)."""
        return CeremonyPlan(
            legacy=self.legacy,
            earlier=self.earlier,
            entries=[e.model_copy(update={"signed": None}) for e in self.entries],
        )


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
    ceremony_id: str | None = Field(
        default=None,
        description="ID of the signing request this result describes, if one is open",
    )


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
    # Every signer's stamp footprint; stamp geometry has one owner
    # (services/pdf/signing.py).
    signers: list[SignerStamp] = Field(default_factory=list)
    current_signer: int | None = Field(
        default=None, description="Index of the signer whose turn it is"
    )
    ceremony_id: str | None = Field(
        default=None,
        description=(
            "The ceremony this view belongs to; the app sends it back with "
            "every sign/cancel so a stale view cannot act on a newer ceremony"
        ),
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
