"""App-only tools used by the pdf_signer MCP App - the signing ceremony.

These are visible to the iframe via ``visibility=["app"]`` and are the ONLY
entry point that produces a signature (plus the elicitation fallback in
``mcp_server/enhancers/pdf_forms.py``, which runs the same server-side path).
The visibility hint is a convention some hosts do not enforce (see
MCP_UI_EDGE_CASES.md A4), so signing does not rely on it - the layered
guarantees are:

1. the server state machine: ``pdf_signer.sign`` refuses any document that
   is not ``awaiting_signature``, a state only ``pdf_request_signature``
   enters;
2. when the client supports elicitation, a host-native confirmation dialog
   that names the document and the typed name - rendered by the host outside
   the iframe, so neither the model nor a spoofed iframe can answer it;
3. the visibility hint itself.

Part of the PDF core (isolation seam): no Gmail imports.
"""

from __future__ import annotations

import asyncio
import base64

from loguru import logger as log
from mcp.server.elicitation import AcceptedElicitation
from mcp.server.mcpserver import Context
from mcp.shared.exceptions import MCPError
from pydantic import BaseModel, Field

from mcp_server.app_tools._auth_guard import guard_user_id
from mcp_server.enhancers.base import client_can_elicit
from mcp_server.server import mcp
from models.pdf_forms import PdfDocStatus
from models.pdf_signing import (
    PdfSignerCancelResult,
    PdfSignerDocument,
    PdfSignResult,
    SignerStamp,
)
from services.pdf_ceremony import (
    abort_signing,
    plan_of,
    progress,
    sign_step,
    stamp_rect_for,
    witness_statement_for,
)
from services.pdf_documents_repo import load_document
from services.pdf_signing import validate_ceremony

_APP_META = {"ui": {"visibility": ["app"]}}


@mcp.tool(
    name="pdf_signer.get_document",
    description="Fetch a PDF document session's bytes for the signing app viewer.",
    meta=_APP_META,
)
def get_document(doc_id: str, user_id: str = "") -> PdfSignerDocument:
    uid = guard_user_id(user_id)
    doc = load_document(doc_id, uid)
    signers: list[SignerStamp] = []
    current: int | None = None
    if doc.placement is not None or doc.signers:
        # Every placement resolved to its exact stamp footprint server-side,
        # so the iframe's "Sign here" highlights share one geometry source
        # with the stamp drawing itself.
        plan = plan_of(doc)
        completed = doc.signers_completed or 0
        current = completed if completed < len(plan) else None
        for row in progress(plan, completed):
            page, rect = stamp_rect_for(doc.current_bytes, plan[row.index])
            signers.append(
                SignerStamp(
                    **row.model_dump(),
                    stamp_page=page,
                    stamp_rect=rect,
                    witness_statement=witness_statement_for(plan, row.index),
                )
            )
    active = signers[current] if current is not None else None
    return PdfSignerDocument(
        doc_id=doc.doc_id,
        filename=doc.filename,
        status=PdfDocStatus(doc.status),
        page_count=doc.page_count,
        stamp_page=active.stamp_page if active else None,
        stamp_rect=active.stamp_rect if active else None,
        signers=signers,
        current_signer=current,
        data_base64=base64.b64encode(doc.current_bytes).decode("ascii"),
    )


class _SignConfirmation(BaseModel):
    """Host-native confirmation schema (flat primitives only, per spec)."""

    confirm: bool = Field(description="Sign the document now")


