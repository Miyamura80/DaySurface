"""Multi-party signing: a director then a witness, on one device.

Covers the s44(2)(b) share-certificate case: ordered steps, the witness's
name/address/presence statement, one seal after the last signer, the edit
lock for the whole ceremony, revert-on-cancel, and the plan validation.
"""

import asyncio
import io
import json
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from mcp.server.elicitation import AcceptedElicitation, DeclinedElicitation
from pydantic import ValidationError
from pypdf import PdfReader

from mcp_server.app_tools import pdf_signer as app_tools
from mcp_server.enhancers import pdf_forms as enhancer
from mcp_server.enhancers.base import EnhancedTool
from mcp_server.enhancers.pdf_forms import (
    _ElicitedSignature,
    _ElicitedWitnessSignature,
    pdf_request_signature_enhanced,
)
from models.pdf_forms import PdfEditInput, SetFieldOp
from models.pdf_signing import (
    PdfRequestSignatureInput,
    SignaturePlacement,
    SignerFields,
    SignerSpec,
    WitnessInput,
)
from services import pdf_documents_repo as repo
from services.pdf_ceremony import (
    PdfSignatureRequestError,
    PdfSignerStepError,
    abort_signing,
    sign_step,
)
from services.pdf_forms_svc import (
    PdfDocumentLockedError,
    PdfExportStateError,
    pdf_edit,
    pdf_export,
    pdf_request_signature,
)
from tests.pdf_fixtures import (
    make_acroform_pdf,
    make_flat_pdf,
    make_share_certificate_pdf,
)
from tests.pdf_harness import PdfSigningTestBase

DIRECTOR = "Eito Miyamura"
WITNESS = "Jane Witness"
ADDRESS = "1 Example Street, London, EC1A 1AA"


def _director_and_witness(**witness_fields) -> list[SignerSpec]:
    fields = witness_fields or {
        "name_field": "witness_name",
        "address_field": "witness_address",
    }
    return [
        SignerSpec(
            role="director",
            placement=SignaturePlacement(field_name="director_signature"),
        ),
        SignerSpec(
            role="witness",
            placement=SignaturePlacement(field_name="witness_signature"),
            fields=SignerFields(**fields),
        ),
    ]


def _seal_status(data: bytes):
    from pyhanko.keys import load_cert_from_pemder  # noqa: PLC0415 - test-local
    from pyhanko.pdf_utils.reader import PdfFileReader  # noqa: PLC0415
    from pyhanko.sign.validation import validate_pdf_signature  # noqa: PLC0415
    from pyhanko_certvalidator import ValidationContext  # noqa: PLC0415

    from services.pdf_signing import sealing_cert_paths  # noqa: PLC0415

    cert_path, _ = sealing_cert_paths()
    vc = ValidationContext(
        trust_roots=[load_cert_from_pemder(str(cert_path))], allow_fetching=False
    )
    reader = PdfFileReader(io.BytesIO(data))
    sigs = reader.embedded_signatures
    return sigs, validate_pdf_signature(sigs[0], vc)


class _Base(PdfSigningTestBase):
    def _request_plan(self, doc_id: str, signers: list[SignerSpec]):
        return pdf_request_signature(
            PdfRequestSignatureInput(user_id="u1", doc_id=doc_id, signers=signers)
        )

    def _open_certificate(self) -> str:
        opened = self._open(make_share_certificate_pdf(), filename="cert.pdf")
        self._request_plan(opened.doc_id, _director_and_witness())
        return opened.doc_id

    def _step(
        self,
        doc_id: str,
        name: str,
        *,
        witness_address: str | None = None,
        witness_present: bool = False,
        **kw,
    ):
        if witness_address is not None or witness_present:
            kw["witness"] = WitnessInput(
                address=witness_address or "", present=witness_present
            )
        return sign_step(
            doc_id=doc_id,
            user_id="u1",
            typed_name=name,
            consent=True,
            channel="app",
            confirmed_via_elicitation=False,
            **kw,
        )


