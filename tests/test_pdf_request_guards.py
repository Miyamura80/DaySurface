"""Guards added after the cubic review of PR 147.

A signature request reports the document's real state when it loses a race,
refuses plans whose stamps cannot be drawn where they claim, and stale
signing views and prompts never ask anyone or write into a newer ceremony.
URL and upload sources keep secrets and transport detail out of storage and
errors.
"""

import asyncio
import base64
import gzip
import io
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pypdfium2 as pdfium
import pytest
from pypdf import PdfReader, PdfWriter
from pypdf.generic import ArrayObject, NameObject, NumberObject, RectangleObject

from api_server.routes.pdf_download import _content_disposition
from db.models.pdf_documents import PdfDocument
from mcp_server.app_tools import pdf_signer as app_tools
from mcp_server.enhancers.base import EnhancedTool
from mcp_server.enhancers.pdf_forms import _Ceremony
from models.pdf_forms import PdfOpenInput, UploadSource, UrlSource
from models.pdf_sessions import PdfListSessionsInput
from models.pdf_signing import (
    PdfRequestSignatureInput,
    SignaturePlacement,
    SignerSpec,
)
from services.pdf import forms_svc, repo, sources
from services.pdf.ceremony import PdfSignatureRequestError, PdfSignerStepError
from services.pdf.forms_svc import _default_export_filename, pdf_request_signature
from services.pdf.inspection import PdfCorruptError
from services.pdf.ports import resolve_source
from services.pdf.sessions_svc import pdf_list_sessions
from tests.pdf_ceremony_harness import (
    DIRECTOR,
    CeremonyTestBase,
    director_and_witness,
)
from tests.pdf_fixtures import (
    make_acroform_pdf,
    make_flat_pdf,
    make_share_certificate_pdf,
)
from tests.pdf_url_mocks import PDF, fake_addrinfo, fake_client


def _at(page: int, x: float, y: float) -> SignaturePlacement:
    return SignaturePlacement(page=page, x=x, y=y)


def _with_boxes(media: list[float], crop: list[float] | None = None) -> bytes:
    """A flat one-page PDF with the given MediaBox (and CropBox)."""
    writer = PdfWriter(clone_from=PdfReader(io.BytesIO(make_flat_pdf())))
    writer.pages[0][NameObject("/MediaBox")] = RectangleObject(media)
    if crop is not None:
        writer.pages[0][NameObject("/CropBox")] = RectangleObject(crop)
    buffer = io.BytesIO()
    writer.write(buffer)
    return buffer.getvalue()


class TestRequestReportsTheRealState(CeremonyTestBase):
    def test_result_names_the_ceremony_it_opened(self):
        doc_id = self._open(make_share_certificate_pdf()).doc_id
        result = self._request_plan(doc_id, director_and_witness())
        assert result.ceremony_id == repo.load_document(doc_id, "u1").ceremony_id

    def test_a_request_racing_a_finished_ceremony_reports_signed(self):
        doc_id = self._open_certificate()
        self._step(doc_id, DIRECTOR)
        self._step(
            doc_id, "Jane Witness", witness_address="1 High St", witness_present=True
        )
        result = forms_svc._still_awaiting(doc_id, "u1")
        assert result.status == "signed"

    def test_a_request_racing_a_cancel_does_not_reopen_signing(self):
        doc_id = self._open(make_share_certificate_pdf()).doc_id  # open
        with pytest.raises(
            PdfSignatureRequestError, match="Call pdf_request_signature again"
        ):
            forms_svc._still_awaiting(doc_id, "u1")

    def test_a_repeated_request_repeats_the_signature_warning(self):
        doc_id = self._open(make_acroform_pdf(signed_sig_field=True)).doc_id
        signer = [SignerSpec(role="signer", placement=_at(1, 300, 400))]
        first = self._request_plan(doc_id, signer)
        again = self._request_plan(doc_id, signer)
        assert "IMPORTANT" in first.guidance
        assert "IMPORTANT" in again.guidance


