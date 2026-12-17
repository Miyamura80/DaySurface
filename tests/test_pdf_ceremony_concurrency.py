"""Two clients or sessions acting on one ceremony: none may erase the other's work.

An edit and a signature request each read the document, work on it, then
write; these tests let the other call commit in between, the way two clients
(or a slow render) can in production. A session that cannot sign must leave
a ceremony already under way untouched.
"""

import asyncio
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from mcp_server.enhancers.base import EnhancedTool
from mcp_server.enhancers.pdf_forms import pdf_request_signature_enhanced
from models.pdf_forms import PdfEditInput, SetFieldOp
from models.pdf_signing import PdfRequestSignatureInput
from services.pdf import forms_svc, repo
from services.pdf.forms_svc import (
    PdfDocumentLockedError,
    pdf_edit,
    pdf_request_signature,
)
from tests.pdf_ceremony_harness import (
    DIRECTOR,
    CeremonyTestBase,
    director_and_witness,
)
from tests.pdf_fixtures import make_share_certificate_pdf


def _edit(doc_id: str, value: str):
    return pdf_edit(
        PdfEditInput(
            user_id="u1",
            doc_id=doc_id,
            ops=[SetFieldOp(name="witness_name", value=value)],
        )
    )


class TestEditRaces(CeremonyTestBase):
    def test_edit_finishing_after_a_signature_cannot_overwrite_the_stamp(self):
        doc_id = self._open(make_share_certificate_pdf(), filename="cert.pdf").doc_id
        real_render = forms_svc.render_pages

        def ceremony_starts_and_director_signs(*args, **kwargs):
            # While the edit is rendering, another client starts the
            # ceremony and the director signs.
            self._request_plan(doc_id, director_and_witness())
            self._step(doc_id, DIRECTOR)
            return real_render(*args, **kwargs)

        with (
            patch.object(forms_svc, "render_pages", ceremony_starts_and_director_signs),
            pytest.raises(PdfDocumentLockedError),
        ):
            _edit(doc_id, "Forged")
        doc = repo.load_document(doc_id, "u1")
        assert doc.signers_completed == 1
        assert b"Forged" not in doc.current_bytes

    def test_edit_committing_during_a_request_is_not_erased_by_cancel(self):
        doc_id = self._open(make_share_certificate_pdf(), filename="cert.pdf").doc_id
        real_open = forms_svc.open_ceremony

        def edit_commits_meanwhile(*args, **kwargs):
            result = real_open(*args, **kwargs)
            _edit(doc_id, "Late Edit")
            return result

        with (
            patch.object(forms_svc, "open_ceremony", edit_commits_meanwhile),
            pytest.raises(repo.PdfDocumentChangedError),
        ):
            self._request_plan(doc_id, director_and_witness())
        doc = repo.load_document(doc_id, "u1")
        # The request did not lock a stale copy: the document is still open
        # with the edit, and a fresh request locks the edited bytes.
        assert doc.status == "open"
        edited = doc.current_bytes
        self._request_plan(doc_id, director_and_witness())
        assert repo.load_document(doc_id, "u1").presign_bytes == edited


class TestNoSigningChannel(CeremonyTestBase):
    def test_resuming_without_a_channel_keeps_given_signatures(self, monkeypatch):
        monkeypatch.setenv("MCP_DISABLE_APPS", "1")
        doc_id = self._open_certificate()
        self._step(doc_id, DIRECTOR)
        before = repo.load_document(doc_id, "u1")
        ctx = MagicMock()
        ctx.configure_mock(**{"session.check_client_capability.return_value": False})
        ctx.elicit = AsyncMock()
        tool = EnhancedTool(
            ctx=ctx,
            input=PdfRequestSignatureInput(
                user_id="u1", doc_id=doc_id, signers=director_and_witness()
            ),
            service_fn=pdf_request_signature,
        )
        result = asyncio.run(pdf_request_signature_enhanced(tool))
        assert result.status == "signing_unavailable"
        after = repo.load_document(doc_id, "u1")
        assert after.status == "awaiting_signature"
        assert after.signers_completed == 1
        assert after.ceremony_id == before.ceremony_id
        assert after.current_bytes == before.current_bytes
