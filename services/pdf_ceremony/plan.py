"""Opening a ceremony: validate the signer plan against the document.

Every check that needs the document runs here, before anything locks:
placements resolve, witnesses have someone to attest, no shared signature
fields, name/address fields are writable text fields, and no two stamps
overlap. Also the guidance text relayed to the user while a ceremony runs.
"""

from __future__ import annotations

from db.models.pdf_documents import PdfDocument
from models.pdf_signing import CeremonyPlan, PlanEntry, SignaturePlacement, SignerSpec
from services import ModelFacingError
from services.pdf_inspect import PdfInspection, inspect_pdf
from services.pdf_signing import (
    DEFAULT_META_LINES,
    PdfPlacementResolutionError,
    rects_overlap,
    resolve_stamp_rect,
)

# Address stamped under a witness signature when no address field exists.
ADDRESS_MAX_LINES = 3


class PdfSignatureRequestError(ModelFacingError):
    """Raised when a signature request is invalid for the document."""


class PdfSignerStepError(ModelFacingError):
    """A ceremony step was submitted with the wrong inputs for its signer."""


def plan_of(doc: PdfDocument) -> CeremonyPlan:
    """The document's stored signer plan (migration 020 backfills old rows)."""
    if not doc.signers:
        raise PdfPlacementResolutionError(
            "Document has no recorded signature placement. Re-run "
            "pdf_request_signature."
        )
    return CeremonyPlan.load(doc.signers)


def meta_line_budget(entry: PlanEntry) -> int:
    """Maximum metadata lines this signer's stamp can draw (sizes the rect)."""
    if entry.role != "witness":
        return DEFAULT_META_LINES
    return DEFAULT_META_LINES + 1 + (ADDRESS_MAX_LINES if entry.stamps_address else 0)


def stamp_rect_for(data: bytes, entry: PlanEntry) -> tuple[int, list[float]]:
    return resolve_stamp_rect(data, entry.placement, meta_line_budget(entry))


# ---------------------------------------------------------------------------
# Validation
# ---------------------------------------------------------------------------


def _check_placement(placement: SignaturePlacement, inspection: PdfInspection) -> None:
    """Document-dependent placement checks.

    The shape half (field_name XOR complete page/x/y) is enforced by
    ``SignaturePlacement``'s own model validator; only the checks that need
    the actual document live here.
    """
    if placement.is_field_based():
        field = next(
            (f for f in inspection.fields if f.name == placement.field_name), None
        )
        if field is None:
            raise PdfSignatureRequestError(
                f"No field named {placement.field_name!r} in this document."
            )
        if field.field_type != "signature":
            raise PdfSignatureRequestError(
                f"Field {placement.field_name!r} is a {field.field_type} field, "
                "not a signature field. Use {page, x, y} placement instead."
            )
    elif placement.page is not None and placement.page > inspection.page_count:
        raise PdfSignatureRequestError(
            f"placement page {placement.page} out of range "
            f"(document has {inspection.page_count} pages)."
        )
    elif placement.x is not None and placement.y is not None:
        # Anchor must be on the page: an off-page stamp would lock the
        # ceremony onto a signature the user can never see.
        size = inspection.page_sizes[(placement.page or 1) - 1]
        if not (0 <= placement.x <= size.width and 0 <= placement.y <= size.height):
            raise PdfSignatureRequestError(
                f"placement ({placement.x}, {placement.y}) is outside page "
                f"{placement.page}'s bounds ({size.width} x {size.height} pt)."
            )


def _check_signer_fields(specs: list[SignerSpec], inspection: PdfInspection) -> None:
    """name_field/address_field must be distinct, writable text fields."""
    by_name = {f.name: f for f in inspection.fields}
    used: set[str] = set()
    for i, spec in enumerate(specs):
        for kind in ("name_field", "address_field"):
            name = getattr(spec.fields, kind) if spec.fields else None
            if name is None:
                continue
            field = by_name.get(name)
            if field is None or field.field_type != "text" or field.read_only:
                raise PdfSignatureRequestError(
                    f"signers[{i}].fields.{kind}: {name!r} is not a writable "
                    "text field in this document."
                )
            if name in used:
                raise PdfSignatureRequestError(
                    f"signers[{i}].fields.{kind}: {name!r} is already used by "
                    "another signer."
                )
            used.add(name)


def _check_no_overlap(plan: CeremonyPlan, data: bytes) -> None:
    rects = [stamp_rect_for(data, entry) for entry in plan.entries]
    for i, (page_i, rect_i) in enumerate(rects):
        for j in range(i):
            page_j, rect_j = rects[j]
            if page_i == page_j and rects_overlap(rect_i, rect_j):
                raise PdfSignatureRequestError(
                    f"signers[{i}] and signers[{j}] stamps would overlap on page "
                    f"{page_i}; place them further apart."
                )


def open_ceremony(
    specs: list[SignerSpec], data: bytes
) -> tuple[PdfInspection, CeremonyPlan]:
    """Validate ``specs`` against the document; return (inspection, plan).

    Rejects witnesses with nobody to attest, shared signature fields,
    overlapping stamps and bad name/address fields. Nothing is stored.
    """
    inspection = inspect_pdf(data, include_text_layout=False)
    for i, spec in enumerate(specs):
        _check_placement(spec.placement, inspection)
        if spec.role == "witness" and not any(s.role != "witness" for s in specs[:i]):
            raise PdfSignatureRequestError(
                f"signers[{i}] is a witness but no signer before it is not a "
                "witness: a witness attests the signature of an earlier "
                "signer (e.g. the director), so list that signer first."
            )
    fields = [s.placement.field_name for s in specs if s.placement.field_name]
    if len(fields) != len(set(fields)):
        raise PdfSignatureRequestError(
            "Two signers share a signature field; each needs their own."
        )
    _check_signer_fields(specs, inspection)
    plan = CeremonyPlan.from_specs(specs)
    _check_no_overlap(plan, data)
    return inspection, plan


# ---------------------------------------------------------------------------
# Guidance relayed to the user (LLM-visible)
# ---------------------------------------------------------------------------

_SINGLE_GUIDANCE = (
    "The document is now locked for signing. Only the user can sign: they "
    "must review the document and type their full legal name in the signing "
    "UI (or the confirmation dialog their client shows). You cannot sign on "
    "their behalf or complete this step - tell the user the document is "
    "ready for their signature."
)


def guidance(plan: CeremonyPlan, completed: int) -> str:
    """What the model relays to the user while a ceremony is in progress."""
    if plan.is_single:
        return _SINGLE_GUIDANCE
    order = ", ".join(f"{i + 1}. {e.label}" for i, e in enumerate(plan.entries))
    text = (
        f"The document is locked for a {plan.count}-person signing ceremony "
        f"({order}). The signers sign one after another on this device, each "
        "typing their own full name - you cannot sign for anyone or complete "
        "any step. The document stays locked until the last signer finishes."
    )
    if plan.has_witness:
        text += (
            " A witness must be physically present when the person they "
            "attest signs, and gives their own name and address."
        )
    if completed:
        text += f" {completed} of {plan.count} have signed so far."
    return text