class TestPlanStampsMustFit(CeremonyTestBase):
    def test_coordinate_stamp_running_off_the_page_is_refused(self):
        doc_id = self._open(make_flat_pdf()).doc_id
        signer = [SignerSpec(role="signer", placement=_at(1, 560, 300))]
        with pytest.raises(PdfSignatureRequestError, match="run off page 1"):
            self._request_plan(doc_id, signer)
        assert repo.load_document(doc_id, "u1").status == repo.PDF_STATUS_OPEN

    def test_offset_page_uses_absolute_bounds(self):
        # A page whose box starts at x=100: a stamp at x=410 ends at 610,
        # inside the right edge (700) though past the page's width (600).
        doc_id = self._open(_with_boxes([100, 0, 700, 800])).doc_id
        with pytest.raises(PdfSignatureRequestError, match="outside page 1"):
            self._request_plan(
                doc_id, [SignerSpec(role="signer", placement=_at(1, 50, 300))]
            )
        self._request_plan(
            doc_id, [SignerSpec(role="signer", placement=_at(1, 410, 300))]
        )
        assert (
            repo.load_document(doc_id, "u1").status
            == repo.PDF_STATUS_AWAITING_SIGNATURE
        )

    def test_crop_box_beyond_the_page_is_not_signable_area(self):
        # Viewers show only CropBox clipped to MediaBox: a stamp in the part
        # of the CropBox past the page's right edge (612) would be invisible.
        doc_id = self._open(_with_boxes([0, 0, 612, 792], [0, 0, 900, 792])).doc_id
        with pytest.raises(PdfSignatureRequestError, match="run off page 1"):
            self._request_plan(
                doc_id, [SignerSpec(role="signer", placement=_at(1, 500, 300))]
            )

    def test_malformed_crop_box_is_reported_as_corrupt(self):
        writer = PdfWriter(clone_from=PdfReader(io.BytesIO(make_flat_pdf())))
        writer.pages[0][NameObject("/CropBox")] = ArrayObject(
            [NumberObject(0), NameObject("/Foo")]
        )
        buffer = io.BytesIO()
        writer.write(buffer)
        doc_id = self._open(buffer.getvalue()).doc_id
        with pytest.raises(PdfCorruptError):
            self._request_plan(
                doc_id, [SignerSpec(role="signer", placement=_at(1, 100, 300))]
            )

    def test_stamp_on_a_negative_origin_page_is_drawn(self):
        # MediaBox from x=-300: a stamp at x=-250 must be drawn, not clipped.
        doc_id = self._open(_with_boxes([-300, 0, 312, 792])).doc_id
        self._request_plan(
            doc_id, [SignerSpec(role="signer", placement=_at(1, -250, 300))]
        )
        doc, _ = self._step(doc_id, DIRECTOR)
        page = pdfium.PdfDocument(doc.current_bytes)[0]
        image = page.render(scale=1).to_pil().convert("L")
        # Page pixel x = PDF x + 300; pixel y = 792 - PDF y. The flat
        # fixture's own text starts at pixel x 372, outside this box.
        stamp_area = image.crop((40, 420, 260, 560))
        assert stamp_area.getextrema()[0] < 128, "no ink where the stamp goes"

    def test_an_already_signed_field_is_refused(self):
        doc_id = self._open(make_acroform_pdf(signed_sig_field=True)).doc_id
        with pytest.raises(PdfSignatureRequestError, match="already holds a signature"):
            pdf_request_signature(
                PdfRequestSignatureInput(
                    user_id="u1",
                    doc_id=doc_id,
                    placement=SignaturePlacement(field_name="signature"),
                )
            )

    def test_an_unrenderable_label_is_refused(self):
        doc_id = self._open(make_flat_pdf()).doc_id
        signer = [
            SignerSpec(role="director", label="Директор", placement=_at(1, 100, 300))
        ]
        with pytest.raises(PdfSignatureRequestError, match="label contains characters"):
            self._request_plan(doc_id, signer)


def _ctx(*, can_elicit: bool) -> MagicMock:
    ctx = MagicMock()
    ctx.configure_mock(**{"session.check_client_capability.return_value": can_elicit})
    ctx.elicit = AsyncMock()
    return ctx


class TestStaleViewsNeverAsk(CeremonyTestBase):
    def _app_sign(self, ctx, doc_id: str, **kw):
        return asyncio.run(
            app_tools.sign(
                ctx,
                doc_id=doc_id,
                typed_name=kw.pop("typed_name", "Jane Witness"),
                consent=True,
                user_id="u1",
                **kw,
            )
        )

    def test_a_view_one_step_behind_is_refused_before_the_dialog(self):
        doc_id = self._open_certificate()
        self._step(doc_id, DIRECTOR)
        ctx = _ctx(can_elicit=True)
        ceremony_id = repo.load_document(doc_id, "u1").ceremony_id
        with pytest.raises(PdfSignerStepError):
            self._app_sign(ctx, doc_id, ceremony_id=ceremony_id, signer_index=0)
        ctx.elicit.assert_not_awaited()

    def test_a_replaced_ceremony_gets_no_rejection_audit(self):
        doc_id = self._open_certificate()
        before = repo.load_document(doc_id, "u1").audit
        with pytest.raises(repo.PdfCeremonyReplacedError):
            # An empty name would normally audit a rejection.
            self._app_sign(
                _ctx(can_elicit=False),
                doc_id,
                ceremony_id="an-earlier-ceremony",
                signer_index=0,
                typed_name=" ",
            )
        assert repo.load_document(doc_id, "u1").audit == before

    def test_prompts_for_a_ceremony_cancelled_meanwhile_ask_nobody(self):
        doc_id = self._open_certificate()
        stale = repo.load_document(doc_id, "u1").ceremony_id
        # Cancelled and restarted before the prompts begin.
        from services.pdf.ceremony import cancel_ceremony  # noqa: PLC0415

        cancel_ceremony(doc_id=doc_id, user_id="u1", reason="test", channel="app")
        self._request_plan(doc_id, director_and_witness())
        tool = MagicMock(spec=EnhancedTool)
        tool.configure_mock(
            input=PdfRequestSignatureInput(
                user_id="u1", doc_id=doc_id, signers=director_and_witness()
            ),
            elicit=AsyncMock(),
        )
        result = asyncio.run(_Ceremony(tool, stale).run())
        tool.elicit.assert_not_awaited()
        assert result.status == "awaiting_user_signature"  # the newer one stands
        assert repo.load_document(doc_id, "u1").ceremony_id != stale


