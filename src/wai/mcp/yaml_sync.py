"""Sync ``mcp_servers:`` from wai.yaml into the database (source='yaml', global scope)."""

from __future__ import annotations

import asyncio
import json
import logging
from typing import Any

from wai.api.admin.common import new_uuid
from wai.config.models import MCPServerConfig
from wai.crypto.aes import encrypt_string
from wai.db.connection import Database
from wai.mcp.client import fetch_mcp_tools
from wai.mcp.legacy import RESERVED_MCP_ALIASES
from wai.security.url import validate_http_url

_AUTH_TYPES = {"none", "bearer", "header"}


async def sync_yaml_mcp_servers(
    db: Database,
    servers: list[MCPServerConfig],
    enc_key: bytes,
    *,
    allow_private: bool = False,
    log: logging.Logger | None = None,
) -> list[str]:
    """Upsert YAML MCP servers. Returns the ids of active servers whose tools should be fetched.

    * Servers created in the dashboard (source != 'yaml') with the same alias are left alone.
    * A server that needs a token whose env var is empty is kept inactive until it is set.
    * YAML servers removed from wai.yaml are deactivated (not deleted, so usage history stays).
    """
    logger = log or logging.getLogger("wai.mcp")
    active_ids: list[str] = []
    seen: set[str] = set()
    for sc in servers:
        alias = (sc.alias or "").strip().lower()
        if not alias or alias in RESERVED_MCP_ALIASES or not sc.url:
            logger.warning("skipping YAML MCP server %r: missing alias/url or reserved alias", sc.alias)
            continue
        seen.add(alias)
        auth_type = (sc.auth_type or "none").strip().lower()
        if auth_type not in _AUTH_TYPES:
            logger.warning("skipping YAML MCP server %s: unsupported auth_type %r", alias, auth_type)
            continue
        try:
            url = validate_http_url(sc.url.strip(), allow_private=allow_private, resolve=False)
        except ValueError as exc:
            logger.warning("skipping YAML MCP server %s: %s", alias, exc)
            continue
        token = (sc.auth_token or "").strip()
        needs_token = auth_type != "none"
        active = 0 if needs_token and not token else 1
        if not active:
            logger.warning("MCP server %s is disabled until its auth token is set in .env.local", alias)

        row = await db.fetchone(
            "SELECT id, source FROM mcp_servers WHERE alias = ? AND org_id IS NULL AND team_id IS NULL AND deleted_at IS NULL",
            (alias,),
        )
        if row is not None and (row["source"] or "api") != "yaml":
            logger.info("MCP server %s is managed in the dashboard; YAML entry ignored", alias)
            continue
        sid = row["id"] if row else new_uuid()
        token_enc = encrypt_string(token, enc_key, f"mcp_server:{sid}".encode()) if needs_token and token else None
        header = sc.auth_header or ("Authorization" if auth_type != "none" else "")
        name = sc.name or alias
        if row is None:
            await db.execute(
                """INSERT INTO mcp_servers (id, alias, name, url, auth_type, auth_header, auth_token_enc,
                                            is_active, source, code_mode_enabled, created_at, updated_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'yaml', 1, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)""",
                (sid, alias, name, url, auth_type, header, token_enc, active),
            )
        else:
            await db.execute(
                """UPDATE mcp_servers SET name = ?, url = ?, auth_type = ?, auth_header = ?, auth_token_enc = ?,
                          is_active = ?, updated_at = CURRENT_TIMESTAMP WHERE id = ?""",
                (name, url, auth_type, header, token_enc, active, sid),
            )
        if active:
            active_ids.append(sid)

    for row in await db.fetchall(
        "SELECT id, alias FROM mcp_servers WHERE source = 'yaml' AND deleted_at IS NULL AND is_active = 1"
    ):
        if row["alias"] not in seen:
            await db.execute("UPDATE mcp_servers SET is_active = 0, updated_at = CURRENT_TIMESTAMP WHERE id = ?", (row["id"],))
            logger.info("MCP server %s removed from wai.yaml; deactivated", row["alias"])
    await db.commit()
    return active_ids


async def refresh_tools(db: Database, server_ids: list[str], enc_key: bytes, log: logging.Logger | None = None) -> None:
    """Fetch and store tools/list for the given servers (best effort; runs in the background)."""
    logger = log or logging.getLogger("wai.mcp")
    for sid in server_ids:
        row = await db.fetchone("SELECT * FROM mcp_servers WHERE id = ?", (sid,))
        if row is None:
            continue
        server: dict[str, Any] = dict(row)
        try:
            tools, err = await fetch_mcp_tools(server, encryption_key=enc_key, timeout=20.0)
        except Exception as exc:  # network errors must never break startup
            tools, err = [], str(exc)
        if not tools:
            logger.warning("could not list tools for MCP server %s: %s", server["alias"], err or "no tools")
            continue
        await db.execute("DELETE FROM mcp_server_tools WHERE server_id = ?", (sid,))
        for tool in tools:
            name = str(tool.get("name") or "").strip()
            if not name:
                continue
            schema = tool.get("inputSchema") if isinstance(tool.get("inputSchema"), dict) else {}
            await db.execute(
                """INSERT INTO mcp_server_tools (id, server_id, name, description, input_schema, fetched_at)
                   VALUES (?, ?, ?, ?, ?, CURRENT_TIMESTAMP)""",
                (new_uuid(), sid, name, str(tool.get("description") or ""), json.dumps(schema)),
            )
        await db.commit()
        logger.info("MCP server %s: %d tools", server["alias"], len(tools))
        await asyncio.sleep(0)
