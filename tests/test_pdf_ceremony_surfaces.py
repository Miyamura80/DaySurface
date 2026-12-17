"""Multi-party signing through its two surfaces: the signer app's tools and
the elicitation fallback (each signer in turn, retries, and rollback)."""

import asyncio
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from mcp.server.elicitation import AcceptedElicitation, DeclinedElicitation

from mcp_server.app_tools import pdf_signer as app_tools
from mcp_server.enhancers import pdf_forms as enhancer
from mcp_server.enhancers.base import EnhancedTool
from mcp_server.enhancers.pdf_forms import (
    _ElicitedSignature,
    _ElicitedWitnessSignature,
    pdf_request_signature_enhanced,
)
from models.pdf_signing import (
    PdfRequestSignatureInput,
    WitnessInput,
)
from services.pdf import repo
from services.pdf.ceremony import PdfSignerStepError, cancel_ceremony
from services.pdf.forms_svc import (
    pdf_request_signature,
)
from tests.pdf_ceremony_harness import (
    ADDRESS,
    DIRECTOR,
    WITNESS,
    CeremonyTestBase,
    director_and_witness,
)
from tests.pdf_fixtures import (
    make_share_certificate_pdf,
)


class TestCeremonySurfaces(CeremonyTestBase):
    def test_get_document_lists_signers_and_witness_statement(self):
        doc_id = self._open_certificate()
        before = app_tools.get_document(doc_id, user_id="u1")
        assert before.current_signer == 0
        assert [s.status for s in before.signers] == ["awaiting", "pending"]
        self._step(doc_id, DIRECTOR)
        after = app_tools.get_document(doc_id, user_id="u1")
        assert after.current_signer == 1
        assert after.signers[0].signed_by == DIRECTOR
        assert after.signers[1].witness_statement == (
            f"I confirm I was physically present when {DIRECTOR} signed."
        )

    def test_app_sign_steps_through_signers(self):
        doc_id = self._open_certificate()
        ctx = MagicMock()
        ctx.configure_mock(**{"session.check_client_capability.return_value": False})
        first = asyncio.run(
            app_tools.sign(
                ctx,
                doc_id,
                ceremony_id=self._ceremony(doc_id),
                signer_index=0,
                typed_name=DIRECTOR,
                consent=True,
                user_id="u1",
            )
        )
        assert first.status == "step_signed"
        assert first.next_signer == 1
        second = asyncio.run(
            app_tools.sign(
                ctx,
                doc_id,
                ceremony_id=self._ceremony(doc_id),
                signer_index=1,
                typed_name=WITNESS,
                consent=True,
                user_id="u1",
                witness=WitnessInput(address=ADDRESS, present=True),
            )
        )
        assert second.status == "signed"

    def _tool(self, doc_id: str, answers) -> tuple[MagicMock, AsyncMock]:
        request = PdfRequestSignatureInput(
            user_id="u1", doc_id=doc_id, signers=director_and_witness()
        )
        elicit = AsyncMock(side_effect=answers)
        tool = MagicMock(spec=EnhancedTool)
        tool.configure_mock(
            input=request,
            call=MagicMock(side_effect=lambda: pdf_request_signature(request)),
            can_show_app=False,
            can_elicit=True,
            elicit=elicit,
        )
        return tool, elicit

    def test_elicitation_runs_each_signer_in_turn(self):
        opened = self._open(make_share_certificate_pdf())
        tool, elicit = self._tool(
            opened.doc_id,
            [
                AcceptedElicitation(
                    data=_ElicitedSignature(full_name=DIRECTOR, consent=True)
                ),
                AcceptedElicitation(
                    data=_ElicitedWitnessSignature(
                        full_name=WITNESS, consent=True, address=ADDRESS, present=True
                    )
                ),
            ],
        )
        result = asyncio.run(pdf_request_signature_enhanced(tool))
        assert result.status == "signed"
        assert [s.signed_by for s in result.signers] == [DIRECTOR, WITNESS]
        witness_prompt = elicit.await_args_list[1].kwargs["message"]
        assert f"physically present when {DIRECTOR} signed" in witness_prompt

    def test_witness_decline_reverts_whole_ceremony(self):
        opened = self._open(make_share_certificate_pdf())
        before = repo.load_document(opened.doc_id, "u1").current_bytes
        tool, _ = self._tool(
            opened.doc_id,
            [
                AcceptedElicitation(
                    data=_ElicitedSignature(full_name=DIRECTOR, consent=True)
                ),
                DeclinedElicitation(),
            ],
        )
        result = asyncio.run(pdf_request_signature_enhanced(tool))
        assert result.status == "signing_declined"
        doc = repo.load_document(opened.doc_id, "u1")
        assert doc.status == repo.PDF_STATUS_OPEN
        assert doc.current_bytes == before

    def test_step_signed_elsewhere_mid_prompt_reports_signed(self):
        # The witness signs through the app while the chat prompt for the
        # same step is open: the prompt's step loses, and the run reports the
        # document as it really is (signed), discarding nothing.
        opened = self._open(make_share_certificate_pdf())
        tool, _ = self._tool(
            opened.doc_id,
            [
                AcceptedElicitation(
                    data=_ElicitedSignature(full_name=DIRECTOR, consent=True)
                ),
                AcceptedElicitation(
                    data=_ElicitedWitnessSignature(
                        full_name=WITNESS, consent=True, address=ADDRESS, present=True
                    )
                ),
            ],
        )
        real = enhancer.sign_step
        calls = []

        def racing(**kw):
            calls.append(kw["signer_index"])
            if len(calls) == 2:  # the app signs this step first, for real
                app_step: dict[str, Any] = {
                    **kw,
                    "channel": "app",
                    "confirmed_via_elicitation": False,
                }
                real(**app_step)
            return real(**kw)

        with patch.object(enhancer, "sign_step", side_effect=racing):
            result = asyncio.run(pdf_request_signature_enhanced(tool))
        assert result.status == "signed"
        doc = repo.load_document(opened.doc_id, "u1")
        assert doc.status == repo.PDF_STATUS_SIGNED
        assert doc.signers_completed == 2

    def _director_then(self, *witness_answers):
        return [
            AcceptedElicitation(
                data=_ElicitedSignature(full_name=DIRECTOR, consent=True)
            ),
            *witness_answers,
        ]

    @staticmethod
    def _raw(data: dict) -> AcceptedElicitation:
        # What a host sends on the wire: fields it left out are just missing.
        return AcceptedElicitation.model_construct(action="accept", data=data)

    def test_witness_retries_after_missing_address_and_keeps_director(self):
        opened = self._open(make_share_certificate_pdf())
        tool, elicit = self._tool(
            opened.doc_id,
            self._director_then(
                # The host left the unticked box and the empty address out.
                self._raw({"full_name": WITNESS, "consent": True}),
                AcceptedElicitation(
                    data=_ElicitedWitnessSignature(
                        full_name=WITNESS, consent=True, address=ADDRESS, present=True
                    )
                ),
            ),
        )
        result = asyncio.run(pdf_request_signature_enhanced(tool))
        assert result.status == "signed"
        assert [s.signed_by for s in result.signers] == [DIRECTOR, WITNESS]
        retry_prompt = elicit.await_args_list[2].kwargs["message"]
        assert retry_prompt.startswith("That was not accepted:")
        assert f"physically present when {DIRECTOR} signed" in retry_prompt

    def test_witness_retries_exhausted_reverts_whole_ceremony(self):
        opened = self._open(make_share_certificate_pdf())
        before = repo.load_document(opened.doc_id, "u1").current_bytes
        bad = self._raw({"full_name": WITNESS, "consent": True})
        tool, elicit = self._tool(opened.doc_id, self._director_then(bad, bad, bad))
        result = asyncio.run(pdf_request_signature_enhanced(tool))
        assert result.status == "signing_declined"
        assert elicit.await_count == 4
        doc = repo.load_document(opened.doc_id, "u1")
        assert doc.status == repo.PDF_STATUS_OPEN
        assert doc.current_bytes == before

    def test_answer_outside_schema_reverts_whole_ceremony(self):
        opened = self._open(make_share_certificate_pdf())
        before = repo.load_document(opened.doc_id, "u1").current_bytes
        tool, _ = self._tool(
            opened.doc_id, self._director_then(self._raw({"consent": True}))
        )
        result = asyncio.run(pdf_request_signature_enhanced(tool))
        assert result.status == "signing_unavailable"
        doc = repo.load_document(opened.doc_id, "u1")
        assert doc.status == repo.PDF_STATUS_OPEN
        assert doc.current_bytes == before

    def test_unexpected_error_mid_elicitation_reverts_whole_ceremony(self):
        opened = self._open(make_share_certificate_pdf())
        before = repo.load_document(opened.doc_id, "u1").current_bytes
        tool, _ = self._tool(
            opened.doc_id,
            self._director_then(
                AcceptedElicitation(
                    data=_ElicitedWitnessSignature(
                        full_name=WITNESS, consent=True, address=ADDRESS, present=True
                    )
                )
            ),
        )
        real = enhancer.sign_step

        def broken(**kw):
            if kw["signer_index"] == 1:
                raise RuntimeError("seal key unavailable")
            return real(**kw)

        with patch.object(enhancer, "sign_step", side_effect=broken):
            result = asyncio.run(pdf_request_signature_enhanced(tool))
        assert result.status == "signing_unavailable"
        doc = repo.load_document(opened.doc_id, "u1")
        assert doc.status == repo.PDF_STATUS_OPEN
        assert doc.current_bytes == before


