"""Tests for the Gmail<->PDF bridge adapters (isolation seam)."""

import base64
from unittest.mock import MagicMock, patch

import pytest
from googleapiclient.errors import HttpError

from models.gmail import (
    GmailAttachmentData,
    GmailDraftAttachment,
    GmailDraftAttachmentsResult,
)
from models.pdf_forms import GmailAttachmentSource, GmailDraftDestination
from services import pdf_gmail_bridge as bridge
from services._gmail_fake import backend
from services.gmail_svc import GmailAttachmentTooLargeError
from services.pdf_ports import ExportContext, deliver_to_destination, resolve_source
from tests.test_template import TestTemplate

_PDF = b"%PDF-1.7 bridge-test"


def _http_error(status: int) -> HttpError:
    resp = MagicMock()
    resp.status = status
    return HttpError(resp, b"{}")


def _pdf_part(attachment_id: str, filename: str, size: int) -> dict:
    return {
        "filename": filename,
        "mimeType": "application/pdf",
        "body": {"attachmentId": attachment_id, "size": size},
    }


def _message(msg_id: str, *parts: dict) -> dict:
    """A Gmail ``format=full`` message; PDFs nested like real multipart mail."""
    return {
        "id": msg_id,
        "threadId": "t1",
        "payload": {
            "mimeType": "multipart/mixed",
            "parts": [
                {"mimeType": "text/plain", "body": {}},
                {"mimeType": "multipart/alternative", "parts": list(parts)},
            ],
        },
    }


def _gmail(*messages: dict, thread_error: int | None = None) -> MagicMock:
    """Fake Gmail client serving one thread ``t1``; unknown message ids 404."""
    svc = MagicMock()
    by_id = {m["id"]: m for m in messages}

    def get_message(*, userId, id, format):  # noqa: A002, N803 - Gmail's kwargs
        req = MagicMock()
        if id in by_id:
            req.execute.return_value = {"id": id, "threadId": "t1"}
        else:
            req.execute.side_effect = _http_error(404)
        return req

    svc.users().messages().get.side_effect = get_message
    thread_req = svc.users().threads().get.return_value
    if thread_error is not None:
        thread_req.execute.side_effect = _http_error(thread_error)
    else:
        thread_req.execute.return_value = {"id": "t1", "messages": list(messages)}
    return svc


def _att(message_id: str, attachment_id: str, data: bytes = _PDF):
    return GmailAttachmentData(
        message_id=message_id,
        attachment_id=attachment_id,
        size=len(data),
        data_base64=base64.b64encode(data).decode("ascii"),
    )


