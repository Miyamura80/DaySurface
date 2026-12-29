"""Tests for the signing gate (US-005) and the signing engine (US-007).

Covers the pdf_request_signature state machine, the stamp + audit + PAdES
seal pipeline, seal validation against the dev certificate, and tamper
detection - the PRD's success metrics for the ceremony.
"""

import io

import pytest
from pydantic import ValidationError
from pypdf import PdfReader, PdfWriter
from pypdf.generic import (
    DictionaryObject,
    NameObject,
    NumberObject,
    TextStringObject,
)

from models.pdf_signing import SignaturePlacement
from services.pdf import ceremony, repo, seal_check, signing
from services.pdf.ceremony import PdfSignatureRequestError
from tests.pdf_fixtures import make_acroform_pdf, make_flat_pdf
from tests.pdf_harness import PdfSigningTestBase


def _validate_seal(data: bytes):
    """Validate the newest embedded signature against the dev trust root."""
    from pyhanko.keys import load_cert_from_pemder  # noqa: PLC0415 - test-local
    from pyhanko.pdf_utils.reader import PdfFileReader  # noqa: PLC0415
    from pyhanko.sign.validation import validate_pdf_signature  # noqa: PLC0415
    from pyhanko_certvalidator import ValidationContext  # noqa: PLC0415

    cert_path, _ = signing.sealing_cert_paths()
    vc = ValidationContext(
        trust_roots=[load_cert_from_pemder(str(cert_path))], allow_fetching=False
    )
    reader = PdfFileReader(io.BytesIO(data))
    assert reader.embedded_signatures, "no embedded signature found"
    return validate_pdf_signature(reader.embedded_signatures[0], vc)


class TestPdfRequestSignature(PdfSigningTestBase):
    def test_field_placement_locks_document(self):
        opened = self._open(make_acroform_pdf())
        result = self._request(
            opened.doc_id, SignaturePlacement(field_name="signature")
        )
        assert result.status == "awaiting_user_signature"
        assert "cannot sign" in result.guidance.lower() or "user" in result.guidance
        doc = repo.load_document(opened.doc_id, "u1")
        assert doc.status == repo.PDF_STATUS_AWAITING_SIGNATURE
        assert (doc.placement or {}).get("field_name") == "signature"
        assert (doc.audit or [])[-1]["event"] == "signature_requested"

    def test_coordinate_placement_for_flat_pdf(self):
        opened = self._open(make_flat_pdf())
        result = self._request(
            opened.doc_id, SignaturePlacement(page=1, x=140.0, y=545.0)
        )
        assert result.status == "awaiting_user_signature"

    def test_non_signature_field_rejected(self):
        opened = self._open(make_acroform_pdf())
        with pytest.raises(PdfSignatureRequestError) as exc:
            self._request(opened.doc_id, SignaturePlacement(field_name="full_name"))
        assert "not a signature field" in str(exc.value)

    def test_unknown_field_rejected(self):
        opened = self._open(make_acroform_pdf())
        with pytest.raises(PdfSignatureRequestError):
            self._request(opened.doc_id, SignaturePlacement(field_name="ghost"))

    def test_both_placement_forms_rejected_by_model(self):
        # The shape rule (XOR) lives on the model itself, so an invalid
        # placement never even reaches the service.
        with pytest.raises(ValidationError, match="not both"):
            SignaturePlacement(field_name="signature", page=1, x=1.0, y=1.0)

    def test_incomplete_coordinates_rejected_by_model(self):
        with pytest.raises(ValidationError, match="all of page, x, y"):
            SignaturePlacement(page=1, x=10.0)

    def test_page_out_of_range_rejected(self):
        opened = self._open(make_flat_pdf())
        with pytest.raises(PdfSignatureRequestError):
            self._request(opened.doc_id, SignaturePlacement(page=7, x=1.0, y=1.0))

    def test_second_request_is_idempotent(self):
        doc_id = self._open_awaiting()
        result = self._request(doc_id, SignaturePlacement(field_name="signature"))
        assert result.status == "awaiting_user_signature"

    def test_presigned_document_disclosed_in_guidance(self):
        opened = self._open(make_acroform_pdf(signed_sig_field=True))
        result = self._request(
            opened.doc_id, SignaturePlacement(page=1, x=140.0, y=545.0)
        )
        assert "invalidate" in result.guidance
        doc = repo.load_document(opened.doc_id, "u1")
        last = (doc.audit or [])[-1]
        assert last["invalidates_existing_signatures"] == ["signature"]

    def test_already_signed_rejected(self):
        doc_id = self._open_awaiting()
        self._sign(doc_id)
        with pytest.raises(PdfSignatureRequestError) as exc:
            self._request(doc_id, SignaturePlacement(field_name="signature"))
        assert "already signed" in str(exc.value)


