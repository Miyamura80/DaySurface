"""``GET /pdf/download/{token}``: serve a pdf_export download link.

No login: the encrypted, short-lived token IS the capability (see
``services/pdf/download.py``). Every failure - forged, expired, stale
bytes or swept session - answers the same 404 so a token probe learns
nothing about which documents exist.
"""

import re
from urllib.parse import quote

from fastapi import APIRouter
from fastapi.responses import Response

from services.pdf.download import PdfDownloadLinkError, open_download
from services.pdf.repo import PdfDocumentNotFoundError

router = APIRouter(tags=["pdf"])

_UNSAFE_HEADER_CHARS = re.compile(r'[\x00-\x1f\x7f"\\]')

# On every answer, found or not: never cache it, never send this URL (and
# its token) on as a Referer, never index it.
_PRIVATE = {
    "Cache-Control": "no-store",
    "Referrer-Policy": "no-referrer",
    "X-Robots-Tag": "noindex, nofollow",
}


def _content_disposition(filename: str) -> str:
    ascii_name = (
        _UNSAFE_HEADER_CHARS.sub("_", filename)
        .encode("ascii", "replace")
        .decode("ascii")
        .replace("?", "_")
        or "document.pdf"
    )
    # Bytes, not str: a stored name with a lone surrogate must not 500 here.
    # safe="" so "/" is escaped too, as RFC 5987's attr-char requires.
    encoded = quote(filename.encode("utf-8", "replace"), safe="")
    return f"attachment; filename=\"{ascii_name}\"; filename*=UTF-8''{encoded}"


@router.get("/pdf/download/{token}", include_in_schema=False)
def pdf_download(token: str) -> Response:
    try:
        doc, filename = open_download(token)
    except (PdfDownloadLinkError, PdfDocumentNotFoundError):
        return Response(
            content="This download link is invalid or has expired.",
            status_code=404,
            media_type="text/plain",
            headers=_PRIVATE,
        )
    return Response(
        content=doc.current_bytes,
        media_type="application/pdf",
        headers={
            "Content-Disposition": _content_disposition(filename),
            "X-Content-Type-Options": "nosniff",
            **_PRIVATE,
        },
    )
