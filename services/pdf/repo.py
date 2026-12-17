"""Repository for server-side PDF document sessions.

PDF bytes live in the ``pdf_documents`` table and never travel through the
model's context - every tool operates on the ``doc_id`` handle these helpers
mint. This module owns the signing state machine
(``open -> awaiting_signature -> signed``); any status change must go through
:func:`update_document`, which rejects invalid transitions.

Part of the PDF core (isolation seam): must not import Gmail modules. See
tasks/prd-pdf-forms-digital-signatures.md.
"""

from __future__ import annotations

import enum
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from human_id import generate_id
from sqlalchemy.orm import defer

from common import global_config
from db.engine import use_db_session
from db.models.pdf_documents import PdfDocument
from models.pdf_forms import PdfDocStatus
from services import ModelFacingError

# Short aliases: the status type itself lives in models/pdf_forms.py so every
# layer (models, services, app tools) shares one definition.
PDF_STATUS_OPEN = PdfDocStatus.OPEN
PDF_STATUS_AWAITING_SIGNATURE = PdfDocStatus.AWAITING_SIGNATURE
PDF_STATUS_SIGNED = PdfDocStatus.SIGNED

# The full state machine. ``awaiting_signature -> open`` is the user-cancel
# path; ``signed`` is terminal (no re-sign, no revocation in v1).
_VALID_TRANSITIONS: dict[PdfDocStatus, frozenset[PdfDocStatus]] = {
    PdfDocStatus.OPEN: frozenset({PdfDocStatus.AWAITING_SIGNATURE}),
    PdfDocStatus.AWAITING_SIGNATURE: frozenset(
        {PdfDocStatus.SIGNED, PdfDocStatus.OPEN}
    ),
    PdfDocStatus.SIGNED: frozenset(),
}


class _Unset(enum.Enum):
    """Type of the "leave this column alone" marker (None means "clear it")."""

    UNSET = enum.auto()


_UNSET = _Unset.UNSET


class PdfDocumentError(ModelFacingError):
    """Base class for PDF document-session errors."""


class PdfDocumentNotFoundError(PdfDocumentError):
    """Raised when a doc_id does not exist (or belongs to another user)."""

    def __init__(self, doc_id: str) -> None:
        self.doc_id = doc_id
        super().__init__(
            f"PDF document session {doc_id!r} not found. It may have expired - "
            "open the source PDF again with pdf_open."
        )


class PdfDocumentTooLargeError(PdfDocumentError):
    """Raised when a PDF exceeds the configured session size ceiling."""

    def __init__(self, *, size: int, max_bytes: int) -> None:
        self.size = size
        self.max_bytes = max_bytes
        super().__init__(
            f"PDF is {size} bytes, over the {max_bytes}-byte limit "
            "(pdf_forms.max_document_bytes)."
        )


class PdfInvalidTransitionError(PdfDocumentError):
    """Raised on a status change the state machine does not allow."""

    def __init__(self, *, doc_id: str, current: str, requested: str) -> None:
        self.doc_id = doc_id
        self.current = current
        self.requested = requested
        super().__init__(
            f"Document {doc_id!r} cannot move from status {current!r} to {requested!r}."
        )


class PdfCeremonyStepConflictError(PdfDocumentError):
    """A ceremony step was submitted for a step that is no longer current."""

    def __init__(self, *, doc_id: str, expected: int, actual: int) -> None:
        self.expected = expected
        self.actual = actual
        super().__init__(
            f"Document {doc_id!r}: signing step {expected + 1} is no longer the "
            f"current step ({actual} signer(s) have completed). Reload the "
            "document in the signing UI and continue from the current signer."
        )


class PdfCeremonyReplacedError(PdfDocumentError):
    """A step or cancel targeted a ceremony that was cancelled or restarted."""

    def __init__(self, doc_id: str) -> None:
        super().__init__(
            f"Document {doc_id!r}: the signing ceremony this request belonged "
            "to was cancelled or restarted in the meantime, so nothing was "
            "changed. Reload the document in the signing UI."
        )


