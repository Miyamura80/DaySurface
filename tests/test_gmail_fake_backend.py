"""Gating tests for the e2e-only fake Gmail backend.

The fake (``services/_gmail_fake/backend.py``) lets the MCP-App e2e harness render
the Gmail apps offline. These tests pin the two invariants that keep it safe:
it is off unless explicitly enabled, and it hard-refuses in production - plus a
happy-path check that, when enabled, ``gmail_get_thread`` returns a real parsed
``GmailThread`` built from the fixtures (no linked account / OAuth / network).
"""

from __future__ import annotations

import base64

import pytest

from common import global_config
from models.gmail import (
    AttachmentInput,
    GmailComposeInput,
    GmailCurateInboxInput,
    GmailGetDraftInput,
    GmailGetThreadInput,
    GmailRemoveAttachmentInput,
)
from models.pdf_forms import GmailAttachmentSource
from services import (
    gmail_svc,
    pdf_gmail_bridge,  # noqa: F401 - registers the gmail_attachment resolver
)
from services.gmail_attachments_svc import gmail_remove_attachment
from services.gmail_curate_svc import gmail_curate_inbox
from services.gmail_draft_helpers import DraftAttachmentNotFoundError
from services.gmail_drafts_svc import gmail_compose, gmail_get_draft
from services.gmail_messages_svc import gmail_get_thread
from services.pdf_ports import resolve_source
from tests.test_template import TestTemplate


class TestGmailFakeBackend(TestTemplate):
    def test_disabled_by_default(self, monkeypatch):
        monkeypatch.delenv("GMAIL_FAKE_BACKEND", raising=False)
        assert gmail_svc._maybe_fake_gmail_client() is None

    def test_flag_other_than_1_stays_disabled(self, monkeypatch):
        monkeypatch.setenv("GMAIL_FAKE_BACKEND", "true")
        assert gmail_svc._maybe_fake_gmail_client() is None

    def test_enabled_serves_fixture_thread(self, monkeypatch):
        monkeypatch.setenv("GMAIL_FAKE_BACKEND", "1")
        monkeypatch.setattr(global_config, "DEV_ENV", "dev", raising=False)
        thread = gmail_get_thread(GmailGetThreadInput(thread_id="t-1001"))
        assert thread.thread_id == "t-1001"
        assert len(thread.messages) == 1
        msg = thread.messages[0]
        assert msg.subject == "Series A term sheet - final redlines"
        assert msg.from_ is not None and "Dana Whitfield" in msg.from_
        # Real service parsing ran end-to-end: the html body + attachment metadata
        # came through the raw-Gmail-API fixture, not a hand-built GmailThread.
        assert msg.body_html is not None and "liquidation preference" in msg.body_html
        assert [a.filename for a in msg.attachments] == ["termsheet-v7.pdf"]
        # Date is derived from internalDate (not the Date header); pin the year so
        # the fixture stays in sync with the Date header + dev-preview fixture.
        assert msg.date is not None and msg.date.year == 2026

    def test_enabled_serves_curated_inbox(self, monkeypatch):
        # The gmail_inbox app falls back to a curated-inbox refresh when it misses
        # the thread result, so the fake must render that path too (batch fetch).
        monkeypatch.setenv("GMAIL_FAKE_BACKEND", "1")
        monkeypatch.setattr(global_config, "DEV_ENV", "dev", raising=False)
        result = gmail_curate_inbox(GmailCurateInboxInput())
        subjects = [t.subject for t in result.threads]
        assert "Series A term sheet - final redlines" in subjects
        thread = next(t for t in result.threads if t.thread_id == "t-1001")
        assert thread.from_ is not None and "Dana Whitfield" in thread.from_

    def test_unknown_thread_id_fails_loudly(self, monkeypatch):
        # An unknown/misspelled fixture id must raise (like Gmail's 404), not
        # synthesize an empty thread that could pass a render check with no content.
        monkeypatch.setenv("GMAIL_FAKE_BACKEND", "1")
        monkeypatch.setattr(global_config, "DEV_ENV", "dev", raising=False)
        with pytest.raises(LookupError):
            gmail_get_thread(GmailGetThreadInput(thread_id="does-not-exist"))

    def test_refused_in_prod(self, monkeypatch):
        monkeypatch.setenv("GMAIL_FAKE_BACKEND", "1")
        monkeypatch.setattr(global_config, "DEV_ENV", "prod", raising=False)
        with pytest.raises(RuntimeError, match="production"):
            gmail_svc._maybe_fake_gmail_client()


