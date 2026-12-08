"""Which authorization server issues the tokens MCP clients send to /mcp.

``MCP_AUTH_MODE`` picks one of two strategies. Every transport-side place that
behaves differently per mode asks :func:`authorization_server` instead of
reading the setting itself:

    authkit (default)  WorkOS AuthKit issues MCP tokens; nothing is mounted
                       here and /mcp verifies them as AuthKit or WorkOS JWTs.
    self               the built-in server in ``api_server.oauth`` issues,
                       stores and can revoke them; WorkOS only signs users in.

``services/account/sign_out_svc.py`` still reads the setting itself: services
may not import ``api_server`` (see ``.importlinter``).

The OAuth server's flow and storage modules are imported inside the built-in
strategy's methods, so the default authkit mode never loads them.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Protocol

import api_server.oauth as oauth_server
from api_server.auth.authkit_auth import _resolve_scopes, authkit_domain
from api_server.auth.unified_auth import AuthenticatedUser
from common import global_config

if TYPE_CHECKING:
    from fastapi import FastAPI


class McpAuthorizationServer(Protocol):
    """The mode-specific behaviour of the server's MCP authorization."""

    issues_tokens: bool
    """True when this server issues, stores and can revoke MCP tokens."""

    def mount(self, app: FastAPI) -> None:
        """Add this server's OAuth endpoints, if it has any, to ``app``."""
        ...

    def authorization_server_url(self) -> str | None:
        """The issuer that RFC 9728 metadata names; ``None`` when unconfigured."""
        ...

    def authorization_server_metadata(self) -> dict:
        """The RFC 8414 document served at this origin's well-known path."""
        ...

    def authenticate_bearer(self, token: str) -> AuthenticatedUser | None:
        """Resolve a bearer token this server issued; ``None`` if it is not one.

        Only consulted when ``issues_tokens`` is true: otherwise /mcp verifies
        bearer tokens as AuthKit or WorkOS JWTs instead.
        """
        ...


class AuthKitAuthorizationServer:
    """WorkOS AuthKit issues MCP tokens; /mcp verifies them as JWTs."""

    issues_tokens = False

    def mount(self, app: FastAPI) -> None:
        return None

    def authorization_server_url(self) -> str | None:
        return authkit_domain()

    def authorization_server_metadata(self) -> dict:
        # Imported here: the well-known routes import this module.
        from api_server.routes.well_known import (  # noqa: PLC0415
            fetch_authkit_metadata,
        )

        return fetch_authkit_metadata()

    def authenticate_bearer(self, token: str) -> AuthenticatedUser | None:
        # AuthKit issues the tokens, so this server stores none to look up.
        return None


class BuiltinAuthorizationServer:
    """The built-in OAuth 2.1 server (``api_server.oauth``) issues MCP tokens."""

    issues_tokens = True

    def mount(self, app: FastAPI) -> None:
        from api_server.oauth import flow  # noqa: PLC0415

        app.include_router(flow.router)
        app.router.routes.extend(oauth_server.create_sdk_routes())

    def authorization_server_url(self) -> str | None:
        from api_server.oauth.flow import issuer_url  # noqa: PLC0415

        return issuer_url()

    def authorization_server_metadata(self) -> dict:
        return oauth_server.authorization_server_metadata()

    def authenticate_bearer(self, token: str) -> AuthenticatedUser | None:
        """Resolve a bearer token this server issued; ``None`` if it is not one."""
        from api_server.oauth.storage import lookup_access_token  # noqa: PLC0415

        access = lookup_access_token(token)
        if access is None or not access.subject:
            return None
        scopes = _resolve_scopes(" ".join(access.scopes))
        if scopes is None:
            return None
        return AuthenticatedUser(
            user_id=access.subject, auth_method="oauth", scopes=scopes
        )


_SERVERS: dict[str, McpAuthorizationServer] = {
    "authkit": AuthKitAuthorizationServer(),
    "self": BuiltinAuthorizationServer(),
}


def authorization_server() -> McpAuthorizationServer:
    """The strategy for the configured ``MCP_AUTH_MODE``.

    Looked up on each call, so a test that patches ``MCP_AUTH_MODE`` gets the
    matching strategy. An unknown mode raises ``KeyError``.
    """
    return _SERVERS[global_config.MCP_AUTH_MODE]