class PdfCeremonyEndedError(PdfDocumentError):
    """A ceremony write found the document no longer awaiting signatures."""

    def __init__(self, *, doc_id: str, current: str) -> None:
        self.current = current
        super().__init__(
            f"Document {doc_id!r} is {current!r}, not awaiting signatures: its "
            "signing ceremony already ended (signed, cancelled or expired)."
        )


@dataclass(frozen=True)
class CeremonyUpdate:
    """Multi-signer column changes for :func:`update_document`.

    Column writes default to ``_UNSET`` ("leave alone"), so None can clear a
    nullable column. The ``expect_*`` conditions default to None ("no
    condition").
    """

    signers: dict[str, Any] | None | _Unset = _UNSET
    signers_completed: int | _Unset = _UNSET
    presign_bytes: bytes | None | _Unset = _UNSET
    ceremony_id: str | None | _Unset = _UNSET
    expect_signers_completed: int | None = None
    # The ceremony the caller loaded: refuses a write that would land on a
    # different (restarted) ceremony even when status and step match.
    expect_ceremony_id: str | None = None
    # Required status for the write (checked and CAS-filtered): a ceremony
    # step must not land on a document a concurrent cancel just reopened.
    expect_status: PdfDocStatus | None = None


def _check_size(data: bytes) -> None:
    max_bytes = global_config.pdf_forms.max_document_bytes
    if len(data) > max_bytes:
        raise PdfDocumentTooLargeError(size=len(data), max_bytes=max_bytes)


def create_document(
    *,
    user_id: str,
    filename: str,
    data: bytes,
    page_count: int,
    source_ref: dict[str, Any] | None = None,
) -> PdfDocument:
    """Mint a new document session and return the stored row.

    Does exactly that and nothing else - the TTL sweep is orchestrated by
    ``pdf_open`` (the session init hook), not hidden in here.
    """
    _check_size(data)
    doc = PdfDocument(
        doc_id=generate_id(),
        user_id=user_id,
        status=PDF_STATUS_OPEN,
        filename=filename,
        original_bytes=data,
        current_bytes=data,
        page_count=page_count,
        source_ref=source_ref,
        audit=[],
    )
    with use_db_session() as session:
        session.add(doc)
        session.commit()
    return doc


_BYTE_COLUMNS = (
    defer(PdfDocument.original_bytes),
    defer(PdfDocument.current_bytes),
    defer(PdfDocument.presign_bytes),
)


def load_document(doc_id: str, user_id: str) -> PdfDocument:
    """Load a session scoped to its owner; raises if missing or foreign."""
    return _load(doc_id, user_id, metadata_only=False)


def load_document_meta(doc_id: str, user_id: str) -> PdfDocument:
    """Like :func:`load_document` without the PDF bytes (status, plan, ids).

    For callers that only read state between steps; touching
    ``original_bytes``/``current_bytes``/``presign_bytes`` on the result
    raises, since the row is detached.
    """
    return _load(doc_id, user_id, metadata_only=True)


def load_document_for_link(doc_id: str) -> PdfDocument:
    """Load by id alone - ONLY for a verified download link.

    The link's HMAC proves the server minted it for this document, and the
    caller (``services/pdf/download.py``) then checks the owner tag in it
    against the row's owner. Everything else loads scoped to its owner.
    """
    with use_db_session() as session:
        doc = (
            session.query(PdfDocument)
            .filter(PdfDocument.doc_id == doc_id)
            .one_or_none()
        )
    if doc is None:
        raise PdfDocumentNotFoundError(doc_id)
    return doc


def _load(doc_id: str, user_id: str, *, metadata_only: bool) -> PdfDocument:
    with use_db_session() as session:
        query = session.query(PdfDocument)
        if metadata_only:
            query = query.options(*_BYTE_COLUMNS)
        doc = query.filter(
            PdfDocument.doc_id == doc_id, PdfDocument.user_id == user_id
        ).one_or_none()
    if doc is None:
        raise PdfDocumentNotFoundError(doc_id)
    return doc


def _ceremony_values(ceremony: CeremonyUpdate) -> dict[str, Any]:
    values: dict[str, Any] = {}
    if ceremony.signers is not _UNSET:
        values["signers"] = ceremony.signers
    if ceremony.signers_completed is not _UNSET:
        values["signers_completed"] = ceremony.signers_completed
    if ceremony.presign_bytes is not _UNSET:
        values["presign_bytes"] = ceremony.presign_bytes
    if ceremony.ceremony_id is not _UNSET:
        values["ceremony_id"] = ceremony.ceremony_id
    return values


