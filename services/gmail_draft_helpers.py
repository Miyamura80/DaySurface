"""Shared helpers for the Gmail services that touch drafts.

Imported by ``gmail_drafts_svc`` (compose / update / get),
``gmail_attachments_svc`` (add / remove attachment), ``gmail_messages_svc``
(thread fetch), and ``gmail_curate_svc`` (inbox curation). They live here -
rather than in any one service module - so no service has to import another,
keeping the import graph acyclic.

Two concerns share the module:

* **Whole-message replace:** Gmail's ``drafts().update`` replaces the entire
  MIME message. To edit one field (or one attachment) without clobbering the
  rest, callers read the current draft, compute the desired full state, and
  hand it to ``_rebuild_draft``. Existing attachment bytes are re-downloaded
  from the live message (Gmail stores them separately, keyed by
  ``attachmentId``) and re-attached so they survive the replace.
* **Thread → draft lookup:** ``drafts().list`` is paginated; the
  ``_iter_drafts`` scan (consumed by ``find_draft_id_for_thread`` and
  ``draft_thread_map``) follows ``nextPageToken`` so a draft past the first
  page is never silently missed.

A third, smaller one: a draft the user sent or discarded in the composer UI
is gone from Gmail, and the model can't see that (the composer's tools are
app-only). ``on_draft`` (whole services) and ``draft_gone_on_404`` (single
calls) turn the resulting 404 into ``DraftGoneError``, which tells the model
so instead of a raw Google error.
"""

from __future__ import annotations

import base64
import functools
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from typing import Any, Protocol

from loguru import logger as log

from models.gmail import (
    AttachmentInput,
    AttachmentReference,
    AttachmentUpload,
    GmailDraft,
    GmailDraftAttachment,
    GmailUpdateDraftInput,
    InlineImageUpload,
    _UnsetType,
)
from services import ClientRefusalError
from services.gmail_svc import _build_raw_message, _parse_message_resource


class DraftGoneError(ClientRefusalError):
    """No draft with this id in Gmail (HTTP 404).

    Usually the user sent or discarded it from the composer, whose tools the
    model never sees; but a wrong id reads the same, so the message leaves
    both open and says how to tell them apart.
    """

    http_status = 404

    def __init__(self, draft_id: str) -> None:
        super().__init__(
            f"Draft {draft_id!r} was not found. Either the user already sent or "
            "discarded it from the composer, or the id is wrong. Check "
            "gmail_list_drafts or the thread (gmail_get_thread) before drafting "
            "again."
        )


@contextmanager
def draft_gone_on_404(draft_id: str) -> Iterator[None]:
    """Inside, a Gmail 404 means the draft (or its message) is gone."""
    # Deferred like gmail_messages_svc: load the SDK on a Gmail call only.
    from googleapiclient.errors import HttpError  # noqa: PLC0415

    try:
        yield
    except HttpError as exc:
        if exc.resp.status == 404:
            raise DraftGoneError(draft_id) from exc
        raise


class _OnDraft(Protocol):
    draft_id: str


def on_draft[I: _OnDraft, O](func: Callable[[I], O]) -> Callable[[I], O]:
    """Run a draft service with any Gmail 404 read as ``DraftGoneError``.

    Every request such a service makes (the draft, its message's attachment
    bytes, the update, the re-read) is about ``input.draft_id``, so a 404 from
    any of them, even mid-edit, means the draft went away.
    """

    @functools.wraps(func)
    def wrapper(input: I) -> O:
        with draft_gone_on_404(input.draft_id):
            return func(input)

    return wrapper


def _get_draft_resource(svc: Any, draft_id: str) -> dict[str, Any]:
    """``drafts.get(format=full)`` for ``draft_id``; ``DraftGoneError`` if missing."""
    with draft_gone_on_404(draft_id):
        return (
            svc.users().drafts().get(userId="me", id=draft_id, format="full").execute()
        )


def _inputs_to_uploads(
    attachments: list[AttachmentInput] | None,
) -> list[AttachmentUpload] | None:
    """Normalize caller-supplied ``AttachmentInput``s to the upload shape."""
    if not attachments:
        return None
    return [
        AttachmentUpload(
            filename=a.filename, mime_type=a.mime_type, data_base64=a.data_base64
        )
        for a in attachments
    ]


