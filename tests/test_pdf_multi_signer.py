"""Multi-party signing: a director then a witness, on one device.

Covers the s44(2)(b) share-certificate case: ordered steps, the witness's
name/address/presence statement, one seal after the last signer, the edit
lock for the whole ceremony, revert-on-cancel, and the plan validation.
"""

import io
import json
from unittest.mock import patch

import pytest
from pydantic import ValidationError
from pypdf import PdfReader, PdfWriter

from models.pdf_forms import PdfEditInput, SetFieldOp
from models.pdf_signing import (
    PdfRequestSignatureInput,
    SignaturePlacement,
    SignerFields,
    SignerSpec,
)
from services.pdf import repo
from services.pdf.ceremony import (
    PdfSignatureRequestError,
    PdfSignerStepError,
    cancel_ceremony,
    plan_of,
    steps,
)
from services.pdf.forms_svc import (
    PdfDocumentLockedError,
    PdfExportStateError,
    pdf_edit,
    pdf_export,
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
    make_acroform_pdf,
    make_flat_pdf,
    make_share_certificate_pdf,
)


def _seal_status(data: bytes):
    from pyhanko.keys import load_cert_from_pemder  # noqa: PLC0415 - test-local
    from pyhanko.pdf_utils.reader import PdfFileReader  # noqa: PLC0415
    from pyhanko.sign.validation import validate_pdf_signature  # noqa: PLC0415
    from pyhanko_certvalidator import ValidationContext  # noqa: PLC0415

    from services.pdf.signing import sealing_cert_paths  # noqa: PLC0415

    cert_path, _ = sealing_cert_paths()
    vc = ValidationContext(
        trust_roots=[load_cert_from_pemder(str(cert_path))], allow_fetching=False
    )
    reader = PdfFileReader(io.BytesIO(data))
    sigs = reader.embedded_signatures
    return sigs, validate_pdf_signature(sigs[0], vc)


