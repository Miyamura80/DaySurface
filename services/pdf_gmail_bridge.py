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
from dataclasses import dataclass
from typing import Any

from models.gmail import (
    AttachmentInput,
    GmailAddAttachmentInput,
    GmailGetAttachmentInput,
    GmailRemoveAttachmentInput,
)
from models.pdf_forms import (
    GmailAttachmentSource,
    GmailDraftDestination,
    PdfDelivery,
    PdfExportedAttachment,
)
from services import ModelFacingError
from services.gmail_attachments_svc import (
    gmail_add_attachment,
    gmail_remove_attachment,
)
from services.gmail_draft_helpers import _none_if_absent
from services.gmail_messages_svc import gmail_get_attachment
from services.gmail_svc import (
    GmailAttachmentTooLargeError,
    _get_gmail_client,
    _parse_message_resource,
)
from services.pdf_ports import (
    ExportContext,
    ResolvedPdfSource,
    register_destination_handler,
    register_source_resolver,
)


class GmailAttachmentNotFoundError(ModelFacingError):
    """Raised when no message in the locator's thread yields the attachment."""

    def __init__(self, *, message_id: str, attachment_id: str) -> None:
        super().__init__(
            f"Attachment {attachment_id!r} not found on message {message_id!r} "
            "or its thread. Re-fetch the thread with gmail_get_thread and pass "
            "the message_id of the message that lists the attachment."
        )


# Used only when a rotated token's bytes match no single part by size: the
# bytes are right (Gmail resolved the token), only the original name is unknown.
_NEUTRAL_FILENAME = "attachment.pdf"


# Senders routinely attach PDFs under a generic type or none at all; pdf_open
# validates the bytes themselves, so these only gate the size-match fallback.
_PDF_MIME_TYPES = frozenset({"application/pdf", "application/x-pdf"})
_GENERIC_MIME_TYPES = frozenset({"", "application/octet-stream", "binary/octet-stream"})


@dataclass(frozen=True)
class _Part:
    """One named attachment part of one message in the thread."""

    message_id: str
    filename: str
    attachment_id: str
    size: int | None
    maybe_pdf: bool


def _thread_messages(svc: Any, message_id: str) -> list[dict[str, Any]]:
    """The locator's thread, the named message first.

    Callers routinely pass a thread id as ``message_id`` (it equals the id of
    the thread's FIRST message) while the PDF sits on a later reply, so the
    whole thread is searched. A minimal ``messages.get`` learns the thread id;
    when the id is not a message id at all it is tried as a thread id.
    """
    stub = _none_if_absent(
        svc.users().messages().get(userId="me", id=message_id, format="minimal").execute
    )
    thread_id = (stub or {}).get("threadId") or message_id
    thread = _none_if_absent(
        svc.users().threads().get(userId="me", id=thread_id).execute
    )
    messages = (thread or {}).get("messages") or []
    return sorted(messages, key=lambda m: m.get("id") != message_id)


def _named_parts(message: dict[str, Any]) -> list[_Part]:
    """The message's named attachments, via the canonical MIME parser."""
    parts = []
    for att in _parse_message_resource(message)["attachments"]:
        filename = att.get("filename")
        if not (filename and att.get("attachment_id")):
            continue
        mime = (att.get("mime_type") or "").lower()
        size = att.get("size")
        parts.append(
            _Part(
                message_id=message["id"],
                filename=filename,
                attachment_id=att["attachment_id"],
                # Gmail can hand numeric fields back as strings.
                size=int(size) if size is not None else None,
                maybe_pdf=mime in _PDF_MIME_TYPES
                or filename.lower().endswith(".pdf")
                or mime in _GENERIC_MIME_TYPES,
            )
        )
    return parts


def _download(user_id: str, message_id: str, attachment_id: str) -> bytes | None:
    """Attachment bytes via the shared service (base64url + size ceiling)."""
    attachment = _none_if_absent(
        lambda: gmail_get_attachment(
            GmailGetAttachmentInput(
                user_id=user_id, message_id=message_id, attachment_id=attachment_id
            )
        )
    )
    return base64.b64decode(attachment.data_base64) if attachment else None


def _filename_by_size(parts: list[_Part], size: int) -> str:
    """The unique part whose recorded size equals the downloaded bytes'.

    A size mismatch is evidence the bytes are a different part, so no part is
    guessed: zero or several matches fall back to a neutral name.
    """
    matches = [p for p in parts if p.size == size]
    return matches[0].filename if len(matches) == 1 else _NEUTRAL_FILENAME


