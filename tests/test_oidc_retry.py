"""SSO discovery retry: a boot-time network failure must not leave SSO off until restart."""

import asyncio
import logging

from wai.auth import oidc
from wai.config.models import SSOConfig


def _cfg() -> SSOConfig:
    return SSOConfig(
        enabled=True,
        issuer="https://login.example.com/tenant/v2.0",
        client_id="cid",
        client_secret="secret",
        redirect_url="https://wai.example.com/api/v1/auth/oidc/callback",
    )


def test_sso_config_missing_flags_empty_tenant():
    cfg = _cfg()
    assert oidc.sso_config_missing(cfg) == []
    cfg.issuer = "https://login.microsoftonline.com//v2.0"
    assert oidc.sso_config_missing(cfg) == ["issuer tenant id"]


def test_admin_router_builds_without_sso_provider(monkeypatch):
    import types

    from wai.api.admin import routes

    stub = types.SimpleNamespace(sso_provider=None, code_mode_server=None)
    monkeypatch.setattr(routes, "get_handler", lambda: stub)
    routes.create_admin_router()


def test_retry_sso_discovery_succeeds_after_failures(monkeypatch):
    calls = {"n": 0}
    sentinel = type("Provider", (), {"issuer": "https://login.example.com/tenant/v2.0"})()

    async def fake_discover(cfg):
        calls["n"] += 1
        if calls["n"] < 3:
            raise OSError("[Errno 11001] getaddrinfo failed")
        return sentinel

    monkeypatch.setattr(oidc.OIDCProvider, "discover", staticmethod(fake_discover))
    ready = []
    asyncio.run(
        oidc.retry_sso_discovery(_cfg(), logging.getLogger("test"), ready.append, initial_delay=0, max_delay=0)
    )
    assert calls["n"] == 3
    assert ready == [sentinel]