class TestDirectorAndWitnessCeremony(CeremonyTestBase):
    def test_full_ceremony_two_stamps_two_audits_one_seal(self):
        doc_id = self._open_certificate()
        unsigned = repo.load_document(doc_id, "u1").current_bytes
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
        assert "witness" not in audit["signers"][0]
        attestation = audit["signers"][1]["witness"]
        assert attestation["present_confirmed"] is True
        assert attestation["address"] == ADDRESS
        assert attestation["attests_signer_index"] == 0
        assert attestation["attests_name"] == DIRECTOR
        assert DIRECTOR in attestation["statement"]
        assert witness.document_sha256 != director.document_sha256
        import hashlib  # noqa: PLC0415

        assert witness.document_sha256 == hashlib.sha256(director_bytes).hexdigest()
        assert director.document_sha256 == hashlib.sha256(unsigned).hexdigest()
        # Exactly one seal, in the director's field, valid and intact.
        sigs, status = _seal_status(data)
        assert len(sigs) == 1
        assert sigs[0].field_name == "director_signature"
        assert status.intact and status.valid and status.trusted
        # Session audit trail records both steps.
        events = [e["event"] for e in doc.audit or []]
        assert events[-2:] == ["signer_signed", "signed"]

    def test_seal_never_lands_in_a_later_signers_field(self):
        # Director placed by coordinates, witness by field: the one seal goes
        # in a dedicated field, not the witness's.
        opened = self._open(make_share_certificate_pdf(), filename="cert.pdf")
        signers = director_and_witness()
        signers[0] = SignerSpec(
            role="director", placement=SignaturePlacement(page=1, x=72, y=120)
        )
        self._request_plan(opened.doc_id, signers)
        self._step(opened.doc_id, DIRECTOR)
        doc, _ = self._step(
            opened.doc_id, WITNESS, witness_address=ADDRESS, witness_present=True
        )
        sigs, _ = _seal_status(doc.current_bytes)
        assert sigs[0].field_name not in {"witness_signature", "director_signature"}

    def test_a_document_sealed_here_before_can_be_sealed_again(self):
        # A coordinate-first ceremony on a PDF that already carries the
        # platform seal must not try to sign into the occupied MyMCP-Seal.
        first = self._open(make_share_certificate_pdf(), filename="cert.pdf")
        signers = director_and_witness()
        signers[0] = SignerSpec(
            role="director", placement=SignaturePlacement(page=1, x=72, y=120)
        )
        self._request_plan(first.doc_id, signers)
        self._step(first.doc_id, DIRECTOR)
        sealed, _ = self._step(
            first.doc_id, WITNESS, witness_address=ADDRESS, witness_present=True
        )
        again = self._open(sealed.current_bytes, filename="cert-signed.pdf")
        self._request_plan(
            again.doc_id,
            [
                SignerSpec(
                    role="director", placement=SignaturePlacement(page=1, x=300, y=120)
                ),
                SignerSpec(
                    role="witness", placement=SignaturePlacement(page=1, x=300, y=40)
                ),
            ],
        )
        # The earlier seal was verified once, at request time: no step
        # re-validates it.
        with patch(
            "services.pdf.seal_check._sealed_here_and_unchanged",
            side_effect=AssertionError("earlier seal re-validated during a step"),
        ):
            self._step(again.doc_id, DIRECTOR)
            doc, _ = self._step(
                again.doc_id, WITNESS, witness_address=ADDRESS, witness_present=True
            )
        assert doc.status == repo.PDF_STATUS_SIGNED
        sigs, _ = _seal_status(doc.current_bytes)
        assert [s.field_name for s in sigs] == ["MyMCP-Seal", "MyMCP-Seal-2"]
        # The first ceremony's evidence survives, kept apart from the new one.
        info = PdfReader(io.BytesIO(doc.current_bytes)).metadata or {}
        audit = json.loads(info["/MyMCPSignatureAudit"])
        assert len(audit["signers"]) == 2
        first_info = PdfReader(io.BytesIO(sealed.current_bytes)).metadata or {}
        assert audit["earlier"] == json.loads(first_info["/MyMCPSignatureAudit"])
        assert audit["earlier"]["signers"][1]["witness"]["present_confirmed"] is True

    def test_unsealed_audit_claims_are_not_carried_forward(self):
        # Anyone can write the audit key into an uploaded PDF; without this
        # server's intact seal it must not appear as earlier evidence.
        writer = PdfWriter(
            clone_from=PdfReader(io.BytesIO(make_share_certificate_pdf()))
        )
        writer.add_metadata(
            {
                "/MyMCPSignatureAudit": json.dumps(
                    {"signers": [{"typed_name": "Forged"}]}
                )
            }
        )
        buffer = io.BytesIO()
        writer.write(buffer)
        opened = self._open(buffer.getvalue(), filename="forged.pdf")
        result = self._request_plan(opened.doc_id, director_and_witness())
        # The user hears that the claimed earlier record is being dropped.
        assert "could not be verified" in result.guidance
        self._step(opened.doc_id, DIRECTOR)
        doc, _ = self._step(
            opened.doc_id, WITNESS, witness_address=ADDRESS, witness_present=True
        )
        info = PdfReader(io.BytesIO(doc.current_bytes)).metadata or {}
        audit = json.loads(info["/MyMCPSignatureAudit"])
        assert "earlier" not in audit
        assert "Forged" not in json.dumps(audit)

    def test_witness_address_stamped_without_address_field(self):
        opened = self._open(make_share_certificate_pdf())
        self._request_plan(
            opened.doc_id, director_and_witness(name_field="witness_name")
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

    def test_presence_confirmation_refused_on_a_non_witness_step(self):
        doc_id = self._open_certificate()
        with pytest.raises(PdfSignerStepError, match="not a witness"):
            self._step(doc_id, DIRECTOR, witness_present=True)
        assert repo.load_document(doc_id, "u1").signers_completed == 0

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
        doc = self._cancel(doc_id, expect_signed=1)
        assert doc.status == repo.PDF_STATUS_OPEN
        assert doc.current_bytes == before
        assert doc.signers_completed == 0
        assert (doc.audit or [])[-1]["discarded_signatures"] == 1

    def _cancel(self, doc_id: str, **kw):
        return cancel_ceremony(
            doc_id=doc_id,
            user_id="u1",
            reason="user_cancelled_in_app",
            channel="app",
            **kw,
        )

    def test_cancel_refused_when_a_signature_landed_unseen(self):
        # The app showed 0 signatures; the director signed on another screen.
        doc_id = self._open_certificate()
        self._step(doc_id, DIRECTOR)
        with pytest.raises(PdfSignerStepError, match="1 signature"):
            self._cancel(doc_id, expect_signed=0)
        doc = repo.load_document(doc_id, "u1")
        assert doc.status == repo.PDF_STATUS_AWAITING_SIGNATURE
        assert doc.signers_completed == 1

    def test_cancel_racing_a_step_still_restores_unsigned_bytes(self):
        # A step lands between the cancel's read and its write: the cancel
        # re-reads and restores the pre-ceremony bytes, never the stamped ones.
        doc_id = self._open_certificate()
        before = repo.load_document(doc_id, "u1").current_bytes
        real_load = steps.load_document
        calls = {"n": 0}

        def load_then_sign(d_id, u_id):
            doc = real_load(d_id, u_id)
            calls["n"] += 1
            if calls["n"] == 1:
                self._step(doc_id, DIRECTOR)
            return doc

        with patch.object(steps, "load_document", load_then_sign):
            doc = self._cancel(doc_id)
        assert doc.status == repo.PDF_STATUS_OPEN
        assert doc.current_bytes == before
        assert doc.presign_bytes is None
        assert (doc.audit or [])[-1]["discarded_signatures"] == 1

    def test_stale_step_after_restart_rejected(self):
        # A step from a cancelled ceremony must not land on its replacement.
        doc_id = self._open_certificate()
        old = repo.load_document(doc_id, "u1")
        self._cancel(doc_id)
        self._request_plan(doc_id, director_and_witness())
        real_load = steps.load_document

        def stale(d_id, u_id):
            doc = real_load(d_id, u_id)
            doc.ceremony_id = old.ceremony_id
            return doc

        with (
            patch.object(steps, "load_document", stale),
            pytest.raises(repo.PdfCeremonyReplacedError),
        ):
            self._step(doc_id, DIRECTOR)
        assert repo.load_document(doc_id, "u1").signers_completed == 0

    def test_rollback_does_not_cancel_a_newer_ceremony(self):
        doc_id = self._open_certificate()
        old_id = repo.load_document(doc_id, "u1").ceremony_id
        self._cancel(doc_id)
        self._request_plan(doc_id, director_and_witness())
        with pytest.raises(repo.PdfCeremonyReplacedError):
            self._cancel(doc_id, expect_ceremony=old_id)
        doc = repo.load_document(doc_id, "u1")
        assert doc.status == repo.PDF_STATUS_AWAITING_SIGNATURE

    def test_cancel_with_no_ceremony_is_refused(self):
        doc_id = self._open_certificate()
        self._cancel(doc_id)
        with pytest.raises(PdfSignerStepError, match="no signing ceremony"):
            self._cancel(doc_id)


class TestPlanValidation(CeremonyTestBase):
    def test_witness_first_rejected(self):
        opened = self._open(make_share_certificate_pdf())
        plan = list(reversed(director_and_witness()))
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
        plan = director_and_witness(name_field="director_signature")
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

    @pytest.mark.parametrize("label", [None, "signer", "Signer"])
    def test_one_signer_list_is_never_legacy(self, label):
        # The old format follows from the request shape (placement=), never
        # from the label text: a one-entry signers list gets the new format.
        opened = self._open(make_acroform_pdf())
        spec = SignerSpec(
            role="signer", placement=SignaturePlacement(field_name="signature")
        )
        if label is not None:
            spec = spec.model_copy(update={"label": label})
        self._request_plan(opened.doc_id, [spec])
        assert plan_of(repo.load_document(opened.doc_id, "u1")).legacy is False
        doc, _ = self._step(opened.doc_id, DIRECTOR)
        info = PdfReader(io.BytesIO(doc.current_bytes)).metadata or {}
        audit = json.loads(info["/MyMCPSignatureAudit"])
        assert audit["ceremony"] == "multi_party"
        assert audit["signers"][0]["typed_name"] == DIRECTOR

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
        self._request_plan(opened.doc_id, director_and_witness()[:1])
        doc, audit = self._step(opened.doc_id, DIRECTOR)
        assert doc.status == repo.PDF_STATUS_SIGNED
        assert audit.role == "director"
        info = PdfReader(io.BytesIO(doc.current_bytes)).metadata or {}
        record = json.loads(info["/MyMCPSignatureAudit"])
        assert record["signers"][0]["role"] == "director"
