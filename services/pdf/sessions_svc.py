"""``pdf_list_sessions``: which documents are open, mid-signing or signed.

Read-only and metadata-only: the byte columns are never loaded, and source
locators are summarized (an upload's or URL's content is never echoed).
"""

from __future__ import annotations

from typing import Any
from urllib.parse import urlsplit

from db.models.pdf_documents import PdfDocument
from models.pdf_forms import PdfDocStatus
from models.pdf_sessions import (
    PdfListSessionsInput,
    PdfListSessionsResult,
    PdfSessionSummary,
)
from services import service
from services.pdf.ceremony import plan_of, wording
from services.pdf.repo import list_documents, sweep_expired_documents


def _describe_source(ref: dict[str, Any] | None) -> str | None:
    if not ref:
        return None
    kind = ref.get("type")
    if kind == "gmail_attachment":
        return f"Gmail attachment on message {ref.get('message_id')}"
    if kind == "url":
        # Host only: query strings can carry access tokens.
        return f"URL on {urlsplit(str(ref.get('url', ''))).hostname or '?'}"
    if kind == "upload":
        return f"Upload ({ref.get('filename')})"
    return str(kind)


def _status_detail(doc: PdfDocument) -> tuple[str, list]:
    status = PdfDocStatus(doc.status)
    if status == PdfDocStatus.OPEN or not doc.signers:
        return status.value, []
    plan = plan_of(doc)
    completed = plan.count if status == PdfDocStatus.SIGNED else doc.signers_completed
    rows = plan.progress(completed)
    if status == PdfDocStatus.AWAITING_SIGNATURE:
        return wording.status_line(plan, completed) or status.value, rows
    return status.value, rows


def _last_export(doc: PdfDocument) -> str | None:
    for event in reversed(doc.audit or []):
        if event.get("event") == "exported":
            return event.get("filename")
    return None


@service(
    name="pdf_list_sessions",
    description=(
        "List the user's PDF document sessions, most recently active first: "
        "doc_id, filename, status (open / awaiting signature from <signer> / "
        "signed), where each PDF came from, per-signer progress and the last "
        "export. Use it to tell which documents are signed and which are "
        "still waiting for someone. Sessions expire after "
        "pdf_forms.session_ttl_hours of inactivity."
    ),
    input_model=PdfListSessionsInput,
    output_model=PdfListSessionsResult,
)
def pdf_list_sessions(input: PdfListSessionsInput) -> PdfListSessionsResult:
    # Same retention hook as pdf_open: expired sessions are gone, not listed.
    sweep_expired_documents()
    docs = list_documents(input.user_id, limit=input.limit, status=input.status)
    out: list[PdfSessionSummary] = []
    for doc in docs:
        detail, rows = _status_detail(doc)
        out.append(
            PdfSessionSummary(
                doc_id=doc.doc_id,
                filename=doc.filename,
                status=PdfDocStatus(doc.status),
                status_detail=detail,
                source_type=(doc.source_ref or {}).get("type"),
                source=_describe_source(doc.source_ref),
                signers=rows,
                page_count=doc.page_count,
                last_exported=_last_export(doc),
                created_at=doc.created_at.isoformat(timespec="seconds"),
                updated_at=doc.updated_at.isoformat(timespec="seconds"),
            )
        )
    return PdfListSessionsResult(sessions=out)