class TestGmailAttachmentResolver(TestTemplate):
    def _resolve(self, svc, message_id, attachment_id, *, download):
        with (
            patch.object(bridge, "_get_gmail_client", return_value=svc),
            patch.object(bridge, "gmail_get_attachment", side_effect=download) as get,
        ):
            resolved = resolve_source(
                "u1",
                GmailAttachmentSource(
                    message_id=message_id, attachment_id=attachment_id
                ),
            )
        return resolved, get

    def test_exact_id_resolves_filename_and_bytes(self):
        svc = _gmail(_message("m1", _pdf_part("a1", "nda.pdf", len(_PDF))))
        resolved, get = self._resolve(
            svc, "m1", "a1", download=lambda i: _att(i.message_id, i.attachment_id)
        )
        assert (resolved.filename, resolved.data) == ("nda.pdf", _PDF)
        assert get.call_count == 1
        # One minimal lookup for the thread id, one thread fetch: no full re-fetch.
        assert svc.users().messages().get.call_args.kwargs["format"] == "minimal"
        assert svc.users().threads().get.call_count == 1

    def test_rotated_token_resolves_by_unique_size(self):
        # Gmail re-issued the token: "old" string-matches nothing, but Gmail
        # still serves it.
        svc = _gmail(
            _message(
                "m1",
                _pdf_part("fresh", "agreement.pdf", len(_PDF)),
                _pdf_part("fresh2", "other.pdf", len(_PDF) + 7),
            )
        )
        resolved, get = self._resolve(
            svc, "m1", "old", download=lambda i: _att(i.message_id, i.attachment_id)
        )
        assert resolved.filename == "agreement.pdf"
        assert get.call_args.args[0].attachment_id == "old"

    def test_lone_part_with_wrong_size_is_not_guessed(self):
        svc = _gmail(_message("m1", _pdf_part("fresh", "nda.pdf", len(_PDF) + 1)))
        resolved, _ = self._resolve(
            svc, "m1", "old", download=lambda i: _att(i.message_id, i.attachment_id)
        )
        assert resolved.filename == bridge._NEUTRAL_FILENAME
        assert resolved.data == _PDF

    def test_equal_size_parts_are_not_guessed(self):
        svc = _gmail(
            _message(
                "m1",
                _pdf_part("x", "v1.pdf", len(_PDF)),
                _pdf_part("y", "v2.pdf", len(_PDF)),
            )
        )
        resolved, _ = self._resolve(
            svc, "m1", "old", download=lambda i: _att(i.message_id, i.attachment_id)
        )
        assert resolved.filename == bridge._NEUTRAL_FILENAME

    def test_thread_id_as_message_id_finds_reply(self):
        # The thread id equals its FIRST message's id; the PDF is on a reply.
        svc = _gmail(
            {"id": "t1", "threadId": "t1", "payload": {"mimeType": "text/plain"}},
            _message("m2", _pdf_part("a2", "intake.pdf", len(_PDF))),
        )
        resolved, get = self._resolve(
            svc, "t1", "a2", download=lambda i: _att(i.message_id, i.attachment_id)
        )
        assert resolved.filename == "intake.pdf"
        assert get.call_args.args[0].message_id == "m2"

    def test_earlier_message_with_other_pdf_does_not_win(self):
        # "Here's the doc" then "here's the corrected doc": Gmail rejects the
        # reply's token on the first message, and the reply's file is chosen.
        svc = _gmail(
            _message("t1", _pdf_part("p1", "draft.pdf", 999)),
            _message("m2", _pdf_part("fresh", "final.pdf", len(_PDF))),
        )

        def download(i):
            if i.message_id != "m2":
                raise _http_error(400)
            return _att(i.message_id, i.attachment_id)

        resolved, get = self._resolve(svc, "t1", "old", download=download)
        assert resolved.filename == "final.pdf"
        assert [c.args[0].message_id for c in get.call_args_list] == ["t1", "m2"]

    def test_too_large_unrelated_message_does_not_abort(self):
        svc = _gmail(
            _message("m1", _pdf_part("p1", "huge.pdf", 10**9)),
            _message("m2", _pdf_part("fresh", "final.pdf", len(_PDF))),
        )

        def download(i):
            if i.message_id == "m1":
                raise GmailAttachmentTooLargeError(
                    attachment_id=i.attachment_id, size=10**9, max_bytes=10
                )
            return _att(i.message_id, i.attachment_id)

        resolved, _ = self._resolve(svc, "m1", "old", download=download)
        assert resolved.filename == "final.pdf"

    def test_unknown_token_raises_model_facing_not_found(self):
        svc = _gmail(_message("m1", _pdf_part("a1", "nda.pdf", len(_PDF))))

        def download(i):
            raise _http_error(400)  # Gmail rejects a token it never issued.

        with pytest.raises(bridge.GmailAttachmentNotFoundError):
            self._resolve(svc, "m1", "missing", download=download)

    def test_rejected_exact_match_does_not_fall_through(self):
        svc = _gmail(
            _message("m1", _pdf_part("a1", "nda.pdf", len(_PDF))),
            _message("m2", _pdf_part("b1", "other.pdf", len(_PDF))),
        )

        def download(i):
            # m2 would succeed, so falling through would return other.pdf.
            if i.message_id == "m1":
                raise _http_error(404)
            return _att(i.message_id, i.attachment_id)

        with pytest.raises(bridge.GmailAttachmentNotFoundError):
            self._resolve(svc, "m1", "a1", download=download)

    def test_bad_ids_become_model_facing_not_found(self):
        svc = _gmail(thread_error=400)
        with pytest.raises(bridge.GmailAttachmentNotFoundError):
            self._resolve(svc, "bad", "a1", download=lambda i: None)

    def test_server_error_is_not_mapped_to_not_found(self):
        svc = _gmail(thread_error=500)
        with pytest.raises(HttpError):
            self._resolve(svc, "m1", "a1", download=lambda i: None)


