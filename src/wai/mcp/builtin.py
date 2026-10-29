"""Built-in WAI MCP server (``/api/v1/mcp/wai``).

Read-only tools about the caller's own WAI account: models, health, usage, budget, keys,
teams, MCP servers and recent errors. Every tool is scoped by the calling key (org, team,
user, role) exactly like the admin API; nothing here creates or changes data.
"""

from __future__ import annotations

import json
import logging
from datetime import datetime, timedelta, timezone
from typing import Any, Awaitable, Callable

from wai.api.admin.common import ROLE_ORG_ADMIN, ROLE_SYSTEM_ADMIN, KeyInfo, has_role

log = logging.getLogger("wai.mcp.builtin")

SERVER_INFO = {"name": "wai", "title": "WAI", "version": "1.0"}
SUPPORTED_PROTOCOLS = ("2025-06-18", "2025-03-26", "2024-11-05")
_MAX_DAYS = 90


class ToolError(Exception):
    """Reported to the client as a tool result with isError=true."""


def _obj(properties: dict[str, Any] | None = None) -> dict[str, Any]:
    return {"type": "object", "properties": properties or {}, "additionalProperties": False}


_DAYS = {"type": "integer", "minimum": 1, "maximum": _MAX_DAYS, "default": 7, "description": "Look-back window in days."}

TOOLS: list[dict[str, Any]] = [
    {
        "name": "list_models",
        "description": "List the models you can call through WAI, with type, context window, price per 1M tokens and aliases. Use the name as the `model` field.",
        "inputSchema": _obj(),
    },
    {
        "name": "get_model_health",
        "description": "Current health (healthy/degraded/unhealthy) and latency of the models you can use.",
        "inputSchema": _obj(),
    },
    {
        "name": "get_my_usage",
        "description": "Your own requests, tokens and estimated cost over the last N days, broken down by model.",
        "inputSchema": _obj({"days": _DAYS}),
    },
    {
        "name": "get_org_usage",
        "description": "Organization-wide usage over the last N days grouped by model, user or team. Organization admins only.",
        "inputSchema": _obj({
            "days": _DAYS,
            "group_by": {"type": "string", "enum": ["model", "user", "team"], "default": "model"},
        }),
    },
    {
        "name": "get_budget",
        "description": "Organization limits and month-to-date spend/tokens, plus the limits on the key you are using.",
        "inputSchema": _obj(),
    },
    {
        "name": "list_my_keys",
        "description": "Your API keys (name, hint, expiry, last used, limits). Secrets are never returned.",
        "inputSchema": _obj(),
    },
    {
        "name": "list_teams",
        "description": "Teams in your organization with member counts (admins see all teams, others see their own).",
        "inputSchema": _obj(),
    },
    {
        "name": "list_mcp_servers",
        "description": "MCP servers available to you through the WAI gateway, with the endpoint path to connect to.",
        "inputSchema": _obj(),
    },
    {
        "name": "get_recent_errors",
        "description": "Your most recent failed LLM requests (time, model, status, error) to help debug tools and scripts.",
        "inputSchema": _obj({"limit": {"type": "integer", "minimum": 1, "maximum": 50, "default": 10}}),
    },
]

TOOL_NAMES = frozenset(t["name"] for t in TOOLS)


def _since(days: Any) -> str:
    try:
        n = int(days)
    except (TypeError, ValueError):
        n = 7
    n = min(max(n, 1), _MAX_DAYS)
    start = datetime.now(timezone.utc) - timedelta(days=n)
    return start.strftime("%Y-%m-%dT%H:00:00+00:00")


def _is_org_admin(k: KeyInfo) -> bool:
    return has_role(k.role, ROLE_ORG_ADMIN) or bool(getattr(k, "is_system_admin", False))


def _num(v: Any) -> float:
    try:
        return round(float(v or 0), 6)
    except (TypeError, ValueError):
        return 0.0


