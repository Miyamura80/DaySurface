"""Multi-party PDF signing: signer plan, step counter, pre-ceremony bytes.

Backfills a one-signer plan for rows that already had a signature requested
(``placement`` set), so every reader can rely on ``signers`` alone.

Revision ID: 020
Revises: 019
Create Date: 2026-12-16
"""

import datetime as dt
import uuid
from collections.abc import Sequence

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


def _backfill_legacy_plans() -> None:
    docs = sa.table(
        "pdf_documents",
        sa.column("doc_id", sa.String),
        sa.column("status", sa.String),
        sa.column("placement", sa.JSON),
        sa.column("audit", sa.JSON),
        sa.column("signers", sa.JSON),
        sa.column("signers_completed", sa.Integer),
        sa.column("ceremony_id", sa.String),
    )
    conn = op.get_bind()
    rows = conn.execute(
        sa.select(docs.c.doc_id, docs.c.status, docs.c.placement, docs.c.audit).where(
            docs.c.placement.is_not(None)
        )
    ).all()
    for doc_id, status, placement, audit in rows:
        signed = _legacy_signed(audit) if status == "signed" else None
        entry = {"role": "signer", "label": "Signer", "placement": placement}
        if signed:
            entry["signed"] = signed
        conn.execute(
            docs.update()
            .where(docs.c.doc_id == doc_id)
            .values(
                # Same shape as CeremonyPlan.dump(); legacy keeps the old
                # stamp/audit format for these documents.
                signers={"legacy": True, "entries": [entry]},
                signers_completed=1 if status == "signed" else 0,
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
            docs.c.presign_bytes,
            docs.c.audit,
        ).where(docs.c.status == "awaiting_signature")
    ).all()
    now = dt.datetime.now(dt.UTC).isoformat()
    for doc_id, signers, completed, presign, audit in rows:
        if _old_code_can_finish(signers, completed or 0):
            continue
        values: dict = {
            "status": "open",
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
        if presign is not None:
            values["current_bytes"] = presign
        conn.execute(docs.update().where(docs.c.doc_id == doc_id).values(**values))


def downgrade() -> None:
    _reopen_unfinishable_ceremonies()
    op.drop_column("pdf_documents", "ceremony_id")
    op.drop_column("pdf_documents", "presign_bytes")
    op.drop_column("pdf_documents", "signers_completed")
    op.drop_column("pdf_documents", "signers")