@mcp.tool(
    name="pdf_signer.sign",
    description=(
        "Complete the current signer's step of the signing ceremony (called "
        "by the signing app after that signer typed their full legal name and "
        "ticked the consent box; a witness also gives their address and "
        "confirms they were present). The last step seals the document."
    ),
    meta=_APP_META,
)
async def sign(
    ctx: Context,
    doc_id: str,
    typed_name: str,
    consent: bool = False,
    user_id: str = "",
    signer_index: int | None = None,
    witness_address: str | None = None,
    witness_present: bool = False,
) -> PdfSignResult:
    uid = guard_user_id(user_id)
    # Enforcement order per US-007: state first, ceremony inputs second,
    # host-native confirmation third, and only then the signature itself.
    # validate_ceremony is the single shared predicate; sign_step
    # re-runs it on a fresh row after the (arbitrarily long) confirmation.
    doc = load_document(doc_id, uid)
    name = validate_ceremony(doc, typed_name, consent)
    confirmed = False
    # Declared-capability + back-channel gate, never attempt-when-unknown:
    # on 2026-07-28 (no server-initiated requests) and under stateless legacy
    # HTTP (production default) ctx.elicit() cannot complete, so this
    # degrades to the app-ceremony-only path with the audit recording
    # confirmed_via_elicitation=False. Stateful legacy deployments
    # (server.mcp_stateless_http: false) with capable hosts get the extra
    # host-native dialog. See mcp_server/server.py.
    if client_can_elicit(ctx.session):
        try:
            result = await ctx.elicit(
                message=_confirmation_message(doc, name),
                schema=_SignConfirmation,
            )
        except MCPError as exc:
            # Declared-but-broken hosts exist: Goose advertises elicitation
            # yet errors requests that originate from an iframe callServerTool
            # (its elicitation routing follows chat tool-streams). The dialog
            # is an additive layer, never load-bearing - the in-app ceremony
            # (typed name + consent + click) already gated this call - so an
            # elicit *error* degrades to the unconfirmed path exactly like an
            # undeclared capability. A user *decline* (below) still aborts.
            log.warning(
                "pdf_signer.sign: host errored the confirmation elicitation "
                "({}); proceeding with app-ceremony-only signing",
                exc,
            )
            result = None
        # The result union isn't parameterized by the schema, so re-validate
        # the accepted payload into the schema model at this boundary.
        accepted = (
            _SignConfirmation.model_validate(result.data)
            if isinstance(result, AcceptedElicitation)
            else None
        )
        if result is not None and (accepted is None or not accepted.confirm):
            # Stays awaiting_signature: the user may retry from the app.
            abort_signing(
                doc_id=doc_id,
                user_id=uid,
                reason="host_confirmation_declined",
                channel="app",
                back_to_open=False,
            )
            return PdfSignResult(
                doc_id=doc_id,
                status="declined",
                message=(
                    "Signing was not confirmed in the host dialog. The "
                    "document is still awaiting signature."
                ),
            )
        confirmed = result is not None
    # Blocking work (pypdf clone + stamp + RSA seal) off the event loop.
    signed_doc, audit = await asyncio.to_thread(
        sign_step,
        doc_id=doc_id,
        user_id=uid,
        typed_name=name,
        consent=consent,
        channel="app",
        confirmed_via_elicitation=confirmed,
        signer_index=signer_index,
        witness_address=witness_address,
        witness_present=witness_present,
    )
    if signed_doc.status != PdfDocStatus.SIGNED:
        nxt = plan_of(signed_doc)[signed_doc.signers_completed]
        return PdfSignResult(
            doc_id=signed_doc.doc_id,
            status="step_signed",
            signed_by=audit["typed_name"],
            signed_at_utc=audit["signed_at_utc"],
            next_signer=signed_doc.signers_completed,
            message=(
                f"Signed by {audit['typed_name']}. Next: {nxt['label']} - hand "
                "them the device to sign in their own name."
            ),
        )
    return PdfSignResult(
        doc_id=signed_doc.doc_id,
        status="signed",
        signed_by=audit["typed_name"],
        signed_at_utc=audit["signed_at_utc"],
        message=f"Signed by {audit['typed_name']} on {audit['signed_at_utc']}.",
    )


def _confirmation_message(doc, name: str) -> str:
    """Host-dialog text for the current step (the last step also seals)."""
    plan = plan_of(doc)
    index = doc.signers_completed or 0
    if len(plan) == 1:
        return (
            f"Sign '{doc.filename}' as \"{name}\"? This applies your "
            "electronic signature and seals the document - it cannot be "
            "edited afterwards."
        )
    label = plan[index]["label"] if index < len(plan) else "Signer"
    tail = (
        "This is the last signature: the document is then sealed and cannot be edited."
        if index >= len(plan) - 1
        else "The next signer signs after you."
    )
    return (
        f"Sign '{doc.filename}' as \"{name}\" ({label}, signer {index + 1} "
        f"of {len(plan)})? {tail}"
    )


@mcp.tool(
    name="pdf_signer.cancel",
    description=(
        "Cancel the signing ceremony (called by the signing app); the "
        "document returns to 'open' and can be edited again. Signatures "
        "already given in this ceremony are discarded."
    ),
    meta=_APP_META,
)
def cancel(doc_id: str, user_id: str = "") -> PdfSignerCancelResult:
    uid = guard_user_id(user_id)
    abort_signing(
        doc_id=doc_id,
        user_id=uid,
        reason="user_cancelled_in_app",
        channel="app",
        back_to_open=True,
    )
    return PdfSignerCancelResult(doc_id=doc_id, status="open")
