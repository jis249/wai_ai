"""Built-in WAI MCP server and wai.yaml MCP server sync."""

from __future__ import annotations

import json
import sqlite3
from types import SimpleNamespace

import pytest

from wai.api.admin.common import KeyInfo
from wai.config.models import MCPServerConfig
from wai.mcp import yaml_sync
from wai.mcp.builtin import TOOLS, WaiMCPServer
from wai.proxy.access import ModelAccessCache

ENC_KEY = b"k" * 32


class FakeDB:
    def __init__(self) -> None:
        self.conn = sqlite3.connect(":memory:")
        self.conn.row_factory = sqlite3.Row
        self.conn.executescript(
            """
            CREATE TABLE models (name TEXT, model_type TEXT, provider TEXT, max_context_tokens INT,
                                 input_price_per_1m REAL, output_price_per_1m REAL, aliases TEXT,
                                 is_active INT DEFAULT 1, deleted_at TEXT);
            CREATE TABLE usage_hourly (org_id TEXT, team_id TEXT, user_id TEXT, key_id TEXT, model_name TEXT,
                                       bucket_hour TEXT, request_count INT, prompt_tokens INT,
                                       completion_tokens INT, total_tokens INT, cost_sum REAL);
            CREATE TABLE api_keys (id TEXT, name TEXT, key_hint TEXT, key_type TEXT, user_id TEXT, org_id TEXT,
                                   expires_at TEXT, last_used_at TEXT, created_at TEXT, monthly_spend_limit REAL,
                                   monthly_token_limit INT, requests_per_minute INT, deleted_at TEXT);
            CREATE TABLE mcp_servers (id TEXT PRIMARY KEY, alias TEXT, name TEXT, url TEXT, auth_type TEXT,
                                      auth_header TEXT, auth_token_enc TEXT, org_id TEXT, team_id TEXT,
                                      is_active INT DEFAULT 1, source TEXT, code_mode_enabled INT,
                                      created_at TEXT, updated_at TEXT, deleted_at TEXT);
            INSERT INTO models VALUES ('qwen', 'chat', 'ollama', 256000, 0, 0, 'coder,local', 1, NULL),
                                      ('gpt', 'chat', 'azure', 400000, 1.75, 14, '', 1, NULL),
                                      ('secret-model', 'chat', 'azure', 0, 0, 0, '', 1, NULL);
            INSERT INTO usage_hourly VALUES
                ('A', NULL, 'u1', 'k1', 'qwen', '2999-01-01T00:00:00+00:00', 3, 10, 20, 30, 0.0),
                ('A', NULL, 'u2', 'k2', 'gpt',  '2999-01-01T00:00:00+00:00', 5, 100, 200, 300, 1.5),
                ('B', NULL, 'u9', 'k9', 'gpt',  '2999-01-01T00:00:00+00:00', 9, 1, 1, 2, 9.0);
            INSERT INTO api_keys VALUES
                ('k1', 'laptop', 'wai_...ab12', 'user_key', 'u1', 'A', NULL, NULL, '2026-01-01', 0, 0, 0, NULL),
                ('s1', 'session', 'wai_...zz', 'session_key', 'u1', 'A', NULL, NULL, '2026-01-01', 0, 0, 0, NULL),
                ('k2', 'other', 'wai_...cd34', 'user_key', 'u2', 'A', NULL, NULL, '2026-01-01', 0, 0, 0, NULL);
            """
        )

    async def execute(self, sql, params=()):
        return self.conn.execute(sql, tuple(params))

    async def fetchall(self, sql, params=()):
        return [dict(r) for r in self.conn.execute(sql, tuple(params)).fetchall()]

    async def fetchone(self, sql, params=()):
        r = self.conn.execute(sql, tuple(params)).fetchone()
        return dict(r) if r else None

    async def commit(self):
        self.conn.commit()


@pytest.fixture
def server():
    access = ModelAccessCache()
    access.load({"A": ["qwen", "gpt"], "B": ["gpt"]}, {}, {})
    h = SimpleNamespace(db=FakeDB(), access_cache=access, health_checker=None)
    return WaiMCPServer(lambda: h)


def key(role="member", user="u1", org="A") -> KeyInfo:
    return KeyInfo(id="k1", key_type="user_key", role=role, org_id=org, user_id=user)


async def call(server, name, args=None, identity=None):
    body = json.dumps({"jsonrpc": "2.0", "id": 7, "method": "tools/call", "params": {"name": name, "arguments": args or {}}})
    resp = await server.handle(body.encode(), identity if identity is not None else key())
    assert resp["id"] == 7
    return resp["result"]