class WaiMCPServer:
    """Minimal MCP (Streamable HTTP, JSON response mode) server over the admin handler state."""

    def __init__(self, handler_getter: Callable[[], Any]) -> None:
        self._h = handler_getter
        self._tools: dict[str, Callable[[KeyInfo, dict[str, Any]], Awaitable[Any]]] = {
            "list_models": self._list_models,
            "get_model_health": self._get_model_health,
            "get_my_usage": self._get_my_usage,
            "get_org_usage": self._get_org_usage,
            "get_budget": self._get_budget,
            "list_my_keys": self._list_my_keys,
            "list_teams": self._list_teams,
            "list_mcp_servers": self._list_mcp_servers,
            "get_recent_errors": self._get_recent_errors,
        }

    # --- JSON-RPC ------------------------------------------------------------------------

    async def handle(self, body: bytes, identity: KeyInfo | None) -> dict[str, Any] | list[Any] | None:
        try:
            doc = json.loads(body)
        except (json.JSONDecodeError, UnicodeDecodeError):
            return _error(None, -32700, "parse error")
        if isinstance(doc, list):
            out = [r for r in [await self._one(m, identity) for m in doc] if r is not None]
            return out or None
        return await self._one(doc, identity)

    async def _one(self, msg: Any, identity: KeyInfo | None) -> dict[str, Any] | None:
        if not isinstance(msg, dict):
            return _error(None, -32600, "invalid request")
        method = msg.get("method")
        req_id = msg.get("id")
        params = msg.get("params") if isinstance(msg.get("params"), dict) else {}
        if req_id is None:
            return None  # notification (e.g. notifications/initialized)
        if method == "initialize":
            requested = params.get("protocolVersion")
            version = requested if requested in SUPPORTED_PROTOCOLS else SUPPORTED_PROTOCOLS[0]
            return _result(req_id, {
                "protocolVersion": version,
                "capabilities": {"tools": {"listChanged": False}},
                "serverInfo": SERVER_INFO,
                "instructions": "Read-only information about your WAI account: models, usage, budget, keys, teams and MCP servers.",
            })
        if method == "ping":
            return _result(req_id, {})
        if method == "tools/list":
            return _result(req_id, {"tools": TOOLS})
        if method == "tools/call":
            return await self._call(req_id, params, identity)
        return _error(req_id, -32601, f"method not found: {method}")

    async def _call(self, req_id: Any, params: dict[str, Any], identity: KeyInfo | None) -> dict[str, Any]:
        name = params.get("name")
        fn = self._tools.get(name) if isinstance(name, str) else None
        if fn is None:
            return _error(req_id, -32602, f"unknown tool: {name}")
        if identity is None:
            return _tool_result(req_id, {"error": "authentication required"}, is_error=True)
        args = params.get("arguments") if isinstance(params.get("arguments"), dict) else {}
        try:
            data = await fn(identity, args)
        except ToolError as exc:
            return _tool_result(req_id, {"error": str(exc)}, is_error=True)
        except Exception:
            log.exception("built-in MCP tool %s failed", name)
            return _tool_result(req_id, {"error": "internal error"}, is_error=True)
        return _tool_result(req_id, data)

    # --- tools ---------------------------------------------------------------------------

    async def _list_models(self, k: KeyInfo, _: dict[str, Any]) -> Any:
        h = self._h()
        rows = await h.db.fetchall(
            """SELECT name, model_type, provider, max_context_tokens, input_price_per_1m,
                      output_price_per_1m, aliases
               FROM models WHERE deleted_at IS NULL AND is_active = 1 ORDER BY name"""
        )
        models = []
        for r in rows:
            if not h.access_cache.check(k.org_id, k.team_id, k.id, r["name"]):
                continue
            models.append({
                "name": r["name"],
                "type": r.get("model_type") or "chat",
                "provider": r.get("provider") or "",
                "max_context_tokens": r.get("max_context_tokens") or 0,
                "input_price_per_1m": _num(r.get("input_price_per_1m")),
                "output_price_per_1m": _num(r.get("output_price_per_1m")),
                "aliases": [a for a in (r.get("aliases") or "").split(",") if a],
            })
        return {"models": models, "tip": 'Use model "auto" to let WAI pick the model per request.' if models else ""}

    async def _get_model_health(self, k: KeyInfo, _: dict[str, Any]) -> Any:
        h = self._h()
        if h.health_checker is None:
            return {"models": []}
        sysadmin = has_role(k.role, ROLE_SYSTEM_ADMIN)
        out = []
        for item in h.health_checker.get_all_health():
            name = item.get("name") or ""
            if not name or not h.access_cache.check(k.org_id, k.team_id, k.id, name):
                continue
            out.append({
                "name": name,
                "status": item.get("status") or "unknown",
                "latency_ms": item.get("latency_ms") or 0,
                "last_check": item.get("last_check") or "",
                **({"last_error": item.get("last_error") or ""} if sysadmin else {}),
            })
        return {"models": out}

    async def _usage(self, where: str, params: list[Any], group_col: str) -> list[dict[str, Any]]:
        h = self._h()
        rows = await h.db.fetchall(
            f"""SELECT {group_col} AS grp, COALESCE(SUM(request_count), 0) AS requests,
                       COALESCE(SUM(prompt_tokens), 0) AS prompt_tokens,
                       COALESCE(SUM(completion_tokens), 0) AS completion_tokens,
                       COALESCE(SUM(total_tokens), 0) AS total_tokens,
                       COALESCE(SUM(cost_sum), 0) AS cost
                FROM usage_hourly WHERE {where}
                GROUP BY {group_col} ORDER BY total_tokens DESC""",
            tuple(params),
        )
        return [
            {
                "key": r["grp"] or "",
                "requests": int(r["requests"] or 0),
                "prompt_tokens": int(r["prompt_tokens"] or 0),
                "completion_tokens": int(r["completion_tokens"] or 0),
                "total_tokens": int(r["total_tokens"] or 0),
                "estimated_cost_usd": _num(r["cost"]),
            }
            for r in rows
        ]

    @staticmethod
    def _totals(rows: list[dict[str, Any]]) -> dict[str, Any]:
        return {
            "requests": sum(r["requests"] for r in rows),
            "total_tokens": sum(r["total_tokens"] for r in rows),
            "estimated_cost_usd": round(sum(r["estimated_cost_usd"] for r in rows), 6),
        }

    async def _get_my_usage(self, k: KeyInfo, args: dict[str, Any]) -> Any:
        since = _since(args.get("days", 7))
        if k.user_id:
            where, params = "org_id = ? AND user_id = ? AND bucket_hour >= ?", [k.org_id, k.user_id, since]
        else:
            where, params = "org_id = ? AND key_id = ? AND bucket_hour >= ?", [k.org_id, k.id, since]
        rows = await self._usage(where, params, "model_name")
        for r in rows:
            r["model"] = r.pop("key")
        return {"since": since, "totals": self._totals(rows), "by_model": rows}

    async def _get_org_usage(self, k: KeyInfo, args: dict[str, Any]) -> Any:
        if not _is_org_admin(k):
            raise ToolError("organization admins only")
        since = _since(args.get("days", 7))
        group_by = args.get("group_by") if args.get("group_by") in ("model", "user", "team") else "model"
        col = {"model": "model_name", "user": "user_id", "team": "team_id"}[group_by]
        rows = await self._usage("org_id = ? AND bucket_hour >= ?", [k.org_id, since], col)
        h = self._h()
        if group_by in ("user", "team") and rows:
            table, label = ("users", "email") if group_by == "user" else ("teams", "name")
            ids = [r["key"] for r in rows if r["key"]]
            names: dict[str, str] = {}
            if ids:
                marks = ",".join("?" for _ in ids)
                for n in await h.db.fetchall(f"SELECT id, {label} AS label FROM {table} WHERE id IN ({marks})", tuple(ids)):
                    names[n["id"]] = n["label"]
            for r in rows:
                r[group_by] = names.get(r["key"], "(none)" if not r["key"] else r["key"])
                del r["key"]
        else:
            for r in rows:
                r["model"] = r.pop("key")
        return {"since": since, "group_by": group_by, "totals": self._totals(rows), "rows": rows}

    async def _get_budget(self, k: KeyInfo, _: dict[str, Any]) -> Any:
        from wai.api.admin import repository as repo

        h = self._h()
        org = await h.db.fetchone(
            """SELECT name, daily_token_limit, monthly_token_limit, requests_per_minute, requests_per_day,
                      monthly_spend_limit FROM organizations WHERE id = ? AND deleted_at IS NULL""",
            (k.org_id,),
        )
        if org is None:
            raise ToolError("organization not found")
        key = await h.db.fetchone(
            """SELECT name, daily_token_limit, monthly_token_limit, requests_per_minute, requests_per_day,
                      monthly_spend_limit, expires_at FROM api_keys WHERE id = ?""",
            (k.id,),
        )
        spend = await repo.get_monthly_spend(h.db, k.org_id)
        tokens = await repo.get_monthly_token_usage(h.db, k.org_id)
        limit = _num(org.get("monthly_spend_limit"))
        return {
            "organization": {
                "name": org["name"],
                "monthly_spend_limit_usd": limit or None,
                "month_to_date_spend_usd": _num(spend),
                "spend_remaining_usd": round(limit - _num(spend), 6) if limit else None,
                "monthly_token_limit": org.get("monthly_token_limit") or None,
                "month_to_date_tokens": tokens,
                "daily_token_limit": org.get("daily_token_limit") or None,
                "requests_per_minute": org.get("requests_per_minute") or None,
                "requests_per_day": org.get("requests_per_day") or None,
            },
            "this_key": {
                "name": key["name"],
                "monthly_spend_limit_usd": _num(key.get("monthly_spend_limit")) or None,
                "monthly_token_limit": key.get("monthly_token_limit") or None,
                "daily_token_limit": key.get("daily_token_limit") or None,
                "requests_per_minute": key.get("requests_per_minute") or None,
                "requests_per_day": key.get("requests_per_day") or None,
                "expires_at": key.get("expires_at") or None,
            } if key else None,
            "note": "0 / null means no limit.",
        }

    async def _list_my_keys(self, k: KeyInfo, _: dict[str, Any]) -> Any:
        h = self._h()
        if k.user_id:
            where, params = "user_id = ? AND key_type <> 'session_key'", (k.user_id,)
        else:
            where, params = "id = ?", (k.id,)
        rows = await h.db.fetchall(
            f"""SELECT name, key_hint, key_type, expires_at, last_used_at, created_at,
                       monthly_spend_limit, monthly_token_limit, requests_per_minute
                FROM api_keys WHERE deleted_at IS NULL AND {where} ORDER BY created_at DESC""",
            params,
        )
        return {"keys": [
            {
                "name": r["name"], "hint": r["key_hint"], "type": r["key_type"],
                "expires_at": r.get("expires_at") or None, "last_used_at": r.get("last_used_at") or None,
                "created_at": r.get("created_at") or "",
                "monthly_spend_limit_usd": _num(r.get("monthly_spend_limit")) or None,
                "monthly_token_limit": r.get("monthly_token_limit") or None,
                "requests_per_minute": r.get("requests_per_minute") or None,
            }
            for r in rows
        ]}

    async def _list_teams(self, k: KeyInfo, _: dict[str, Any]) -> Any:
        h = self._h()
        if _is_org_admin(k):
            where, params = "t.org_id = ?", (k.org_id,)
        elif k.user_id:
            where = "t.org_id = ? AND t.id IN (SELECT team_id FROM team_memberships WHERE user_id = ?)"
            params = (k.org_id, k.user_id)
        else:
            where, params = "t.id = ?", (k.team_id or "",)
        rows = await h.db.fetchall(
            f"""SELECT t.name, t.slug, (SELECT COUNT(*) FROM team_memberships m WHERE m.team_id = t.id) AS members
                FROM teams t WHERE t.deleted_at IS NULL AND {where} ORDER BY t.name""",
            params,
        )
        return {"teams": [{"name": r["name"], "slug": r["slug"], "members": int(r["members"] or 0)} for r in rows]}

    async def _list_mcp_servers(self, k: KeyInfo, _: dict[str, Any]) -> Any:
        from wai.api.admin.mcp_proxy import check_mcp_access

        h = self._h()
        rows = await h.db.fetchall(
            """SELECT * FROM mcp_servers WHERE is_active = 1 AND deleted_at IS NULL
               AND (org_id IS NULL OR org_id = ?)
               AND (team_id IS NULL OR team_id = ?
                    OR (? = '' AND team_id IN (SELECT team_id FROM team_memberships WHERE user_id = ?)))
               ORDER BY alias""",
            (k.org_id, k.team_id, k.team_id, k.user_id or ""),
        )
        servers = [{"alias": "wai", "name": "WAI", "endpoint": "/api/v1/mcp/wai", "tools": len(TOOLS)}]
        for r in rows:
            server = dict(r)
            if await check_mcp_access(h, server, k):
                continue
            count = await h.db.fetchone("SELECT COUNT(*) AS n FROM mcp_server_tools WHERE server_id = ?", (server["id"],))
            servers.append({
                "alias": server["alias"], "name": server["name"],
                "endpoint": f"/api/v1/mcp/{server['alias']}", "tools": int(count["n"]) if count else 0,
            })
        return {"servers": servers, "note": "Connect with your WAI API key as a Bearer token."}

    async def _get_recent_errors(self, k: KeyInfo, args: dict[str, Any]) -> Any:
        h = self._h()
        try:
            limit = min(max(int(args.get("limit", 10)), 1), 50)
        except (TypeError, ValueError):
            limit = 10
        if k.user_id:
            where = "org_id = ? AND key_id IN (SELECT id FROM api_keys WHERE user_id = ?)"
            params: tuple[Any, ...] = (k.org_id, k.user_id)
        else:
            where, params = "org_id = ? AND key_id = ?", (k.org_id, k.id)
        rows = await h.db.fetchall(
            f"""SELECT created_at, model_name, requested_model, status_code, latency_ms, error
                FROM request_logs WHERE {where} AND status_code >= 400
                ORDER BY created_at DESC LIMIT {limit}""",
            params,
        )
        return {"errors": [
            {
                "time": r["created_at"], "model": r.get("model_name") or "",
                "requested_model": r.get("requested_model") or "", "status": r.get("status_code"),
                "latency_ms": r.get("latency_ms") or 0, "error": (r.get("error") or "")[:500],
            }
            for r in rows
        ]}


def _result(req_id: Any, result: dict[str, Any]) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": req_id, "result": result}


def _error(req_id: Any, code: int, message: str) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": req_id, "error": {"code": code, "message": message}}


def _tool_result(req_id: Any, data: Any, *, is_error: bool = False) -> dict[str, Any]:
    return _result(req_id, {
        "content": [{"type": "text", "text": json.dumps(data, default=str, indent=2)}],
        "structuredContent": data if isinstance(data, dict) else {"value": data},
        "isError": is_error,
    })
