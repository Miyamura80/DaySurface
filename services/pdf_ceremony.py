"""Multi-party signing ceremony: signer plan, per-signer steps, final seal.

Part of the PDF core (isolation seam): no Gmail imports. Not a ``@service``:
reached only from the app-only ``pdf_signer.sign`` tool and the
host-elicitation fallback, both human-gated (see ``services/pdf_signing.py``).

The plan is an ordered signer list stored on the session (``signers``
column). Every step:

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
ceremony started, discarding partial signatures.

Legacy sessions (no ``signers`` column, only ``placement``) and legacy
requests (one ``placement``) run as a one-signer plan whose stamp and
embedded audit are byte-for-byte the pre-multi-party format.
"""

from __future__ import annotations

import datetime as dt
import hashlib
import textwrap
from typing import Any

from db.models.pdf_documents import PdfDocument
from models.pdf_forms import PdfDocStatus, PdfEditOp, SetFieldOp
from models.pdf_signing import (
    DEFAULT_ROLE_LABELS,
    SignaturePlacement,
    SignerProgress,
    SignerSpec,
    witness_statement,
)
from services import ModelFacingError
from services.pdf_documents_repo import CeremonyUpdate, load_document, update_document
from services.pdf_edit_engine import apply_ops
from services.pdf_overlay import unencodable_pdf_text
from services.pdf_signing import (
    DEFAULT_META_LINES,
    SEAL_FIELD_NAME,
    PdfPlacementResolutionError,
    apply_pades_seal,
    apply_stamp_and_audit,
    resolve_stamp_rect,
    validate_ceremony,
)

# Address stamped under a witness signature when no address field exists.
_ADDRESS_WRAP = 56  # characters per metadata line (6.5pt Helvetica, 200pt)
ADDRESS_MAX_LINES = 3
_ADDRESS_MAX_CHARS = 300


class PdfSignatureRequestError(ModelFacingError):
    """Raised when a signature request is invalid for the document."""


class PdfSignerStepError(ModelFacingError):
    """A ceremony step was submitted with the wrong inputs for its signer."""


# ---------------------------------------------------------------------------
# Plan helpers (pure)
# ---------------------------------------------------------------------------


def build_plan(specs: list[SignerSpec]) -> list[dict[str, Any]]:
    """Serialize validated signer specs into the stored plan."""
    return [
        {
            "role": spec.role,
            "label": spec.display_label(),
            "placement": spec.placement.model_dump(),
            "fields": spec.fields.model_dump() if spec.fields else None,
            "signed": None,
        }
        for spec in specs
    ]


def plan_of(doc: PdfDocument) -> list[dict[str, Any]]:
    """The document's signer plan; legacy rows become one plain signer."""
    if doc.signers:
        return [dict(entry) for entry in doc.signers]
    if doc.placement is None:
        raise PdfPlacementResolutionError(
            "Document has no recorded signature placement. Re-run "
            "pdf_request_signature."
        )
    return [
        {
            "role": "signer",
            "label": DEFAULT_ROLE_LABELS["signer"],
            "placement": doc.placement,
            "fields": None,
            "signed": None,
        }
    ]


def attested_index(plan: list[dict[str, Any]], index: int) -> int | None:
    """The signer a witness at ``index`` attests: nearest earlier non-witness."""
    for i in range(index - 1, -1, -1):
        if plan[i]["role"] != "witness":
            return i
    return None


def _stamps_address(entry: dict[str, Any]) -> bool:
    fields = entry.get("fields") or {}
    return entry["role"] == "witness" and not fields.get("address_field")


def meta_line_budget(entry: dict[str, Any]) -> int:
    """Maximum metadata lines this signer's stamp can draw (sizes the rect)."""
    if entry["role"] != "witness":
        return DEFAULT_META_LINES
    return DEFAULT_META_LINES + 1 + (ADDRESS_MAX_LINES if _stamps_address(entry) else 0)


def stamp_rect_for(data: bytes, entry: dict[str, Any]) -> tuple[int, list[float]]:
    placement = SignaturePlacement.model_validate(entry["placement"])
    return resolve_stamp_rect(data, placement, meta_line_budget(entry))


def progress(plan: list[dict[str, Any]], completed: int) -> list[SignerProgress]:
    out = []
    for i, entry in enumerate(plan):
        signed = entry.get("signed") or {}
        status = (
            "signed" if i < completed else "awaiting" if i == completed else "pending"
        )
        out.append(
            SignerProgress(
                index=i,
                role=entry["role"],
                label=entry["label"],
                status=status,
                signed_by=signed.get("typed_name"),
                signed_at_utc=signed.get("signed_at_utc"),
            )
        )
    return out