async def test_initialize_and_tools_list(server):
    init = await server.handle(json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize",
                                           "params": {"protocolVersion": "2025-06-18"}}).encode(), key())
    assert init["result"]["protocolVersion"] == "2025-06-18"
    assert init["result"]["capabilities"]["tools"] is not None
    assert await server.handle(b'{"jsonrpc":"2.0","method":"notifications/initialized"}', key()) is None
    listed = await server.handle(b'{"jsonrpc":"2.0","id":2,"method":"tools/list"}', key())
    names = {t["name"] for t in listed["result"]["tools"]}
    assert names == {t["name"] for t in TOOLS} and len(names) == 9
    for t in listed["result"]["tools"]:
        assert t["inputSchema"]["type"] == "object"


async def test_list_models_only_shows_accessible(server):
    res = await call(server, "list_models")
    assert res["isError"] is False
    names = [m["name"] for m in res["structuredContent"]["models"]]
    assert names == ["gpt", "qwen"]
    assert "secret-model" not in res["content"][0]["text"]


async def test_my_usage_is_scoped_to_caller(server):
    res = (await call(server, "get_my_usage", {"days": 7}))["structuredContent"]
    assert res["totals"] == {"requests": 3, "total_tokens": 30, "estimated_cost_usd": 0.0}
    assert [r["model"] for r in res["by_model"]] == ["qwen"]


async def test_org_usage_requires_org_admin(server):
    denied = await call(server, "get_org_usage")
    assert denied["isError"] is True
    ok = (await call(server, "get_org_usage", {"group_by": "model"}, identity=key(role="org_admin")))["structuredContent"]
    assert ok["totals"]["requests"] == 8  # org A only, never org B's 9 requests


async def test_list_my_keys_hides_other_users_and_sessions(server):
    keys = (await call(server, "list_my_keys"))["structuredContent"]["keys"]
    assert [k["name"] for k in keys] == ["laptop"]
    assert "key_hash" not in json.dumps(keys)


async def test_unknown_tool_and_missing_identity(server):
    body = b'{"jsonrpc":"2.0","id":3,"method":"tools/call","params":{"name":"drop_tables"}}'
    assert (await server.handle(body, key()))["error"]["code"] == -32602
    anon = await server.handle(b'{"jsonrpc":"2.0","id":4,"method":"tools/call","params":{"name":"list_models"}}', None)
    assert anon["result"]["isError"] is True


# --- wai.yaml sync ------------------------------------------------------------------------


async def test_yaml_sync_upserts_and_gates_on_token():
    db = FakeDB()
    servers = [
        MCPServerConfig(alias="mslearn", name="Microsoft Learn", url="https://learn.microsoft.com/api/mcp"),
        MCPServerConfig(alias="github", name="GitHub", url="https://api.githubcopilot.com/mcp/readonly",
                        auth_type="bearer", auth_token=""),
        MCPServerConfig(alias="wai", url="https://example.com/mcp"),  # reserved alias
    ]
    active = await yaml_sync.sync_yaml_mcp_servers(db, servers, ENC_KEY)
    rows = {r["alias"]: r for r in await db.fetchall("SELECT * FROM mcp_servers")}
    assert set(rows) == {"mslearn", "github"}
    assert rows["mslearn"]["is_active"] == 1 and rows["mslearn"]["source"] == "yaml"
    assert rows["github"]["is_active"] == 0 and rows["github"]["auth_token_enc"] is None
    assert active == [rows["mslearn"]["id"]]

    # Token appears later: server is activated and the token stored encrypted, same row.
    servers[1] = MCPServerConfig(alias="github", name="GitHub", url="https://api.githubcopilot.com/mcp/readonly",
                                 auth_type="bearer", auth_token="ghp_secret")
    await yaml_sync.sync_yaml_mcp_servers(db, servers[:2], ENC_KEY)
    gh = await db.fetchone("SELECT * FROM mcp_servers WHERE alias = 'github'")
    assert gh["id"] == rows["github"]["id"] and gh["is_active"] == 1
    assert gh["auth_token_enc"] and "ghp_secret" not in gh["auth_token_enc"]

    # Removed from YAML -> deactivated, not deleted.
    await yaml_sync.sync_yaml_mcp_servers(db, servers[:1], ENC_KEY)
    gh = await db.fetchone("SELECT * FROM mcp_servers WHERE alias = 'github'")
    assert gh["is_active"] == 0 and gh["deleted_at"] is None


async def test_yaml_sync_never_overwrites_dashboard_servers():
    db = FakeDB()
    await db.execute(
        "INSERT INTO mcp_servers (id, alias, name, url, source, is_active) VALUES ('x', 'deepwiki', 'Mine', 'https://mine.example/mcp', 'api', 1)"
    )
    await yaml_sync.sync_yaml_mcp_servers(db, [MCPServerConfig(alias="deepwiki", url="https://mcp.deepwiki.com/mcp")], ENC_KEY)
    row = await db.fetchone("SELECT * FROM mcp_servers WHERE alias = 'deepwiki'")
    assert row["name"] == "Mine" and row["url"] == "https://mine.example/mcp"
