"""Opening a ceremony: validate the signer plan against the document.

Every check that needs the document runs here, before anything locks:
placements resolve, witnesses have someone to attest, no shared signature
fields, name/address fields are writable text fields, and no two stamps
overlap.
"""

from __future__ import annotations

from dataclasses import dataclass

from db.models.pdf_documents import PdfDocument
from models.pdf_signing import (
    CeremonyPlan,
    PdfRequestSignatureInput,
    PlanEntry,
    SignaturePlacement,
    SignerSpec,
)
from services import ModelFacingError
from services.pdf.inspection import PdfInspection, inspect_pdf
from services.pdf.overlay import unencodable_pdf_text
from services.pdf.seal_check import read_embedded_audit
from services.pdf.signing import (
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
    """A ceremony step or cancel was refused (the base of the two below).

    Raised as-is for state the signer cannot fix by typing something else:
    a stale step index, every signer already done, a witness ahead of the
    person they attest, or signatures that landed unseen before a cancel.
    """


class PdfSignerInputError(PdfSignerStepError):
    """The signer's own inputs were rejected; the same signer may try again."""


class PdfNoCeremonyError(PdfSignerStepError):
    """A cancel found no signing ceremony in progress on the document."""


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
        if field.value is not None:
            # Already signed: stamping over it would break that signature,
            # and the final seal could never be written into it.
            raise PdfSignatureRequestError(
                f"Field {placement.field_name!r} already holds a signature; "
                "choose an empty signature field or {page, x, y} placement."
            )
    elif placement.page is not None and placement.page > inspection.page_count:
        raise PdfSignatureRequestError(
            f"placement page {placement.page} out of range "
            f"(document has {inspection.page_count} pages)."
        )
    elif placement.x is not None and placement.y is not None:
        # Anchor must be on the page: an off-page stamp would lock the
        # ceremony onto a signature the user can never see.
        area = inspection.page_sizes[(placement.page or 1) - 1]
        if not area.contains(placement.x, placement.y):
            raise PdfSignatureRequestError(
                f"placement ({placement.x}, {placement.y}) is outside page "
                f"{placement.page or 1}'s visible area {area.describe()}."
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


def _check_stamps(plan: CeremonyPlan, data: bytes, inspection: PdfInspection) -> None:
    """Every stamp fits: coordinate stamps wholly on their page, none overlapping.

    The anchor check in ``_check_placement`` is not enough: the stamp extends
    right of and below its anchor, so an anchor near an edge would push the
    signature off the page. Field placements keep their author-drawn spot.
    """
    rects = [stamp_rect_for(data, entry) for entry in plan.entries]
    for i, (page_i, rect_i) in enumerate(rects):
        if not plan.entries[i].placement.is_field_based():
            area = inspection.page_sizes[page_i - 1]
            x0, y0, x1, y1 = rect_i
            if not (area.contains(x0, y0) and area.contains(x1, y1)):
                raise PdfSignatureRequestError(
                    f"signers[{i}]'s stamp ({x1 - x0:.0f} x {y1 - y0:.0f} pt from "
                    f"its anchor) would run off page {page_i}'s visible area "
                    f"{area.describe()}; move it further from the edge."
                )
        for j in range(i):
            page_j, rect_j = rects[j]
            if page_i == page_j and rects_overlap(rect_i, rect_j):
                raise PdfSignatureRequestError(
                    f"signers[{i}] and signers[{j}] stamps would overlap on page "
                    f"{page_i}; place them further apart."
                )


@dataclass(frozen=True)
class OpenedCeremony:
    """A validated plan, plus what the user must hear before anyone signs."""

    inspection: PdfInspection
    plan: CeremonyPlan
    # The document claims an earlier signing record that could not be
    # verified, so the new record will not carry it forward.
    earlier_audit_dropped: bool


def open_ceremony(request: PdfRequestSignatureInput, data: bytes) -> OpenedCeremony:
    """Validate the requested plan against the document.

    The earlier audit, if the document carries one sealed here, is verified
    once here and stored on the plan, not re-validated at every step.

    Rejects witnesses with nobody to attest, shared signature fields,
    overlapping stamps and bad name/address fields. Nothing is stored.
    """
    specs = request.signer_plan()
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
    for i, spec in enumerate(specs):
        if bad := unencodable_pdf_text(spec.display_label()):
            # Same rule as names: the stamp must show exactly what the audit says.
            raise PdfSignatureRequestError(
                f"signers[{i}].label contains characters the stamp cannot "
                f"render: {bad!r}. Use a Latin-script label."
            )
    embedded = read_embedded_audit(data)
    plan = CeremonyPlan.from_request(request).model_copy(
        update={"earlier": embedded.record}
    )
    _check_stamps(plan, data, inspection)
    return OpenedCeremony(inspection, plan, earlier_audit_dropped=embedded.dropped)