def _resolve_gmail_attachment(
    user_id: str, source: GmailAttachmentSource
) -> ResolvedPdfSource:
    """Fetch a Gmail attachment's bytes + filename for a pdf_open session.

    Gmail's ``attachmentId`` is an opaque token, not a stable key: a later
    fetch of the same message can return a different string for the same part,
    so a token taken from an earlier gmail_get_thread may match nothing in a
    fresh payload. An exact match is used when there is one; otherwise the
    caller's token is downloaded as-is from each message carrying a possible
    PDF (named message first, each at most once) and its filename recovered
    by size among that message's possible PDFs.

    TODO: carry a stable locator (``partId`` or the filename) in
    ``GmailAttachmentSource`` so the size match is no longer needed.
    """
    svc = _get_gmail_client(user_id)
    token = source.attachment_id
    by_message = [_named_parts(msg) for msg in _thread_messages(svc, source.message_id)]
    # An exact id match trusts the caller whatever the part's MIME type says;
    # pdf_open rejects non-PDF bytes on its own.
    exact = next(
        (p for parts in by_message for p in parts if p.attachment_id == token), None
    )
    if exact is not None:
        data = _download(user_id, exact.message_id, token)
        if data is None:
            # Gmail rejected a token it just listed: an anomaly, not a reason to
            # guess at another message's file.
            raise GmailAttachmentNotFoundError(
                message_id=source.message_id, attachment_id=token
            )
        return ResolvedPdfSource(filename=exact.filename, data=data)
    too_large: GmailAttachmentTooLargeError | None = None
    candidates = [
        pdf_parts
        for parts in by_message
        if (pdf_parts := [p for p in parts if p.maybe_pdf])
    ]
    for parts in candidates:
        try:
            data = _download(user_id, parts[0].message_id, token)
        except GmailAttachmentTooLargeError as exc:
            # Might be the target or an unrelated message; keep looking, and
            # report the size refusal only if nothing else resolves.
            too_large = exc
            continue
        if data is not None:
            return ResolvedPdfSource(
                filename=_filename_by_size(parts, len(data)), data=data
            )
    if too_large is not None:
        raise too_large
    raise GmailAttachmentNotFoundError(
        message_id=source.message_id, attachment_id=token
    )


def _replace_targets(
    attachments: list[PdfExportedAttachment], new_filename: str, ctx: ExportContext
) -> list[PdfExportedAttachment]:
    """The draft's copies of the original PDF, never the file just added.

    Matched by the opened document's filename. When the export reuses that
    filename, the original size tells the copies apart; a same-size clash
    replaces nothing rather than guessing.
    """
    named = [a for a in attachments if a.filename == ctx.original_filename]
    if new_filename != ctx.original_filename:
        return named
    by_size = [a for a in named if a.size == ctx.original_size]
    return by_size if len(by_size) < len(named) else []


def _deliver_to_gmail_draft(
    user_id: str,
    destination: GmailDraftDestination,
    filename: str,
    data: bytes,
    ctx: ExportContext,
) -> PdfDelivery:
    """Attach the exported PDF to a Gmail draft via the existing service.

    ``replace_original`` removes the original's copies only AFTER the new
    file is attached, so a failure part-way never leaves the draft with
    neither file.
    """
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
    attachments = [
        PdfExportedAttachment(
            filename=a.filename,
            mime_type=a.mime_type,
            size=a.size,
            attachment_id=a.attachment_id,
        )
        for a in result.attachments
    ]
    replaced: list[str] = []
    warnings: list[str] = []
    if destination.replace_original:
        targets = _replace_targets(attachments, filename, ctx)
        if not targets:
            warnings.append(
                f"replace_original: no attachment named "
                f"{ctx.original_filename!r} was found on the draft to replace "
                "(or it could not be told apart from the new file); the new "
                "file was added alongside the existing attachments."
            )
        for target in targets:
            after = gmail_remove_attachment(
                GmailRemoveAttachmentInput(
                    user_id=user_id,
                    draft_id=destination.draft_id,
                    attachment_id=target.attachment_id or "",
                )
            )
            replaced.append(target.filename or "")
            attachments = [
                PdfExportedAttachment(
                    filename=a.filename,
                    mime_type=a.mime_type,
                    size=a.size,
                    attachment_id=a.attachment_id,
                )
                for a in after.attachments
            ]
    return PdfDelivery(
        ref_id=result.draft_id,
        attachments=attachments,
        replaced_attachments=replaced,
        warnings=warnings,
    )


register_source_resolver("gmail_attachment", _resolve_gmail_attachment)
register_destination_handler("gmail_draft", _deliver_to_gmail_draft)
