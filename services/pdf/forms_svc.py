"""LLM-visible PDF tools: open, edit, request-signature, export.

Part of the PDF core (isolation seam): no Gmail imports. Sources and
destinations resolve through the ports in ``services/pdf/ports.py``; the
Gmail adapters live in ``services/pdf_gmail_bridge.py``.

Security invariant: no service in this module (or anywhere LLM-visible)
produces a signature. Signing happens only in the app-only
``pdf_signer.sign`` tool or the host-elicitation fallback, both of which are
human-gated (see the PRD's three-layer model).

Coordinates are PDF user space: origin bottom-left, points (1/72 inch).
"""

from __future__ import annotations

import uuid
from pathlib import PurePosixPath

from models.pdf_forms import (
    PdfDocStatus,
    PdfEditInput,
    PdfEditResult,
    PdfExportInput,
    PdfExportResult,
    PdfOpenInput,
    PdfOpenResult,
    PdfSource,
    UrlSource,
)
from models.pdf_signing import (
    CeremonyPlan,
    PdfRequestSignatureInput,
    PdfRequestSignatureResult,
)
from services import ModelFacingError, service
from services.pdf.ceremony import (
    PdfSignatureRequestError,
    guidance,
    open_ceremony,
    plan_of,
    wording,
)
from services.pdf.edit_engine import apply_ops
from services.pdf.inspection import inspect_pdf
from services.pdf.ports import ExportContext, deliver_to_destination, resolve_source
from services.pdf.render import render_pages
from services.pdf.repo import (
    CeremonyUpdate,
    PdfDocumentChangedError,
    PdfInvalidTransitionError,
    create_document,
    load_document,
    sweep_expired_documents,
    update_document,
)
from services.pdf.sources import redacted_url


class PdfEditSignedSourceError(ModelFacingError):
    """Editing a document that carries third-party signatures needs an ack."""

    def __init__(self, signatures: list[str]) -> None:
        names = ", ".join(signatures)
        super().__init__(
            f"This document already carries digital signature(s) ({names}); "
            "editing will cryptographically invalidate them. If the user "
            "explicitly confirms they accept that, retry with "
            "acknowledge_signature_invalidation=true."
        )


class PdfDocumentLockedError(ModelFacingError):
    """Raised when an edit targets a document that is no longer editable."""

    def __init__(self, *, doc_id: str, status: str) -> None:
        self.doc_id = doc_id
        self.status = status
        if status == PdfDocStatus.AWAITING_SIGNATURE:
            detail = (
                "a signature has been requested; the user must sign (or cancel "
                "in the signing UI) before further edits"
            )
        else:
            detail = "signed documents are immutable"
        super().__init__(f"Document {doc_id!r} is {status!r}: {detail}.")


def _document_warnings(inspection) -> list[str]:
    """Non-fatal caveats surfaced by pdf_open (and disclosed downstream)."""
    warnings: list[str] = []
    if inspection.existing_signatures:
        names = ", ".join(inspection.existing_signatures)
        warnings.append(
            f"This document already carries digital signature(s) ({names}). "
            "Any edit - and the signing ceremony itself - will "
            "cryptographically invalidate them. pdf_edit requires "
            "acknowledge_signature_invalidation=true; tell the user before "
            "proceeding."
        )
    if inspection.has_xfa:
        warnings.append(
            "This is an XFA (LiveCycle) form. The field inventory shown here "
            "is the AcroForm view, which may be incomplete, and edits may "
            "not appear in XFA-only viewers. Verify results with "
            "render_pages before exporting."
        )
    return warnings


def _source_locator(source: PdfSource) -> dict:
    """What pdf_list_sessions shows as the source; never a secret.

    An upload's bytes are already the session's bytes, and a URL's query
    string (a presigned token, say) has no use once the bytes are stored.
    """
    ref = source.model_dump(exclude={"data_base64"})
    if isinstance(source, UrlSource):
        ref["url"] = redacted_url(source.url)
    return ref


