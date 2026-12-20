"""New PDF sources/destinations, add_field, and pdf_list_sessions.

- sources: upload (base64) and url (SSRF-guarded, IP-pinned fetch);
- destinations: download (signed link or bytes) and gmail_draft
  replace_original;
- pdf_edit add_field on a flat PDF, then signing into the new field;
- pdf_list_sessions status reporting.
"""

import base64
import datetime as dt
import socket
import time
from unittest.mock import patch

import httpx
import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError

from api_server.routes import pdf_download as route
from models.gmail import (
    AttachmentUpload,
    GmailDraftAttachment,
    GmailDraftAttachmentsResult,
)
from models.pdf_forms import (
    AddFieldOp,
    DownloadDestination,
    GmailDraftDestination,
    PdfDocStatus,
    PdfEditInput,
    PdfExportInput,
    SetFieldOp,
    UploadSource,
    UrlSource,
)
from models.pdf_sessions import PdfListSessionsInput
from models.pdf_signing import SignaturePlacement
from services import _ssrf_guard as ssrf_guard
from services import gmail_attachments_svc as attachments_svc
from services import pdf_gmail_bridge as bridge
from services.pdf import download, sources
from services.pdf.edit_engine import PdfEditBatchError
from services.pdf.forms_svc import pdf_edit, pdf_export
from services.pdf.ports import ExportContext, resolve_source
from services.pdf.sessions_svc import pdf_list_sessions
from tests.pdf_fixtures import make_acroform_pdf, make_flat_pdf
from tests.pdf_harness import PdfSigningTestBase
from tests.pdf_url_mocks import PDF, fake_addrinfo, fake_client
from tests.test_template import TestTemplate


class TestUploadSource(TestTemplate):
    def test_upload_decodes_and_sanitizes_filename(self):
        resolved = resolve_source(
            "u1",
            UploadSource(
                filename="../../etc/cert.pdf",
                data_base64=base64.b64encode(PDF).decode(),
            ),
        )
        assert resolved.data == PDF
        assert resolved.filename == "cert.pdf"

    def test_bad_base64_rejected(self):
        with pytest.raises(sources.PdfSourceError, match="base64"):
            resolve_source("u1", UploadSource(filename="a.pdf", data_base64="!!!"))


class TestUrlSource(TestTemplate):
    def test_fetch_is_pinned_to_the_checked_address(self):
        seen = {}

        def handler(request: httpx.Request):
            seen.update(
                url=str(request.url),
                host=request.headers["host"],
                sni=request.extensions.get("sni_hostname"),
            )
            return httpx.Response(
                200,
                content=PDF,
                headers={"content-disposition": 'attachment; filename="cert.pdf"'},
            )

        with fake_addrinfo("93.184.216.34"), fake_client(handler):
            resolved = resolve_source(
                "u1", UrlSource(url="https://docs.example.com/x/y?id=1")
            )
        assert resolved.data == PDF
        assert resolved.filename == "cert.pdf"
        assert seen == {
            "url": "https://93.184.216.34/x/y?id=1",
            "host": "docs.example.com",
            "sni": "docs.example.com",
        }

    @pytest.mark.parametrize(
        "ip",
        [
            "127.0.0.1",
            "10.0.0.5",
            "169.254.169.254",
            "100.64.0.1",
            "::1",
            "fd00::1",
            "64:ff9b::7f00:1",  # NAT64 form of 127.0.0.1
            "2002:7f00:1::1",  # 6to4 form of 127.0.0.1
        ],
    )
    def test_non_public_addresses_refused(self, ip):
        with (
            fake_addrinfo(ip),
            fake_client(lambda r: httpx.Response(200, content=PDF)),
            pytest.raises(sources.PdfSourceError, match="non-public"),
        ):
            resolve_source("u1", UrlSource(url="https://internal.example/"))

    def test_redirect_to_private_address_refused(self):
        def handler(request):
            return httpx.Response(302, headers={"location": "https://evil.example/"})

        def addrinfo(host, port, **_kw):
            ip = "93.184.216.34" if host == "docs.example.com" else "10.1.2.3"
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (ip, port))]

        with (
            patch.object(ssrf_guard.socket, "getaddrinfo", side_effect=addrinfo),
            fake_client(handler),
            pytest.raises(sources.PdfSourceError, match="non-public"),
        ):
            resolve_source("u1", UrlSource(url="https://docs.example.com/a"))

    def test_http_and_credentials_refused(self):
        for url in ("http://docs.example.com/a.pdf", "https://u:p@docs.example.com/"):
            with pytest.raises(sources.PdfSourceError):
                resolve_source("u1", UrlSource(url=url))

    def test_oversize_body_refused(self):
        with (
            fake_addrinfo("93.184.216.34"),
            fake_client(lambda r: httpx.Response(200, content=b"x" * 64)),
            patch.object(sources.global_config.pdf_forms, "max_document_bytes", 32),
            pytest.raises(sources.PdfSourceError, match="over the 32-byte"),
        ):
            resolve_source("u1", UrlSource(url="https://docs.example.com/a"))

    def test_client_ignores_env_proxy(self):
        with sources._http_client(time.monotonic() + 5) as client:
            assert client.trust_env is False

    def test_a_timeout_becomes_a_source_error(self):
        # Mapping only; the real stalling-server deadline is exercised in
        # tests/test_ssrf_fetch_deadline.py::TestPdfUrlSourceDeadline.
        def handler(request):
            raise httpx.ReadTimeout("deadline", request=request)

        with (
            fake_addrinfo("93.184.216.34"),
            fake_client(handler),
            pytest.raises(sources.PdfSourceError, match="too long"),
        ):
            resolve_source("u1", UrlSource(url="https://docs.example.com/a"))

    def test_redirect_loop_capped(self):
        loop = lambda r: httpx.Response(302, headers={"location": "/again"})  # noqa: E731
        with (
            fake_addrinfo("93.184.216.34"),
            fake_client(loop),
            pytest.raises(sources.PdfSourceError, match="Too many redirects"),
        ):
            resolve_source("u1", UrlSource(url="https://docs.example.com/a"))


