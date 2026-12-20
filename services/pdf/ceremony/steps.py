"""One ceremony step at a time: sign the current signer, or abort.

Not a ``@service``: reached only from the app-only ``pdf_signer.sign`` tool
and the host-elicitation fallback, both human-gated (see
``services/pdf/signing.py``).

Every step:

1. checks the shared ceremony predicate (state, typed name, consent) plus the
   step's own inputs (a witness gives an address and confirms presence);
2. fills the signer's name/address text fields, if the plan names them;
3. draws the signer's visible stamp and rewrites the embedded audit record
   with every signer so far (role, typed name, timestamp, pre-step hash);
4. writes compare-and-set on the step counter, so two submissions can never
   sign the same step.

The status stays ``awaiting_signature`` between steps, so pdf_edit and
pdf_export stay locked out for the whole ceremony. Only the last step
applies the PAdES seal and moves the document to ``signed`` - one lock.
Cancelling or declining part-way reverts to the bytes captured when the
ceremony started, discarding partial signatures. Every write is tied to the
ceremony id it read, so nothing from a cancelled ceremony lands on a newer
one.
"""

from __future__ import annotations

import datetime as dt
import hashlib
import textwrap

from db.models.pdf_documents import PdfDocument
from models.pdf_forms import PdfDocStatus, PdfEditOp, SetFieldOp
from models.pdf_signing import (
    CeremonyPlan,
    PlanEntry,
    SignerAudit,
    WitnessAttestation,
    WitnessInput,
    witness_statement,
)
from services.pdf.ceremony.plan import (
    ADDRESS_MAX_LINES,
    PdfNoCeremonyError,
    PdfSignerInputError,
    PdfSignerStepError,
    plan_of,
)
from services.pdf.edit_engine import apply_ops
from services.pdf.inspection import inspect_pdf
from services.pdf.overlay import unencodable_pdf_text
from services.pdf.repo import (
    CeremonyUpdate,
    PdfCeremonyReplacedError,
    PdfCeremonyStepConflictError,
    load_document,
    update_document,
)
from services.pdf.signing import (
    SEAL_FIELD_NAME,
    apply_pades_seal,
    apply_stamp_and_audit,
    validate_ceremony,
)

_ADDRESS_WRAP = 56  # characters per metadata line (6.5pt Helvetica, 200pt)
_ADDRESS_MAX_CHARS = 300


def _norm(name: str) -> str:
    return " ".join(name.split()).casefold()


def _check_witness(
    plan: CeremonyPlan, index: int, name: str, given: WitnessInput | None
) -> tuple[WitnessAttestation, list[str]]:
    """Validate a witness step's inputs; returns the attestation + stamp lines."""
    target = plan.attested(index)
    attested = plan.entries[target].signed if target is not None else None
    if target is None or attested is None:
        raise PdfSignerStepError(
            "The signer this witness attests has not signed yet; the witness "
            "signs after them."
        )
    if given is None or not given.present:
        raise PdfSignerInputError(
            "The witness must confirm: " + witness_statement(attested.typed_name)
        )
    if _norm(name) == _norm(attested.typed_name):
        raise PdfSignerInputError(
            "A witness cannot be the person whose signature they attest. A "
            "different person must type their own name as the witness."
        )
    clean = " ".join(given.address.split())
    if not clean:
        raise PdfSignerInputError("The witness must give their full address.")
    if len(clean) > _ADDRESS_MAX_CHARS:
        raise PdfSignerInputError(
            f"The witness address is over {_ADDRESS_MAX_CHARS} characters."
        )
    if bad := unencodable_pdf_text(clean):
        raise PdfSignerInputError(
            f"The witness address contains characters the stamp cannot render: "
            f"{bad!r}. Use a Latin-script form of the address."
        )
    lines: list[str] = []
    if plan.entries[index].stamps_address:
        lines = textwrap.wrap(f"Address: {clean}", _ADDRESS_WRAP)
        if len(lines) > ADDRESS_MAX_LINES:
            raise PdfSignerInputError(
                "The witness address is too long to stamp under the signature "
                f"(max {ADDRESS_MAX_LINES} lines). Shorten it."
            )
    attestation = WitnessAttestation(
        attests_signer_index=target,
        attests_name=attested.typed_name,
        statement=witness_statement(attested.typed_name),
        address=clean,
    )
    return attestation, lines


def _fill_fields(data: bytes, entry: PlanEntry, name: str, address: str | None):
    fields = entry.fields
    ops: list[PdfEditOp] = []
    if fields and fields.name_field:
        ops.append(SetFieldOp(name=fields.name_field, value=name))
    if fields and fields.address_field and address:
        ops.append(SetFieldOp(name=fields.address_field, value=address))
    return apply_ops(data, ops) if ops else data


