"""``upload`` and ``url`` source resolvers for pdf_open.

``url`` fetches server-side, so it is an SSRF surface. Every hop goes through
the shared guard in :mod:`services._ssrf_guard` (the same path as image proxy
and webhook delivery): the host is resolved once on a timed resolver thread,
every answer must be globally routable, and the connection is pinned to the
checked address. The client ignores environment proxies and enforces one
deadline over the whole download. On top of that, this module adds the PDF
rules:

- https only (documents headed for signing are not fetched in cleartext) and
  no credentials in the URL;
- redirects are followed by hand, each hop re-checked, up to a cap;
- the body is streamed and cut off at ``pdf_forms.max_document_bytes``.
"""

from __future__ import annotations

import base64
import binascii
import re
import time
from pathlib import PurePosixPath
from urllib.parse import SplitResult, unquote, urljoin, urlsplit

import httpx

from common import global_config
from models.pdf_forms import UploadSource, UrlSource
from services import ModelFacingError
from services._ssrf_guard import (
    ResolverBusyError,
    ResolverThreads,
    SsrfError,
    build_client,
    validate_and_pin,
)
from services.pdf.ports import ResolvedPdfSource, register_source_resolver

_FALLBACK_NAME = "document.pdf"
_DOWNLOAD_FAILED = "Could not download the URL (the connection failed)."
_DISPOSITION_NAME = re.compile(r"filename\*?=(?:UTF-8'')?\"?([^\";]+)\"?", re.I)


class PdfSourceError(ModelFacingError):
    """The source could not be turned into PDF bytes."""


def _safe_filename(name: str | None) -> str:
    """A plain basename (no path parts), or the fallback."""
    base = PurePosixPath((name or "").replace("\\", "/")).name.strip()
    return base[:255] or _FALLBACK_NAME


def _resolve_upload(user_id: str, source: UploadSource) -> ResolvedPdfSource:
    del user_id  # uploads are not user-scoped beyond the session row
    max_bytes = global_config.pdf_forms.max_document_bytes
    # base64 inflates 4/3: refuse oversize input before decoding it.
    if len(source.data_base64) > (max_bytes * 4) // 3 + 4:
        raise PdfSourceError(
            f"upload is over the {max_bytes}-byte limit (pdf_forms.max_document_bytes)."
        )
    try:
        data = base64.b64decode(source.data_base64, validate=True)
    except (binascii.Error, ValueError) as exc:
        raise PdfSourceError(
            "upload.data_base64 is not valid standard base64."
        ) from exc
    if len(data) > max_bytes:
        # The pre-decode check allows a few bytes of base64 slack.
        raise PdfSourceError(
            f"upload is over the {max_bytes}-byte limit (pdf_forms.max_document_bytes)."
        )
    return ResolvedPdfSource(filename=_safe_filename(source.filename), data=data)


# Own resolver threads: a host whose DNS never answers holds one of these,
# never a request worker.
_RESOLVER = ResolverThreads(4)
# Each socket operation is capped at this; the whole fetch at the config value.
_SOCKET_TIMEOUT_SECONDS = 10.0


def _http_client(deadline: float) -> httpx.Client:
    """The fetch client (a seam for tests): no env proxy, no auto-redirects."""
    timeout = min(
        _SOCKET_TIMEOUT_SECONDS, global_config.pdf_forms.url_fetch_timeout_seconds
    )
    return build_client(timeout=timeout, deadline=deadline)


def _split(url: str) -> SplitResult:
    try:
        parts = urlsplit(url)
        parts.port  # noqa: B018 - raises ValueError on a malformed port
    except ValueError as exc:  # e.g. an unbalanced IPv6 bracket
        raise PdfSourceError("The URL is malformed.") from exc
    return parts


