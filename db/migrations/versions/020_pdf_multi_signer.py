"""Multi-party PDF signing: signer plan, step counter, pre-ceremony bytes.

Backfills a plan for rows that already had a signature requested
(``placement`` set), so every reader can rely on ``signers`` alone. A
multi-party document that was signed, rolled back to 019 and upgraded again
gets its full plan back from the record sealed into the PDF; any other row
gets a one-signer plan.

Revision ID: 020
Revises: 019
Create Date: 2026-12-16
"""

import datetime as dt
import io
import json
import uuid
from collections.abc import Callable, Sequence
from typing import Any

import sqlalchemy as sa
from alembic import op

revision: str = "020"
down_revision: str | None = "019"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("pdf_documents", sa.Column("signers", sa.JSON(), nullable=True))
    op.add_column(
        "pdf_documents",
        sa.Column(
            "signers_completed", sa.Integer(), nullable=False, server_default="0"
        ),
    )
    op.add_column(
        "pdf_documents", sa.Column("presign_bytes", sa.LargeBinary(), nullable=True)
    )
    op.add_column(
        "pdf_documents", sa.Column("ceremony_id", sa.String(64), nullable=True)
    )
    _backfill_legacy_plans()


def _legacy_signed(audit: list | None) -> dict | None:
    """The audit record of a legacy row's completed signature, if any."""
    for event in reversed(audit or []):
        if isinstance(event, dict) and event.get("event") == "signed":
            return {k: v for k, v in event.items() if k not in ("event", "at")}
    return None


_AUDIT_INFO_KEY = "/MyMCPSignatureAudit"
_SIGNED_EVENTS = ("signer_signed", "signed")


def _embedded_record(pdf: bytes | None) -> dict | None:
    """The multi-party audit record a signing sealed into ``pdf``."""
    from pypdf import PdfReader  # noqa: PLC0415 - only needed for this backfill
    from pypdf.errors import PdfReadError  # noqa: PLC0415

    if not pdf:
        return None
    try:
        raw = (PdfReader(io.BytesIO(pdf)).metadata or {}).get(_AUDIT_INFO_KEY)
        record = json.loads(raw) if isinstance(raw, str) else None
    except (PdfReadError, ValueError, TypeError, KeyError):
        return None
    if not isinstance(record, dict) or record.get("ceremony") != "multi_party":
        return None
    return record


def _rebuilt_plan(
    audit: list | None, load_pdf: Callable[[], bytes | None]
) -> dict[str, Any] | None:
    """The full plan of a multi-party document signed before a rollback.

    The placements and fields come from the trail's last
    ``signature_requested`` event; the signer records come from the PDF's own
    sealed audit and must match the trail's signing events one for one.
    ``load_pdf`` is called only once the trail alone could yield a full plan,
    so the backfill reads at most one PDF body at a time and only for rows
    that need it. Anything missing or inconsistent returns None and the row
    gets the one-signer plan.
    """
    events = [e for e in audit or [] if isinstance(e, dict)]
    requests = [
        i for i, e in enumerate(events) if e.get("event") == "signature_requested"
    ]
    if not requests:
        return None
    requested = events[requests[-1]].get("signers")
    specs: list[dict] = [
        spec
        for spec in (requested if isinstance(requested, list) else [])
        if isinstance(spec, dict) and isinstance(spec.get("placement"), dict)
    ]
    trail = [
        {k: v for k, v in e.items() if k not in ("event", "at")}
        for e in events[requests[-1] + 1 :]
        if e.get("event") in _SIGNED_EVENTS
    ]
    # Every requested signer needs a placement and a signing event.
    if (
        not trail
        or not isinstance(requested, list)
        or (len(specs) != len(requested) or len(specs) != len(trail))
    ):
        return None
    record = _embedded_record(load_pdf())
    if record is None or record.get("signers") != trail:
        return None
    entries = []
    for spec, signed in zip(specs, trail, strict=True):
        if (spec.get("role"), spec.get("label")) != (
            signed.get("role"),
            signed.get("label"),
        ):
            return None
        keys = ("role", "label", "placement", "fields")
        entry = {k: spec.get(k) for k in keys if spec.get(k) is not None}
        entries.append({**entry, "signed": signed})
    plan: dict[str, Any] = {"legacy": False, "entries": entries}
    if isinstance(record.get("earlier"), dict):
        plan["earlier"] = record["earlier"]
    return plan