class TestDirectorAndWitnessCeremony(_Base):
    def test_full_ceremony_two_stamps_two_audits_one_seal(self):
        doc_id = self._open_certificate()
        doc, director = self._step(doc_id, DIRECTOR, signer_index=0)
        assert doc.status == repo.PDF_STATUS_AWAITING_SIGNATURE
        assert doc.signers_completed == 1
        assert director.role == "director"
        director_bytes = doc.current_bytes

        doc, witness = self._step(
            doc_id,
            WITNESS,
            signer_index=1,
            witness_address=ADDRESS,
            witness_present=True,
        )
        assert doc.status == repo.PDF_STATUS_SIGNED
        data = doc.current_bytes
        # Both visible stamps, with role and pre-signing hash.
        text = PdfReader(io.BytesIO(data)).pages[0].extract_text()
        assert f"Signed by {DIRECTOR} (Director)" in text
        assert f"Signed by {WITNESS} (Witness)" in text
        assert f"Witness to the signature of {DIRECTOR}" in text
        assert text.count("SHA-256 (pre-signature)") == 2
        # Witness name and address written into their fields.
        fields = PdfReader(io.BytesIO(data)).get_fields() or {}
        assert fields["witness_name"].get("/V") == WITNESS
        assert fields["witness_address"].get("/V") == ADDRESS
        # Embedded audit lists every signer in order, hash-chained.
        info = PdfReader(io.BytesIO(data)).metadata or {}
        audit = json.loads(info["/MyMCPSignatureAudit"])
        assert [s["role"] for s in audit["signers"]] == ["director", "witness"]
        assert audit["signers"][1]["witness_present_confirmed"] is True
        assert audit["signers"][1]["address"] == ADDRESS
        assert DIRECTOR in audit["signers"][1]["witness_statement"]
        assert witness.document_sha256 != director.document_sha256
        import hashlib  # noqa: PLC0415

        assert witness.document_sha256 == hashlib.sha256(director_bytes).hexdigest()
        # Exactly one seal, in the director's field, valid and intact.
        sigs, status = _seal_status(data)
        assert len(sigs) == 1
        assert sigs[0].field_name == "director_signature"
        assert status.intact and status.valid
        # Session audit trail records both steps.
        events = [e["event"] for e in doc.audit or []]
        assert events[-2:] == ["signer_signed", "signed"]

    def test_witness_address_stamped_without_address_field(self):
        opened = self._open(make_share_certificate_pdf())
        self._request_plan(
            opened.doc_id, _director_and_witness(name_field="witness_name")
        )
        self._step(opened.doc_id, DIRECTOR)
        doc, _ = self._step(
            opened.doc_id, WITNESS, witness_address=ADDRESS, witness_present=True
        )
        text = PdfReader(io.BytesIO(doc.current_bytes)).pages[0].extract_text()
        assert "Address: 1 Example Street" in text

    def test_edit_and_export_rejected_between_signers(self):
        doc_id = self._open_certificate()
        self._step(doc_id, DIRECTOR)
        with pytest.raises(PdfDocumentLockedError):
            pdf_edit(
                PdfEditInput(
                    user_id="u1",
                    doc_id=doc_id,
                    ops=[SetFieldOp(name="witness_name", value="Forged")],
                )
            )
        from models.pdf_forms import GmailDraftDestination, PdfExportInput  # noqa: PLC0415

        with pytest.raises(PdfExportStateError):
            pdf_export(
                PdfExportInput(
                    user_id="u1",
                    doc_id=doc_id,
                    destination=GmailDraftDestination(draft_id="d1"),
                )
            )

    def test_witness_must_confirm_presence_and_give_address(self):
        doc_id = self._open_certificate()
        self._step(doc_id, DIRECTOR)
        with pytest.raises(PdfSignerStepError, match="physically present"):
            self._step(doc_id, WITNESS, witness_address=ADDRESS)
        with pytest.raises(PdfSignerStepError, match="address"):
            self._step(doc_id, WITNESS, witness_present=True)

    def test_director_cannot_witness_themselves(self):
        doc_id = self._open_certificate()
        self._step(doc_id, DIRECTOR)
        with pytest.raises(PdfSignerStepError, match="cannot be the person"):
            self._step(
                doc_id,
                f"  {DIRECTOR.upper()} ",
                witness_address=ADDRESS,
                witness_present=True,
            )

    def test_stale_step_index_rejected(self):
        doc_id = self._open_certificate()
        self._step(doc_id, DIRECTOR, signer_index=0)
        with pytest.raises(PdfSignerStepError, match="not the current signer"):
            self._step(doc_id, DIRECTOR, signer_index=0)

    def test_cancel_mid_ceremony_discards_director_signature(self):
        doc_id = self._open_certificate()
        before = repo.load_document(doc_id, "u1").current_bytes
        self._step(doc_id, DIRECTOR)
        doc = abort_signing(
            doc_id=doc_id,
            user_id="u1",
            reason="user_cancelled_in_app",
            channel="app",
            back_to_open=True,
        )
        assert doc.status == repo.PDF_STATUS_OPEN
        assert doc.current_bytes == before
        assert doc.signers_completed == 0
        assert (doc.audit or [])[-1]["discarded_signatures"] == 1


