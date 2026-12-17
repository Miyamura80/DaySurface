"""Acceptance: GPU-EVM Ltd share certificate executed under CA 2006 s44(2)(b).

A sole director signs in the presence of a witness who attests. End to end
through the real services and app-only signing tools; Gmail is the in-repo
fake backend (GMAIL_FAKE_BACKEND=1), so draft attachment handling runs the
real gmail_add_attachment / gmail_remove_attachment code.

1. open a one-page certificate (director signature line; witness signature,
   name and address fields);
2. request signatures: director, then witness;
3. director types their name; witness types name + address, confirms presence;
4. export to the draft, replacing the original attachment;
5. the exported PDF has both stamps, both audit records, the witness's name
   and address, and exactly one seal; edits between the two signatures fail;
6. (legacy single-placement calls: see test_pdf_multi_signer.py and the
   unchanged test_pdf_signing.py suite).
"""

import asyncio
import base64
import io
import json
from unittest.mock import MagicMock

import pytest
from pypdf import PdfReader

from mcp_server.app_tools import pdf_signer as app_tools
from models.gmail import (
    AttachmentInput,
    GmailComposeInput,
    GmailGetAttachmentInput,
    GmailGetDraftInput,
)
from models.pdf_forms import (
    GmailDraftDestination,
    PdfEditInput,
    PdfExportInput,
    PdfOpenInput,
    SetFieldOp,
    UploadSource,
)
from models.pdf_signing import (
    PdfRequestSignatureInput,
    SignaturePlacement,
    SignerFields,
    SignerSpec,
    WitnessInput,
)
from services.gmail_drafts_svc import gmail_compose, gmail_get_draft
from services.gmail_messages_svc import gmail_get_attachment
from services.pdf.forms_svc import (
    PdfDocumentLockedError,
    PdfExportStateError,
    pdf_edit,
    pdf_export,
    pdf_open,
    pdf_request_signature,
)
from tests.pdf_fixtures import make_share_certificate_pdf
from tests.pdf_harness import PdfSigningTestBase

DIRECTOR = "Eito Miyamura"
WITNESS = "Jane Witness"
ADDRESS = "1 Example Street, London, EC1A 1AA"


def _seals(data: bytes):
    from pyhanko.keys import load_cert_from_pemder  # noqa: PLC0415 - test-local
    from pyhanko.pdf_utils.reader import PdfFileReader  # noqa: PLC0415
    from pyhanko.sign.validation import validate_pdf_signature  # noqa: PLC0415
    from pyhanko_certvalidator import ValidationContext  # noqa: PLC0415

    from services.pdf.signing import sealing_cert_paths  # noqa: PLC0415

    cert_path, _ = sealing_cert_paths()
    vc = ValidationContext(
        trust_roots=[load_cert_from_pemder(str(cert_path))], allow_fetching=False
    )
    sigs = PdfFileReader(io.BytesIO(data)).embedded_signatures
    return sigs, [validate_pdf_signature(s, vc) for s in sigs]