class TestSourcesKeepSecretsOut(CeremonyTestBase):
    def test_redacted_url_keeps_ipv6_brackets(self):
        url = "https://user:pw@[2001:db8::1]:8443/a.pdf?X-Sig=secret#p"
        assert sources.redacted_url(url) == "https://[2001:db8::1]:8443/a.pdf"

    def test_decoded_upload_over_the_cap_is_refused(self):
        data = base64.b64encode(b"%PDF-" + b"x" * 40).decode()
        with (
            patch.object(sources.global_config.pdf_forms, "max_document_bytes", 44),
            pytest.raises(sources.PdfSourceError, match="over the 44-byte"),
        ):
            resolve_source("u1", UploadSource(filename="a.pdf", data_base64=data))

    def test_compressed_response_refused_before_inflating(self):
        seen = {"accept": None, "read": False}

        class _Untouched(httpx.SyncByteStream):
            # Records any read: the refusal must come before the body is
            # consumed, or a small compressed body could inflate first.
            def __iter__(self):
                seen["read"] = True
                yield gzip.compress(b"\0" * 1_000_000)  # tiny on the wire

        def handler(request):
            seen["accept"] = request.headers.get("accept-encoding")
            return httpx.Response(
                200, stream=_Untouched(), headers={"content-encoding": "gzip"}
            )

        with (
            fake_addrinfo("93.184.216.34"),
            fake_client(handler),
            pytest.raises(sources.PdfSourceError, match="compressed"),
        ):
            resolve_source("u1", UrlSource(url="https://docs.example.com/a.pdf"))
        assert seen["accept"] == "identity"
        assert seen["read"] is False

    def test_malformed_url_is_a_source_error(self):
        with pytest.raises(sources.PdfSourceError, match="malformed"):
            resolve_source("u1", UrlSource(url="https://[::1/x.pdf"))

    def test_transport_errors_do_not_echo_their_detail(self):
        def handler(request):
            raise httpx.ConnectError("connect to 10.0.0.7:443 failed", request=request)

        with (
            fake_addrinfo("93.184.216.34"),
            fake_client(handler),
            pytest.raises(sources.PdfSourceError) as caught,
        ):
            resolve_source("u1", UrlSource(url="https://docs.example.com/a.pdf"))
        assert "10.0.0.7" not in str(caught.value)

    def test_stored_url_drops_its_query_token(self):
        with (
            fake_addrinfo("93.184.216.34"),
            fake_client(lambda r: httpx.Response(200, content=PDF)),
        ):
            opened = forms_svc.pdf_open(
                PdfOpenInput(
                    user_id="u1",
                    source=UrlSource(
                        url="https://docs.example.com/a.pdf?X-Amz-Signature=s3cr3t"
                    ),
                )
            )
        stored = repo.load_document(opened.doc_id, "u1").source_ref or {}
        assert stored["url"] == "https://docs.example.com/a.pdf"
        listed = pdf_list_sessions(PdfListSessionsInput(user_id="u1"))
        assert "s3cr3t" not in str(listed.model_dump())


class TestSessionsAndExports(CeremonyTestBase):
    def test_listing_drops_expired_sessions(self):
        doc_id = self._open(make_flat_pdf()).doc_id
        with self.SessionLocal() as session:
            session.query(PdfDocument).filter(PdfDocument.doc_id == doc_id).update(
                {PdfDocument.updated_at: datetime.now(UTC) - timedelta(days=365)}
            )
            session.commit()
        listed = pdf_list_sessions(PdfListSessionsInput(user_id="u1"))
        assert doc_id not in [s.doc_id for s in listed.sessions]

    def test_default_export_name_stays_within_attachment_limits(self):
        name = _default_export_filename("x" * 250 + ".pdf", signed=True)
        assert len(name) <= 255
        assert name.endswith("-signed.pdf")

    def test_download_header_survives_odd_filenames(self):
        header = _content_disposition("a/b\udc80.pdf")
        assert "filename*=UTF-8''a%2Fb%3F.pdf" in header