@service(
    name="pdf_open",
    description=(
        "Open a PDF into a server-side editing session and return everything "
        "needed to plan edits. source: {type:'gmail_attachment', message_id, "
        "attachment_id}, {type:'url', url} (public https), or {type:'upload', "
        "filename, data_base64}. Returns a doc_id handle, the fillable form-field "
        "inventory (name, type, current value, page, rect), and - for flat "
        "PDFs without form fields - the existing text layout with coordinates "
        "for anchoring text overlays. The PDF bytes stay server-side; every "
        "later pdf_* call takes the doc_id. Optionally pass render_pages "
        "(1-based page numbers) to also get PNG renders of pages for visual "
        "inspection. Coordinates are PDF user space: origin at the page's "
        "bottom-left corner, in points (1/72 inch)."
    ),
    input_model=PdfOpenInput,
    output_model=PdfOpenResult,
    mutating=True,
)
def pdf_open(input: PdfOpenInput) -> PdfOpenResult:
    # Session init doubles as the retention hook (long-running pattern:
    # init -> continue(id) -> cleanup): sweep expired sessions up front.
    sweep_expired_documents()
    resolved = resolve_source(input.user_id, input.source)
    inspection = inspect_pdf(resolved.data)
    # Render BEFORE persisting: a rejected render_pages request must not
    # leave an orphaned session row behind the error.
    page_images = render_pages(resolved.data, input.render_pages, inspection.page_count)
    doc = create_document(
        user_id=input.user_id,
        filename=resolved.filename,
        data=resolved.data,
        page_count=inspection.page_count,
        source_ref=_source_locator(input.source),
    )
    return PdfOpenResult(
        doc_id=doc.doc_id,
        filename=doc.filename,
        status=PdfDocStatus.OPEN,
        page_count=inspection.page_count,
        page_sizes=inspection.page_sizes,
        has_acroform=inspection.has_acroform,
        fields=inspection.fields,
        text_layout=inspection.text_layout,
        text_layout_truncated=inspection.text_layout_truncated,
        page_images=page_images,
        existing_signatures=inspection.existing_signatures,
        warnings=_document_warnings(inspection),
    )


@service(
    name="pdf_edit",
    description=(
        "Apply a batch of edits to an open PDF document session. Ops: "
        "{op:'set_field', name, value} fills an AcroForm field (checkbox/"
        "radio/choice values must match the field's options); {op:'add_text', "
        "page, x, y, text, font_size?} stamps a text overlay onto a flat PDF "
        "at PDF user-space coordinates (points, inside the page's visible "
        "area from pdf_open's page_sizes: left/bottom plus width/height); "
        "{op:'add_field', kind:'text'|'signature'|'date', name, page, x, y, "
        "width, height} creates an empty field on a flat PDF (e.g. a "
        "signature field for pdf_request_signature). The "
        "batch is atomic: any invalid op rejects the whole batch and the "
        "document is unchanged. Pass render_pages (1-based) to get PNG "
        "renders back for verifying placement. Rejected once a signature has "
        "been requested or the document is signed."
    ),
    input_model=PdfEditInput,
    output_model=PdfEditResult,
    mutating=True,
)
def pdf_edit(input: PdfEditInput) -> PdfEditResult:
    doc = load_document(input.doc_id, input.user_id)
    if doc.status != PdfDocStatus.OPEN:
        raise PdfDocumentLockedError(doc_id=input.doc_id, status=doc.status)
    # Docs carrying third-party signatures: a pypdf rewrite invalidates them,
    # so require an explicit, user-confirmed acknowledgement first.
    pre = inspect_pdf(doc.current_bytes, include_text_layout=False)
    if pre.existing_signatures and not input.acknowledge_signature_invalidation:
        raise PdfEditSignedSourceError(pre.existing_signatures)
    new_bytes = apply_ops(doc.current_bytes, input.ops)
    inspection = inspect_pdf(new_bytes, include_text_layout=False)
    # Render BEFORE persisting: a rejected render_pages request must fail the
    # whole call with the document unchanged, or a retry would re-apply the
    # overlay ops on top of the committed first attempt.
    page_images = render_pages(new_bytes, input.render_pages, inspection.page_count)
    try:
        # Only onto the exact bytes this edit was computed from, and only
        # while still open: an edit finishing after a signature request (or a
        # signer's stamp) must not overwrite what the ceremony locked.
        update_document(
            input.doc_id,
            input.user_id,
            data=new_bytes,
            page_count=inspection.page_count,
            expect_status=PdfDocStatus.OPEN,
            expect_bytes=doc.current_bytes,
        )
    except PdfDocumentChangedError as exc:
        if exc.current != PdfDocStatus.OPEN:
            raise PdfDocumentLockedError(
                doc_id=input.doc_id, status=exc.current
            ) from exc
        raise
    return PdfEditResult(
        doc_id=input.doc_id,
        status=PdfDocStatus.OPEN,
        applied_ops=len(input.ops),
        fields=inspection.fields,
        page_images=page_images,
    )


