"""FastAPI application factory."""

from __future__ import annotations

import logging
import asyncio
import os
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import Depends, FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException as StarletteHTTPException

from wai.api.admin import register_routes
from wai.api.admin.handler import get_handler, init_handler
from wai.api.admin.models import reload_admin_model_registry
from wai.api.health.routes import register_health_routes
from wai.audit.logger import AuditLogger
from wai.audit.middleware import AuditMiddleware
from wai.auth.bootstrap import bootstrap, ensure_sso_default_org, print_bootstrap_credentials
from wai.auth.oidc import build_sso_provider, retry_sso_discovery, sso_config_missing
from wai.mcp.builtin import WaiMCPServer
from wai.config import load
from wai.config.models import Config as ConfigModel
from wai.crypto.aes import parse_key
from wai.db.connection import Database
from wai.db.migrate import run_migrations
from wai.health.mcp_checker import MCPHealthChecker
from wai.health.model_checker import ModelHealthChecker
from wai.ratelimit import BruteForceGuard, RateLimiter
from wai.usage.logger import UsageLogger
from wai.middleware.request_id import RequestIDMiddleware
from wai.proxy.auth import proxy_auth_middleware
from wai.proxy.auto_router_settings import apply_to_proxy, load_auto_router_config
from wai.proxy.handler import ProxyHandler
from wai.proxy.models_handler import models_handler
from wai.proxy.registry import Registry, load_db_into_registry, sync_yaml_models

logger = logging.getLogger("wai")


def _register_exception_handlers(app: FastAPI) -> None:
    """Return JSON error bodies compatible with the admin UI (expects error.message)."""

    @app.exception_handler(StarletteHTTPException)
    async def http_exception_handler(_request: Request, exc: StarletteHTTPException):
        headers = getattr(exc, "headers", None)
        if isinstance(exc.detail, dict) and "error" in exc.detail:
            return JSONResponse(status_code=exc.status_code, content=exc.detail, headers=headers)
        return JSONResponse(
            status_code=exc.status_code,
            content={"error": {"code": "http_error", "message": str(exc.detail)}},
            headers=headers,
        )

    @app.exception_handler(RequestValidationError)
    async def validation_exception_handler(_request: Request, exc: RequestValidationError):
        return JSONResponse(
            status_code=422,
            content={"error": {"code": "bad_request", "message": "invalid request body"}},
        )