def witness_statement_for(plan: list[dict[str, Any]], index: int) -> str | None:
    """The presence statement for a witness step (names the attested signer).

    Before the attested signer has signed, their label stands in for the name.
    """
    if plan[index]["role"] != "witness":
        return None
    target = attested_index(plan, index)
    if target is None:
        return None
    signed = plan[target].get("signed") or {}
    return witness_statement(signed.get("typed_name") or plan[target]["label"])


def _norm(name: str) -> str:
    return " ".join(name.split()).casefold()


# ---------------------------------------------------------------------------
# One ceremony step
# ---------------------------------------------------------------------------


def _check_witness_inputs(
    plan: list[dict[str, Any]],
    index: int,
    name: str,
    address: str | None,
    present: bool,
) -> tuple[str, list[str]]:
    """Validate a witness step; returns (address, stamped address lines)."""
    target = attested_index(plan, index)
    attested = (plan[target].get("signed") or {}) if target is not None else {}
    attested_name = attested.get("typed_name")
    if not attested_name:
        raise PdfSignerStepError(
            "The signer this witness attests has not signed yet; the witness "
            "signs after them."
        )
    if not present:
        raise PdfSignerStepError(
            "The witness must confirm: " + witness_statement(attested_name)
        )
    if _norm(name) == _norm(attested_name):
        raise PdfSignerStepError(
            "A witness cannot be the person whose signature they attest. A "
            "different person must type their own name as the witness."
        )
    clean = " ".join((address or "").split())
    if not clean:
        raise PdfSignerStepError("The witness must give their full address.")
    if len(clean) > _ADDRESS_MAX_CHARS:
        raise PdfSignerStepError(
            f"The witness address is over {_ADDRESS_MAX_CHARS} characters."
        )
    if bad := unencodable_pdf_text(clean):
        raise PdfSignerStepError(
            f"The witness address contains characters the stamp cannot render: "
            f"{bad!r}. Use a Latin-script form of the address."
        )
    lines: list[str] = []
    if _stamps_address(plan[index]):
        lines = textwrap.wrap(f"Address: {clean}", _ADDRESS_WRAP)
        if len(lines) > ADDRESS_MAX_LINES:
            raise PdfSignerStepError(
                "The witness address is too long to stamp under the signature "
                f"(max {ADDRESS_MAX_LINES} lines). Shorten it."
            )
    return clean, lines


def _fill_fields(data: bytes, entry: dict[str, Any], name: str, address: str | None):
    fields = entry.get("fields") or {}
    ops: list[PdfEditOp] = []
    if fields.get("name_field"):
        ops.append(SetFieldOp(name=fields["name_field"], value=name))
    if fields.get("address_field") and address:
        ops.append(SetFieldOp(name=fields["address_field"], value=address))
    return apply_ops(data, ops) if ops else data


def _meta_lines(entry: dict[str, Any], audit: dict[str, Any], extra: list[str]):
    who = audit["typed_name"]
    when = audit["signed_at_utc"]
    first = (
        f"Signed by {who} on {when}"
        if entry["role"] == "signer"
        else f"Signed by {who} ({entry['label']}) on {when}"
    )
    lines = [first]
    if entry["role"] == "witness":
        lines.append(f"Witness to the signature of {audit['attests_name']}")
        lines.extend(extra)
    lines.append(f"SHA-256 (pre-signature): {audit['document_sha256'][:16]}...")
    return lines


def _info_audit(plan: list[dict[str, Any]], audits: list[dict[str, Any]]):
    """Embedded audit: the legacy dict for one signer, a list record otherwise."""
    if len(plan) == 1:
        return audits[0]
    return {"ceremony": "multi_party", "signer_count": len(plan), "signers": audits}


def _seal_field(plan: list[dict[str, Any]]) -> str:
    """First field-based signer's field (one signer: their field), else fresh."""
    for entry in plan:
        name = (entry.get("placement") or {}).get("field_name")
        if name:
            return name
    return SEAL_FIELD_NAME