class TestPlanValidation(_Base):
    def test_witness_first_rejected(self):
        opened = self._open(make_share_certificate_pdf())
        plan = list(reversed(_director_and_witness()))
        with pytest.raises(PdfSignatureRequestError, match="witness attests"):
            self._request_plan(opened.doc_id, plan)

    def test_shared_signature_field_rejected(self):
        opened = self._open(make_share_certificate_pdf())
        same = SignaturePlacement(field_name="director_signature")
        plan = [
            SignerSpec(role="director", placement=same),
            SignerSpec(role="signer", placement=same),
        ]
        with pytest.raises(PdfSignatureRequestError, match="share a signature"):
            self._request_plan(opened.doc_id, plan)

    def test_name_field_must_be_text(self):
        opened = self._open(make_share_certificate_pdf())
        plan = _director_and_witness(name_field="director_signature")
        with pytest.raises(PdfSignatureRequestError, match="writable text field"):
            self._request_plan(opened.doc_id, plan)

    def test_overlapping_stamps_rejected(self):
        opened = self._open(make_share_certificate_pdf())
        plan = [
            SignerSpec(
                role="director", placement=SignaturePlacement(page=1, x=72, y=100)
            ),
            SignerSpec(
                role="signer", placement=SignaturePlacement(page=1, x=80, y=105)
            ),
        ]
        with pytest.raises(PdfSignatureRequestError, match="overlap"):
            self._request_plan(opened.doc_id, plan)

    def test_placement_and_signers_are_exclusive(self):
        with pytest.raises(ValidationError, match="exactly one"):
            PdfRequestSignatureInput(doc_id="d", signers=None, placement=None)
        with pytest.raises(ValidationError, match="address_field applies only"):
            SignerSpec(
                role="director",
                placement=SignaturePlacement(field_name="x"),
                fields=SignerFields(address_field="a"),
            )

    def test_legacy_single_placement_unchanged(self):
        opened = self._open(make_acroform_pdf())
        result = pdf_request_signature(
            PdfRequestSignatureInput(
                user_id="u1",
                doc_id=opened.doc_id,
                placement=SignaturePlacement(field_name="signature"),
            )
        )
        assert result.signers[0].role == "signer"
        doc, _ = self._step(opened.doc_id, DIRECTOR)
        assert doc.status == repo.PDF_STATUS_SIGNED
        assert f"Signed by {DIRECTOR} on".encode() in doc.current_bytes
        info = PdfReader(io.BytesIO(doc.current_bytes)).metadata or {}
        # The embedded audit keeps the single-signer dict shape.
        assert json.loads(info["/MyMCPSignatureAudit"])["typed_name"] == DIRECTOR

    def test_two_plain_signers_are_both_labelled(self):
        # Only a lone default "Signer" keeps the unlabelled legacy stamp; two
        # role=signer parties (buyer/seller) each get their label.
        opened = self._open(make_flat_pdf())
        self._request_plan(
            opened.doc_id,
            [
                SignerSpec(
                    role="signer",
                    label="Buyer",
                    placement=SignaturePlacement(page=1, x=72, y=120),
                ),
                SignerSpec(
                    role="signer",
                    label="Seller",
                    placement=SignaturePlacement(page=1, x=320, y=120),
                ),
            ],
        )
        self._step(opened.doc_id, DIRECTOR)
        doc, _ = self._step(opened.doc_id, WITNESS)
        text = PdfReader(io.BytesIO(doc.current_bytes)).pages[0].extract_text()
        assert f"Signed by {DIRECTOR} (Buyer)" in text
        assert f"Signed by {WITNESS} (Seller)" in text
        info = PdfReader(io.BytesIO(doc.current_bytes)).metadata or {}
        audit = json.loads(info["/MyMCPSignatureAudit"])
        assert [s["label"] for s in audit["signers"]] == ["Buyer", "Seller"]

    def test_single_director_audit_records_role(self):
        opened = self._open(make_share_certificate_pdf())
        self._request_plan(opened.doc_id, _director_and_witness()[:1])
        doc, audit = self._step(opened.doc_id, DIRECTOR)
        assert doc.status == repo.PDF_STATUS_SIGNED
        assert audit.role == "director"
        info = PdfReader(io.BytesIO(doc.current_bytes)).metadata or {}
        record = json.loads(info["/MyMCPSignatureAudit"])
        assert record["signers"][0]["role"] == "director"


class TestCeremonySurfaces(_Base):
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
            user_id="u1", doc_id=doc_id, signers=_director_and_witness()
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