class TestElicitationEndings(CeremonyTestBase):
    """How an elicited ceremony reports an early end: always the real state."""

    def _run(self, doc_id: str, elicit_side_effect):
        request = PdfRequestSignatureInput(
            user_id="u1", doc_id=doc_id, signers=director_and_witness()
        )
        tool = MagicMock(spec=EnhancedTool)
        tool.configure_mock(
            input=request,
            call=MagicMock(side_effect=lambda: pdf_request_signature(request)),
            can_show_app=False,
            can_elicit=True,
            elicit=AsyncMock(side_effect=elicit_side_effect),
        )
        return asyncio.run(pdf_request_signature_enhanced(tool)), tool.elicit

    @staticmethod
    def _director():
        return AcceptedElicitation(
            data=_ElicitedSignature(full_name=DIRECTOR, consent=True)
        )

    @staticmethod
    def _witness():
        return AcceptedElicitation(
            data=_ElicitedWitnessSignature(
                full_name=WITNESS, consent=True, address=ADDRESS, present=True
            )
        )

    def _cancel_elsewhere(self, doc_id: str) -> None:
        cancel_ceremony(doc_id=doc_id, user_id="u1", reason="test", channel="app")

    def test_replaced_mid_prompt_reports_the_newer_ceremony(self):
        # While the witness prompt is open, the user cancels on another
        # screen and the model restarts signing: this run must neither sign
        # nor cancel the new ceremony, and must not claim it rolled back.
        opened = self._open(make_share_certificate_pdf())
        doc_id = opened.doc_id

        asked: list[None] = []

        async def answers(**_kw):
            asked.append(None)
            if len(asked) == 1:
                return self._director()
            self._cancel_elsewhere(doc_id)
            self._request_plan(doc_id, director_and_witness())
            return self._witness()

        result, _ = self._run(doc_id, answers)
        assert result.status == "awaiting_user_signature"
        assert "replaced by a newer signing request" in result.guidance
        assert "editable again" not in result.guidance
        doc = repo.load_document(doc_id, "u1")
        assert doc.status == repo.PDF_STATUS_AWAITING_SIGNATURE
        assert doc.signers_completed == 0  # the witness did not land on it

    def test_failed_rollback_reports_still_locked(self):
        opened = self._open(make_share_certificate_pdf())
        real = enhancer.sign_step

        def broken(**kw):
            if kw["signer_index"] == 1:
                raise RuntimeError("seal key unavailable")
            return real(**kw)

        with (
            patch.object(enhancer, "sign_step", side_effect=broken),
            patch.object(
                enhancer, "cancel_ceremony", side_effect=RuntimeError("db down")
            ),
        ):
            result, _ = self._run(opened.doc_id, [self._director(), self._witness()])
        assert result.status == "awaiting_user_signature"
        assert "could not be cancelled" in result.guidance
        assert "editable again" not in result.guidance
        doc = repo.load_document(opened.doc_id, "u1")
        assert doc.status == repo.PDF_STATUS_AWAITING_SIGNATURE
        assert doc.signers_completed == 1
        assert result.ceremony_id == doc.ceremony_id  # still open: say which one

    def test_signed_elsewhere_reports_signed(self):
        opened = self._open(make_share_certificate_pdf())
        doc_id = opened.doc_id

        asked: list[None] = []

        async def answers(**_kw):
            asked.append(None)
            if len(asked) == 1:
                return self._director()
            # The witness finishes in the signing app meanwhile (off the loop,
            # as the app tool runs it: the seal starts its own event loop).
            await asyncio.to_thread(
                self._step,
                doc_id,
                WITNESS,
                witness_address=ADDRESS,
                witness_present=True,
            )
            return self._witness()

        result, _ = self._run(doc_id, answers)
        assert result.status == "signed"
        assert repo.load_document(doc_id, "u1").status == repo.PDF_STATUS_SIGNED

    def test_state_error_is_not_retried(self):
        # A step the signer cannot fix by retyping ends the run at once.
        opened = self._open(make_share_certificate_pdf())

        def stale(**kw):
            raise PdfSignerStepError("Signer 2 is not the current signer.")

        with patch.object(enhancer, "sign_step", side_effect=stale):
            result, elicit = self._run(opened.doc_id, [self._director()])
        assert elicit.await_count == 1
        assert result.status == "signing_declined"
        assert "not the current signer" in result.guidance

    def test_pdf_value_error_is_not_blamed_on_the_host(self):
        opened = self._open(make_share_certificate_pdf())

        def bug(**kw):
            raise ValueError("bad xref table")

        with patch.object(enhancer, "sign_step", side_effect=bug):
            result, _ = self._run(opened.doc_id, [self._director()])
        assert result.status == "signing_unavailable"
        assert "failed to show the signing prompt" not in result.guidance
        assert "editable again" in result.guidance
        assert repo.load_document(opened.doc_id, "u1").status == repo.PDF_STATUS_OPEN

    def test_task_cancellation_rolls_back_and_propagates(self):
        opened = self._open(make_share_certificate_pdf())
        before = repo.load_document(opened.doc_id, "u1").current_bytes
        with pytest.raises(asyncio.CancelledError):
            self._run(opened.doc_id, [self._director(), asyncio.CancelledError()])
        doc = repo.load_document(opened.doc_id, "u1")
        assert doc.status == repo.PDF_STATUS_OPEN
        assert doc.current_bytes == before

    def test_task_cancellation_survives_a_failing_rollback(self):
        opened = self._open(make_share_certificate_pdf())
        with (
            patch.object(
                enhancer, "cancel_ceremony", side_effect=RuntimeError("db down")
            ),
            pytest.raises(asyncio.CancelledError),
        ):
            self._run(opened.doc_id, [self._director(), asyncio.CancelledError()])