class TestDownloadDestination(PdfSigningTestBase):
    def _export(self, doc_id: str):
        return pdf_export(
            PdfExportInput(
                user_id="u1", doc_id=doc_id, destination=DownloadDestination()
            )
        )

    def test_result_carries_a_link_never_bytes(self):
        # FR-10: no PDF bytes in an LLM-visible result, whatever is asked.
        with pytest.raises(ValidationError):
            DownloadDestination.model_validate({"type": "download", "mode": "bytes"})
        opened = self._open(PDF)
        result = self._export(opened.doc_id)
        assert result.download is not None and result.download.url
        assert "JVBERi" not in result.model_dump_json()
        assert result.draft_id is None and result.attachments == []

    def test_link_serves_pdf_until_document_changes(self):
        opened = self._open(make_acroform_pdf(), filename="nda.pdf")
        result = self._export(opened.doc_id)
        link = result.download
        assert link is not None and link.url and link.expires_at_utc
        token = link.url.rsplit("/", 1)[-1]
        client = TestClient(_app())
        response = client.get(f"/pdf/download/{token}")
        assert response.status_code == 200
        assert response.content.startswith(b"%PDF-")
        assert 'filename="nda-filled.pdf"' in response.headers["content-disposition"]
        assert response.headers["cache-control"] == "no-store"
        assert response.headers["referrer-policy"] == "no-referrer"
        assert "noindex" in response.headers["x-robots-tag"]
        # An edit after export makes the old link stale.
        pdf_edit(
            PdfEditInput(
                user_id="u1",
                doc_id=opened.doc_id,
                ops=[SetFieldOp(name="full_name", value="Changed")],
            )
        )
        assert client.get(f"/pdf/download/{token}").status_code == 404

    def test_forged_and_expired_links_refused(self):
        opened = self._open(PDF)
        token = download.mint_token(
            doc_id=opened.doc_id,
            user_id="u1",
            filename="a.pdf",
            data=PDF,
            expires=dt.datetime.now(dt.UTC) - dt.timedelta(seconds=1),
        )
        client = TestClient(_app())
        assert client.get(f"/pdf/download/{token}").status_code == 404
        # One flipped character anywhere fails the AES-GCM tag.
        live = download.mint_token(
            doc_id=opened.doc_id,
            user_id="u1",
            filename="a.pdf",
            data=PDF,
            expires=dt.datetime.now(dt.UTC) + dt.timedelta(minutes=5),
        )
        for i in (0, len(live) // 2, len(live) - 2):
            flipped = live[:i] + ("A" if live[i] != "A" else "B") + live[i + 1 :]
            with pytest.raises(download.PdfDownloadLinkError):
                download.verify_token(flipped)
        missing = client.get("/pdf/download/garbage")
        assert missing.status_code == 404
        assert missing.headers["cache-control"] == "no-store"
        assert missing.headers["referrer-policy"] == "no-referrer"
        assert "noindex" in missing.headers["x-robots-tag"]

    def test_link_reveals_nothing_readable(self):
        # URLs outlive their 15 minutes in browser history and proxy logs:
        # no user id, document id or filename may be readable in them.
        opened = self._open(PDF, filename="Secret Share Cert.pdf")
        token = self._export(opened.doc_id).download.url.rsplit("/", 1)[-1]
        raw = base64.urlsafe_b64decode(token + "=" * (-len(token) % 4))
        # Markers long enough that random ciphertext cannot hold them by chance.
        for secret in (opened.doc_id.encode(), b"Secret Share Cert", b'{"d":"'):
            assert secret not in raw
        assert not raw.startswith(b"{")
        assert set(download.verify_token(token)) == {"d", "o", "f", "h", "e"}

    def test_link_for_another_owner_is_refused(self):
        # A validly signed link whose owner tag is not the document's owner.
        opened = self._open(PDF)
        token = download.mint_token(
            doc_id=opened.doc_id,
            user_id="someone-else",
            filename="a.pdf",
            data=PDF,
            expires=dt.datetime.now(dt.UTC) + dt.timedelta(minutes=5),
        )
        assert TestClient(_app()).get(f"/pdf/download/{token}").status_code == 404


def _app():
    from fastapi import FastAPI  # noqa: PLC0415 - minimal app, no middleware

    app = FastAPI()
    app.include_router(route.router)
    return app


def _att(name: str, size: int, att_id: str) -> GmailDraftAttachment:
    return GmailDraftAttachment(
        filename=name,
        mime_type="application/pdf",
        size=size,
        attachment_id=att_id,
        message_id="m",
    )


class TestReplaceOriginal(TestTemplate):
    _CTX = ExportContext(doc_id="d", original_filename="cert.pdf")

    def _deliver(self, destination, filename, current):
        """Run the real export path against a fake Gmail draft of ``current``."""
        files = [{"filename": n, "size": z, "attachmentId": i} for n, z, i in current]
        rebuilds = []

        def rebuild(svc, *, draft_id, message_id, parsed, attachment_uploads):
            del svc, message_id, parsed
            rebuilds.append([u.filename for u in attachment_uploads])
            return GmailDraftAttachmentsResult(
                draft_id=draft_id,
                attachments=[
                    _att(u.filename, 1, "new" if u.data_base64 != "kept" else "x")
                    for u in attachment_uploads
                ],
            )

        def keep(svc, message_id, a):
            del svc, message_id
            return AttachmentUpload(
                filename=a["filename"], mime_type="x", data_base64="kept"
            )

        with (
            patch.object(attachments_svc, "_get_gmail_client"),
            patch.object(
                attachments_svc,
                "_load_draft_for_attachment_edit",
                return_value=({}, "m1"),
            ),
            patch.object(attachments_svc, "_current_attachments", return_value=files),
            patch.object(attachments_svc, "_existing_to_upload", side_effect=keep),
            patch.object(
                attachments_svc, "_rebuild_preserving_content", side_effect=rebuild
            ),
        ):
            result = bridge._deliver_to_gmail_draft(
                "u1", destination, filename, b"%PDF-new", self._CTX
            )
        return result, rebuilds

    def test_original_replaced_in_one_rebuild(self):
        result, calls = self._deliver(
            GmailDraftDestination(draft_id="d1", replace_original=True),
            "cert-signed.pdf",
            [("cert.pdf", 100, "a"), ("cert.pdf", 100, "b"), ("notes.txt", 5, "c")],
        )
        # One draft rebuild, not one per removed file.
        assert calls == [["notes.txt", "cert-signed.pdf"]]
        assert result.replaced_attachments == ["cert.pdf", "cert.pdf"]
        assert [a.filename for a in result.attachments] == [
            "notes.txt",
            "cert-signed.pdf",
        ]

    def test_export_reusing_the_original_name_never_removes_itself(self):
        result, _ = self._deliver(
            GmailDraftDestination(draft_id="d1", replace_original=True),
            "cert.pdf",
            [("cert.pdf", 100, "a")],
        )
        assert result.replaced_attachments == ["cert.pdf"]
        assert [a.filename for a in result.attachments] == ["cert.pdf"]
        assert result.attachments[0].attachment_id == "new"

    def test_without_replace_original_nothing_is_removed(self):
        result, _ = self._deliver(
            GmailDraftDestination(draft_id="d1"),
            "cert-signed.pdf",
            [("cert.pdf", 100, "a")],
        )
        assert result.replaced_attachments == []
        assert not result.warnings
        assert len(result.attachments) == 2

    def test_nothing_to_replace_warns(self):
        result, _ = self._deliver(
            GmailDraftDestination(draft_id="d1", replace_original=True),
            "cert-signed.pdf",
            [("other.pdf", 100, "a")],
        )
        assert result.replaced_attachments == []
        assert result.warnings and "replace_original" in result.warnings[0]


class TestAddField(PdfSigningTestBase):
    def test_add_fields_to_flat_pdf_then_fill_and_sign(self):
        opened = self._open(make_flat_pdf())
        assert not opened.has_acroform
        result = pdf_edit(
            PdfEditInput(
                user_id="u1",
                doc_id=opened.doc_id,
                ops=[
                    AddFieldOp(
                        kind="signature",
                        name="sig",
                        page=1,
                        x=72,
                        y=100,
                        width=200,
                        height=40,
                    ),
                    AddFieldOp(
                        kind="date",
                        name="date",
                        page=1,
                        x=300,
                        y=100,
                        width=100,
                        height=18,
                    ),
                    SetFieldOp(name="date", value="16/12/2026"),
                ],
            )
        )
        by_name = {f.name: f for f in result.fields}
        assert by_name["sig"].field_type == "signature"
        assert by_name["date"].field_type == "text"
        assert by_name["date"].value == "16/12/2026"
        self._request(opened.doc_id, SignaturePlacement(field_name="sig"))
        doc, _ = self._sign(opened.doc_id)
        assert doc.status == "signed"

    def test_duplicate_and_off_page_fields_rejected(self):
        opened = self._open(make_acroform_pdf())
        with pytest.raises(PdfEditBatchError) as exc:
            pdf_edit(
                PdfEditInput(
                    user_id="u1",
                    doc_id=opened.doc_id,
                    ops=[
                        AddFieldOp(
                            kind="text",
                            name="full_name",
                            page=1,
                            x=1,
                            y=1,
                            width=10,
                            height=10,
                        ),
                        AddFieldOp(
                            kind="text",
                            name="far",
                            page=1,
                            x=600,
                            y=1,
                            width=100,
                            height=10,
                        ),
                    ],
                )
            )
        errors = [e["error"] for e in exc.value.errors]
        assert "already exists" in errors[0]
        assert "not inside page" in errors[1]


class TestListSessions(PdfSigningTestBase):
    def test_status_detail_per_document(self):
        open_doc = self._open(make_flat_pdf(), filename="open.pdf")
        awaiting = self._open_awaiting()
        signed = self._open_awaiting()
        self._sign(signed)
        result = pdf_list_sessions(PdfListSessionsInput(user_id="u1"))
        by_id = {s.doc_id: s for s in result.sessions}
        assert by_id[open_doc.doc_id].status_detail == "open"
        assert by_id[awaiting].status_detail == "awaiting signature from Signer"
        assert by_id[signed].status_detail == "signed"
        assert by_id[signed].signers[0].signed_by == "Eito Miyamura"
        assert by_id[open_doc.doc_id].source_type == "gmail_attachment"
        only_signed = pdf_list_sessions(
            PdfListSessionsInput(user_id="u1", status=PdfDocStatus.SIGNED)
        )
        assert [s.doc_id for s in only_signed.sessions] == [signed]
        assert pdf_list_sessions(PdfListSessionsInput(user_id="u2")).sessions == []

    def test_status_filter_applies_before_the_limit(self):
        signed = self._open_awaiting()
        self._sign(signed)
        for _ in range(3):  # newer open sessions that would fill the limit
            self._open(make_flat_pdf())
        result = pdf_list_sessions(
            PdfListSessionsInput(user_id="u1", status=PdfDocStatus.SIGNED, limit=1)
        )
        assert [s.doc_id for s in result.sessions] == [signed]
