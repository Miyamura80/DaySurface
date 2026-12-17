"""``download`` destination for pdf_export: a signed link, or raw bytes.

A link is a capability: ``/pdf/download/<token>`` serves the document to
whoever holds it until it expires, without a login (the person clicking it
is usually in a browser, not an MCP client). The token is
``base64url(payload).base64url(HMAC-SHA256)`` over the doc id, owner,
filename, expiry AND the SHA-256 of the exported bytes - so a link minted
for one version of a document can never serve a later edit of it.
"""

from __future__ import annotations

import base64
import datetime as dt
import hashlib
import hmac
import json
from typing import Any
from urllib.parse import urlsplit

from common import global_config
from db.models.pdf_documents import PdfDocument
from models.pdf_forms import DownloadDestination, PdfDelivery, PdfDownload
from services import ModelFacingError
from services.pdf_documents_repo import load_document
from services.pdf_ports import ExportContext, register_destination_handler

DOWNLOAD_PATH = "/pdf/download/"


class PdfDownloadLinkError(ModelFacingError):
    """The download link is malformed, forged, expired or stale."""


def _key() -> bytes:
    # Domain-separated from every other use of the session secret.
    return hmac.new(
        global_config.SESSION_SECRET_KEY.encode(), b"pdf-download-link-v1", "sha256"
    ).digest()


def _b64(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def _unb64(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def mint_token(
    *, doc_id: str, user_id: str, filename: str, data: bytes, expires: dt.datetime
) -> str:
    payload = _b64(
        json.dumps(
            {
                "d": doc_id,
                "u": user_id,
                "f": filename,
                "h": hashlib.sha256(data).hexdigest(),
                "e": int(expires.timestamp()),
            },
            separators=(",", ":"),
        ).encode()
    )
    sig = _b64(hmac.new(_key(), payload.encode(), "sha256").digest())
    return f"{payload}.{sig}"


def verify_token(token: str, *, now: dt.datetime | None = None) -> dict[str, Any]:
    """The token's payload, or :class:`PdfDownloadLinkError` (never partial)."""
    payload, _, sig = token.partition(".")
    try:
        expected = hmac.new(_key(), payload.encode(), "sha256").digest()
        if not hmac.compare_digest(expected, _unb64(sig)):
            raise PdfDownloadLinkError("This download link is not valid.")
        claims = json.loads(_unb64(payload))
    except (ValueError, TypeError) as exc:
        raise PdfDownloadLinkError("This download link is not valid.") from exc
    now = now or dt.datetime.now(dt.UTC)
    if not isinstance(claims, dict) or int(claims.get("e", 0)) < now.timestamp():
        raise PdfDownloadLinkError("This download link has expired.")
    return claims


def open_download(token: str) -> tuple[PdfDocument, str]:
    """Resolve a link to (document, filename); refuses if the bytes changed."""
    claims = verify_token(token)
    doc = load_document(str(claims["d"]), str(claims["u"]))
    if hashlib.sha256(doc.current_bytes).hexdigest() != claims["h"]:
        raise PdfDownloadLinkError(
            "The document changed after this link was made; export it again."
        )
    return doc, str(claims["f"])


def _public_base() -> str | None:
    """Origin the link is served from (API_PUBLIC_URL, else MCP's origin)."""
    if global_config.API_PUBLIC_URL:
        return global_config.API_PUBLIC_URL.rstrip("/")
    if global_config.MCP_PUBLIC_URL:
        parts = urlsplit(global_config.MCP_PUBLIC_URL)
        return f"{parts.scheme}://{parts.netloc}"
    return None


def _deliver_download(
    user_id: str,
    destination: DownloadDestination,
    filename: str,
    data: bytes,
    ctx: ExportContext,
) -> PdfDelivery:
    if destination.mode == "bytes":
        return PdfDelivery(
            download=PdfDownload(data_base64=base64.b64encode(data).decode("ascii"))
        )
    ttl = dt.timedelta(minutes=global_config.pdf_forms.download_url_ttl_minutes)
    expires = dt.datetime.now(dt.UTC) + ttl
    token = mint_token(
        doc_id=ctx.doc_id,
        user_id=user_id,
        filename=filename,
        data=data,
        expires=expires,
    )
    base = _public_base()
    warnings = (
        []
        if base
        else [
            "API_PUBLIC_URL is not configured, so the link is a server-relative "
            "path; prefix it with this server's address."
        ]
    )
    return PdfDelivery(
        download=PdfDownload(
            url=f"{base or ''}{DOWNLOAD_PATH}{token}",
            expires_at_utc=expires.isoformat(timespec="seconds"),
        ),
        warnings=warnings,
    )


register_destination_handler("download", _deliver_download)
