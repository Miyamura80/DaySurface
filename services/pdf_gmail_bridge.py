"""Gmail adapters for the PDF ports - the ONLY module importing both sides.

The PDF core (``pdf_forms_svc``, ``pdf_inspect``, ``pdf_render``,
``pdf_signing``, ``pdf_documents_repo``, ``models.pdf_forms``) knows nothing
about Gmail; this bridge registers the ``gmail_attachment`` source resolver
and the ``gmail_draft`` destination handler against the ports in
``services/pdf_ports.py`` at import time (``discover_services()`` imports
every ``services.*`` module, so registration happens before any transport
serves a call).

Extracting the PDF domain as a standalone add-on later = moving the core
modules out, replacing this one file, and excising the Gmail-shaped locator
variants (``GmailAttachmentSource`` / ``GmailDraftDestination``) from
``models/pdf_forms.py``. Enforced by the import-linter contract in
``.importlinter``.
"""

from __future__ import annotations

import base64
from typing import Any

from models.gmail import (
    AttachmentInput,
    GmailAddAttachmentInput,
    GmailGetAttachmentInput,
)
from models.pdf_forms import PdfDelivery, PdfExportedAttachment
from services import ModelFacingError
from services.gmail_attachments_svc import gmail_add_attachment
from services.gmail_messages_svc import gmail_get_attachment
from services.gmail_svc import _get_gmail_client
from services.pdf_ports import (
    ResolvedPdfSource,
    register_destination_handler,
    register_source_resolver,
)


class GmailAttachmentNotFoundError(ModelFacingError):
    """Raised when the attachment_id is not present on the given message."""

    def __init__(self, *, message_id: str, attachment_id: str) -> None:
        super().__init__(
            f"Attachment {attachment_id!r} not found on message {message_id!r} "
            "or its thread. Re-fetch the thread with gmail_get_thread and pass "
            "the message_id of the message that lists the attachment."
        )


def _attachment_parts(message: dict[str, Any]) -> list[dict[str, Any]]:
    """Every named MIME part of ``message`` whose bytes live behind an attachmentId."""
    found: list[dict[str, Any]] = []
    stack = [message.get("payload") or {}]
    while stack:
        part = stack.pop()
        body = part.get("body") or {}
        if part.get("filename") and body.get("attachmentId"):
            found.append(part)
        stack.extend(part.get("parts") or [])
    return found


def _gmail_get_or_none(request: Any) -> dict[str, Any] | None:
    """Execute a Gmail GET; a 400/404 (bad or unknown id) answers None."""
    # Deferred like gmail_messages_svc: load the SDK on a Gmail call only.
    from googleapiclient.errors import HttpError  # noqa: PLC0415

    try:
        return request.execute()
    except HttpError as exc:
        if exc.resp.status in (400, 404):
            return None
        raise


def _candidate_messages(svc: Any, message_id: str) -> list[dict[str, Any]]:
    """The named message first, then the rest of its thread.

    Callers routinely pass a thread id as ``message_id`` (it equals the id of
    the thread's FIRST message), while the PDF sits on a later reply; walking
    the thread makes that locator work too.
    """
    messages_api = svc.users().messages()
    named = _gmail_get_or_none(messages_api.get(userId="me", id=message_id))
    thread_id = (named or {}).get("threadId") or message_id
    thread = _gmail_get_or_none(svc.users().threads().get(userId="me", id=thread_id))
    candidates = [named] if named else []
    for msg in (thread or {}).get("messages") or []:
        if not named or msg.get("id") != named.get("id"):
            candidates.append(msg)
    return candidates


def _fetch_bytes(user_id: str, message_id: str, attachment_id: str) -> bytes | None:
    """Download via the shared service (base64url + size ceiling); None on 400/404."""
    from googleapiclient.errors import HttpError  # noqa: PLC0415

    try:
        attachment = gmail_get_attachment(
            GmailGetAttachmentInput(
                user_id=user_id, message_id=message_id, attachment_id=attachment_id
            )
        )
    except HttpError as exc:
        if exc.resp.status in (400, 404):
            return None
        raise
    return base64.b64decode(attachment.data_base64)


def _filename_by_size(parts: list[dict[str, Any]], size: int) -> str | None:
    """Pick the part a rotated token pointed at: unique size match, else lone part."""
    sized = [p for p in parts if (p.get("body") or {}).get("size") == size]
    if len(sized) == 1:
        return sized[0]["filename"]
    if len(parts) == 1:
        return parts[0]["filename"]
    return None


def _resolve_gmail_attachment(user_id: str, source: Any) -> ResolvedPdfSource:
    """Fetch a Gmail attachment's bytes + filename for a pdf_open session.

    Gmail's ``attachmentId`` is an opaque, per-fetch token, not a stable key: a
    fresh ``messages.get`` can hand back a different string for the same part,
    while ``attachments.get`` still accepts the earlier one. So an exact id
    match is tried first, then the caller's token is downloaded as-is and
    matched to its part by size.
    """
    svc = _get_gmail_client(user_id)
    candidates = _candidate_messages(svc, source.message_id)
    for msg in candidates:
        for part in _attachment_parts(msg):
            if part["body"]["attachmentId"] == source.attachment_id:
                data = _fetch_bytes(user_id, msg["id"], source.attachment_id)
                if data is not None:
                    return ResolvedPdfSource(filename=part["filename"], data=data)
    for msg in candidates:
        parts = _attachment_parts(msg)
        if not parts:
            continue
        data = _fetch_bytes(user_id, msg["id"], source.attachment_id)
        if data is None:
            continue
        filename = _filename_by_size(parts, len(data))
        if filename is not None:
            return ResolvedPdfSource(filename=filename, data=data)
    raise GmailAttachmentNotFoundError(
        message_id=source.message_id, attachment_id=source.attachment_id
    )


def _deliver_to_gmail_draft(
    user_id: str, destination: Any, filename: str, data: bytes
) -> PdfDelivery:
    """Attach the exported PDF to a Gmail draft via the existing service."""
    result = gmail_add_attachment(
        GmailAddAttachmentInput(
            user_id=user_id,
            draft_id=destination.draft_id,
            attachment=AttachmentInput(
                filename=filename,
                mime_type="application/pdf",
                data_base64=base64.b64encode(data).decode("ascii"),
            ),
        )
    )
    return PdfDelivery(
        ref_id=result.draft_id,
        attachments=[
            PdfExportedAttachment(
                filename=a.filename,
                mime_type=a.mime_type,
                size=a.size,
                attachment_id=a.attachment_id,
            )
            for a in result.attachments
        ],
    )


register_source_resolver("gmail_attachment", _resolve_gmail_attachment)
register_destination_handler("gmail_draft", _deliver_to_gmail_draft)
