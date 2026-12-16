"""Multi-party PDF signing: signer plan, step counter, pre-ceremony bytes.

Revision ID: 020
Revises: 019
Create Date: 2026-12-16
"""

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


def downgrade() -> None:
    op.drop_column("pdf_documents", "presign_bytes")
    op.drop_column("pdf_documents", "signers_completed")
    op.drop_column("pdf_documents", "signers")