def _backfill_legacy_plans() -> None:
    docs = sa.table(
        "pdf_documents",
        sa.column("doc_id", sa.String),
        sa.column("status", sa.String),
        sa.column("placement", sa.JSON),
        sa.column("audit", sa.JSON),
        sa.column("current_bytes", sa.LargeBinary),
        sa.column("signers", sa.JSON),
        sa.column("signers_completed", sa.Integer),
        sa.column("ceremony_id", sa.String),
    )
    conn = op.get_bind()
    # Metadata only: a PDF body is fetched per row, and only when needed.
    rows = conn.execute(
        sa.select(docs.c.doc_id, docs.c.status, docs.c.placement, docs.c.audit)
        .where(docs.c.placement.is_not(None))
        .order_by(docs.c.doc_id)
    ).all()
    for doc_id, status, placement, audit in rows:

        def load_pdf(doc_id: str = doc_id) -> bytes | None:
            return conn.execute(
                sa.select(docs.c.current_bytes).where(docs.c.doc_id == doc_id)
            ).scalar_one_or_none()

        plan: dict[str, Any] | None = (
            _rebuilt_plan(audit, load_pdf) if status == "signed" else None
        )
        if plan is None:
            signed = _legacy_signed(audit) if status == "signed" else None
            entry = {"role": "signer", "label": "Signer", "placement": placement}
            if signed:
                entry["signed"] = signed
            # Same shape as CeremonyPlan.dump(); legacy keeps the old
            # stamp/audit format for these documents.
            plan = {"legacy": True, "entries": [entry]}
        completed = len(plan["entries"]) if status == "signed" else 0
        conn.execute(
            docs.update()
            .where(docs.c.doc_id == doc_id)
            .values(
                signers=plan,
                signers_completed=completed,
                ceremony_id=uuid.uuid4().hex
                if status == "awaiting_signature"
                else None,
            )
        )


def _old_code_can_finish(signers: dict | None, completed: int) -> bool:
    """Revision 019 signs one signer from ``placement``; nothing else survives."""
    entries = (signers or {}).get("entries") or []
    return len(entries) == 1 and completed == 0


def _reopen_unfinishable_ceremonies() -> None:
    """Before the columns go: reopen ceremonies revision 019 cannot finish.

    A multi-signer ceremony, or one where someone already signed, would
    otherwise stay ``awaiting_signature`` with ``placement`` pointing at the
    first signer - and the old code would stamp the next person over the
    signatures already there. Such rows go back to ``open`` with the bytes
    the ceremony started from, and the audit trail says why.
    """
    docs = sa.table(
        "pdf_documents",
        sa.column("doc_id", sa.String),
        sa.column("status", sa.String),
        sa.column("placement", sa.JSON),
        sa.column("audit", sa.JSON),
        sa.column("current_bytes", sa.LargeBinary),
        sa.column("presign_bytes", sa.LargeBinary),
        sa.column("signers", sa.JSON),
        sa.column("signers_completed", sa.Integer),
    )
    conn = op.get_bind()
    rows = conn.execute(
        sa.select(
            docs.c.doc_id,
            docs.c.signers,
            docs.c.signers_completed,
            docs.c.audit,
        ).where(docs.c.status == "awaiting_signature")
    ).all()
    now = dt.datetime.now(dt.UTC).isoformat()
    for doc_id, signers, completed, audit in rows:
        if _old_code_can_finish(signers, completed or 0):
            continue
        values: dict = {
            "status": "open",
            # The bytes the ceremony started from, copied in SQL so no PDF
            # body passes through this process.
            "current_bytes": sa.func.coalesce(
                docs.c.presign_bytes, docs.c.current_bytes
            ),
            # SQL NULL, not JSON null: a later re-upgrade backfills rows
            # whose placement IS NOT NULL.
            "placement": sa.null(),
            "audit": [
                *(audit or []),
                {
                    "at": now,
                    "event": "sign_aborted",
                    "reason": "migration_020_downgrade",
                    "channel": "migration",
                    "discarded_signatures": completed or 0,
                },
            ],
        }
        conn.execute(docs.update().where(docs.c.doc_id == doc_id).values(**values))


def downgrade() -> None:
    _reopen_unfinishable_ceremonies()
    op.drop_column("pdf_documents", "ceremony_id")
    op.drop_column("pdf_documents", "presign_bytes")
    op.drop_column("pdf_documents", "signers_completed")
    op.drop_column("pdf_documents", "signers")