class TestShareCertificateAcceptance(PdfSigningTestBase):
    @pytest.fixture(autouse=True)
    def _fake_gmail(self, monkeypatch):
        monkeypatch.setenv("GMAIL_FAKE_BACKEND", "1")

    def test_director_and_witness_execute_certificate(self):
        original = make_share_certificate_pdf()
        draft = gmail_compose(
            GmailComposeInput(
                to="registrar@example.com",
                subject="Executed share certificate",
                body="Attached.",
                attachments=[
                    AttachmentInput(
                        filename="cert.pdf",
                        mime_type="application/pdf",
                        data_base64=base64.b64encode(original).decode(),
                    )
                ],
            )
        )

        # 1. Open the certificate.
        opened = pdf_open(
            PdfOpenInput(
                user_id="u1",
                source=UploadSource(
                    filename="cert.pdf",
                    data_base64=base64.b64encode(original).decode(),
                ),
            )
        )
        names = {f.name: f.field_type for f in opened.fields}
        assert names == {
            "director_signature": "signature",
            "witness_signature": "signature",
            "witness_name": "text",
            "witness_address": "text",
        }

        # 2. Director, then witness.
        requested = pdf_request_signature(
            PdfRequestSignatureInput(
                user_id="u1",
                doc_id=opened.doc_id,
                signers=[
                    SignerSpec(
                        role="director",
                        placement=SignaturePlacement(field_name="director_signature"),
                    ),
                    SignerSpec(
                        role="witness",
                        placement=SignaturePlacement(field_name="witness_signature"),
                        fields=SignerFields(
                            name_field="witness_name", address_field="witness_address"
                        ),
                    ),
                ],
            )
        )
        assert [s.role for s in requested.signers] == ["director", "witness"]
        assert "physically present" in requested.guidance

        # 3a. The director signs in the signing app.
        ctx = MagicMock()
        ctx.configure_mock(**{"session.check_client_capability.return_value": False})
        step = asyncio.run(
            app_tools.sign(
                ctx,
                opened.doc_id,
                ceremony_id=self._ceremony(opened.doc_id),
                signer_index=0,
                typed_name=DIRECTOR,
                consent=True,
                user_id="u1",
            )
        )
        assert step.status == "step_signed"

        # 5 (part). Between signatures the document cannot be edited or exported.
        with pytest.raises(PdfDocumentLockedError):
            pdf_edit(
                PdfEditInput(
                    user_id="u1",
                    doc_id=opened.doc_id,
                    ops=[SetFieldOp(name="witness_address", value="Elsewhere")],
                )
            )
        with pytest.raises(PdfExportStateError):
            pdf_export(
                PdfExportInput(
                    user_id="u1",
                    doc_id=opened.doc_id,
                    destination=GmailDraftDestination(draft_id=draft.draft_id),
                )
            )
        witness_view = app_tools.get_document(opened.doc_id, user_id="u1")
        assert witness_view.signers[1].witness_statement == (
            f"I confirm I was physically present when {DIRECTOR} signed."
        )

        # 3b. The witness signs, giving name and address and confirming presence.
        final = asyncio.run(
            app_tools.sign(
                ctx,
                opened.doc_id,
                ceremony_id=self._ceremony(opened.doc_id),
                signer_index=1,
                typed_name=WITNESS,
                consent=True,
                user_id="u1",
                witness=WitnessInput(address=ADDRESS, present=True),
            )
        )
        assert final.status == "signed"

        # 4. Export, replacing the original attachment on the draft.
        exported = pdf_export(
            PdfExportInput(
                user_id="u1",
                doc_id=opened.doc_id,
                destination=GmailDraftDestination(
                    draft_id=draft.draft_id, replace_original=True
                ),
            )
        )
        assert exported.filename == "cert-signed.pdf"
        assert exported.replaced_attachments == ["cert.pdf"]
        on_draft = gmail_get_draft(GmailGetDraftInput(draft_id=draft.draft_id))
        assert [a.filename for a in on_draft.attachments] == ["cert-signed.pdf"]
        att = on_draft.attachments[0]
        signed_pdf = base64.b64decode(
            gmail_get_attachment(
                GmailGetAttachmentInput(
                    message_id=att.message_id or "",
                    attachment_id=att.attachment_id or "",
                )
            ).data_base64
        )

        # 5. What the registrar receives.
        reader = PdfReader(io.BytesIO(signed_pdf))
        text = reader.pages[0].extract_text()
        assert f"Signed by {DIRECTOR} (Director)" in text
        assert f"Signed by {WITNESS} (Witness)" in text
        assert f"Witness to the signature of {DIRECTOR}" in text
        fields = reader.get_fields() or {}
        assert fields["witness_name"].get("/V") == WITNESS
        assert fields["witness_address"].get("/V") == ADDRESS
        audit = json.loads((reader.metadata or {})["/MyMCPSignatureAudit"])
        records = audit["signers"]
        assert [(r["role"], r["typed_name"]) for r in records] == [
            ("director", DIRECTOR),
            ("witness", WITNESS),
        ]
        for record in records:
            assert record["signed_at_utc"] and len(record["document_sha256"]) == 64
        assert records[1]["witness"]["present_confirmed"] is True
        assert records[1]["witness"]["address"] == ADDRESS
        sigs, statuses = _seals(signed_pdf)
        assert len(sigs) == 1, "exactly one final lock"
        assert statuses[0].intact and statuses[0].valid
