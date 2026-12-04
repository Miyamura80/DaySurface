"""Offline fake Gmail backend for the MCP-App e2e harness (``GMAIL_FAKE_BACKEND``).

``backend`` fakes the googleapiclient surface; ``fixtures`` holds the raw
Gmail API thread payloads it serves.
"""

from services._gmail_fake.backend import _FakeGmailResource, build_fake_gmail_client

__all__ = ["_FakeGmailResource", "build_fake_gmail_client"]
