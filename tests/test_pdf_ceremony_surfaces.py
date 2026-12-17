"""Multi-party signing through its two surfaces: the signer app's tools and
the elicitation fallback (each signer in turn, retries, and rollback)."""

import asyncio
from unittest.mock import AsyncMock, MagicMock, patch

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
)
from services import pdf_documents_repo as repo
from services.pdf_forms_svc import (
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
                ctx, doc_id, DIRECTOR, consent=True, user_id="u1", signer_index=0
            )
        )
        assert first.status == "step_signed"
        assert first.next_signer == 1
        second = asyncio.run(
            app_tools.sign(
                ctx,
                doc_id,
                WITNESS,
                consent=True,
                user_id="u1",
                signer_index=1,
                witness_address=ADDRESS,
                witness_present=True,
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

    def test_lost_step_race_mid_elicitation_reverts_whole_ceremony(self):
        opened = self._open(make_share_certificate_pdf())
        before = repo.load_document(opened.doc_id, "u1").current_bytes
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
            if len(calls) == 2:  # another surface signed this step first
                raise repo.PdfCeremonyStepConflictError(
                    doc_id=kw["doc_id"], expected=1, actual=2
                )
            return real(**kw)

        with patch.object(enhancer, "sign_step", side_effect=racing):
            result = asyncio.run(pdf_request_signature_enhanced(tool))
        assert result.status == "signing_declined"
        doc = repo.load_document(opened.doc_id, "u1")
        assert doc.status == repo.PDF_STATUS_OPEN
        assert doc.current_bytes == before  # director's signature discarded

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
