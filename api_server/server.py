"""FastAPI application - CORS, session middleware, route registration."""

import hashlib
import logging
import re
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from importlib.metadata import PackageNotFoundError
from importlib.metadata import version as _pkg_version
from typing import Any, Literal, TypedDict

import itsdangerous
import uvicorn
from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from starlette.middleware.sessions import SessionMiddleware
from starlette.types import ASGIApp

from api_server.auth.authorization_server import authorization_server
from api_server.middleware.error_handler import (
    ErrorHandlerMiddleware,
    RequestIdMiddleware,
    attachment_too_large_handler,
    client_refusal_handler,
    invalid_argument_handler,
    retry_later_handler,
)
from api_server.middleware.mcp_auth import MCPAuthMiddleware
from api_server.middleware.rate_limit import RateLimitMiddleware
from api_server.middleware.security_headers import SecurityHeadersMiddleware
from api_server.oauth.cimd import lifespan as cimd_lifespan
from api_server.routes import (
    agentic_payments,
    ask,
    auth,
    google_oauth,
    health,
    index,
    pdf_download,
    services,
    waitlist,
    well_known,
)
from api_server.routes.google import webhooks as google_webhooks
from api_server.routes.payments import checkout, metering, subscription, webhooks
from api_server.runner import runner_lifespan
from common import global_config
from mcp_server.server import lifespan as mcp_lifespan
from mcp_server.server import mount_on as mount_mcp_server
from services import ClientRefusalError, InvalidArgument, RetryLaterError
from services.gmail_svc import GmailAttachmentTooLargeError

# Logging (scrubber + prod diagnose gating) is configured in api_server/__init__.py,
# which Python executes before this module so the setup precedes every import here.

# uvicorn's access logger is stdlib logging, separate from loguru and therefore
# not reached by the scrubber above. Its request line includes the raw query
# string, so the public Google OAuth callback (?code=...&state=...) would log
# one-time authorization secrets verbatim. Redact those parameters from every
# uvicorn.access record before it is formatted. The filter only rewrites string
# positional args and never raises, so it cannot affect request handling.
_OAUTH_SECRET_QS = re.compile(
    r"\b(code|state|access_token|refresh_token|id_token|token)=[^&\s\"']+",
    re.IGNORECASE,
)

# PDF download links carry their bearer token in the PATH, not the query, so
# the query-string pattern above would log it verbatim.
_PDF_DOWNLOAD_TOKEN = re.compile(r"(/pdf/download/)[^/?#\s\"']+")


def _redact_access_line(value: str) -> str:
    value = _OAUTH_SECRET_QS.sub(r"\1=[REDACTED]", value)
    return _PDF_DOWNLOAD_TOKEN.sub(r"\1[REDACTED]", value)


