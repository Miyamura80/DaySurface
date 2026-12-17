"""PDF tools enhancers: page images as ``ImageContent`` + the signing handoff.

``pdf_open`` / ``pdf_edit``: optional page rasterizations move from the
structured result into ``ImageContent`` blocks (same pattern as
``gmail_attachment.py``) so vision hosts render them; headless transports
(CLI/API) keep the base64 in the structured result.

``pdf_request_signature``: attaches the pdf_signer MCP App when the host can
render iframes. On hosts without apps but with elicitation, falls back to
host-native typed-name prompts (US-008), one per signer in order (a witness
also gives an address and confirms presence) - the elicitation dialog is rendered
by the host outside any iframe, so the model cannot answer it; the accepted
response runs the same server-side stamp+audit+seal path with
``channel: "elicitation"`` recorded. With neither capability the request is
rolled back and the model is told signing is unavailable here.

Part of the PDF core (isolation seam): no Gmail imports.
"""

import asyncio

from mcp.server.elicitation import AcceptedElicitation
from mcp.shared.exceptions import MCPError
from pydantic import BaseModel, Field

from mcp_server.enhancers import enhance
from mcp_server.enhancers.base import EnhancedTool
from models.pdf_forms import (
    PdfDocStatus,
    PdfEditInput,
    PdfEditResult,
    PdfOpenInput,
    PdfOpenResult,
)
from models.pdf_signing import (
    CeremonyPlan,
    PdfRequestSignatureInput,
    PdfRequestSignatureResult,
)
from services import ModelFacingError
from services.pdf_ceremony import abort_signing, plan_of, sign_step
from services.pdf_documents_repo import load_document

SIGNER_APP_URI = "ui://daysurface/pdf_signer"


def _move_page_images_to_content[T: PdfOpenResult | PdfEditResult](
    tool: EnhancedTool, result: T
) -> T:
    """Attach page PNGs as ImageContent and drop them from the structured result."""
    if not result.page_images:
        return result
    for image in result.page_images:
        tool.send_image(data=image.data_base64, mime_type=image.mime_type)
    return result.model_copy(update={"page_images": []})


@enhance("pdf_open", fallback="headless")
async def pdf_open_enhanced(
    tool: EnhancedTool[PdfOpenInput, PdfOpenResult],
) -> PdfOpenResult:
    # Blocking work (pypdf parse + optional pypdfium2 render) off the loop.
    result = await asyncio.to_thread(tool.call)
    return _move_page_images_to_content(tool, result)


@enhance("pdf_edit", fallback="headless")
async def pdf_edit_enhanced(
    tool: EnhancedTool[PdfEditInput, PdfEditResult],
) -> PdfEditResult:
    # Blocking work (pypdf rewrite + optional pypdfium2 render) off the loop.
    result = await asyncio.to_thread(tool.call)
    return _move_page_images_to_content(tool, result)


class _ElicitedSignature(BaseModel):
    """Flat schema for the no-app signing fallback (host-native dialog)."""

    full_name: str = Field(
        description="Your full legal name, typed by you - this is your signature"
    )
    consent: bool = Field(
        description=("I agree that typing my name constitutes my electronic signature")
    )


class _ElicitedWitnessSignature(_ElicitedSignature):
    """Witness step: also their address and the presence confirmation."""

    address: str = Field(description="Your full address (as the witness)")
    present: bool = Field(
        description="I confirm I was physically present when the signer signed"
    )


_UNAVAILABLE_ELICIT = (
    "This client advertised elicitation but failed to show the signing "
    "prompt, so signing is unavailable here. The document is editable again "
    "(any signatures from this attempt were discarded); the filled PDF can "
    "be exported with pdf_export and signed elsewhere."
)


def _step_message(doc, plan: CeremonyPlan, index: int) -> str:
    entry = plan.entries[index]
    if plan.is_single:
        return (
            f"'{doc.filename}' is ready to sign. Type your full legal name to "
            "sign it - this applies your electronic signature and seals the "
            "document."
        )
    head = (
        f"'{doc.filename}' - signer {index + 1} of {plan.count}: "
        f"{entry.label}. Hand the device to the {entry.label.lower()}; "
        "only they may fill this in, in their own name."
    )
    if entry.role == "witness":
        statement = plan.witness_statement_for(index)
        return f'{head} Before signing, the witness confirms: "{statement}"'
    return head


