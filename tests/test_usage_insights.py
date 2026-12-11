import sqlite3

from wai.api.admin import repository as repo
from wai.api.admin import usage


class FakeDB:
    def __init__(self) -> None:
        self.conn = sqlite3.connect(":memory:")
        self.conn.row_factory = sqlite3.Row
        self.conn.executescript(
            """
            CREATE TABLE api_keys (
                id TEXT PRIMARY KEY, key_type TEXT NOT NULL, service_account_id TEXT
            );
            CREATE TABLE service_accounts (
                id TEXT PRIMARY KEY, name TEXT NOT NULL, org_id TEXT NOT NULL
            );
            CREATE TABLE usage_hourly (
                org_id TEXT NOT NULL, team_id TEXT NOT NULL, user_id TEXT NOT NULL,
                key_id TEXT NOT NULL, model_name TEXT NOT NULL, bucket_hour TEXT NOT NULL,
                request_count INTEGER NOT NULL, prompt_tokens INTEGER NOT NULL,
                completion_tokens INTEGER NOT NULL, total_tokens INTEGER NOT NULL,
                cost_sum REAL NOT NULL, duration_sum_ms REAL NOT NULL
            );
            INSERT INTO api_keys VALUES
                ('sa-key-1', 'sa_key', 'sa-1'),
                ('user-key', 'user_key', NULL),
                ('sa-key-2', 'sa_key', 'sa-2');
            INSERT INTO service_accounts VALUES
                ('sa-1', 'Build runner', 'org-1'),
                ('sa-2', 'Deployment bot', 'org-2');
            INSERT INTO usage_hourly VALUES
                ('org-1', '', '', 'sa-key-1', 'model-a', '2026-12-10T10:00:00+00:00', 2, 10, 20, 30, 0.3, 100),
                ('org-1', '', 'user-1', 'user-key', 'model-a', '2026-12-10T10:00:00+00:00', 5, 50, 50, 100, 1.0, 500),
                ('org-1', '', '', 'sa-key-1', 'model-a', '2026-12-10T11:00:00+00:00', 1, 5, 5, 10, 0.1, 50),
                ('org-2', '', '', 'sa-key-2', 'model-a', '2026-12-10T10:00:00+00:00', 3, 30, 30, 60, 0.6, 300);
            """
        )

    async def fetchall(self, sql, params=()):
        return [dict(row) for row in self.conn.execute(sql, tuple(params)).fetchall()]


async def test_service_account_usage_groups_only_account_keys_and_labels_by_name():
    db = FakeDB()

    aggregates = await repo.get_scoped_usage_aggregates(
        db,
        "org-1",
        "",
        "",
        "2026-12-10T10:00:00+00:00",
        "2026-12-10T12:00:00+00:00",
        "service_account",
    )
    labeled = await usage._enrich_group_labels(db, "org-1", "service_account", aggregates)

    assert "service_account" in usage.VALID_GROUP_BY_ORG
    assert len(labeled) == 1
    assert labeled[0]["group_key"] == "sa-1"
    assert labeled[0]["group_label"] == "Build runner"
    assert labeled[0]["total_requests"] == 3
    assert labeled[0]["total_tokens"] == 40
    assert labeled[0]["cost_estimate"] == 0.4


async def test_system_wide_service_account_usage_includes_all_orgs():
    db = FakeDB()

    aggregates = await repo.get_scoped_usage_aggregates(
        db,
        "",
        "",
        "",
        "2026-12-10T10:00:00+00:00",
        "2026-12-10T12:00:00+00:00",
        "service_account",
    )
    labeled = await usage._enrich_group_labels(db, "", "service_account", aggregates)

    assert {row["group_label"] for row in labeled} == {"Build runner", "Deployment bot"}
