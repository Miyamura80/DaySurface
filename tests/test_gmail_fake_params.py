"""The fake Gmail backend rejects parameters the real Gmail API rejects.

Without this, the fake's ``**kwargs`` methods accepted ``metadataHeaders`` on
``drafts.get`` and the e2e tier could not see the gmail_list_drafts crash.
"""

from __future__ import annotations

import pytest

from common import global_config
from models.gmail import GmailComposeInput, GmailListDraftsInput
from services._gmail_fake.backend import build_fake_gmail_client
from services.gmail_drafts_svc import gmail_compose, gmail_list_drafts
from tests.test_template import TestTemplate


class TestFakeGmailParams(TestTemplate):
    def test_drafts_get_rejects_metadata_headers(self):
        svc = build_fake_gmail_client()
        with pytest.raises(TypeError, match="metadataHeaders"):
            svc.users().drafts().get(userId="me", id="d", metadataHeaders=["To"])

    def test_messages_get_accepts_metadata_headers(self):
        svc = build_fake_gmail_client()
        svc.users().messages().get(
            userId="me", id="m-1", format="metadata", metadataHeaders=["From"]
        )

    def test_stack_query_params_accepted_everywhere(self):
        svc = build_fake_gmail_client()
        svc.users().messages().get(userId="me", id="m-1", trace="t", pp=False)

    def test_body_only_on_payload_methods(self):
        svc = build_fake_gmail_client()
        with pytest.raises(TypeError, match="body"):
            svc.users().drafts().get(userId="me", id="d", body={})

    def test_accessor_methods_take_no_check(self):
        svc = build_fake_gmail_client()
        assert svc.users().messages().attachments() is not None

    def test_list_drafts_runs_on_fake(self, monkeypatch):
        monkeypatch.setenv("GMAIL_FAKE_BACKEND", "1")
        monkeypatch.setattr(global_config, "DEV_ENV", "dev", raising=False)
        gmail_compose(
            GmailComposeInput(to="a@example.com", subject="Board pack", body="hi")
        )
        result = gmail_list_drafts(GmailListDraftsInput(limit=10))
        match = next(d for d in result.drafts if d.subject == "Board pack")
        assert match.to == "a@example.com"
