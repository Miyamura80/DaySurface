"""The MCP authorization-server strategy picked by ``MCP_AUTH_MODE``."""

from unittest.mock import patch

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from api_server import runner
from api_server.auth.authorization_server import (
    AuthKitAuthorizationServer,
    BuiltinAuthorizationServer,
    authorization_server,
)
from api_server.middleware.mcp_auth import _www_authenticate_value
from api_server.routes import well_known
from common import global_config
from tests.test_template import TestTemplate

AUTHKIT = "https://auth.example.com"
MCP_URL = "https://mcp.example.com/mcp"
PRM = "https://mcp.example.com/.well-known/oauth-protected-resource/mcp"
_OAUTH_PATHS = {"/authorize", "/token", "/revoke", "/oauth/consent"}


class TestStrategySelection(TestTemplate):
    def test_default_is_authkit(self):
        assert isinstance(authorization_server(), AuthKitAuthorizationServer)

    def test_follows_a_patched_mode(self):
        with patch.object(global_config, "MCP_AUTH_MODE", "self"):
            assert isinstance(authorization_server(), BuiltinAuthorizationServer)
        assert isinstance(authorization_server(), AuthKitAuthorizationServer)

    def test_unknown_mode_fails_loudly(self):
        with (
            patch.object(global_config, "MCP_AUTH_MODE", "bogus"),
            pytest.raises(KeyError),
        ):
            authorization_server()

    @pytest.mark.parametrize(("mode", "enabled"), [("authkit", False), ("self", True)])
    def test_only_a_token_issuing_server_purges(self, mode, enabled):
        with patch.object(global_config, "MCP_AUTH_MODE", mode):
            assert runner.oauth_purge_enabled() is enabled


class TestAuthKitStrategy(TestTemplate):
    def test_is_inert(self):
        server = AuthKitAuthorizationServer()
        app = FastAPI()
        before = list(app.router.routes)
        server.mount(app)
        assert app.router.routes == before
        assert server.issues_tokens is False

    def test_names_the_authkit_domain(self):
        with patch.object(global_config, "WORKOS_AUTHKIT_DOMAIN", AUTHKIT + "/"):
            url = AuthKitAuthorizationServer().authorization_server_url()
        assert url == AUTHKIT

    def test_unconfigured_names_no_issuer(self):
        with patch.object(global_config, "WORKOS_AUTHKIT_DOMAIN", None):
            assert AuthKitAuthorizationServer().authorization_server_url() is None

    def test_resolves_no_bearer_token_itself(self):
        assert AuthKitAuthorizationServer().authenticate_bearer("any") is None


class TestBuiltinStrategy(TestTemplate):
    def test_mounts_the_oauth_endpoints(self):
        app = FastAPI()
        with (
            patch.object(global_config, "WORKOS_CLIENT_ID", "client_test"),
            patch.object(global_config, "WORKOS_API_KEY", "sk_test"),
            # Pin the outside-development settings too, so the test does not
            # depend on the ambient DEV_ENV.
            patch.object(global_config, "MCP_PUBLIC_URL", MCP_URL),
            patch.object(
                global_config, "SESSION_SECRET_KEY", "test-secret-" + "x" * 32
            ),
        ):
            BuiltinAuthorizationServer().mount(app)
        client = TestClient(app)
        for path in _OAUTH_PATHS:
            assert client.get(path).status_code != 404, path

    def test_mount_still_requires_workos(self):
        with (
            patch.object(global_config, "WORKOS_API_KEY", None),
            pytest.raises(RuntimeError, match="WORKOS_API_KEY"),
        ):
            BuiltinAuthorizationServer().mount(FastAPI())

    def test_names_this_origin_as_issuer(self):
        with patch.object(global_config, "MCP_PUBLIC_URL", MCP_URL):
            url = BuiltinAuthorizationServer().authorization_server_url()
        assert url == "https://mcp.example.com"

    def test_unknown_bearer_token_is_refused(self):
        with patch("api_server.oauth.storage.lookup_access_token", return_value=None):
            assert BuiltinAuthorizationServer().authenticate_bearer("nope") is None


class TestDiscoveryFollowsTheStrategy(TestTemplate):
    """PRM and the 401 challenge name an issuer exactly when the strategy has one."""

    @pytest.mark.parametrize(
        ("mode", "domain", "issuer"),
        [
            ("authkit", None, None),
            ("authkit", AUTHKIT, AUTHKIT),
            ("self", None, "https://mcp.example.com"),
            ("self", AUTHKIT, "https://mcp.example.com"),
        ],
    )
    def test_both_modes(self, mode, domain, issuer):
        app = FastAPI()
        app.include_router(well_known.router)
        with (
            patch.object(global_config, "MCP_AUTH_MODE", mode),
            patch.object(global_config, "WORKOS_AUTHKIT_DOMAIN", domain),
            patch.object(global_config, "MCP_PUBLIC_URL", MCP_URL),
        ):
            challenge = _www_authenticate_value().decode()
            prm = TestClient(app).get("/.well-known/oauth-protected-resource/mcp")
        if issuer is None:
            assert challenge == 'Bearer realm="mcp"'
            assert prm.status_code == 404
        else:
            assert challenge == f'Bearer realm="mcp", resource_metadata="{PRM}"'
            assert prm.json()["authorization_servers"] == [issuer]