def _meta_lines(
    plan: CeremonyPlan, entry: PlanEntry, audit: SignerAudit, extra: list[str]
) -> list[str]:
    who, when = audit.typed_name, audit.signed_at_utc
    lines = [
        f"Signed by {who} on {when}"
        if plan.legacy
        else f"Signed by {who} ({entry.label}) on {when}"
    ]
    if audit.witness is not None:
        lines.append(f"Witness to the signature of {audit.witness.attests_name}")
        lines.extend(extra)
    lines.append(f"SHA-256 (pre-signature): {audit.document_sha256[:16]}...")
    return lines


def _info_audit(plan: CeremonyPlan, upto: int) -> dict:
    """Embedded audit: the legacy dict for a legacy plan, a list record otherwise.

    ``plan.earlier`` is the audit a previous signing left in the document
    before this ceremony began. It is kept under its own key, never merged
    into this ceremony's signers, so countersigning a signed PDF does not
    erase the earlier evidence (its witness's presence confirmation, its
    hashes).
    """
    audits = [e.signed.record() for e in plan.entries[: upto + 1] if e.signed]
    record = (
        dict(audits[0])
        if plan.legacy
        else {"ceremony": "multi_party", "signer_count": plan.count, "signers": audits}
    )
    if plan.earlier is not None:
        record["earlier"] = plan.earlier
    return record


def _seal_field(plan: CeremonyPlan, data: bytes) -> str:
    """The first signer's signature field, else a fresh platform field.

    Never a later signer's field: a director placed by coordinates must not
    have the document's only seal land in the witness's field. The platform
    field is ``MyMCP-Seal``, or ``MyMCP-Seal-2``, ... when a document sealed
    here before already has one: pyHanko will not sign into a field that
    holds a value, and failing there would leave the ceremony locked.
    """
    chosen = plan.entries[0].placement.field_name
    if chosen:
        return chosen
    taken = {f.name for f in inspect_pdf(data, include_text_layout=False).fields}
    name, n = SEAL_FIELD_NAME, 1
    while name in taken:
        n += 1
        name = f"{SEAL_FIELD_NAME}-{n}"
    return name


def require_current(
    plan: CeremonyPlan, completed: int, signer_index: int | None = None
) -> int:
    """The index of the signer who signs next; refuses any other signer.

    ``signer_index`` is the step the caller's view is on, when it says: a
    view that has not caught up must not sign (or ask) for the wrong person.
    """
    index = plan.current(completed)
    if index is None:
        raise PdfSignerStepError("Every signer has already signed this document.")
    if signer_index is not None and signer_index != index:
        raise PdfSignerStepError(
            f"Signer {signer_index + 1} is not the current signer (signer "
            f"{index + 1}, {plan.entries[index].label}, signs next). Reload "
            "the signing view."
        )
    return index


def sign_step(
    *,
    doc_id: str,
    user_id: str,
    typed_name: str,
    consent: bool,
    channel: str,
    confirmed_via_elicitation: bool,
    signer_index: int | None = None,
    witness: WitnessInput | None = None,
    expect_ceremony: str | None = None,
) -> tuple[PdfDocument, SignerAudit]:
    """Sign the current signer's step; seals on the last. Returns (doc, audit).

    ``signer_index`` (when given) must equal the current step - a stale
    submission from a UI that has not caught up is refused rather than
    applied to the wrong signer. ``expect_ceremony`` (the ceremony id the
    caller was shown) refuses a step aimed at a ceremony that has since been
    cancelled or replaced, even when the step index happens to match.
    Synchronous and CPU/IO-heavy: async callers wrap it in
    ``asyncio.to_thread``. Reloads the row by id so the bytes
    signed are the bytes that exist after any (long) host confirmation.
    """
    doc = load_document(doc_id, user_id)
    if expect_ceremony is not None and doc.ceremony_id != expect_ceremony:
        raise PdfCeremonyReplacedError(doc_id)
    name = validate_ceremony(doc, typed_name, consent)
    plan = plan_of(doc)
    index = require_current(plan, doc.signers_completed, signer_index)
    entry = plan.entries[index]
    attestation: WitnessAttestation | None = None
    stamped_lines: list[str] = []
    if entry.role == "witness":
        attestation, stamped_lines = _check_witness(plan, index, name, witness)
    elif witness is not None and (witness.present or witness.address.strip()):
        raise PdfSignerInputError(
            f"Signer {index + 1} ({entry.label}) is not a witness: only a "
            "witness step takes an address or a presence confirmation."
        )

    tagged = not plan.legacy
    audit = SignerAudit(
        typed_name=name,
        signed_at_utc=dt.datetime.now(dt.UTC).isoformat(timespec="seconds"),
        document_sha256=hashlib.sha256(doc.current_bytes).hexdigest(),
        channel=channel,
        confirmed_via_elicitation=confirmed_via_elicitation,
        filename=doc.filename,
        role=entry.role if tagged else None,
        label=entry.label if tagged else None,
        signer_index=index if tagged else None,
        witness=attestation,
    )
    data = _fill_fields(
        doc.current_bytes, entry, name, attestation.address if attestation else None
    )
    plan = plan.with_signed(index, audit)
    data = apply_stamp_and_audit(
        data,
        entry.placement,
        name,
        _meta_lines(plan, entry, audit, stamped_lines),
        _info_audit(plan, index),
    )
    last = plan.is_last(index)
    if last:
        data = apply_pades_seal(data, _seal_field(plan, data))
    updated = update_document(
        doc_id,
        user_id,
        data=data,
        new_status=PdfDocStatus.SIGNED if last else None,
        audit_event={"event": "signed" if last else "signer_signed", **audit.record()},
        ceremony=CeremonyUpdate(
            signers=plan.dump(),
            signers_completed=index + 1,
            expect_signers_completed=index,
            expect_ceremony_id=doc.ceremony_id,
            expect_status=PdfDocStatus.AWAITING_SIGNATURE,
        ),
    )
    return updated, audit