class TestPerformSigning(PdfSigningTestBase):
    def test_full_ceremony_produces_valid_seal(self):
        doc_id = self._open_awaiting()
        doc, audit = self._sign(doc_id)
        assert doc.status == repo.PDF_STATUS_SIGNED
        # Visible stamp + printed metadata are in the (uncompressed) bytes.
        assert b"Eito Miyamura" in doc.current_bytes
        assert b"Signed by Eito Miyamura" in doc.current_bytes
        # Audit trail embedded in the PDF and recorded on the session.
        assert b"MyMCPSignatureAudit" in doc.current_bytes
        last = (doc.audit or [])[-1]
        assert last["event"] == "signed"
        assert last["typed_name"] == "Eito Miyamura"
        assert last["consent"] is True
        assert last["channel"] == "app"
        assert last["confirmed_via_elicitation"] is True
        assert len(last["document_sha256"]) == 64
        # The PAdES seal verifies against the server certificate.
        status = _validate_seal(doc.current_bytes)
        assert status.intact
        assert status.valid
        assert status.trusted

    def test_coordinate_placement_stamp(self):
        opened = self._open(make_flat_pdf())
        self._request(opened.doc_id, SignaturePlacement(page=1, x=140.0, y=545.0))
        doc, _ = self._sign(opened.doc_id)
        assert b"Eito Miyamura" in doc.current_bytes
        assert _validate_seal(doc.current_bytes).intact

    def test_text_placeholder_in_an_unused_signature_field_does_not_block(self):
        # Some forms store a plain string such as (Unsigned) in an empty
        # signature field's /V. pyHanko reads every /V as a signature
        # dictionary, so checking for an earlier seal must not crash on it.
        writer = PdfWriter(clone_from=PdfReader(io.BytesIO(make_acroform_pdf())))
        for annot in writer.pages[0].annotations or []:
            field = annot.get_object()
            if field.get("/FT") == "/Sig":
                field[NameObject("/V")] = TextStringObject("Unsigned")
        # The audit key makes the reader go on to validate the signatures.
        writer.add_metadata({"/MyMCPSignatureAudit": "{}"})
        buffer = io.BytesIO()
        writer.write(buffer)
        embedded = seal_check.read_embedded_audit(buffer.getvalue())
        assert embedded.claimed and embedded.record is None
        opened = self._open(buffer.getvalue())
        self._request(opened.doc_id, SignaturePlacement(page=1, x=140.0, y=300.0))
        doc, _ = self._sign(opened.doc_id)
        assert b"Eito Miyamura" in doc.current_bytes

    def test_a_non_text_audit_key_counts_as_a_dropped_claim(self):
        # A forged or malformed key must still be disclosed as dropped.
        writer = PdfWriter(clone_from=PdfReader(io.BytesIO(make_acroform_pdf())))
        # add_metadata would coerce the value to text; write the raw number.
        writer.add_metadata({"/Producer": "test"})
        ref = writer._info  # noqa: SLF001 - pypdf has no public raw setter
        info = ref.get_object() if ref is not None else None
        assert isinstance(info, DictionaryObject)
        info[NameObject("/MyMCPSignatureAudit")] = NumberObject(7)
        buffer = io.BytesIO()
        writer.write(buffer)
        embedded = seal_check.read_embedded_audit(buffer.getvalue())
        assert embedded.claimed and embedded.dropped

    def test_a_damaged_audit_object_is_dropped_not_raised(self):
        # The key points at an indirect object whose body is garbage.
        writer = PdfWriter(clone_from=PdfReader(io.BytesIO(make_acroform_pdf())))
        writer.add_metadata({"/Producer": "test"})
        ref = writer._add_object(TextStringObject("AUDITBODY"))  # noqa: SLF001
        info = writer._info.get_object() if writer._info else None  # noqa: SLF001
        assert isinstance(info, DictionaryObject)
        info[NameObject("/MyMCPSignatureAudit")] = ref
        buffer = io.BytesIO()
        writer.write(buffer)
        good = buffer.getvalue()
        assert good.count(b"(AUDITBODY)") == 1
        # Same length, so every cross-reference offset stays valid and only
        # the audit object itself is broken.
        damaged = good.replace(b"(AUDITBODY)", b"<<<<[[[[[[[")
        assert len(damaged) == len(good)
        embedded = seal_check.read_embedded_audit(damaged)
        assert embedded.claimed and embedded.dropped

    def test_tampering_is_detected(self):
        doc_id = self._open_awaiting()
        doc, _ = self._sign(doc_id)
        tampered = doc.current_bytes.replace(b"Signed by", b"S1gned by", 1)
        assert tampered != doc.current_bytes
        status = _validate_seal(tampered)
        assert status.intact is False

    def test_wrong_state_rejected(self):
        opened = self._open(make_acroform_pdf())
        with pytest.raises(signing.PdfSigningStateError):
            self._sign(opened.doc_id)

    def test_double_sign_rejected(self):
        doc_id = self._open_awaiting()
        self._sign(doc_id)
        with pytest.raises(signing.PdfSigningStateError):
            self._sign(doc_id)

    def test_empty_name_rejected(self):
        doc_id = self._open_awaiting()
        with pytest.raises(signing.PdfSigningInputError):
            self._sign(doc_id, typed_name="   ")
        # Failed attempt must not consume the awaiting state.
        assert (
            repo.load_document(doc_id, "u1").status
            == repo.PDF_STATUS_AWAITING_SIGNATURE
        )

    def test_missing_consent_rejected(self):
        doc_id = self._open_awaiting()
        with pytest.raises(signing.PdfSigningInputError):
            self._sign(doc_id, consent=False)

    def test_stale_rejection_never_audits_after_signed(self):
        # Race: a rejected submission carrying a stale 'awaiting' row must
        # not append sign_rejected to a document that has since been sealed.
        doc_id = self._open_awaiting()
        stale = repo.load_document(doc_id, "u1")
        self._sign(doc_id)
        with pytest.raises(signing.PdfSigningInputError):
            signing.validate_ceremony(stale, "   ", True)
        events = [e["event"] for e in repo.load_document(doc_id, "u1").audit or []]
        assert "sign_rejected" not in events
        assert events[-1] == "signed"

    def test_rejected_submission_is_audited_while_awaiting(self):
        doc_id = self._open_awaiting()
        doc = repo.load_document(doc_id, "u1")
        with pytest.raises(signing.PdfSigningInputError):
            signing.validate_ceremony(doc, "", True)
        events = [e["event"] for e in repo.load_document(doc_id, "u1").audit or []]
        assert events[-1] == "sign_rejected"

    def test_non_latin1_name_rejected(self):
        # The stamp face is standard-14 Helvetica (Latin-1): a CJK name would
        # silently render as '?' on a legal document, so it must be refused.
        doc_id = self._open_awaiting()
        with pytest.raises(signing.PdfSigningInputError) as exc:
            self._sign(doc_id, typed_name="宮村英人")
        assert "cannot render" in str(exc.value)
        assert (
            repo.load_document(doc_id, "u1").status
            == repo.PDF_STATUS_AWAITING_SIGNATURE
        )

    def test_signed_output_reports_seal_on_reinspection(self):
        # Round-trip: our own sealed output, re-opened, must surface as a
        # document carrying an existing signature (gap-2 detection works on
        # real pyHanko signatures, not just synthetic /V dicts). Field-based
        # placement signs the USER'S chosen field, not a separate seal field.
        from services.pdf.inspection import inspect_pdf  # noqa: PLC0415 - test-local

        doc_id = self._open_awaiting()
        doc, _ = self._sign(doc_id)
        inspection = inspect_pdf(doc.current_bytes, include_text_layout=False)
        assert inspection.existing_signatures == ["signature"]

    def test_coordinate_placement_seals_platform_field(self):
        # Flat PDFs have no signature field to sign into; the seal creates
        # the platform field.
        from services.pdf.inspection import inspect_pdf  # noqa: PLC0415 - test-local

        opened = self._open(make_flat_pdf())
        self._request(opened.doc_id, SignaturePlacement(page=1, x=140.0, y=545.0))
        doc, _ = self._sign(opened.doc_id)
        inspection = inspect_pdf(doc.current_bytes, include_text_layout=False)
        assert inspection.existing_signatures == ["MyMCP-Seal"]

    def test_cancel_back_to_open(self):
        doc_id = self._open_awaiting()
        doc = ceremony.cancel_ceremony(
            doc_id=doc_id,
            user_id="u1",
            reason="user_cancelled_in_app",
            channel="app",
        )
        assert doc.status == repo.PDF_STATUS_OPEN
        assert doc.ceremony_id is None
        assert (doc.audit or [])[-1]["event"] == "sign_aborted"

    def test_declined_confirmation_stays_awaiting(self):
        doc_id = self._open_awaiting()
        ceremony_id = repo.load_document(doc_id, "u1").ceremony_id
        assert ceremony_id is not None
        doc = ceremony.record_declined_confirmation(
            doc_id=doc_id,
            user_id="u1",
            reason="host_confirmation_declined",
            channel="app",
            ceremony_id=ceremony_id,
        )
        assert doc.status == repo.PDF_STATUS_AWAITING_SIGNATURE
        assert (doc.audit or [])[-1]["reason"] == "host_confirmation_declined"

    def test_late_decline_never_lands_in_a_newer_ceremony(self):
        doc_id = self._open_awaiting()
        before = repo.load_document(doc_id, "u1")
        with pytest.raises(repo.PdfCeremonyReplacedError):
            ceremony.record_declined_confirmation(
                doc_id=doc_id,
                user_id="u1",
                reason="host_confirmation_declined",
                channel="app",
                ceremony_id="an-earlier-ceremony",
            )
        assert repo.load_document(doc_id, "u1").audit == before.audit

    def test_dev_cert_is_cached(self):
        first = signing.sealing_cert_paths()
        stat_before = first[0].stat().st_mtime_ns
        second = signing.sealing_cert_paths()
        assert first == second
        assert second[0].stat().st_mtime_ns == stat_before


def test_long_stamp_lines_shrink_to_the_validated_width():
    import re  # noqa: PLC0415 - test-local

    long_meta = (
        "Signed by Alexandra Montgomery (Managing Director) on "
        "2026-12-17T18:17:29+00:00"
    )
    content = signing._stamp_content(72.0, 100.0, "Alexandra Montgomery", [long_meta])
    runs = re.findall(
        rb"/MyMCPSigF\d ([\d.]+) Tf [\d.]+ [\d.]+ Td \((.*?)\) Tj", content
    )
    assert len(runs) == 2
    for size, escaped in runs:
        text = escaped.replace(rb"\(", b"(").replace(rb"\)", b")")
        width = len(text) * signing._HELVETICA_EM_BOUND * float(size)
        assert width <= signing._STAMP_WIDTH + 0.01
    # Short lines keep the normal size.
    short = signing._stamp_content(72.0, 100.0, "Ann", ["Signed by Ann"])
    assert b"%.2f Tf" % signing._META_FONT_SIZE in short