def _iter_drafts(svc: Any) -> Iterator[tuple[str, str]]:
    """Yield ``(thread_id, draft_id)`` for every draft, across all list pages.

    Paginates via ``nextPageToken`` so drafts past the first page (100) are
    never silently skipped. Best-effort: a Gmail API failure mid-scan ends the
    iteration with what was already yielded instead of raising, since draft
    info is supplementary for every caller.
    """
    page_token: str | None = None
    try:
        while True:
            drafts_resp = (
                svc.users()
                .drafts()
                .list(userId="me", maxResults=100, pageToken=page_token)
                .execute()
            )
            for d in drafts_resp.get("drafts", []) or []:
                d_msg = d.get("message") or {}
                tid = d_msg.get("threadId")
                if tid and d.get("id"):
                    yield tid, d["id"]
            page_token = drafts_resp.get("nextPageToken")
            if not page_token:
                break
    except Exception:  # noqa: BLE001  # drafts lookup is best-effort; don't fail the caller
        log.debug("drafts.list failed during thread→draft scan; stopping early")


def find_draft_id_for_thread(svc: Any, thread_id: str) -> str | None:
    """Return the draft_id of the first draft on ``thread_id``, or ``None``.

    Early-exits: stops paginating ``drafts().list`` as soon as a draft on the
    thread is found. First-match-wins for a thread carrying several drafts -
    deliberate, and consistent with ``draft_thread_map``.
    """
    for tid, draft_id in _iter_drafts(svc):
        if tid == thread_id:
            return draft_id
    return None


def draft_thread_map(svc: Any) -> dict[str, str]:
    """Build a thread_id → draft_id map across all drafts.list pages.

    Paginates via ``nextPageToken`` so a thread's draft isn't a false negative
    for accounts with more than one page (100) of drafts. First-match-wins: a
    thread carrying several drafts maps to the earliest-listed one -
    deliberate (the old curate-local copy was last-match-wins), and consistent
    with ``find_draft_id_for_thread``'s early exit.
    """
    mapping: dict[str, str] = {}
    for tid, draft_id in _iter_drafts(svc):
        mapping.setdefault(tid, draft_id)
    return mapping


class DraftAttachmentNotFoundError(ClientRefusalError):
    """An ``attachment_id`` that names no file on the draft.

    A ``ClientRefusalError`` so the text reaches the model: a plain
    ``ValueError`` is sanitized to a bare "Error executing tool" on MCP.
    """

    http_status = 404

    def __init__(self, attachment_id: str, draft_id: str) -> None:
        super().__init__(
            f"attachment_id {attachment_id!r} is not on draft {draft_id!r}. Call "
            f"gmail_get_draft for {draft_id!r} and pass an attachment_id from its "
            "attachments list."
        )


class AmbiguousDraftAttachmentError(ClientRefusalError):
    """A stale ``attachment_id`` whose bytes match several differently named files."""

    def __init__(self, attachment_id: str, draft_id: str) -> None:
        super().__init__(
            f"attachment_id {attachment_id!r} matches more than one file on draft "
            f"{draft_id!r}. Call gmail_get_draft for {draft_id!r} and pass an "
            "attachment_id from its attachments list in the very next call."
        )


def _none_if_absent[T](call: Callable[[], T]) -> T | None:
    """Run a Gmail call whose only caller input is an id (so 400 = bad id) -> None."""
    # Deferred like gmail_messages_svc: load the SDK on a Gmail call only.
    from googleapiclient.errors import HttpError  # noqa: PLC0415

    try:
        return call()
    except HttpError as exc:
        if exc.resp.status in (400, 404):
            return None
        raise


def _b64_bytes(data: str) -> bytes:
    """Decode base64 in either alphabet (Gmail: url-safe; inline parse: standard)."""
    url = data.replace("+", "-").replace("/", "_")
    return base64.urlsafe_b64decode(url + "=" * (-len(url) % 4))