def record_declined_confirmation(
    *, doc_id: str, user_id: str, reason: str, channel: str, ceremony_id: str
) -> PdfDocument:
    """Note a declined host confirmation; the ceremony stays open for a retry.

    Tied to ``ceremony_id``: a dialog answered late, after its ceremony was
    cancelled or replaced, is refused instead of landing in the new one.
    """
    return update_document(
        doc_id,
        user_id,
        audit_event={"event": "sign_aborted", "reason": reason, "channel": channel},
        ceremony=CeremonyUpdate(
            expect_ceremony_id=ceremony_id,
            expect_status=PdfDocStatus.AWAITING_SIGNATURE,
        ),
    )


_CANCEL_ATTEMPTS = 3


def cancel_ceremony(
    *,
    doc_id: str,
    user_id: str,
    reason: str,
    channel: str,
    expect_signed: int | None = None,
    expect_ceremony: str | None = None,
) -> PdfDocument:
    """End the ceremony: back to ``open`` with the bytes it started from.

    The pre-ceremony bytes are always restored (they equal the current bytes
    when nobody has signed), so a signature that lands while the cancel is in
    flight is discarded with the rest rather than left on an editable
    document. The write is tied to the ceremony and step count it read.

    ``expect_signed`` is what the canceller was shown (the signing app's
    signature count). If more signatures exist by now, the cancel is refused
    so the user can see them before discarding. Without it (the server's own
    rollbacks), a step landing mid-cancel just makes the cancel re-read and
    try again. ``expect_ceremony`` (a server rollback's own ceremony id)
    refuses to cancel a newer ceremony that replaced it.
    """
    for _ in range(_CANCEL_ATTEMPTS):
        doc = load_document(doc_id, user_id)
        if expect_ceremony is not None and doc.ceremony_id != expect_ceremony:
            raise PdfCeremonyReplacedError(doc_id)
        if doc.status != PdfDocStatus.AWAITING_SIGNATURE:
            raise PdfNoCeremonyError(
                f"Document {doc_id!r} is {doc.status}, not awaiting signatures, "
                "so there is no signing ceremony to cancel."
            )
        completed = doc.signers_completed
        if expect_signed is not None and completed != expect_signed:
            raise PdfSignerStepError(
                f"{completed} signature(s) now exist on this document, not "
                f"{expect_signed}. Reload the signing UI before cancelling."
            )
        plan = plan_of(doc).reset().dump()
        try:
            return update_document(
                doc_id,
                user_id,
                data=doc.presign_bytes,
                new_status=PdfDocStatus.OPEN,
                audit_event={
                    "event": "sign_aborted",
                    "reason": reason,
                    "channel": channel,
                    "discarded_signatures": completed,
                },
                ceremony=CeremonyUpdate(
                    signers=plan,
                    signers_completed=0,
                    presign_bytes=None,
                    ceremony_id=None,
                    expect_ceremony_id=doc.ceremony_id,
                    expect_signers_completed=completed,
                    expect_status=PdfDocStatus.AWAITING_SIGNATURE,
                ),
            )
        except PdfCeremonyStepConflictError:
            if expect_signed is not None:
                raise
    raise PdfSignerStepError(
        "Signing steps kept landing while cancelling; try cancelling again."
    )