class TestGmailDraftDestination(TestTemplate):
    def test_delivers_via_one_draft_rebuild(self):
        added = GmailDraftAttachmentsResult(
            draft_id="d1",
            attachments=[
                GmailDraftAttachment(
                    filename="nda-signed.pdf",
                    mime_type="application/pdf",
                    size=len(_PDF),
                    attachment_id="att-9",
                    message_id="m-9",
                )
            ],
        )
        with patch.object(
            bridge, "swap_draft_attachments", return_value=(added, [])
        ) as add_mock:
            result = deliver_to_destination(
                "u1",
                GmailDraftDestination(draft_id="d1"),
                "nda-signed.pdf",
                _PDF,
                ExportContext(
                    doc_id="doc", original_filename="nda.pdf", original_size=10
                ),
            )
        kwargs = add_mock.call_args.kwargs
        assert kwargs["draft_id"] == "d1"
        sent = kwargs["attachment"]
        assert sent.filename == "nda-signed.pdf"
        assert sent.mime_type == "application/pdf"
        assert base64.b64decode(sent.data_base64) == _PDF
        # Without replace_original nothing on the draft is picked for removal.
        assert kwargs["pick_removed"]([{"filename": "nda.pdf"}]) == []
        assert result.ref_id == "d1"
        # message_id (an internal Gmail detail) is not forwarded; no bytes either.
        assert len(result.attachments) == 1
        attachment = result.attachments[0]
        assert attachment.filename == "nda-signed.pdf"
        assert attachment.mime_type == "application/pdf"
        assert attachment.size == len(_PDF)
        assert attachment.attachment_id == "att-9"


class TestGenericMimePdfs(TestTemplate):
    """Senders often attach PDFs as octet-stream or with no MIME type."""

    def _resolve(self, svc, attachment_id):
        with (
            patch.object(bridge, "_get_gmail_client", return_value=svc),
            patch.object(
                bridge,
                "gmail_get_attachment",
                side_effect=lambda i: _att(i.message_id, i.attachment_id),
            ),
        ):
            return resolve_source(
                "u1",
                GmailAttachmentSource(message_id="m1", attachment_id=attachment_id),
            )

    def _part(self, attachment_id, filename, mime, size=len(_PDF)):
        part = _pdf_part(attachment_id, filename, size)
        if mime is None:
            del part["mimeType"]
        else:
            part["mimeType"] = mime
        return part

    def test_exact_id_ignores_mime_type(self):
        svc = _gmail(
            _message("m1", self._part("a1", "deal", "application/octet-stream"))
        )
        assert self._resolve(svc, "a1").filename == "deal"

    def test_fallback_accepts_pdf_filename_without_mime(self):
        svc = _gmail(_message("m1", self._part("fresh", "deal.pdf", None)))
        assert self._resolve(svc, "old").filename == "deal.pdf"

    def test_fallback_skips_non_pdf_attachments(self):
        # A same-size PNG must never lend its name to a rotated token's bytes.
        svc = _gmail(
            _message(
                "m1",
                self._part("img", "photo.png", "image/png"),
                self._part("fresh", "deal.pdf", "application/x-pdf"),
            )
        )
        assert self._resolve(svc, "old").filename == "deal.pdf"


class TestFakeRotatingTokens(TestTemplate):
    def test_fake_serves_only_minted_tokens(self):
        users = backend.build_fake_gmail_client().users()
        thread = users.threads().get(userId="me", id="t-1003").execute()
        minted = thread["messages"][1]["payload"]["parts"][1]["body"]["attachmentId"]
        attachments = users.messages().attachments()
        assert attachments.get(userId="me", messageId="m-4", id=minted).execute()
        with pytest.raises(NotImplementedError):
            attachments.get(
                userId="me", messageId="m-4", id="att-referral-invalid"
            ).execute()