def find_draft_attachment(
    svc: Any,
    *,
    draft_id: str,
    message_id: str,
    current: list[dict[str, Any]],
    attachment_id: str,
) -> dict[str, Any]:
    """The entry of ``current`` (the draft's files) that ``attachment_id`` names.

    Gmail's ``attachmentId`` is a per-fetch token: every read of the draft can
    return a different string for the same part, while ``attachments.get``
    keeps accepting the earlier ones. So an id the caller copied from
    ``gmail_get_draft`` rarely equals this call's own read. An exact match
    wins; otherwise the caller's token is downloaded and matched by content.
    """
    for meta in current:
        if meta.get("attachment_id") == attachment_id:
            return meta
    blob = _none_if_absent(
        lambda: _download_attachment_data(svc, message_id, attachment_id)
    )
    if blob is None:  # "" is a valid zero-byte file
        raise DraftAttachmentNotFoundError(attachment_id, draft_id)
    wanted = _b64_bytes(blob)
    matches = []
    for meta in current:
        size = meta.get("size")
        if size is not None and size != len(wanted):
            continue
        if not meta.get("data"):
            # Cached on the entry: later lookups and the re-upload reuse it.
            meta["data"] = _download_attachment_data(
                svc, message_id, meta.get("attachment_id") or ""
            )
        if _b64_bytes(meta["data"]) == wanted:
            matches.append(meta)
    if not matches:
        raise DraftAttachmentNotFoundError(attachment_id, draft_id)
    if len({(m.get("filename"), m.get("mime_type")) for m in matches}) > 1:
        raise AmbiguousDraftAttachmentError(attachment_id, draft_id)
    # Identical name, type and bytes: the copies are interchangeable.
    return matches[0]


def _draft_resource_to_model(draft: dict[str, Any]) -> GmailDraft:
    """Map a Gmail ``drafts.get(format=full)`` payload to ``GmailDraft``."""
    msg = draft.get("message") or {}
    parsed = _parse_message_resource(msg)
    msg_id = parsed.get("message_id") or ""
    atts = [
        GmailDraftAttachment(
            filename=a.get("filename"),
            mime_type=a.get("mime_type"),
            size=a.get("size"),
            attachment_id=a.get("attachment_id"),
            message_id=msg_id,
        )
        for a in parsed.get("attachments") or []
        if a.get("filename")
    ]
    return GmailDraft(
        draft_id=draft.get("id") or "",
        thread_id=parsed.get("thread_id"),
        to=parsed.get("to"),
        cc=parsed.get("cc"),
        bcc=parsed.get("bcc"),  # drafts retain Bcc until sent
        subject=parsed.get("subject"),
        body=parsed.get("body_text") or parsed.get("body_html"),
        attachments=atts,
    )


def _fetch_draft_model(svc: Any, draft_id: str) -> GmailDraft:
    """Re-read a draft at ``format=full`` and map it - the authoritative saved state.

    Gmail's ``drafts().create`` / ``drafts().update`` responses carry only a
    minimal message (``id`` / ``threadId``), so mapping them directly yields an
    all-null ``GmailDraft`` and misses the attachment ids Gmail assigns during
    the whole-message replace. A follow-up ``get`` returns the persisted
    recipients, subject, body, and current attachment ids that every draft
    mutation's response contract promises.
    """
    full = _get_draft_resource(svc, draft_id)
    return _draft_resource_to_model(full)


def _download_attachment_data(svc: Any, message_id: str, attachment_id: str) -> str:
    """Return the base64url-encoded bytes of an attachment already on a message.

    Gmail stores attachment bodies separately from the message envelope, keyed
    by ``attachmentId``. ``drafts().update`` replaces the whole MIME message, so
    to preserve an existing file across an edit we must re-download its bytes
    and re-attach them.
    """
    blob = (
        svc.users()
        .messages()
        .attachments()
        .get(userId="me", messageId=message_id, id=attachment_id)
        .execute()
    )
    return blob.get("data") or ""


def _current_attachments(parsed: dict[str, Any]) -> list[dict[str, Any]]:
    """Named, byte-retrievable attachments currently on a parsed draft message.

    Filters to parts that have a filename AND either a Gmail ``attachmentId``
    (downloadable via the attachments API) or inline ``data`` already in hand.
    Parts with neither (some inline image variants, malformed parts) are
    excluded so a preserve/rebuild never calls the attachments API with an
    empty id.
    """
    return [
        a
        for a in (parsed.get("attachments") or [])
        if a.get("filename") and (a.get("attachment_id") or a.get("data"))
    ]


def _resolve_inline_images(
    svc: Any, message_id: str, parsed: dict[str, Any]
) -> list[InlineImageUpload]:
    """Resolve CID-referenced inline images (filename-less ``Content-ID`` parts).

    These belong to the HTML body, so they are preserved whenever the HTML body
    is. ``_parse_message_resource`` captures inline-image bytes as *standard*
    base64; normalize to base64url (the shape ``_build_raw_message`` decodes),
    or re-download by ``attachmentId`` when the bytes were not inlined.
    """
    out: list[InlineImageUpload] = []
    for a in parsed.get("attachments") or []:
        content_id = a.get("content_id")
        if not content_id or a.get("filename"):
            continue
        std_data = a.get("data")
        if std_data:
            raw = base64.b64decode(std_data + "=" * (-len(std_data) % 4))
            data_b64 = base64.urlsafe_b64encode(raw).decode("ascii")
        elif a.get("attachment_id"):
            data_b64 = _download_attachment_data(svc, message_id, a["attachment_id"])
        else:
            continue
        out.append(
            InlineImageUpload(
                content_id=content_id,
                mime_type=a.get("mime_type") or "application/octet-stream",
                data_base64=data_b64,
            )
        )
    return out