class TestFakeRotatingPdfAttachment(TestTemplate):
    """The t-1003 fixture reproduces the pdf_open bug report offline."""

    def _thread_attachment(self, monkeypatch):
        monkeypatch.setenv("GMAIL_FAKE_BACKEND", "1")
        monkeypatch.setattr(global_config, "DEV_ENV", "dev", raising=False)
        thread = gmail_get_thread(GmailGetThreadInput(thread_id="t-1003"))
        reply = thread.messages[-1]
        (att,) = [a for a in reply.attachments if a.filename]
        return thread, reply, att

    def test_attachment_id_rotates_per_fetch(self, monkeypatch):
        _, _, first = self._thread_attachment(monkeypatch)
        _, _, second = self._thread_attachment(monkeypatch)
        assert first.attachment_id != second.attachment_id

    def test_pdf_open_with_thread_id_and_stale_token(self, monkeypatch):
        thread, reply, att = self._thread_attachment(monkeypatch)
        assert reply.message_id != thread.thread_id  # the PDF is on the reply
        # Exactly the failing call from the bug report: thread id as message_id.
        resolved = resolve_source(
            "u1",
            GmailAttachmentSource(
                message_id=thread.thread_id, attachment_id=att.attachment_id
            ),
        )
        # Recovered from the reply, not the neutral fallback name.
        assert resolved.filename != pdf_gmail_bridge._NEUTRAL_FILENAME
        assert resolved.filename == "referral-agreement.pdf"
        assert resolved.data.startswith(b"%PDF-")


class TestFakeRotatingDraftAttachment(TestTemplate):
    """Draft attachment ids rotate per read, as in the gmail_remove_attachment report."""

    def _draft(self, monkeypatch):
        monkeypatch.setenv("GMAIL_FAKE_BACKEND", "1")
        monkeypatch.setattr(global_config, "DEV_ENV", "dev", raising=False)
        files = [
            AttachmentInput(
                filename=name,
                mime_type="application/pdf",
                data_base64=base64.urlsafe_b64encode(data).decode("ascii"),
            )
            for name, data in (("unsigned.pdf", b"%PDF-un"), ("signed.pdf", b"%PDF-si"))
        ]
        return gmail_compose(
            GmailComposeInput(
                to="a@example.com", subject="s", body="b", attachments=files
            )
        ).draft_id

    def _ids(self, draft_id: str) -> dict[str, str]:
        draft = gmail_get_draft(GmailGetDraftInput(draft_id=draft_id))
        return {a.filename or "": a.attachment_id or "" for a in draft.attachments}

    def test_ids_rotate_per_read(self, monkeypatch):
        draft_id = self._draft(monkeypatch)
        assert self._ids(draft_id) != self._ids(draft_id)

    def test_remove_with_id_from_get_draft(self, monkeypatch):
        draft_id = self._draft(monkeypatch)
        ids = self._ids(draft_id)
        # Exactly the failing call: a fresh id from gmail_get_draft.
        result = gmail_remove_attachment(
            GmailRemoveAttachmentInput(
                draft_id=draft_id, attachment_id=ids["unsigned.pdf"]
            )
        )
        assert [a.filename for a in result.attachments] == ["signed.pdf"]

    def test_released_id_is_model_facing_not_found(self, monkeypatch):
        draft_id = self._draft(monkeypatch)
        stale = self._ids(draft_id)["unsigned.pdf"]
        gmail_remove_attachment(
            GmailRemoveAttachmentInput(draft_id=draft_id, attachment_id=stale)
        )
        # The edit replaced the message, so the old token is gone.
        with pytest.raises(DraftAttachmentNotFoundError):
            gmail_remove_attachment(
                GmailRemoveAttachmentInput(draft_id=draft_id, attachment_id=stale)
            )
