"""``upload`` and ``url`` source resolvers for pdf_open.

``url`` fetches server-side, so it is an SSRF surface. Guards:

- https only (documents headed for signing are not fetched in cleartext);
- every hop's host is resolved once and EVERY resolved address must be
  globally routable - private, loopback, link-local, CGNAT, multicast and
  reserved ranges are refused (cloud metadata endpoints included);
- the connection is pinned to the checked address (the URL carries the IP,
  TLS SNI and certificate checks use the hostname), so a DNS answer that
  changes between check and connect (rebinding) cannot redirect it;
- redirects are followed by hand, each hop re-checked, up to a cap;
- the body is streamed and cut off at ``pdf_forms.max_document_bytes``.
"""

from __future__ import annotations

import base64
import binascii
import ipaddress
import re
import socket
from pathlib import PurePosixPath
from urllib.parse import unquote, urljoin, urlsplit

import httpx

from common import global_config
from models.pdf_forms import UploadSource, UrlSource
from services import ModelFacingError
from services.pdf_ports import ResolvedPdfSource, register_source_resolver

_FALLBACK_NAME = "document.pdf"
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
    return ResolvedPdfSource(filename=_safe_filename(source.filename), data=data)


def _public_addresses(host: str, port: int) -> list[str]:
    """Resolve ``host``; refuse unless every address is globally routable."""
    try:
        infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except socket.gaierror as exc:
        raise PdfSourceError(f"Could not resolve host {host!r}.") from exc
    addresses: list[str] = []
    for info in infos:
        ip = ipaddress.ip_address(info[4][0])
        mapped = getattr(ip, "ipv4_mapped", None)
        check = mapped or ip
        if not check.is_global or check.is_multicast:
            raise PdfSourceError(
                f"Host {host!r} resolves to a non-public address; only public "
                "https URLs can be opened."
            )
        addresses.append(str(ip))
    if not addresses:
        raise PdfSourceError(f"Host {host!r} has no addresses.")
    return addresses


def _http_client() -> httpx.Client:
    """The fetch client (a seam for tests). Redirects are handled by hand."""
    timeout = global_config.pdf_forms.url_fetch_timeout_seconds
    return httpx.Client(timeout=timeout, follow_redirects=False)


def _pinned_request(client: httpx.Client, url: str) -> httpx.Response:
    parts = urlsplit(url)
    if parts.scheme != "https" or not parts.hostname:
        raise PdfSourceError("Only https:// URLs can be opened.")
    if parts.username or parts.password:
        raise PdfSourceError("URLs with embedded credentials are not accepted.")
    host = parts.hostname
    port = parts.port or 443
    ip = _public_addresses(host, port)[0]
    literal = f"[{ip}]" if ":" in ip else ip
    path = parts.path or "/"
    if parts.query:
        path += f"?{parts.query}"
    request = client.build_request(
        "GET",
        f"https://{literal}:{port}{path}",
        headers={"Host": host if port == 443 else f"{host}:{port}"},
        extensions={"sni_hostname": host},
    )
    return client.send(request, stream=True)


def _read_capped(response: httpx.Response) -> bytes:
    max_bytes = global_config.pdf_forms.max_document_bytes
    chunks: list[bytes] = []
    size = 0
    for chunk in response.iter_bytes():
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
    return _safe_filename(unquote(urlsplit(url).path))


def _resolve_url(user_id: str, source: UrlSource) -> ResolvedPdfSource:
    del user_id
    url = source.url.strip()
    hops = global_config.pdf_forms.url_fetch_max_redirects
    with _http_client() as client:
        for _ in range(hops + 1):
            try:
                response = _pinned_request(client, url)
            except httpx.HTTPError as exc:
                raise PdfSourceError(f"Could not download the URL: {exc}") from exc
            try:
                if response.is_redirect:
                    location = response.headers.get("location")
                    if not location:
                        raise PdfSourceError("Redirect without a Location header.")
                    url = urljoin(url, location)
                    continue
                if response.status_code != 200:
                    raise PdfSourceError(
                        f"The URL returned HTTP {response.status_code}."
                    )
                data = _read_capped(response)
                name = source.filename or _filename_from(response, url)
                return ResolvedPdfSource(filename=_safe_filename(name), data=data)
            finally:
                response.close()
    raise PdfSourceError(f"Too many redirects (more than {hops}).")


register_source_resolver("upload", _resolve_upload)
register_source_resolver("url", _resolve_url)