def sign_step(
    *,
    doc_id: str,
    user_id: str,
    typed_name: str,
    consent: bool,
    channel: str,
    confirmed_via_elicitation: bool,
    signer_index: int | None = None,
    witness_address: str | None = None,
    witness_present: bool = False,
) -> tuple[PdfDocument, dict[str, Any]]:
    """Sign the current signer's step; seals on the last. Returns (doc, audit).

    ``signer_index`` (when given) must equal the current step - a stale
    submission from a UI that has not caught up is refused rather than
    applied to the wrong signer. Synchronous and CPU/IO-heavy: async callers
    wrap it in ``asyncio.to_thread``. Reloads the row by id so the bytes
    signed are the bytes that exist after any (long) host confirmation.
    """
    doc = load_document(doc_id, user_id)
    name = validate_ceremony(doc, typed_name, consent)
    plan = plan_of(doc)
    index = doc.signers_completed or 0
    if index >= len(plan):
        raise PdfSignerStepError("Every signer has already signed this document.")
    if signer_index is not None and signer_index != index:
        raise PdfSignerStepError(
            f"Signer {signer_index + 1} is not the current signer (signer "
            f"{index + 1}, {plan[index]['label']}, signs next)."
        )
    entry = plan[index]
    address: str | None = None
    extra: list[str] = []
    audit: dict[str, Any] = {}
    if entry["role"] == "witness":
        address, extra = _check_witness_inputs(
            plan, index, name, witness_address, witness_present
        )
        target = attested_index(plan, index)
        # _check_witness_inputs guarantees the attested signer has signed.
        attests_name = plan[target or 0]["signed"]["typed_name"]
        audit.update(
            address=address,
            witness_present_confirmed=True,
            witness_statement=witness_statement(attests_name),
            attests_signer_index=target,
            attests_name=attests_name,
        )
    elif witness_address:
        raise PdfSignerStepError("Only a witness step takes an address.")

    audit = {
        "typed_name": name,
        "signed_at_utc": dt.datetime.now(dt.UTC).isoformat(timespec="seconds"),
        "document_sha256": hashlib.sha256(doc.current_bytes).hexdigest(),
        "consent": True,
        "channel": channel,
        "confirmed_via_elicitation": confirmed_via_elicitation,
        "filename": doc.filename,
        **(
            {"role": entry["role"], "label": entry["label"], "signer_index": index}
            if len(plan) > 1
            else {}
        ),
        **audit,
    }
    data = _fill_fields(doc.current_bytes, entry, name, address)
    entry["signed"] = audit
    audits = [e["signed"] for e in plan[: index + 1]]
    data = apply_stamp_and_audit(
        data,
        SignaturePlacement.model_validate(entry["placement"]),
        name,
        _meta_lines(entry, audit, extra),
        _info_audit(plan, audits),
    )
    last = index == len(plan) - 1
    if last:
        data = apply_pades_seal(data, _seal_field(plan))
    updated = update_document(
        doc_id,
        user_id,
        data=data,
        new_status=PdfDocStatus.SIGNED if last else None,
        audit_event={"event": "signed" if last else "signer_signed", **audit},
        ceremony=CeremonyUpdate(
            signers=plan,
            signers_completed=index + 1,
            expect_signers_completed=index,
            expect_status=PdfDocStatus.AWAITING_SIGNATURE,
        ),
    )
    return updated, audit


def abort_signing(
    *, doc_id: str, user_id: str, reason: str, channel: str, back_to_open: bool
) -> PdfDocument:
    """Record a failed/cancelled ceremony attempt in the audit trail.

    ``back_to_open=True`` is the cancel path: the document returns to
    ``open`` and - if some signers already signed - to the bytes captured
    when the ceremony began, so no half-signed document can be edited or
    exported. ``False`` keeps it awaiting (a declined confirmation dialog -
    the signer may retry from the signing UI).
    """
    if not back_to_open:
        return update_document(
            doc_id,
            user_id,
            audit_event={"event": "sign_aborted", "reason": reason, "channel": channel},
        )
    doc = load_document(doc_id, user_id)
    completed = doc.signers_completed or 0
    revert = completed > 0 and doc.presign_bytes is not None
    plan = [{**e, "signed": None} for e in doc.signers] if doc.signers else None
    return update_document(
        doc_id,
        user_id,
        data=doc.presign_bytes if revert else None,
        new_status=PdfDocStatus.OPEN,
        audit_event={
            "event": "sign_aborted",
            "reason": reason,
            "channel": channel,
            "discarded_signatures": completed if revert else 0,
        },
        ceremony=CeremonyUpdate(signers=plan, signers_completed=0, presign_bytes=None),
    )