async def _elicit_ceremony(
    tool: EnhancedTool[PdfRequestSignatureInput, PdfRequestSignatureResult],
) -> PdfRequestSignatureResult:
    """Run every remaining signer through a host-native dialog, in order.

    Any decline, withheld consent, rejected step or host error cancels the
    ceremony (and discards signatures already given in it), so a half-signed
    document is never left behind.
    """
    doc_id = tool.input.doc_id
    user_id = tool.input.user_id

    def _abort(reason: str) -> None:
        abort_signing(
            doc_id=doc_id,
            user_id=user_id,
            reason=reason,
            channel="elicitation",
            back_to_open=True,
        )

    while True:
        doc = load_document(doc_id, user_id)
        plan = plan_of(doc)
        index = plan.current(doc.signers_completed)
        if index is None:  # finished by another channel meanwhile
            return _signed_result(doc_id, plan)
        witness = plan.entries[index].role == "witness"
        schema = _ElicitedWitnessSignature if witness else _ElicitedSignature
        try:
            elicited = await tool.elicit(
                message=_step_message(doc, plan, index), schema=schema
            )
        except MCPError:
            # Declared-but-broken host (see pdf_signer.sign for the Goose
            # variant). Letting this propagate would trip the enhancer's
            # headless fallback, whose idempotent awaiting branch returns
            # "awaiting" forever - leaving the document locked with no
            # signing surface. Roll back instead.
            _abort("elicitation_failed")
            return PdfRequestSignatureResult(
                doc_id=doc_id,
                status="signing_unavailable",
                guidance=_UNAVAILABLE_ELICIT,
            )
        # The result union isn't parameterized by the schema, so re-validate
        # the accepted payload into the schema model at this boundary.
        answer = (
            schema.model_validate(elicited.data)
            if isinstance(elicited, AcceptedElicitation)
            else None
        )
        if answer is None or not answer.consent or not answer.full_name.strip():
            _abort("elicitation_declined")
            return PdfRequestSignatureResult(
                doc_id=doc_id,
                status="signing_declined",
                guidance=(
                    "Signing was declined, so the ceremony was cancelled and "
                    "any signatures already given in it were discarded. The "
                    "document is editable again; ask the user what they'd "
                    "like to change."
                ),
            )
        try:
            # Blocking work (pypdf clone + stamp + RSA seal) off the loop.
            signed_doc, _ = await asyncio.to_thread(
                sign_step,
                doc_id=doc_id,
                user_id=user_id,
                typed_name=answer.full_name,
                consent=answer.consent,
                channel="elicitation",
                confirmed_via_elicitation=True,
                signer_index=index,
                witness_address=answer.address
                if isinstance(answer, _ElicitedWitnessSignature)
                else None,
                witness_present=isinstance(answer, _ElicitedWitnessSignature)
                and answer.present,
            )
        except ModelFacingError as exc:
            # Any rejected step - bad inputs, a lost step race, a state
            # change - would otherwise leave earlier signatures applied with
            # no signing surface left. Roll the whole ceremony back.
            _abort("elicitation_invalid_step")
            return PdfRequestSignatureResult(
                doc_id=doc_id,
                status="signing_declined",
                guidance=(
                    f"The signing step was rejected: {exc} The ceremony was "
                    "cancelled and the document is editable again; call "
                    "pdf_request_signature to start over."
                ),
            )
        if signed_doc.status == PdfDocStatus.SIGNED:
            return _signed_result(doc_id, plan_of(signed_doc))


def _signed_result(doc_id: str, plan: CeremonyPlan) -> PdfRequestSignatureResult:
    if plan.is_single and plan.entries[0].signed:
        audit = plan.entries[0].signed
        text = (
            f"Signed by {audit.typed_name} on {audit.signed_at_utc} and sealed. "
            "The document is now immutable; use pdf_export to deliver it."
        )
    else:
        text = (
            f"All {plan.count} signers have signed and the document is sealed. "
            "It is now immutable; use pdf_export to deliver it."
        )
    return PdfRequestSignatureResult(
        doc_id=doc_id,
        status="signed",
        guidance=text,
        signers=plan.progress(plan.count),
    )


@enhance("pdf_request_signature", fallback="headless", app_uri=SIGNER_APP_URI)
async def pdf_request_signature_enhanced(
    tool: EnhancedTool[PdfRequestSignatureInput, PdfRequestSignatureResult],
) -> PdfRequestSignatureResult:
    result = await asyncio.to_thread(tool.call)
    if result.status != "awaiting_user_signature":
        return result
    if tool.can_show_app:
        tool.send_app(SIGNER_APP_URI)
        return result
    if tool.can_elicit:
        return await _elicit_ceremony(tool)
    # Neither apps nor elicitation: don't leave the document locked.
    abort_signing(
        doc_id=tool.input.doc_id,
        user_id=tool.input.user_id,
        reason="no_signing_channel_available",
        channel="none",
        back_to_open=True,
    )
    return PdfRequestSignatureResult(
        doc_id=tool.input.doc_id,
        status="signing_unavailable",
        guidance=(
            "This client supports neither MCP Apps nor elicitation, so there "
            "is no way for the user to sign here. Form filling still works: "
            "the edits are saved and the filled PDF can be exported with "
            "pdf_export, then signed in a client that supports signing."
        ),
    )