def create_app(config: ConfigModel | None = None, config_path: str = "") -> FastAPI:
    cfg, used_defaults = load(config_path) if config is None else (config, False)
    if used_defaults:
        logger.warning("no config file found; using environment defaults")

    registry = Registry.from_yaml(cfg.models)
    db = Database(cfg.database.driver, cfg.database.dsn)
    state: dict = {
        "access_cache": None,
        "alias_cache": None,
        "proxy_handler": None,
        "bootstrap_result": None,
        "health_checker": None,
        "usage_logger": None,
        "routes_registered": False,
    }

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        await db.connect(
            min_size=min(5, cfg.database.max_open_conns),
            max_size=cfg.database.max_open_conns,
            max_inactive_connection_lifetime=cfg.database.conn_max_lifetime.total_seconds(),
        )
        await run_migrations(db, logger)

        from wai.api.admin.mcp_servers import purge_legacy_mcp_servers

        await purge_legacy_mcp_servers(db, logger)

        enc_key = parse_key(cfg.settings.encryption_key)
        await sync_yaml_models(db, cfg.models, enc_key, logger)

        from wai.mcp.yaml_sync import refresh_tools, sync_yaml_mcp_servers

        mcp_ids = await sync_yaml_mcp_servers(
            db,
            cfg.mcp_servers,
            enc_key,
            allow_private=os.environ.get("WAI_MCP_ALLOW_PRIVATE_URLS", "").lower() in ("1", "true", "yes"),
            log=logger,
        )
        if mcp_ids:
            # Tool discovery talks to external servers; never hold up startup for it.
            mcp_task = asyncio.create_task(refresh_tools(db, mcp_ids, enc_key, logger))
            state.setdefault("background_tasks", set()).add(mcp_task)
            mcp_task.add_done_callback(state["background_tasks"].discard)
        await load_db_into_registry(db, registry, enc_key, logger)

        from wai.api.admin.common import derive_hmac_secret

        hmac_secret = derive_hmac_secret(enc_key)

        async def reload_models() -> None:
            await load_db_into_registry(db, registry, enc_key, logger)
            await reload_admin_model_registry(handler)
            hc = state.get("health_checker")
            if hc is not None:
                # Probe in the background so dashboard saves don't wait on every model's health check.
                task = asyncio.create_task(hc.probe_all())
                state.setdefault("background_tasks", set()).add(task)
                task.add_done_callback(state["background_tasks"].discard)

        from wai.proxy.access import ModelAccessCache, load_alias_cache, reload_access_cache

        access_cache = ModelAccessCache()
        await reload_access_cache(db, access_cache)

        rate_limiter = RateLimiter(db, log=logger)
        await rate_limiter.start()
        state["rate_limiter"] = rate_limiter
        brute_force = BruteForceGuard(db, cfg.settings.rate_limit, log=logger)
        audit_logger = AuditLogger(db, log=logger)
        await audit_logger.start()
        app.state.audit_logger = audit_logger

        from wai.updates import UpdateChecker

        handler = init_handler(
            db,
            encryption_key=enc_key,
            reload_models=reload_models,
            fallback_max_depth=cfg.settings.fallback_max_depth,
            access_cache=access_cache,
            rate_limiter=rate_limiter,
            brute_force=brute_force,
            audit_logger=audit_logger,
            update_checker=UpdateChecker(),
            mcp_server=WaiMCPServer(get_handler),
            sso_config=cfg.sso,
            sso_provider=await build_sso_provider(cfg.sso, logger),
            # Internal MCP servers (private IPs / split-horizon DNS) need WAI_MCP_ALLOW_PRIVATE_URLS=true.
            mcp_allow_private_urls=os.environ.get("WAI_MCP_ALLOW_PRIVATE_URLS", "").lower() in ("1", "true", "yes"),
        )
        if handler.sso_provider is None and cfg.sso.enabled and not sso_config_missing(cfg.sso):
            # Discovery failed (e.g. DNS not ready at boot); keep trying instead of leaving SSO off until restart.
            def _set_sso_provider(provider) -> None:
                handler.sso_provider = provider

            state["sso_retry_task"] = asyncio.create_task(retry_sso_discovery(cfg.sso, logger, _set_sso_provider))
        await handler.seed_key_cache()
        await reload_admin_model_registry(handler)

        state["bootstrap_result"] = await bootstrap(
            db,
            cfg.settings,
            hmac_secret,
            key_cache=handler.key_cache,
            log=logger,
        )
        if state["bootstrap_result"] is not None:
            await reload_access_cache(db, access_cache)
        await ensure_sso_default_org(db, cfg.sso, logger)
        # Show first-run credentials at startup (not on shutdown, where they were missed).
        print_bootstrap_credentials(state["bootstrap_result"])

        state["access_cache"] = access_cache
        state["alias_cache"] = await load_alias_cache(db)

        health_checker = ModelHealthChecker(
            db,
            enc_key,
            log=logger,
            interval_seconds=float(getattr(cfg.settings, "health_check_interval_seconds", 60) or 60),
        )
        await health_checker.start()
        handler.health_checker = health_checker
        state["health_checker"] = health_checker

        mcp_health_checker = MCPHealthChecker(db, enc_key, log=logger)
        await mcp_health_checker.start()
        handler.mcp_health_checker = mcp_health_checker
        state["mcp_health_checker"] = mcp_health_checker

        usage_logger = UsageLogger(db, cfg.settings.usage, log=logger)
        await usage_logger.start()
        state["usage_logger"] = usage_logger

        from wai.alerts.service import start_alerting, stop_alerting

        # Alert dispatcher + scheduled checks (budget, error rate, digest); emit_alert() is a no-op without it.
        state["alerting"] = await start_alerting(db, enc_key, log=logger)

        auto_cfg = await load_auto_router_config(db, cfg.settings.auto_router)
        state["proxy_handler"] = ProxyHandler(
            registry,
            access_cache=state["access_cache"],
            alias_cache=state["alias_cache"],
            usage_logger=usage_logger,
            log=logger,
            max_request_body=cfg.server.proxy.max_request_body,
            max_response_body=cfg.server.proxy.max_response_body,
            max_stream_duration=cfg.server.proxy.max_stream_duration.total_seconds(),
            auto_router_config=auto_cfg,
            fallback_max_depth=cfg.settings.fallback_max_depth,
            health_checker=health_checker,
            rate_limiter=rate_limiter,
            reliability=cfg.reliability,
        )

        if not state["routes_registered"]:
            _register_api_routes(app)
            state["routes_registered"] = True

        app.state.config = cfg
        app.state.db = db
        app.state.registry = registry
        app.state.proxy_handler = state["proxy_handler"]

        yield

        sso_retry = state.pop("sso_retry_task", None)
        if sso_retry is not None:
            sso_retry.cancel()
        hc = state.get("health_checker")
        if hc is not None:
            await hc.stop()
        mhc = state.get("mcp_health_checker")
        if mhc is not None:
            await mhc.stop()
        await stop_alerting(state.get("alerting"))
        from wai.pricing import stop_auto_sync

        await stop_auto_sync()
        ul = state.get("usage_logger")
        if ul is not None:
            await ul.stop()
        audit = getattr(app.state, "audit_logger", None)
        if audit is not None:
            await audit.stop()
        await rate_limiter.stop()
        mcp_client = getattr(handler, "_mcp_client", None)
        if mcp_client is not None:
            await mcp_client.aclose()
        if state["proxy_handler"]:
            await state["proxy_handler"].close()
        await db.close()

    app = FastAPI(title="WAI", lifespan=lifespan)
    _register_exception_handlers(app)
    app.add_middleware(AuditMiddleware)
    app.add_middleware(RequestIDMiddleware)

    dev_mode = os.environ.get("WAI_DEV", "").lower() in ("1", "true", "yes")
    if dev_mode:
        app.add_middleware(
            CORSMiddleware,
            allow_origins=["http://127.0.0.1:5173", "http://localhost:5173"],
            allow_methods=["*"],
            allow_headers=["*"],
        )

    register_health_routes(app, db)

    def _register_api_routes(target_app: FastAPI) -> None:
        register_routes(target_app)

        @target_app.get("/v1/models", dependencies=[Depends(proxy_auth_middleware)])
        async def list_models(request: Request):
            auto_enabled = bool(getattr(cfg.settings.auto_router, "enabled", True))
            return await models_handler(
                registry,
                state["access_cache"],
                auto_enabled=auto_enabled,
            )(request)

        # Anthropic Messages API (/v1/messages, /v1/messages/count_tokens): must precede the catch-all.
        from wai.proxy.anthropic import register_anthropic_routes

        register_anthropic_routes(target_app, lambda: state["proxy_handler"], proxy_auth_middleware)

        @target_app.api_route("/v1/{path:path}", methods=["GET", "POST", "PUT", "PATCH", "DELETE"])
        async def proxy_route(request: Request, path: str):
            await proxy_auth_middleware(request)
            ph: ProxyHandler | None = state["proxy_handler"]
            if ph is None:
                auto_cfg = await load_auto_router_config(db, cfg.settings.auto_router)
                ph = ProxyHandler(
                    registry,
                    access_cache=state["access_cache"],
                    alias_cache=state["alias_cache"],
                    usage_logger=state.get("usage_logger"),
                    auto_router_config=auto_cfg,
                    fallback_max_depth=cfg.settings.fallback_max_depth,
                    health_checker=state.get("health_checker"),
                    rate_limiter=state.get("rate_limiter"),
                    reliability=cfg.reliability,
                )
                state["proxy_handler"] = ph
                app.state.proxy_handler = ph
                apply_to_proxy(ph, auto_cfg)
            return await ph.handle(request, path)

        ui_dist = Path(__file__).resolve().parents[2] / "ui" / "dist"
        _SPA_EXCLUDE = ("api/", "v1/", "healthz", "readyz", "metrics", "health", "docs", "openapi.json")

        if ui_dist.is_dir() and (ui_dist / "index.html").is_file():
            from fastapi.responses import FileResponse
            from fastapi import HTTPException

            @target_app.get("/")
            @target_app.get("/{full_path:path}", include_in_schema=False)
            async def serve_spa(full_path: str = ""):
                if full_path.startswith(_SPA_EXCLUDE):
                    raise HTTPException(status_code=404)
                if full_path:
                    try:
                        asset = (ui_dist / full_path).resolve()
                    except (OSError, ValueError):
                        raise HTTPException(status_code=404) from None
                    if not asset.is_relative_to(ui_dist.resolve()):
                        raise HTTPException(status_code=404)
                    if asset.is_file():
                        return FileResponse(asset)
                return FileResponse(ui_dist / "index.html")
        else:

            @target_app.get("/", include_in_schema=False)
            async def dev_root():
                from fastapi.responses import HTMLResponse

                return HTMLResponse(
                    """<!DOCTYPE html>
<html><head><title>WAI</title></head>
<body style="font-family:sans-serif;max-width:640px;margin:2rem auto;padding:0 1rem">
<h1>WAI API is running</h1>
<p>The admin UI is not built yet. Run:</p>
<pre>cd ui && npm ci && npm run build</pre>
<p>Then restart the server and open <a href="/login">/login</a></p>
<p>Or use Vite dev UI: <a href="http://127.0.0.1:5173/login">http://127.0.0.1:5173/login</a></p>
<p>Or IIS frontend: <a href="http://127.0.0.1:8081/login">http://127.0.0.1:8081/login</a></p>
</body></html>"""
                )

            @target_app.get("/login", include_in_schema=False)
            async def dev_login_redirect():
                from fastapi.responses import RedirectResponse

                return RedirectResponse("http://127.0.0.1:5173/login")

    return app
