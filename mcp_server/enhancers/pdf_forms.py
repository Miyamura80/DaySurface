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
from typing import Literal

from loguru import logger as log
from mcp.server.elicitation import AcceptedElicitation
from mcp.shared.exceptions import MCPError
from pydantic import BaseModel, Field, ValidationError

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
from services.pdf.ceremony import (
    PdfSignerInputError,
    cancel_ceremony,
    plan_of,
    sign_step,
    wording,
)
from services.pdf.repo import load_document_meta
from services.pdf.signing import PdfSigningInputError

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


# How often one signer may re-enter a step whose inputs were rejected (a
# witness address that is too long, a name the stamp cannot render, ...)
# before the ceremony is cancelled. Signatures already given are kept while
# the same signer retries.
_STEP_ATTEMPTS = 3


class _HostElicitationError(Exception):
    """The host could not show the prompt, or answered outside its schema."""


_Answer = _ElicitedSignature | _ElicitedWitnessSignature
_ResultStatus = Literal["signed", "signing_declined", "signing_unavailable"]


class _Ceremony:
    """One elicited ceremony run, tied to the ceremony id it started on."""

    def __init__(
        self,
        tool: EnhancedTool[PdfRequestSignatureInput, PdfRequestSignatureResult],
        ceremony_id: str | None,
    ) -> None:
        self.tool = tool
        self.doc_id = tool.input.doc_id
        self.user_id = tool.input.user_id
        self.ceremony_id = ceremony_id

    def result(self, status: _ResultStatus, guidance: str) -> PdfRequestSignatureResult:
        return PdfRequestSignatureResult(
            doc_id=self.doc_id, status=status, guidance=guidance
        )

    def _rollback(self, reason: str) -> bool:
        """Cancel this run's ceremony; True only if this call rolled it back.

        Never raises: it runs inside the handlers of ``run``, where an escaping
        error would replace the one being handled.
        """
        try:
            cancel_ceremony(
                doc_id=self.doc_id,
                user_id=self.user_id,
                reason=reason,
                channel="elicitation",
                expect_ceremony=self.ceremony_id,
            )
        except ModelFacingError:
            # Already over (signed, cancelled) or replaced by a newer
            # request: the caller reports the real state instead.
            return False
        except Exception:  # noqa: BLE001
            # Defensive boundary inside an error handler: a failing rollback
            # (DB down, ...) must not mask the original error or escape into
            # the enhancer crash fallback. Logged; the caller reports state.
            log.exception("pdf signing rollback failed for {}", self.doc_id)
            return False
        return True

    async def _end(
        self, reason: str, status: _ResultStatus, rolled_back: str
    ) -> PdfRequestSignatureResult:
        """Roll back, then say what is true: ``rolled_back`` or the real state."""
        if await asyncio.to_thread(self._rollback, reason):
            return self.result(status, rolled_back)
        try:
            doc = await asyncio.to_thread(load_document_meta, self.doc_id, self.user_id)
        except ModelFacingError as exc:  # expired or deleted meanwhile
            return self.result("signing_unavailable", str(exc))
        except Exception:  # noqa: BLE001
            # Defensive boundary: the rollback and this read both failed (DB
            # down, ...). Escaping would trip the crash fallback, which replays
            # a stale "awaiting" result; say plainly that the state is unknown.
            log.exception("pdf signing state read failed for {}", self.doc_id)
            return self.result("signing_unavailable", wording.STATE_UNKNOWN)
        if doc.status == PdfDocStatus.SIGNED:
            return _signed_result(self.doc_id, plan_of(doc))
        if doc.status != PdfDocStatus.AWAITING_SIGNATURE:
            return self.result(status, wording.REOPENED_ELSEWHERE)
        plan = plan_of(doc)
        if doc.ceremony_id != self.ceremony_id:
            text = wording.replaced(plan, doc.signers_completed)
        else:
            text = wording.still_locked(plan, doc.signers_completed)
        return PdfRequestSignatureResult(
            doc_id=self.doc_id,
            status="awaiting_user_signature",
            guidance=text,
            signers=plan.progress(doc.signers_completed),
            ceremony_id=doc.ceremony_id,
        )

    async def _answer(
        self, plan: CeremonyPlan, index: int, prompt: str
    ) -> _Answer | None:
        """Ask the current signer; None means they declined."""
        witness = plan.entries[index].role == "witness"
        schema = _ElicitedWitnessSignature if witness else _ElicitedSignature
        try:
            elicited = await self.tool.elicit(message=prompt, schema=schema)
            if not isinstance(elicited, AcceptedElicitation):
                return None
            # The result union isn't parameterized by the schema, so
            # re-validate the accepted payload into the schema model here.
            answer = schema.model_validate(elicited.data)
        except (MCPError, ValidationError) as exc:
            # Declared-but-broken host (see pdf_signer.sign for the Goose
            # variant), or an accepted answer that does not match the schema.
            raise _HostElicitationError from exc
        if not answer.consent or not answer.full_name.strip():
            return None
        return answer

    async def _sign_current(self) -> PdfRequestSignatureResult | None:
        """Run the current signer's step; a result ends the ceremony."""
        doc = await asyncio.to_thread(load_document_meta, self.doc_id, self.user_id)
        if doc.status != PdfDocStatus.SIGNED and (
            doc.status != PdfDocStatus.AWAITING_SIGNATURE
            or doc.ceremony_id != self.ceremony_id
        ):
            # Cancelled or replaced since this call opened it: prompt nobody.
            # _end's rollback is refused (not ours) and it reports the truth.
            return await self._end(
                "elicitation_stale", "signing_declined", wording.REOPENED_ELSEWHERE
            )
        plan = plan_of(doc)
        index = plan.current(doc.signers_completed)
        if index is None:  # finished by another channel meanwhile
            return _signed_result(self.doc_id, plan)
        base = wording.elicitation_prompt(plan, index, doc.filename)
        prompt = base
        for attempt in range(1, _STEP_ATTEMPTS + 1):
            answer = await self._answer(plan, index, prompt)
            if answer is None:
                return await self._end(
                    "elicitation_declined", "signing_declined", wording.DECLINED
                )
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
                    expect_ceremony=self.ceremony_id,
                )
            except (PdfSignerInputError, PdfSigningInputError) as exc:
                # The signer's own inputs: the same signer may try again.
                # Any other refusal is state they cannot fix by retyping.
                prompt = wording.retry_prompt(base, str(exc), _STEP_ATTEMPTS - attempt)
                continue
            if signed_doc.status == PdfDocStatus.SIGNED:
                return _signed_result(self.doc_id, plan_of(signed_doc))
            return None
        return await self._end(
            "elicitation_invalid_step",
            "signing_declined",
            wording.retries_exhausted(_STEP_ATTEMPTS),
        )

    async def run(self) -> PdfRequestSignatureResult:
        """Every remaining signer in order; never leaves a half-signed lock.

        Whatever ends the run early - a decline, a host that cannot show the
        prompt or answers outside the schema, a lost race, a PDF or database
        error, or the task being cancelled - rolls this ceremony back, and
        the guidance says what actually happened to the document.
        """
        try:
            while True:
                done = await self._sign_current()
                if done is not None:
                    return done
        except asyncio.CancelledError:
            # The DB work runs on a thread so the loop keeps serving; the
            # shield lets it finish even if this task is cancelled again.
            # _rollback never raises, so the cancellation propagates intact.
            cleanup = asyncio.ensure_future(
                asyncio.to_thread(self._rollback, "elicitation_cancelled")
            )
            with contextlib.suppress(asyncio.CancelledError):
                await asyncio.shield(cleanup)
            raise
        except _HostElicitationError:
            return await self._end(
                "elicitation_failed", "signing_unavailable", wording.ELICITATION_BROKEN
            )
        except ModelFacingError as exc:
            # A lost step race, a ceremony replaced or ended elsewhere, a
            # document that expired: the text is written for the model.
            return await self._end(
                "elicitation_step_rejected",
                "signing_declined",
                wording.failed_because(str(exc)),
            )
        except Exception:  # noqa: BLE001
            # Defensive boundary: letting anything escape would trip the
            # enhancer crash fallback, which replays the "awaiting" result
            # for a document nobody can sign here. Logged; roll back and say so.
            log.exception("pdf signing ceremony failed for {}", self.doc_id)
            return await self._end(
                "elicitation_error", "signing_unavailable", wording.FAILED
            )