class TestStaleSignerView(CeremonyTestBase):
    """A signing-app view left open from a cancelled ceremony (finding 2)."""

    def _restarted(self) -> tuple[str, str]:
        """A ceremony cancelled and restarted; returns (doc_id, old id)."""
        doc_id = self._open_certificate()
        old = self._ceremony(doc_id)
        cancel_ceremony(doc_id=doc_id, user_id="u1", reason="test", channel="app")
        self._request_plan(doc_id, director_and_witness())
        assert self._ceremony(doc_id) != old
        return doc_id, old

    def test_get_document_returns_the_ceremony_id(self):
        doc_id = self._open_certificate()
        view = app_tools.get_document(doc_id, user_id="u1")
        assert view.ceremony_id == self._ceremony(doc_id)

    def test_stale_view_cannot_sign_the_newer_ceremony(self):
        doc_id, old = self._restarted()
        ctx = MagicMock()
        ctx.configure_mock(**{"session.check_client_capability.return_value": True})
        ctx.elicit = AsyncMock()
        with pytest.raises(repo.PdfCeremonyReplacedError):
            asyncio.run(
                app_tools.sign(
                    ctx,
                    doc_id,
                    ceremony_id=old,
                    signer_index=0,  # matches the new ceremony's step too
                    typed_name=DIRECTOR,
                    consent=True,
                    user_id="u1",
                )
            )
        ctx.elicit.assert_not_awaited()  # refused before the host dialog
        doc = repo.load_document(doc_id, "u1")
        assert doc.signers_completed == 0

    def test_stale_view_cannot_cancel_the_newer_ceremony(self):
        doc_id, old = self._restarted()
        with pytest.raises(repo.PdfCeremonyReplacedError):
            app_tools.cancel(doc_id, ceremony_id=old, signed_count=0, user_id="u1")
        doc = repo.load_document(doc_id, "u1")
        assert doc.status == repo.PDF_STATUS_AWAITING_SIGNATURE

    def test_host_omitting_the_unticked_confirm_box_reads_as_declined(self):
        doc_id = self._open_certificate()
        ctx = MagicMock()
        ctx.configure_mock(**{"session.check_client_capability.return_value": True})
        ctx.elicit = AsyncMock(
            return_value=AcceptedElicitation.model_construct(action="accept", data={})
        )
        result = asyncio.run(
            app_tools.sign(
                ctx,
                doc_id,
                ceremony_id=self._ceremony(doc_id),
                signer_index=0,
                typed_name=DIRECTOR,
                consent=True,
                user_id="u1",
            )
        )
        assert result.status == "declined"
        assert repo.load_document(doc_id, "u1").signers_completed == 0
