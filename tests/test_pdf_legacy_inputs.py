"""Inputs valid before the new PDF sources and destinations still validate.

Before ``upload``, ``url`` and ``download`` existed, ``type`` was optional and
defaulted to Gmail. REST and MCP both validate requests through these input
models, so a client that never sent ``type`` must keep working.
"""

import pytest
from pydantic import ValidationError

from models.pdf_forms import (
    DownloadDestination,
    GmailAttachmentSource,
    GmailDraftDestination,
    PdfExportInput,
    PdfOpenInput,
    UrlSource,
)


def test_tagless_gmail_attachment_source_still_selects_gmail():
    payload = {"user_id": "u1", "source": {"message_id": "m1", "attachment_id": "a1"}}
    parsed = PdfOpenInput.model_validate(payload)
    assert isinstance(parsed.source, GmailAttachmentSource)
    assert parsed.source.message_id == "m1"


def test_tagless_gmail_draft_destination_still_selects_gmail():
    payload = {"user_id": "u1", "doc_id": "d", "destination": {"draft_id": "dr1"}}
    parsed = PdfExportInput.model_validate(payload)
    assert isinstance(parsed.destination, GmailDraftDestination)
    assert parsed.destination.replace_original is False


def test_tagged_variants_still_route_by_type():
    opened = PdfOpenInput.model_validate(
        {"user_id": "u1", "source": {"type": "url", "url": "https://x.example/a.pdf"}}
    )
    assert isinstance(opened.source, UrlSource)
    exported = PdfExportInput.model_validate(
        {"user_id": "u1", "doc_id": "d", "destination": {"type": "download"}}
    )
    assert isinstance(exported.destination, DownloadDestination)


def test_unknown_type_is_refused():
    with pytest.raises(ValidationError):
        PdfOpenInput.model_validate({"user_id": "u1", "source": {"type": "ftp"}})
