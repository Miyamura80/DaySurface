"""``download`` destination for pdf_export: a short-lived signed link.

The bytes never enter the model's context (FR-10); only the link does. A
link is a capability: ``/pdf/download/<token>`` serves the document to
whoever holds it until it expires, without a login (the person clicking it
is usually in a browser, not an MCP client). The token is
``base64url(nonce || AES-256-GCM(claims))``: the claims (doc id, a keyed hash
of the owner, filename, expiry AND the SHA-256 of the exported bytes) are
encrypted as well as authenticated. URLs land in browser history and in
proxy and edge logs outside this server, so the link carries no readable
personal data (not even the filename) after it expires; and a link minted
for one version of a document can never serve a later edit of it.
"""

from __future__ import annotations

import base64
import binascii
import datetime as dt
import hashlib
import hmac
import json
import os
from typing import Any
from urllib.parse import urlsplit

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from common import global_config
from db.models.pdf_documents import PdfDocument
from models.pdf_forms import DownloadDestination, PdfDelivery, PdfDownload
from services import ModelFacingError
from services.pdf.ports import ExportContext, register_destination_handler
from services.pdf.repo import load_document_for_link

DOWNLOAD_PATH = "/pdf/download/"


class PdfDownloadLinkError(ModelFacingError):
    """The download link is malformed, forged, expired or stale."""


_NONCE_BYTES = 12
_AAD = b"pdf-download-link-v2"


def _subkey(purpose: bytes) -> bytes:
    """A 32-byte key for one purpose, domain-separated from every other use
    of the session secret and from each other."""
    return hmac.new(
        global_config.SESSION_SECRET_KEY.encode(),
        b"pdf-download-link-v2:" + purpose,
        "sha256",
    ).digest()


def _key() -> bytes:
    """The AES-256-GCM key for the token itself."""
    return _subkey(b"encrypt")


def _b64(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def _unb64(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def _owner_tag(user_id: str) -> str:
    """Opaque, keyed stand-in for the owner: binds the link without naming them."""
    tag = hmac.new(_subkey(b"owner"), user_id.encode(), "sha256").digest()
    return _b64(tag[:16])


def mint_token(
    *, doc_id: str, user_id: str, filename: str, data: bytes, expires: dt.datetime
) -> str:
    claims = json.dumps(
        {
            "d": doc_id,
            "o": _owner_tag(user_id),
            "f": filename,
            "h": hashlib.sha256(data).hexdigest(),
            "e": int(expires.timestamp()),
        },
        separators=(",", ":"),
    ).encode()
    nonce = os.urandom(_NONCE_BYTES)
    return _b64(nonce + AESGCM(_key()).encrypt(nonce, claims, _AAD))


def verify_token(token: str, *, now: dt.datetime | None = None) -> dict[str, Any]:
    """The token's claims, or :class:`PdfDownloadLinkError` (never partial)."""
    try:
        raw = _unb64(token)
        if len(raw) <= _NONCE_BYTES:
            raise ValueError("token too short")
        nonce, sealed = raw[:_NONCE_BYTES], raw[_NONCE_BYTES:]
        claims = json.loads(AESGCM(_key()).decrypt(nonce, sealed, _AAD))
    except (InvalidTag, binascii.Error, ValueError, TypeError) as exc:
        raise PdfDownloadLinkError("This download link is not valid.") from exc
    now = now or dt.datetime.now(dt.UTC)
    if not isinstance(claims, dict) or int(claims.get("e", 0)) < now.timestamp():
        raise PdfDownloadLinkError("This download link has expired.")
    return claims


def open_download(token: str) -> tuple[PdfDocument, str]:
    """Resolve a link to (document, filename); refuses if the bytes changed."""
    claims = verify_token(token)
    doc = load_document_for_link(str(claims["d"]))
    if not hmac.compare_digest(_owner_tag(doc.user_id), str(claims.get("o", ""))):
        # The doc id was re-used by another owner (or the claim is missing):
        # answer exactly like a missing document.
        raise PdfDownloadLinkError("This download link is not valid.")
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
    del destination  # link only; the filename was already resolved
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
