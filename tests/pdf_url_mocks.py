"""Shared mocks for PDF URL-source tests: fake DNS and a fake HTTP transport."""

from __future__ import annotations

import socket
from unittest.mock import patch

import httpx

from services import _ssrf_guard as ssrf_guard
from services.pdf import sources
from tests.pdf_fixtures import make_flat_pdf

PDF = make_flat_pdf()


def fake_addrinfo(*ips: str):
    """Make every DNS lookup resolve to ``ips``."""

    def fake(host, port, **_kw):
        family = socket.AF_INET6 if ":" in ips[0] else socket.AF_INET
        return [(family, socket.SOCK_STREAM, 6, "", (ip, port)) for ip in ips]

    return patch.object(ssrf_guard.socket, "getaddrinfo", side_effect=fake)


def fake_client(handler):
    """Serve URL fetches from ``handler`` instead of the network."""
    return patch.object(
        sources,
        "_http_client",
        lambda deadline: httpx.Client(transport=httpx.MockTransport(handler)),
    )