def _awaiting_result(
    doc_id: str, plan: CeremonyPlan, completed: int, text: str, ceremony_id: str | None
) -> PdfRequestSignatureResult:
    return PdfRequestSignatureResult(
        doc_id=doc_id,
        status="awaiting_user_signature",
        guidance=text,
        signers=plan.progress(completed),
        ceremony_id=ceremony_id,
    )


def _signature_warning(names: list[str]) -> str:
    """The disclosure owed before signing over third-party signatures."""
    if not names:
        return ""
    return (
        f" IMPORTANT: this document already carries digital signature(s) "
        f"({', '.join(names)}) which the new signature will cryptographically "
        "invalidate - make sure the user knows before they sign."
    )


def _still_awaiting(doc_id: str, user_id: str) -> PdfRequestSignatureResult:
    """Re-emit the recorded ceremony's state (idempotent re-request).

    Reloaded, so a request that lost a race reports what is true now: a
    ceremony another channel finished is signed, one cancelled meanwhile is
    not reopened from a stale view.
    """
    doc = load_document(doc_id, user_id)
    if doc.status == PdfDocStatus.SIGNED:
        plan = plan_of(doc)
        return PdfRequestSignatureResult(
            doc_id=doc_id,
            status="signed",
            guidance=wording.sealed(plan),
            signers=plan.progress(plan.count),
        )
    if doc.status != PdfDocStatus.AWAITING_SIGNATURE:
        raise PdfSignatureRequestError(
            f"Document {doc_id!r} changed while signing was being requested "
            "(the ceremony was cancelled). Call pdf_request_signature again."
        )
    plan = plan_of(doc)
    completed = doc.signers_completed
    # Re-emitted guidance owes the same disclosure as the first request.
    names = (
        inspect_pdf(doc.presign_bytes).existing_signatures if doc.presign_bytes else []
    )
    text = guidance(plan, completed) + _signature_warning(names)
    return _awaiting_result(doc_id, plan, completed, text, doc.ceremony_id)


@service(
    name="pdf_request_signature",
    description=(
        "Hand a filled PDF document over for signing. Locks the document (no "
        "further edits) and opens the signing ceremony: each signer reviews "
        "the document and types their own full legal name - signing can never "
        "be performed by the assistant. One signer: pass placement (a "
        "signature field's name from pdf_open's fields[], or {page, x, y} in "
        "PDF user space, origin bottom-left, points). Several signers or a "
        "witness: pass signers, in order, e.g. [{role:'director', placement}, "
        "{role:'witness', placement, fields:{name_field, address_field}}]; "
        "they sign one after another on the same device, a witness also gives "
        "their name and address and confirms they were physically present. "
        "The document is sealed once, after the last signer. Call pdf_export "
        "afterwards to deliver the signed file."
    ),
    input_model=PdfRequestSignatureInput,
    output_model=PdfRequestSignatureResult,
    mutating=True,
)
def pdf_request_signature(
    input: PdfRequestSignatureInput,
) -> PdfRequestSignatureResult:
    doc = load_document(input.doc_id, input.user_id)
    if doc.status == PdfDocStatus.SIGNED:
        raise PdfSignatureRequestError(
            f"Document {input.doc_id!r} is already signed; re-signing is not supported."
        )
    if doc.status == PdfDocStatus.AWAITING_SIGNATURE:
        # Idempotent re-request: keep the recorded plan, re-emit guidance
        # (and, via the enhancer, re-open the signing surface at the
        # current signer).
        return _still_awaiting(input.doc_id, input.user_id)
    inspection, plan = open_ceremony(input, doc.current_bytes)
    # A pypdf rewrite at signing time invalidates third-party signatures;
    # the user must hear that BEFORE they sign, not discover it after.
    text = guidance(plan, 0) + _signature_warning(inspection.existing_signatures)
    ceremony_id = uuid.uuid4().hex
    first = plan.entries[0].placement
    try:
        update_document(
            input.doc_id,
            input.user_id,
            new_status=PdfDocStatus.AWAITING_SIGNATURE,
            # Not read by this version (the plan is); kept so a rollback to
            # before migration 020 still finds the first signer's placement.
            placement=first.model_dump(),
            audit_event={
                "event": "signature_requested",
                "placement": first.model_dump(),
                # Every signer's placement and fields, not only the first:
                # the audit trail survives a rollback of migration 020, and
                # re-upgrading rebuilds the plan of signed documents from it.
                "signers": [
                    e.model_dump(mode="json", exclude={"signed"}, exclude_none=True)
                    for e in plan.entries
                ],
                "invalidates_existing_signatures": inspection.existing_signatures,
            },
            ceremony=CeremonyUpdate(
                signers=plan.dump(),
                signers_completed=0,
                presign_bytes=doc.current_bytes,
                ceremony_id=ceremony_id,
            ),
            # The plan was validated (and the rollback copy taken) from these
            # bytes: an edit that committed meanwhile fails the lock instead
            # of being erased by a later cancel.
            expect_bytes=doc.current_bytes,
        )
    except PdfDocumentChangedError as exc:
        if exc.current == PdfDocStatus.AWAITING_SIGNATURE:
            return _still_awaiting(input.doc_id, input.user_id)
        raise
    except PdfInvalidTransitionError:
        # Concurrent request won the open -> awaiting race (the repo's row
        # lock makes the transition atomic). Its plan stands; behave
        # exactly like the idempotent re-request branch above.
        return _still_awaiting(input.doc_id, input.user_id)
    return _awaiting_result(input.doc_id, plan, 0, text, ceremony_id)