class _AccessLogSecretRedactor(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        if isinstance(record.args, tuple):
            record.args = tuple(
                _redact_access_line(a) if isinstance(a, str) else a for a in record.args
            )
        return True


logging.getLogger("uvicorn.access").addFilter(_AccessLogSecretRedactor())


try:
    _APP_VERSION = _pkg_version("daysurface")
except PackageNotFoundError:
    _APP_VERSION = "0.1.0"

# Advertise the public host in the OpenAPI `servers` block when configured, so
# the published spec is self-describing (codegen, Swagger "Try it out", and the
# landing-page API reference all target the real deployment, not a relative path).
_openapi_servers = (
    [{"url": global_config.API_PUBLIC_URL}] if global_config.API_PUBLIC_URL else None
)

# Document the versioning + deprecation contract in the spec itself so codegen
# and agents discover it without reading prose docs. Endpoints are URL-versioned
# under `/api/v1`; deprecated operations additionally emit RFC 9745
# `Deprecation` and RFC 8594 `Sunset` response headers (see api_server/deprecation.py).
_API_DESCRIPTION = (
    "One codebase exposed over CLI, MCP, and HTTP.\n\n"
    "**Versioning:** endpoints are URL-versioned under `/api/v1`. Breaking "
    "changes ship under a new path prefix; the prior version keeps serving "
    "until its sunset date.\n\n"
    "**Deprecation policy:** a deprecated endpoint returns a `Deprecation` "
    "header (RFC 9745), a `Sunset` header (RFC 8594) once a removal date is "
    'set, and a `Link; rel="deprecation"` header pointing to the policy page. '
    "See https://daysurface.com/docs/api/deprecation.\n\n"
    "**Pagination:** list endpoints are cursor-based. Follow `next_cursor` "
    "until `has_more` is false."
)


class SessionCookiePolicy(TypedDict):
    """The subset of ``SessionMiddleware`` options this app pins deliberately."""

    https_only: bool
    same_site: Literal["lax", "strict", "none"]


def session_cookie_policy() -> SessionCookiePolicy:
    """Cookie flags for ``SessionMiddleware`` (ASVS V3.4.1 / V3.4.3).

    Starlette defaults ``https_only`` to False, which ships the session cookie
    without ``Secure`` - it would then travel over a downgraded http:// request.
    Turned on everywhere except local development, where the server is served
    over plain http and a ``Secure`` cookie would simply never be stored,
    breaking any browser flow that round-trips through the session.

    ``same_site`` is stated rather than inherited so the CSRF posture is
    explicit: ``lax`` still lets the cookie ride the top-level GET redirect
    back from Google's OAuth consent screen, which ``strict`` would drop.

    ``global_config.is_dev`` fails secure - an unset or misspelled ``DEV_ENV``
    reads as production - so a typo cannot drop the ``Secure`` flag.
    """
    return {"https_only": not global_config.is_dev, "same_site": "lax"}


class Sha256SessionMiddleware(SessionMiddleware):
    """Starlette's ``SessionMiddleware``, signing the cookie with HMAC-SHA256.

    Starlette builds an itsdangerous ``TimestampSigner`` with its default
    digest, SHA-1. HMAC-SHA1 is not broken, but nothing here should depend on
    SHA-1, so the signer is replaced with a SHA-256 one.
    """

    def __init__(self, app: ASGIApp, secret_key: str, **kwargs: Any) -> None:
        super().__init__(app, secret_key, **kwargs)
        self.signer = itsdangerous.TimestampSigner(
            str(secret_key), digest_method=hashlib.sha256
        )


@asynccontextmanager
async def _lifespan(app: FastAPI) -> AsyncIterator[None]:
    """Compose MCP sessions, the periodic runners and the CIMD fetch tasks."""
    async with mcp_lifespan(app), runner_lifespan(app), cimd_lifespan():
        yield


app = FastAPI(
    title="daysurface-api",
    version=_APP_VERSION,
    description=_API_DESCRIPTION,
    servers=_openapi_servers,
    lifespan=_lifespan,
)

# --- Middleware (last-added = outermost in Starlette) ---------------------

app.add_middleware(ErrorHandlerMiddleware)  # type: ignore[arg-type]
app.add_middleware(RateLimitMiddleware)  # type: ignore[arg-type]
app.add_middleware(RequestIdMiddleware)  # type: ignore[arg-type]

# Pure ASGI middleware that only acts on /mcp; sits outside RequestId/RateLimit
# so authenticated SSE streams are not buffered through BaseHTTPMiddleware.
app.add_middleware(MCPAuthMiddleware)  # type: ignore[arg-type]

app.add_middleware(
    Sha256SessionMiddleware,  # type: ignore[arg-type]
    secret_key=global_config.SESSION_SECRET_KEY,
    **session_cookie_policy(),
)

app.add_middleware(
    CORSMiddleware,  # type: ignore[arg-type]
    allow_origins=global_config.server.allowed_origins,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# Outermost, deliberately: it is the only middleware that must stamp *every*
# byte-producing path, including CORS preflights, the MCPAuthMiddleware 401
# challenge (which writes to `send` directly), and the MCPServer mount below.
#
# On the mount: `mount_mcp_server(app)` calls `app.mount("/", mcp_app)`, which
# registers an ordinary route on `app.router`. `add_middleware` wraps the
# router, not the individual routes, so /mcp responses traverse this middleware
# exactly like /health does - the mount does not bypass it. That holds only
# because the mount goes through `app.mount`; a second ASGI app composed
# *around* `app` (e.g. `Mount("/mcp", mcp_app)` in a parent Starlette router)
# would need its own registration.
#
# The docs paths are read off the app rather than hardcoded in the middleware,
# so customising or disabling `docs_url`/`redoc_url` can never leave the looser
# CSP pointed at a path FastAPI no longer serves the bundles on.
app.add_middleware(
    SecurityHeadersMiddleware,  # type: ignore[arg-type]
    docs_paths=frozenset(
        path
        for path in (
            app.docs_url,
            app.redoc_url,
            app.swagger_ui_oauth2_redirect_url,
        )
        if path
    ),
)

# --- Exception handlers ---------------------------------------------------
# Map the oversized-attachment domain error to 413 so an over-cap
# gmail_get_attachment request is a client error, not a generic 500.
app.add_exception_handler(GmailAttachmentTooLargeError, attachment_too_large_handler)
# An upstream rate limit that outlasted the retries is a back-off, not a 500.
app.add_exception_handler(RetryLaterError, retry_later_handler)
# A deliberate refusal (draft gone, duplicate reply) is the caller's 4xx.
app.add_exception_handler(ClientRefusalError, client_refusal_handler)
# A service rejecting one of its arguments is the caller's 400.
app.add_exception_handler(InvalidArgument, invalid_argument_handler)

# --- Routes ---------------------------------------------------------------

app.include_router(index.router)
app.include_router(health.router)
app.include_router(well_known.router)
app.include_router(services.router)
app.include_router(auth.router)
app.include_router(google_oauth.router)
app.include_router(checkout.router)
app.include_router(metering.router)
app.include_router(subscription.router)
app.include_router(webhooks.router)
app.include_router(google_webhooks.router)
app.include_router(agentic_payments.router)
app.include_router(ask.router)
app.include_router(waitlist.router)
app.include_router(pdf_download.router)

# --- OAuth authorization server for MCP clients ----------------------------
# Only with MCP_AUTH_MODE=self (api_server/oauth/); a no-op for AuthKit.
# Registered before the MCP mount below, which sits at "/" and would otherwise
# answer /authorize and /token.
authorization_server().mount(app)

# --- MCP server (streamable HTTP) -----------------------------------------
# Mounts MCPServer at /mcp so CLI/API/MCP share one process, port, and middleware.
_mcp_app = mount_mcp_server(app)

# The mount sits at "/", so it - not FastAPI - answers every path the routers
# above don't claim. Registering the 404 handler there is what turns Starlette's
# bare "Not Found" into a document that names the MCP endpoint; on the FastAPI
# app it would never fire.
_mcp_app.add_exception_handler(404, index.not_found_handler)


def main() -> None:
    """Entry-point for ``daysurface-api`` console script."""
    uvicorn.run(
        "api_server.server:app",
        host=global_config.server.host,
        port=global_config.server.port,
        reload=False,
    )
