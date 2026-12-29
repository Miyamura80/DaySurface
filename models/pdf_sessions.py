"""Contracts for ``pdf_list_sessions``: which PDF sessions exist and where each stands.

Part of the PDF core (isolation seam): no imports from ``models.gmail``.
"""

from __future__ import annotations

from pydantic import BaseModel, Field

from models.pdf_forms import PdfDocStatus
from models.pdf_signing import SignerProgress


class PdfListSessionsInput(BaseModel):
    user_id: str = ""
    status: PdfDocStatus | None = Field(
        default=None, description="Only sessions in this status"
    )
    limit: int = Field(default=20, ge=1, le=100)


class PdfSessionSummary(BaseModel):
    doc_id: str
    filename: str
    status: PdfDocStatus
    status_detail: str = Field(
        description="e.g. 'open', 'awaiting signature from Witness', 'signed'"
    )
    source_type: str | None = None
    source: str | None = Field(
        default=None, description="Where the PDF came from, in words"
    )
    signers: list[SignerProgress] = Field(default_factory=list)
    page_count: int
    last_exported: str | None = Field(
        default=None, description="Filename of the latest pdf_export, if any"
    )
    created_at: str
    updated_at: str


class PdfListSessionsResult(BaseModel):
    sessions: list[PdfSessionSummary] = Field(default_factory=list)