def _signed_result(doc_id: str, plan: CeremonyPlan) -> PdfRequestSignatureResult:
    return PdfRequestSignatureResult(
        doc_id=doc_id,
        status="signed",
        guidance=wording.sealed(plan),
        signers=plan.progress(plan.count),
    )


@enhance("pdf_request_signature", fallback="headless", app_uri=SIGNER_APP_URI)
async def pdf_request_signature_enhanced(
    tool: EnhancedTool[PdfRequestSignatureInput, PdfRequestSignatureResult],
) -> PdfRequestSignatureResult:
    if not (tool.can_show_app or tool.can_elicit):
        # Nobody can sign here: start nothing, so the document stays editable,
        # and touch nothing, so a ceremony already under way (e.g. resumed
        # from another session) keeps the signatures it has.
        return PdfRequestSignatureResult(
            doc_id=tool.input.doc_id,
            status="signing_unavailable",
            guidance=wording.NO_CHANNEL,
        )
    result = await asyncio.to_thread(tool.call)
    if result.status != "awaiting_user_signature":
        return result
    if tool.can_show_app:
        tool.send_app(SIGNER_APP_URI)
        return result
    # Bound to the ceremony this call opened or observed, never to whatever
    # is current by the time the prompts run: a newer request is not ours.
    return await _Ceremony(tool, result.ceremony_id).run()
