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
from services.pdf_ports import deliver_to_destination, resolve_source
from tests.test_template import TestTemplate

_PDF = b"%PDF-1.7 bridge-test"


def _fake_gmail_client(payload: dict):
    svc = MagicMock()
    msg = {"id": "m1", "threadId": "t1", "payload": payload}
    svc.users().messages().get.return_value.execute.return_value = msg
    svc.users().threads().get.return_value.execute.return_value = {"messages": [msg]}
    return svc


def _nested_payload(attachment_id: str, filename: str) -> dict:
    return {
        "mimeType": "multipart/mixed",
        "parts": [
            {"mimeType": "text/plain", "body": {}},
            {
                "mimeType": "multipart/alternative",
                "parts": [
                    {
                        "filename": filename,
                        "mimeType": "application/pdf",
                        "body": {"attachmentId": attachment_id},
                    }
                ],
            },
        ],
    }


class TestGmailAttachmentResolver(TestTemplate):
    def test_resolves_filename_and_bytes(self):
        source = GmailAttachmentSource(message_id="m1", attachment_id="a1")
        att = GmailAttachmentData(
            message_id="m1",
            attachment_id="a1",
            size=len(_PDF),
            data_base64=base64.b64encode(_PDF).decode("ascii"),
        )
        with (
            patch.object(
                bridge,
                "_get_gmail_client",
                return_value=_fake_gmail_client(_nested_payload("a1", "nda.pdf")),
            ),
            patch.object(bridge, "gmail_get_attachment", return_value=att),
        ):
            # Dispatch through the port registry to prove registration works.
            resolved = resolve_source("u1", source)
        assert resolved.filename == "nda.pdf"
        assert resolved.data == _PDF

    def test_unknown_attachment_raises(self):
        source = GmailAttachmentSource(message_id="m1", attachment_id="missing")
        with (
            patch.object(
                bridge,
                "_get_gmail_client",
                return_value=_fake_gmail_client(_nested_payload("a1", "nda.pdf")),
            ),
            # Gmail rejects a token it never issued with a 400.
            patch.object(bridge, "gmail_get_attachment", side_effect=_http_error(400)),
            pytest.raises(bridge.GmailAttachmentNotFoundError),
        ):
            resolve_source("u1", source)


class TestGmailDraftDestination(TestTemplate):
    def test_delivers_via_gmail_add_attachment(self):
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
            bridge, "gmail_add_attachment", return_value=added
        ) as add_mock:
            result = deliver_to_destination(
                "u1", GmailDraftDestination(draft_id="d1"), "nda-signed.pdf", _PDF
            )
        sent = add_mock.call_args.args[0]
        assert sent.draft_id == "d1"
        assert sent.attachment.filename == "nda-signed.pdf"
        assert sent.attachment.mime_type == "application/pdf"
        assert base64.b64decode(sent.attachment.data_base64) == _PDF
        assert result.ref_id == "d1"
        # message_id (an internal Gmail detail) is not forwarded; no bytes either.
        assert len(result.attachments) == 1
        attachment = result.attachments[0]
        assert attachment.filename == "nda-signed.pdf"
        assert attachment.mime_type == "application/pdf"
        assert attachment.size == len(_PDF)
        assert attachment.attachment_id == "att-9"


def _http_error(status: int):
    resp = MagicMock()
    resp.status = status
    return HttpError(resp, b"{}")


class TestGmailAttachmentResolverRobustness(TestTemplate):
    """Regression: pdf_open failed for attachments listed by gmail_get_thread."""

    def _att(self, message_id: str, attachment_id: str) -> GmailAttachmentData:
        return GmailAttachmentData(
            message_id=message_id,
            attachment_id=attachment_id,
            size=len(_PDF),
            data_base64=base64.b64encode(_PDF).decode("ascii"),
        )

    def test_rotated_attachment_token_still_resolves(self):
        # Gmail re-issues attachmentId tokens per fetch: the id the caller got
        # from gmail_get_thread no longer string-matches the fresh payload,
        # but attachments.get still accepts it.
        payload = _nested_payload("fresh-token", "agreement.pdf")
        payload["parts"][1]["parts"][0]["body"]["size"] = len(_PDF)
        svc = _fake_gmail_client(payload)
        with (
            patch.object(bridge, "_get_gmail_client", return_value=svc),
            patch.object(
                bridge, "gmail_get_attachment", return_value=self._att("m1", "old")
            ) as get_mock,
        ):
            resolved = resolve_source(
                "u1", GmailAttachmentSource(message_id="m1", attachment_id="old")
            )
        assert resolved.filename == "agreement.pdf"
        assert resolved.data == _PDF
        assert get_mock.call_args.args[0].attachment_id == "old"

    def test_thread_id_passed_as_message_id_finds_later_message(self):
        # The thread id equals its FIRST message's id; the PDF is on a reply.
        svc = MagicMock()
        first = {"id": "t1", "threadId": "t1", "payload": {"mimeType": "text/plain"}}
        reply = {
            "id": "m2",
            "threadId": "t1",
            "payload": _nested_payload("a2", "intake.pdf"),
        }
        svc.users().messages().get.return_value.execute.return_value = first
        svc.users().threads().get.return_value.execute.return_value = {
            "messages": [first, reply]
        }
        with (
            patch.object(bridge, "_get_gmail_client", return_value=svc),
            patch.object(
                bridge, "gmail_get_attachment", return_value=self._att("m2", "a2")
            ) as get_mock,
        ):
            resolved = resolve_source(
                "u1", GmailAttachmentSource(message_id="t1", attachment_id="a2")
            )
        assert resolved.filename == "intake.pdf"
        assert get_mock.call_args.args[0].message_id == "m2"

    def test_gmail_400_becomes_model_facing_not_found(self):
        svc = MagicMock()
        svc.users().messages().get.return_value.execute.side_effect = _http_error(400)
        svc.users().threads().get.return_value.execute.side_effect = _http_error(400)
        with (
            patch.object(bridge, "_get_gmail_client", return_value=svc),
            pytest.raises(bridge.GmailAttachmentNotFoundError),
        ):
            resolve_source(
                "u1", GmailAttachmentSource(message_id="bad", attachment_id="a1")
            )