def _ceremony_conflict(
    row: PdfDocument, ceremony: CeremonyUpdate | None
) -> PdfDocumentError | None:
    """Which ``expect_*`` condition ``row`` breaks, if any - the ONE ruling.

    Used before the write and again on the re-read after a lost race, so the
    two can never disagree. Most specific first: a replaced ceremony, then a
    moved-on step, then an ended ceremony.
    """
    if ceremony is None:
        return None
    if (
        ceremony.expect_ceremony_id is not None
        and row.ceremony_id != ceremony.expect_ceremony_id
    ):
        return PdfCeremonyReplacedError(row.doc_id)
    expected = ceremony.expect_signers_completed
    if expected is not None and row.signers_completed != expected:
        return PdfCeremonyStepConflictError(
            doc_id=row.doc_id, expected=expected, actual=row.signers_completed
        )
    if ceremony.expect_status is not None and row.status != ceremony.expect_status:
        return PdfCeremonyEndedError(doc_id=row.doc_id, current=row.status)
    return None


def _ceremony_filters(query, ceremony: CeremonyUpdate | None):
    """The SQL side of the same conditions (the compare-and-set predicate)."""
    if ceremony is None:
        return query
    if ceremony.expect_status is not None:
        query = query.filter(PdfDocument.status == ceremony.expect_status.value)
    if ceremony.expect_ceremony_id is not None:
        query = query.filter(PdfDocument.ceremony_id == ceremony.expect_ceremony_id)
    if ceremony.expect_signers_completed is not None:
        query = query.filter(
            PdfDocument.signers_completed == ceremony.expect_signers_completed
        )
    return query


def _build_update_values(
    doc: PdfDocument,
    *,
    data: bytes | None,
    page_count: int | None,
    new_status: PdfDocStatus | None,
    placement: dict[str, Any] | None | _Unset,
    audit_event: dict[str, Any] | None,
    ceremony: CeremonyUpdate | None = None,
) -> dict[Any, Any]:
    """Validate the requested changes against ``doc`` and build the UPDATE values.

    Keyed loosely (``dict[Any, Any]``) to match ``Query.update``'s parameter
    type, whose key union is wider than ``str``.
    """
    values: dict[Any, Any] = {"updated_at": datetime.now(UTC)}
    if new_status is not None:
        # Self-transitions are invalid too (no X -> X edges exist): a racer
        # that loads the row AFTER a winner sealed it would otherwise see
        # signed == signed, skip the transition entirely, and silently
        # overwrite the winner's bytes + audit.
        current = PdfDocStatus(doc.status)
        if new_status not in _VALID_TRANSITIONS[current]:
            raise PdfInvalidTransitionError(
                doc_id=doc.doc_id, current=doc.status, requested=new_status
            )
        values["status"] = new_status.value
    if data is not None:
        _check_size(data)
        values["current_bytes"] = data
    if page_count is not None:
        values["page_count"] = page_count
    if placement is not _UNSET:
        values["placement"] = placement
    if ceremony is not None:
        values.update(_ceremony_values(ceremony))
    if audit_event is not None:
        stamped = {"at": datetime.now(UTC).isoformat(), **audit_event}
        # JSON columns don't track in-place mutation; reassign a new list.
        values["audit"] = [*(doc.audit or []), stamped]
    return values


