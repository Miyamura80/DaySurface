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
import contextlib

from loguru import logger as log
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
    WitnessInput,
)
from services import ModelFacingError
from services.pdf_ceremony import (
    PdfSignerStepError,
    cancel_ceremony,
    plan_of,
    sign_step,
    wording,
)
from services.pdf_documents_repo import load_document
from services.pdf_signing import PdfSigningInputError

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
    # Checkbox-like fields default to False: some hosts leave an unticked
    # box (or an untouched field) out of the answer altogether.
    consent: bool = Field(
        default=False,
        description="I agree that typing my name constitutes my electronic signature",
    )

    def witness(self) -> WitnessInput | None:
        """A plain signer gives no witness inputs."""
        return None


class _ElicitedWitnessSignature(_ElicitedSignature):
    """Witness step: also their address and the presence confirmation."""

    address: str = Field(default="", description="Your full address (as the witness)")
    present: bool = Field(
        default=False,
        description="I confirm I was physically present when the signer signed",
    )

    def witness(self) -> WitnessInput:
        return WitnessInput(address=self.address, present=self.present)


_UNAVAILABLE_ELICIT = (
    "This client advertised elicitation but failed to show the signing "
    "prompt, so signing is unavailable here. The document is editable again "
    "(any signatures from this attempt were discarded); the filled PDF can "
    "be exported with pdf_export and signed elsewhere."
)
_DECLINED = (
    "Signing was declined, so the ceremony was cancelled and any signatures "
    "already given in it were discarded. The document is editable again; ask "
    "the user what they'd like to change."
)
_FAILED = (
    "Signing failed part-way, so the ceremony was cancelled and any "
    "signatures already given in it were discarded. The document is editable "
    "again; call pdf_request_signature to start over."
)

# How often one signer may re-enter a step whose inputs were rejected (a
# witness address that is too long, a name the stamp cannot render, ...)
# before the ceremony is cancelled. Signatures already given are kept while
# the same signer retries.
_STEP_ATTEMPTS = 3


class _Ceremony:
    """One elicited ceremony run, tied to the ceremony id it started on."""

    def __init__(
        self, tool: EnhancedTool[PdfRequestSignatureInput, PdfRequestSignatureResult]
    ) -> None:
        self.tool = tool
        self.doc_id = tool.input.doc_id
        self.user_id = tool.input.user_id
        self.ceremony_id = load_document(self.doc_id, self.user_id).ceremony_id

    def result(self, status, guidance: str) -> PdfRequestSignatureResult:
        return PdfRequestSignatureResult(
            doc_id=self.doc_id, status=status, guidance=guidance
        )

    def cancel(self, reason: str) -> None:
        """Roll back this ceremony; nothing to do if it already ended."""
        # Already cancelled, finished or replaced by a newer request: there is
        # nothing of this ceremony left to roll back.
        with contextlib.suppress(ModelFacingError):
            cancel_ceremony(
                doc_id=self.doc_id,
                user_id=self.user_id,
                reason=reason,
                channel="elicitation",
                expect_ceremony=self.ceremony_id,
            )

    async def _answer(self, plan: CeremonyPlan, index: int, prompt: str):
        """Ask the current signer; None means they declined."""
        witness = plan.entries[index].role == "witness"
        schema = _ElicitedWitnessSignature if witness else _ElicitedSignature
        elicited = await self.tool.elicit(message=prompt, schema=schema)
        # The result union isn't parameterized by the schema, so re-validate
        # the accepted payload into the schema model at this boundary.
        if not isinstance(elicited, AcceptedElicitation):
            return None
        answer = schema.model_validate(elicited.data)
        if not answer.consent or not answer.full_name.strip():
            return None
        return answer

    async def _sign_current(self) -> PdfRequestSignatureResult | None:
        """Run the current signer's step; a result ends the ceremony."""
        doc = load_document(self.doc_id, self.user_id)
        plan = plan_of(doc)
        index = plan.current(doc.signers_completed)
        if index is None:  # finished by another channel meanwhile
            return _signed_result(self.doc_id, plan)
        base = wording.elicitation_prompt(plan, index, doc.filename)
        prompt = base
        for attempt in range(1, _STEP_ATTEMPTS + 1):
            answer = await self._answer(plan, index, prompt)
            if answer is None:
                self.cancel("elicitation_declined")
                return self.result("signing_declined", _DECLINED)
            try:
                # Blocking work (pypdf clone + stamp + RSA seal) off the loop.
                signed_doc, _ = await asyncio.to_thread(
                    sign_step,
                    doc_id=self.doc_id,
                    user_id=self.user_id,
                    typed_name=answer.full_name,
                    consent=answer.consent,
                    channel="elicitation",
                    confirmed_via_elicitation=True,
                    signer_index=index,
                    witness=answer.witness(),
                )
            except (PdfSignerStepError, PdfSigningInputError) as exc:
                # The signer's own inputs: let the same signer try again.
                prompt = wording.retry_prompt(base, str(exc), _STEP_ATTEMPTS - attempt)
                continue
            if signed_doc.status == PdfDocStatus.SIGNED:
                return _signed_result(self.doc_id, plan_of(signed_doc))
            return None
        self.cancel("elicitation_invalid_step")
        return self.result(
            "signing_declined",
            f"The signer's inputs were rejected {_STEP_ATTEMPTS} times. {_FAILED}",
        )

    async def run(self) -> PdfRequestSignatureResult:
        """Every remaining signer in order; never leaves a half-signed lock.

        Whatever ends the run early - a decline, a host that cannot show the
        prompt or sends an answer outside the schema, a lost race, a PDF or
        database error, or the task being cancelled - rolls this ceremony
        back, so the document is never left awaiting with no way to sign.
        """
        try:
            while True:
                done = await self._sign_current()
                if done is not None:
                    return done
        except asyncio.CancelledError:
            self.cancel("elicitation_cancelled")
            raise
        except (MCPError, ValueError):
            # Declared-but-broken host (see pdf_signer.sign for the Goose
            # variant), or an accepted answer that does not match the schema.
            self.cancel("elicitation_failed")
            return self.result("signing_unavailable", _UNAVAILABLE_ELICIT)
        except ModelFacingError as exc:
            # A lost step race, a ceremony cancelled elsewhere, a document
            # that expired: the text is written for the model.
            self.cancel("elicitation_step_rejected")
            return self.result("signing_declined", f"{exc} {_FAILED}")
        except Exception:  # noqa: BLE001
            # Defensive boundary: letting anything escape would trip the
            # enhancer crash fallback, which replays the "awaiting" result
            # for a document nobody can sign here. Roll back and say so.
            log.exception("pdf signing ceremony failed for {}", self.doc_id)
            self.cancel("elicitation_error")
            return self.result("signing_unavailable", _FAILED)


def _signed_result(doc_id: str, plan: CeremonyPlan) -> PdfRequestSignatureResult:
    return PdfRequestSignatureResult(
        doc_id=doc_id,
        status="signed",
        guidance=(
            f"{wording.all_signed(plan)} and the document is sealed. It is now "
            "immutable; use pdf_export to deliver it."
        ),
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
        return await _Ceremony(tool).run()
    # Neither apps nor elicitation: don't leave the document locked.
    cancel_ceremony(
        doc_id=tool.input.doc_id,
        user_id=tool.input.user_id,
        reason="no_signing_channel_available",
        channel="none",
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
