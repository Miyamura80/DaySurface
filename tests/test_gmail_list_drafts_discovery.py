"""gmail_list_drafts against the real Gmail discovery client.

The MagicMock client in ``tests/gmail_fakes.py`` accepts any keyword, so it
hid that ``drafts.get`` was called with ``metadataHeaders`` (a
``messages.get``-only parameter). The real discovery client validates
parameters when it builds a request and raised ``TypeError``, which reached
MCP callers as a bare "Error executing tool gmail_list_drafts". This test
builds requests with the real client so an unsupported parameter fails here.
"""

from __future__ import annotations

import json
from unittest.mock import patch

from googleapiclient.discovery import build
from googleapiclient.http import HttpMockSequence

from models.gmail import GmailListDraftsInput
from services.gmail_drafts_svc import gmail_list_drafts
from tests.gmail_fakes import header_list
from tests.test_template import TestTemplate


class _FakeBatch:
    """Run each queued request's callback with a canned draft payload."""

    def __init__(self, payloads: dict[str, dict]):
        self._payloads = payloads
        self._queue: list[tuple] = []

    def add(self, req, callback):
        self._queue.append((req, callback))

    def execute(self):
        for i, (req, cb) in enumerate(self._queue):
            draft_id = req.uri.split("/drafts/")[1].split("?")[0]
            cb(str(i), self._payloads[draft_id], None)


class TestGmailListDraftsRealClient(TestTemplate):
    def test_builds_valid_drafts_get_requests(self):
        listing = {"drafts": [{"id": "d-1"}]}
        http = HttpMockSequence([({"status": "200"}, json.dumps(listing))])
        svc = build("gmail", "v1", http=http, static_discovery=True)
        payloads = {
            "d-1": {
                "id": "d-1",
                "message": {
                    "id": "m-1",
                    "snippet": "Hi",
                    "internalDate": "1700000000000",
                    "payload": {
                        "headers": header_list(
                            {"To": "alice@example.com", "Subject": "Hello"}
                        )
                    },
                },
            }
        }
        with (
            patch("services.gmail_drafts_svc._get_gmail_client", return_value=svc),
            patch.object(
                svc,
                "new_batch_http_request",
                create=True,
                side_effect=lambda: _FakeBatch(payloads),
            ),
        ):
            result = gmail_list_drafts(GmailListDraftsInput(user_id="alice", limit=5))

        assert [d.draft_id for d in result.drafts] == ["d-1"]
        assert result.drafts[0].to == "alice@example.com"
        assert result.drafts[0].subject == "Hello"