def _existing_to_upload(
    svc: Any, message_id: str, meta: dict[str, Any]
) -> AttachmentUpload:
    """Resolve an existing draft attachment into an ``AttachmentUpload``.

    Uses inline ``data`` when the parse already captured it; otherwise
    re-downloads the bytes by ``attachmentId`` (Gmail stores them separately).
    """
    data = meta.get("data") or _download_attachment_data(
        svc, message_id, meta.get("attachment_id") or ""
    )
    return AttachmentUpload(
        filename=meta.get("filename") or "attachment",
        mime_type=meta.get("mime_type") or "application/octet-stream",
        data_base64=data,
    )


def _resolve_update_attachments(
    svc: Any,
    message_id: str,
    parsed: dict[str, Any],
    input: GmailUpdateDraftInput,
) -> list[AttachmentUpload]:
    """Resolve the desired attachment uploads for an update, honoring omit/null.

    - ``attachments`` omitted (``UNSET``)   -> preserve every existing file.
    - ``attachments`` is ``null`` or ``[]`` -> clear all files.
    - ``attachments`` is a list            -> each item is a new upload
      (``AttachmentInput``) or a reference to keep an existing file
      (``AttachmentReference``).
    """
    current = _current_attachments(parsed)
    if isinstance(input.attachments, _UnsetType):
        return [_existing_to_upload(svc, message_id, a) for a in current]
    if input.attachments is None:
        return []

    uploads: list[AttachmentUpload] = []
    for item in input.attachments:
        if isinstance(item, AttachmentReference):
            meta = find_draft_attachment(
                svc,
                draft_id=input.draft_id,
                message_id=message_id,
                current=current,
                attachment_id=item.attachment_id,
            )
            uploads.append(_existing_to_upload(svc, message_id, meta))
        else:  # AttachmentInput - fresh upload
            uploads.append(
                AttachmentUpload(
                    filename=item.filename,
                    mime_type=item.mime_type,
                    data_base64=item.data_base64,
                )
            )
    return uploads


def draft_message_body(raw: str, thread_id: str | None) -> dict[str, Any]:
    """Assemble the ``drafts().create``/``update`` request body from a raw MIME.

    Shared so create (compose/reply) and update (rebuild) agree on the
    ``{"message": {"raw", "threadId"}}`` envelope.
    """
    body_dict: dict[str, Any] = {"message": {"raw": raw}}
    if thread_id:
        body_dict["message"]["threadId"] = thread_id
    return body_dict


def _rebuild_draft(
    svc: Any,
    *,
    draft_id: str,
    parsed: dict[str, Any],
    to: str,
    subject: str,
    body: str,
    cc: str | None,
    bcc: str | None,
    attachment_uploads: list[AttachmentUpload],
    body_html: str | None = None,
    in_reply_to: str | None = None,
    references: str | None = None,
    inline_images: list[InlineImageUpload] | None = None,
) -> GmailDraft:
    """Replace a draft's MIME with the given state and return its echoed model.

    ``drafts().update`` is a whole-message replace; callers compute the desired
    field values (preserving what they did not change) and the full attachment
    set before calling this. ``body_html`` preserves HTML-only bodies,
    ``inline_images`` keeps its cid: images, and ``in_reply_to``/``references``
    preserve reply-threading headers.
    """
    raw = _build_raw_message(
        to=to,
        subject=subject,
        body=body,
        body_html=body_html,
        cc=cc,
        bcc=bcc,
        in_reply_to=in_reply_to,
        references=references,
        attachments=attachment_uploads or None,
        inline_images=inline_images or None,
    )
    body_dict = draft_message_body(raw, parsed.get("thread_id"))
    svc.users().drafts().update(userId="me", id=draft_id, body=body_dict).execute()
    # The update response omits the message payload and its post-replace
    # attachment ids; re-fetch at format=full for the true saved state.
    return _fetch_draft_model(svc, draft_id)