def _pinned_request(client: httpx.Client, url: str, deadline: float) -> httpx.Response:
    parts = _split(url)
    if parts.scheme != "https" or not parts.hostname:
        raise PdfSourceError("Only https:// URLs can be opened.")
    if parts.username or parts.password:
        raise PdfSourceError("URLs with embedded credentials are not accepted.")
    left = deadline - time.monotonic()
    if left <= 0:
        raise PdfSourceError("Downloading the URL took too long.")
    try:
        target = validate_and_pin(url, resolver=_RESOLVER, timeout=left)
    except SsrfError as exc:
        raise PdfSourceError(f"{exc}; only public https URLs can be opened.") from exc
    except ResolverBusyError as exc:
        raise PdfSourceError(
            "The URL's host is not answering; try again later."
        ) from exc
    # Ask for the bytes as-is: _read_capped refuses compressed bodies, which
    # would otherwise be inflated before the size cap could see them.
    headers = {**target.headers, "Accept-Encoding": "identity"}
    request = client.build_request(
        "GET", target.url, headers=headers, extensions=target.extensions
    )
    return client.send(request, stream=True)


def _read_capped(response: httpx.Response) -> bytes:
    max_bytes = global_config.pdf_forms.max_document_bytes
    encoding = response.headers.get("content-encoding", "identity").strip().lower()
    if encoding not in ("", "identity"):
        # iter_bytes() would decompress each chunk before we could count it,
        # so a small compressed body could expand far past the cap in memory.
        raise PdfSourceError(
            f"The URL sent a compressed ({encoding}) response; only "
            "uncompressed files can be opened."
        )
    chunks: list[bytes] = []
    size = 0
    for chunk in response.iter_bytes():  # identity only: no inflation here
        size += len(chunk)
        if size > max_bytes:
            raise PdfSourceError(
                f"The file at the URL is over the {max_bytes}-byte limit."
            )
        chunks.append(chunk)
    return b"".join(chunks)


def _filename_from(response: httpx.Response, url: str) -> str:
    match = _DISPOSITION_NAME.search(response.headers.get("content-disposition", ""))
    if match:
        return _safe_filename(unquote(match.group(1)))
    return _safe_filename(unquote(_split(url).path))


def _resolve_url(user_id: str, source: UrlSource) -> ResolvedPdfSource:
    del user_id
    url = source.url.strip()
    hops = global_config.pdf_forms.url_fetch_max_redirects
    deadline = time.monotonic() + global_config.pdf_forms.url_fetch_timeout_seconds
    with _http_client(deadline) as client:
        for _ in range(hops + 1):
            try:
                response = _pinned_request(client, url, deadline)
            except httpx.TimeoutException as exc:
                raise PdfSourceError("Downloading the URL took too long.") from exc
            except httpx.HTTPError as exc:
                # Fixed text: httpx messages can carry hosts and transport detail.
                raise PdfSourceError(_DOWNLOAD_FAILED) from exc
            try:
                if response.is_redirect:
                    location = response.headers.get("location")
                    if not location:
                        raise PdfSourceError("Redirect without a Location header.")
                    try:
                        url = urljoin(url, location)
                    except ValueError as exc:
                        raise PdfSourceError("The URL is malformed.") from exc
                    continue
                if response.status_code != 200:
                    raise PdfSourceError(
                        f"The URL returned HTTP {response.status_code}."
                    )
                try:
                    data = _read_capped(response)
                except httpx.TimeoutException as exc:
                    raise PdfSourceError("Downloading the URL took too long.") from exc
                except httpx.HTTPError as exc:
                    raise PdfSourceError(_DOWNLOAD_FAILED) from exc
                name = source.filename or _filename_from(response, url)
                return ResolvedPdfSource(filename=_safe_filename(name), data=data)
            finally:
                response.close()
    raise PdfSourceError(f"Too many redirects (more than {hops}).")


def redacted_url(url: str) -> str:
    """The URL without query, fragment or credentials, for storing.

    Presigned links carry their access token in the query string; the bytes
    are already stored, so the token has no further use and is not kept.
    """
    try:
        parts = urlsplit(url.strip())
        host = parts.hostname or ""
        port = f":{parts.port}" if parts.port else ""
    except ValueError:
        return ""
    if ":" in host:  # IPv6 literal: keep the brackets the URL syntax requires
        host = f"[{host}]"
    return f"{parts.scheme}://{host}{port}{parts.path}"


register_source_resolver("upload", _resolve_upload)
register_source_resolver("url", _resolve_url)
