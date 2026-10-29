-- Migration: 0020_mcp_server_description.up.sql
-- Description: mcp_servers.description. The admin API has always written and read this
-- column, but no migration created it, so creating an MCP server failed.

ALTER TABLE mcp_servers ADD COLUMN IF NOT EXISTS description TEXT NOT NULL DEFAULT '';