class PdfExportStateError(ModelFacingError):
    """Raised when exporting a document that is mid-signing."""

    def __init__(self, doc_id: str) -> None:
        super().__init__(
            f"Document {doc_id!r} is awaiting the user's signature. Wait for "
            "them to sign (or cancel in the signing UI) before exporting."
        )


_MAX_FILENAME = 255  # what pdf_open and Gmail attachments accept


def _default_export_filename(original: str, signed: bool) -> str:
    suffix = "-signed.pdf" if signed else "-filled.pdf"
    # A source name already near the limit must still export.
    stem = (PurePosixPath(original).stem or "document")[: _MAX_FILENAME - len(suffix)]
    return f"{stem}{suffix}"


@service(
    name="pdf_export",
    description=(
        "Deliver a PDF document session. destination {type:'gmail_draft', "
        "draft_id, replace_original?} attaches it to a Gmail draft "
        "server-side (bytes never enter this conversation); "
        "replace_original=true also removes the draft's attachments named "
        "like the opened file (filename match only; if none matches, the new "
        "file is added alongside and the result carries a warning). {type:'download'} returns a "
        "short-lived signed link (the bytes never enter this conversation). "
        "Default filename is '{original-stem}-signed.pdf' for signed "
        "documents, '{original-stem}-filled.pdf' otherwise; override with "
        "destination.filename. Rejected while a signing ceremony is in "
        "progress."
    ),
    input_model=PdfExportInput,
    output_model=PdfExportResult,
    mutating=True,
)
def pdf_export(input: PdfExportInput) -> PdfExportResult:
    doc = load_document(input.doc_id, input.user_id)
    if doc.status == PdfDocStatus.AWAITING_SIGNATURE:
        raise PdfExportStateError(input.doc_id)
    signed = doc.status == PdfDocStatus.SIGNED
    filename = input.destination.filename or _default_export_filename(
        doc.filename, signed
    )
    delivery = deliver_to_destination(
        input.user_id,
        input.destination,
        filename,
        doc.current_bytes,
        ExportContext(
            doc_id=doc.doc_id,
            original_filename=doc.filename,
        ),
    )
    update_document(
        input.doc_id,
        input.user_id,
        audit_event={
            "event": "exported",
            "destination_type": input.destination.type,
            "filename": filename,
            "replaced_attachments": delivery.replaced_attachments,
        },
    )
    return PdfExportResult(
        doc_id=input.doc_id,
        status="signed" if signed else "open",
        filename=filename,
        destination_type=input.destination.type,
        draft_id=delivery.ref_id,
        attachments=delivery.attachments,
        replaced_attachments=delivery.replaced_attachments,
        download=delivery.download,
        warnings=delivery.warnings,
    )