def update_document(
    doc_id: str,
    user_id: str,
    *,
    data: bytes | None = None,
    page_count: int | None = None,
    new_status: PdfDocStatus | None = None,
    placement: dict[str, Any] | None | _Unset = _UNSET,
    audit_event: dict[str, Any] | None = None,
    audit_only_if_status: PdfDocStatus | None = None,
    ceremony: CeremonyUpdate | None = None,
) -> PdfDocument:
    """Apply bytes / status / placement / audit changes in one transaction.

    ``new_status`` is validated against the state machine; an invalid
    transition raises and nothing is written. ``audit_event`` is appended to
    the document's append-only audit list with a UTC timestamp.

    ``audit_only_if_status`` makes a non-transition write conditional: when
    the row's status differs (e.g. a rejected ceremony submission racing a
    successful seal), nothing is written and the current row is returned -
    keeping the audit chronology of terminal documents clean.

    ``ceremony`` carries the multi-signer columns. Its
    ``expect_signers_completed`` makes the write compare-and-set on the step
    counter: between steps the status stays ``awaiting_signature``, so the
    status CAS alone cannot stop two submissions signing the same step.

    Concurrency: status transitions are compare-and-set - the UPDATE is
    conditioned on the status observed in this transaction, so two racing
    transitions can never both win. The SELECT additionally takes FOR UPDATE
    where the backend honors it (Postgres), making the loser block-then-fail
    instead of fail-after-work; on SQLite (no row locks - reads run in
    autocommit before the write transaction opens) the CAS predicate alone
    guarantees single-winner semantics, with the loser raising
    :class:`PdfInvalidTransitionError`.
    """
    with use_db_session() as session:
        doc = (
            session.query(PdfDocument)
            .filter(PdfDocument.doc_id == doc_id, PdfDocument.user_id == user_id)
            .with_for_update()
            .one_or_none()
        )
        if doc is None:
            raise PdfDocumentNotFoundError(doc_id)
        if audit_only_if_status is not None and doc.status != audit_only_if_status:
            return doc  # condition not met - deliberately write nothing
        if conflict := _ceremony_conflict(doc, ceremony):
            raise conflict
        observed_status = doc.status
        values = _build_update_values(
            doc,
            data=data,
            page_count=page_count,
            new_status=new_status,
            placement=placement,
            audit_event=audit_event,
            ceremony=ceremony,
        )
        query = session.query(PdfDocument).filter(
            PdfDocument.doc_id == doc_id, PdfDocument.user_id == user_id
        )
        if new_status is not None or audit_only_if_status is not None:
            # CAS: only the writer that still sees the observed status wins.
            query = query.filter(PdfDocument.status == observed_status)
        query = _ceremony_filters(query, ceremony)
        updated = query.update(values, synchronize_session=False)
        if updated == 0:
            session.rollback()
            fresh = (
                session.query(PdfDocument)
                .filter(PdfDocument.doc_id == doc_id, PdfDocument.user_id == user_id)
                .one_or_none()
            )
            if fresh is None:
                # Concurrently deleted (TTL sweep) - never hand back the
                # stale pre-race row as though the write merely no-op'd.
                raise PdfDocumentNotFoundError(doc_id)
            if audit_only_if_status is not None and "status" not in values:
                return fresh
            raise _ceremony_conflict(fresh, ceremony) or PdfInvalidTransitionError(
                doc_id=fresh.doc_id,
                current=fresh.status,
                requested=new_status.value if new_status is not None else "?",
            )
        session.commit()
        session.refresh(doc)
    return doc


def sweep_expired_documents() -> int:
    """Delete sessions idle for longer than ``pdf_forms.session_ttl_hours``.

    Returns the number of rows removed. Signed documents expire too: the
    sealed artifact of record is whatever ``pdf_export`` delivered, not the
    session row.
    """
    ttl = timedelta(hours=global_config.pdf_forms.session_ttl_hours)
    cutoff = datetime.now(UTC) - ttl
    with use_db_session() as session:
        removed = (
            session.query(PdfDocument)
            .filter(PdfDocument.updated_at < cutoff)
            .delete(synchronize_session=False)
        )
        session.commit()
    return int(removed)


def list_documents(
    user_id: str, *, limit: int, status: PdfDocStatus | None = None
) -> list[PdfDocument]:
    """The owner's sessions, newest activity first - metadata columns only.

    ``status`` filters in SQL, so the limit applies after the filter. The
    byte columns are deferred so listing never pulls whole PDFs into
    memory; callers must not touch ``original_bytes``/``current_bytes``/
    ``presign_bytes`` on the returned rows.
    """
    with use_db_session() as session:
        query = (
            session.query(PdfDocument)
            .options(*_BYTE_COLUMNS)
            .filter(PdfDocument.user_id == user_id)
        )
        if status is not None:
            query = query.filter(PdfDocument.status == status.value)
        return query.order_by(PdfDocument.updated_at.desc()).limit(limit).all()
