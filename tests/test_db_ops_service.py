"""Tests for DbOpsService — system-side dev-DB operation executor."""

from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.services.db_ops_service import DbOpsService, DbOpsError


# #2097-style ticket description with a fenced SQL block wrapped in a transaction.
TICKET_2097_DESC = """## 목적
dev DB 업무 데이터 삭제.

## 실행할 DELETE 블록
```sql
START TRANSACTION;
DELETE FROM care_plan_services;
-- preserve order: child before parent
DELETE FROM interviews;
DELETE FROM care_plans;
COMMIT;
```

## 완료 검증
care_plans COUNT(*) == 0
"""


class _FakeCursorCM:
    """Async context manager wrapping a mock cursor (aiomysql `async with` shape)."""

    def __init__(self, cur):
        self._cur = cur

    async def __aenter__(self):
        return self._cur

    async def __aexit__(self, *exc):
        return False


def _fake_conn(cur):
    conn = MagicMock()
    conn.cursor = MagicMock(return_value=_FakeCursorCM(cur))
    conn.begin = AsyncMock()
    conn.commit = AsyncMock()
    conn.rollback = AsyncMock()
    conn.close = MagicMock()
    return conn


# --- parsing -----------------------------------------------------------------------

class TestExtract:
    def test_extracts_from_sql_fence_and_strips_txn_and_comments(self):
        stmts = DbOpsService.extract_sql_statements(TICKET_2097_DESC)
        assert stmts == [
            "DELETE FROM care_plan_services",
            "DELETE FROM interviews",
            "DELETE FROM care_plans",
        ]
        # START TRANSACTION / COMMIT and the -- comment line are gone
        assert all("TRANSACTION" not in s and "COMMIT" not in s for s in stmts)

    def test_empty_description_returns_empty(self):
        assert DbOpsService.extract_sql_statements("") == []
        assert DbOpsService.extract_sql_statements(None) == []

    def test_falls_back_to_raw_when_no_fence(self):
        stmts = DbOpsService.extract_sql_statements("DELETE FROM foo; INSERT INTO bar VALUES (1);")
        assert stmts == ["DELETE FROM foo", "INSERT INTO bar VALUES (1)"]


# --- classification ----------------------------------------------------------------

class TestAnalyze:
    def test_delete_is_destructive_and_table_parsed(self):
        a = DbOpsService.analyze(["DELETE FROM `care_plans`"])
        assert a.destructive is True
        assert a.requires_approval is True
        assert a.referenced_tables == ["care_plans"]
        assert a.statements[0].keyword == "DELETE"
        assert a.statements[0].table == "care_plans"

    def test_insert_is_not_destructive(self):
        a = DbOpsService.analyze(["INSERT IGNORE INTO products (id) VALUES (1)"])
        assert a.destructive is False
        assert a.requires_approval is False
        assert a.referenced_tables == ["products"]

    def test_mixed_is_destructive_if_any_destructive(self):
        a = DbOpsService.analyze([
            "INSERT INTO a VALUES (1)",
            "DELETE FROM b",
        ])
        assert a.destructive is True
        assert a.referenced_tables == ["a", "b"]

    def test_truncate_and_drop_and_update_destructive(self):
        for sql, tbl in [("TRUNCATE TABLE t", "t"), ("DROP TABLE IF EXISTS t", "t"),
                         ("UPDATE t SET x=1", "t")]:
            a = DbOpsService.analyze([sql])
            assert a.destructive is True, sql
            assert a.statements[0].table == tbl


# --- guardrails --------------------------------------------------------------------

class TestGuardrails:
    def test_empty_statements_rejected(self):
        with pytest.raises(DbOpsError):
            DbOpsService.check_guardrails(DbOpsService.analyze([]))

    def test_destructive_on_protected_table_rejected(self):
        for tbl in ["users", "accounts", "elderly_persons", "m_facility_types"]:
            a = DbOpsService.analyze([f"DELETE FROM {tbl}"])
            with pytest.raises(DbOpsError):
                DbOpsService.check_guardrails(a)

    def test_destructive_on_normal_table_allowed(self):
        a = DbOpsService.analyze(["DELETE FROM care_plans"])
        DbOpsService.check_guardrails(a)  # no raise

    def test_ddl_statements_rejected(self):
        # schema changes must go through lib/db.ts ensureSchema(), not db_operation
        for sql in [
            "CREATE TABLE foo (id INT)",
            "ALTER TABLE care_plans ADD COLUMN note VARCHAR(50)",
            "ALTER TABLE care_plans DROP COLUMN note",
            "DROP TABLE care_plans",
            "RENAME TABLE a TO b",
        ]:
            a = DbOpsService.analyze([sql])
            with pytest.raises(DbOpsError):
                DbOpsService.check_guardrails(a)

    def test_truncate_is_allowed_data_op(self):
        # TRUNCATE empties data but leaves schema intact → not a DDL block
        a = DbOpsService.analyze(["TRUNCATE TABLE care_plans"])
        DbOpsService.check_guardrails(a)  # no raise

    def test_dml_mixed_with_ddl_rejected(self):
        a = DbOpsService.analyze([
            "DELETE FROM care_plans",
            "ALTER TABLE care_plans ADD COLUMN x INT",
        ])
        with pytest.raises(DbOpsError):
            DbOpsService.check_guardrails(a)

    def test_insert_into_protected_table_allowed(self):
        # protection only blocks DESTRUCTIVE statements
        a = DbOpsService.analyze(["INSERT INTO users (id) VALUES (1)"])
        DbOpsService.check_guardrails(a)  # no raise


# --- connection scope --------------------------------------------------------------

class TestConnection:
    def test_environment_is_dev_only(self):
        assert DbOpsService.ENVIRONMENT == "dev"

    @pytest.mark.asyncio
    async def test_connect_targets_dev_db_and_project_schema(self):
        cur = MagicMock()
        with patch("app.services.db_ops_service.aiomysql.connect",
                   new=AsyncMock(return_value=_fake_conn(cur))) as mock_connect:
            await DbOpsService._connect(80)
        kwargs = mock_connect.call_args.kwargs
        assert kwargs["db"] == "p80_db"
        assert kwargs["autocommit"] is False
        # dev RDS host from ENV_CONFIG["dev"]
        from app.services.cd_client_service import CDClient
        assert kwargs["host"] == CDClient.ENV_CONFIG["dev"]["DB_HOST"]


# --- execute -----------------------------------------------------------------------

class TestExecute:
    @pytest.mark.asyncio
    async def test_runs_all_statements_in_one_transaction(self):
        cur = MagicMock()
        cur.execute = AsyncMock()
        cur.rowcount = 5
        conn = _fake_conn(cur)
        analysis = DbOpsService.analyze(["DELETE FROM care_plans", "DELETE FROM interviews"])

        with patch.object(DbOpsService, "_connect", new=AsyncMock(return_value=conn)), \
             patch.object(DbOpsService, "_count", new=AsyncMock(side_effect=[10, 20, 0, 0])):
            result = await DbOpsService.execute(80, analysis)

        executed = [c.args[0] for c in cur.execute.call_args_list]
        assert executed == ["DELETE FROM care_plans", "DELETE FROM interviews"]
        conn.begin.assert_awaited_once()
        conn.commit.assert_awaited_once()
        conn.rollback.assert_not_awaited()
        conn.close.assert_called_once()
        assert result.before == {"care_plans": 10, "interviews": 20}
        assert result.after == {"care_plans": 0, "interviews": 0}
        assert result.statements_run == 2

    @pytest.mark.asyncio
    async def test_rolls_back_and_raises_on_error(self):
        cur = MagicMock()
        cur.execute = AsyncMock(side_effect=[None, RuntimeError("boom")])
        cur.rowcount = 0
        conn = _fake_conn(cur)
        analysis = DbOpsService.analyze(["DELETE FROM care_plans", "DELETE FROM interviews"])

        with patch.object(DbOpsService, "_connect", new=AsyncMock(return_value=conn)), \
             patch.object(DbOpsService, "_count", new=AsyncMock(return_value=0)):
            with pytest.raises(DbOpsError):
                await DbOpsService.execute(80, analysis)

        conn.rollback.assert_awaited_once()
        conn.commit.assert_not_awaited()
        conn.close.assert_called_once()

    @pytest.mark.asyncio
    async def test_execute_refuses_protected_table(self):
        analysis = DbOpsService.analyze(["DELETE FROM users"])
        with patch.object(DbOpsService, "_connect", new=AsyncMock()) as mock_connect:
            with pytest.raises(DbOpsError):
                await DbOpsService.execute(80, analysis)
        mock_connect.assert_not_called()  # rejected before connecting


# --- bulk_insert (CSV import) ------------------------------------------------------

class TestBulkInsert:
    @pytest.mark.asyncio
    async def test_default_is_idempotent_upsert(self):
        # Regression (success_rate_drop / 1062 "Duplicate entry"): a CSV re-import of
        # master data must upsert, not abort the whole load on a pre-existing key.
        cur = MagicMock()
        cur.execute = AsyncMock()
        cur.rowcount = 2
        conn = _fake_conn(cur)
        with patch.object(DbOpsService, "_connect", new=AsyncMock(return_value=conn)), \
             patch.object(DbOpsService, "_unique_key_columns",
                          new=AsyncMock(return_value={"id"})):
            n = await DbOpsService.bulk_insert(
                80, "m_service_types", ["id", "name"], [[12, "a"], [13, "b"]]
            )
        sql = cur.execute.call_args.args[0]
        assert sql.startswith("INSERT INTO `m_service_types`")
        assert "ON DUPLICATE KEY UPDATE" in sql
        conn.commit.assert_awaited_once()
        conn.rollback.assert_not_awaited()
        assert n == 2

    @pytest.mark.asyncio
    async def test_upsert_excludes_key_columns_from_set(self):
        # Root cause of the repeating 1062: updating a KEY column on a row matched via
        # a second unique index can move that key onto another row → "Duplicate entry
        # '12' for key 'PRIMARY'". The SET clause must refresh only NON-key columns.
        cur = MagicMock()
        cur.execute = AsyncMock()
        cur.rowcount = 2
        conn = _fake_conn(cur)
        with patch.object(DbOpsService, "_connect", new=AsyncMock(return_value=conn)), \
             patch.object(DbOpsService, "_unique_key_columns",
                          new=AsyncMock(return_value={"id", "code"})):
            await DbOpsService.bulk_insert(
                80, "m_service_types", ["id", "code", "name"], [[12, "S", "a"]]
            )
        sql = cur.execute.call_args.args[0]
        assert "ON DUPLICATE KEY UPDATE" in sql
        # only the non-key `name` is refreshed; key columns are NOT in the SET clause
        assert "`name`=VALUES(`name`)" in sql
        assert "`id`=VALUES(`id`)" not in sql
        assert "`code`=VALUES(`code`)" not in sql

    @pytest.mark.asyncio
    async def test_upsert_all_key_columns_falls_back_to_insert_ignore(self):
        # If every inserted column is a key column there is nothing safe to refresh →
        # degrade to INSERT IGNORE (1062-proof) rather than emit a risky upsert.
        cur = MagicMock()
        cur.execute = AsyncMock()
        cur.rowcount = 1
        conn = _fake_conn(cur)
        with patch.object(DbOpsService, "_connect", new=AsyncMock(return_value=conn)), \
             patch.object(DbOpsService, "_unique_key_columns",
                          new=AsyncMock(return_value={"id"})):
            await DbOpsService.bulk_insert(80, "m_service_types", ["id"], [[12]])
        sql = cur.execute.call_args.args[0]
        assert sql.startswith("INSERT IGNORE INTO `m_service_types`")
        assert "ON DUPLICATE KEY UPDATE" not in sql

    @pytest.mark.asyncio
    async def test_upsert_key_exclusion_is_case_insensitive(self):
        # The AI CSV→table column mapping may emit a key column in different casing than
        # information_schema returns ("ID" vs "id"). The exclusion must be case-insensitive
        # so the key column never leaks into the SET clause (which would move the key and
        # re-introduce the recurring 1062).
        cur = MagicMock()
        cur.execute = AsyncMock()
        cur.rowcount = 1
        conn = _fake_conn(cur)
        with patch.object(DbOpsService, "_connect", new=AsyncMock(return_value=conn)), \
             patch.object(DbOpsService, "_unique_key_columns",
                          new=AsyncMock(return_value={"id"})):
            await DbOpsService.bulk_insert(80, "m_service_types", ["ID", "name"], [[12, "a"]])
        sql = cur.execute.call_args.args[0]
        assert "`name`=VALUES(`name`)" in sql
        assert "VALUES(`ID`)" not in sql  # key column excluded despite casing mismatch

    @pytest.mark.asyncio
    async def test_chunk_1062_retries_as_insert_ignore(self):
        # The repeating immune anomaly: ON DUPLICATE KEY UPDATE cannot resolve every 1062
        # (AUTO_INCREMENT PK colliding with a seeded id; a row matching two unique indexes).
        # Such a chunk must NOT roll the whole load back and fail the ticket — it is retried
        # as INSERT IGNORE so the conflicting row is skipped and the load/ticket succeed.
        dup = Exception(1062, "Duplicate entry '12' for key 'm_service_types.PRIMARY'")
        cur = MagicMock()
        cur.execute = AsyncMock(side_effect=[dup, None])  # upsert 1062s, IGNORE retry succeeds
        cur.rowcount = 1
        conn = _fake_conn(cur)
        with patch.object(DbOpsService, "_connect", new=AsyncMock(return_value=conn)), \
             patch.object(DbOpsService, "_unique_key_columns",
                          new=AsyncMock(return_value={"id"})):
            n = await DbOpsService.bulk_insert(
                80, "m_service_types", ["id", "name"], [[12, "a"]]
            )
        assert cur.execute.await_count == 2
        first_sql = cur.execute.await_args_list[0].args[0]
        second_sql = cur.execute.await_args_list[1].args[0]
        assert "ON DUPLICATE KEY UPDATE" in first_sql            # original upsert
        assert second_sql.startswith("INSERT IGNORE INTO `m_service_types`")
        assert "ON DUPLICATE KEY UPDATE" not in second_sql       # 1062-proof retry
        conn.commit.assert_awaited_once()
        conn.rollback.assert_not_awaited()                       # load NOT lost
        assert n == 1

    @pytest.mark.asyncio
    async def test_non_duplicate_error_still_rolls_back(self):
        # Only errno 1062 is recoverable via the INSERT IGNORE retry; any other error
        # (e.g. a syntax error 1064) must still roll the whole transaction back and raise.
        err = Exception(1064, "You have an error in your SQL syntax")
        cur = MagicMock()
        cur.execute = AsyncMock(side_effect=err)
        cur.rowcount = 0
        conn = _fake_conn(cur)
        with patch.object(DbOpsService, "_connect", new=AsyncMock(return_value=conn)), \
             patch.object(DbOpsService, "_unique_key_columns",
                          new=AsyncMock(return_value={"id"})):
            with pytest.raises(DbOpsError):
                await DbOpsService.bulk_insert(80, "m_service_types", ["id", "name"], [[12, "a"]])
        conn.rollback.assert_awaited_once()
        conn.commit.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_ignore_mode_uses_insert_ignore(self):
        cur = MagicMock()
        cur.execute = AsyncMock()
        cur.rowcount = 1
        conn = _fake_conn(cur)
        with patch.object(DbOpsService, "_connect", new=AsyncMock(return_value=conn)):
            await DbOpsService.bulk_insert(
                80, "m_service_types", ["id"], [[12]], on_duplicate="ignore"
            )
        sql = cur.execute.call_args.args[0]
        assert sql.startswith("INSERT IGNORE INTO `m_service_types`")
        assert "ON DUPLICATE KEY UPDATE" not in sql

    @pytest.mark.asyncio
    async def test_error_mode_is_plain_insert(self):
        cur = MagicMock()
        cur.execute = AsyncMock()
        cur.rowcount = 1
        conn = _fake_conn(cur)
        with patch.object(DbOpsService, "_connect", new=AsyncMock(return_value=conn)):
            await DbOpsService.bulk_insert(
                80, "t", ["id"], [[1]], on_duplicate="error"
            )
        sql = cur.execute.call_args.args[0]
        assert sql.startswith("INSERT INTO `t`")
        assert "IGNORE" not in sql and "ON DUPLICATE KEY UPDATE" not in sql

    @pytest.mark.asyncio
    async def test_unknown_mode_rejected_before_connect(self):
        with patch.object(DbOpsService, "_connect", new=AsyncMock()) as mock_connect:
            with pytest.raises(DbOpsError):
                await DbOpsService.bulk_insert(80, "t", ["id"], [[1]], on_duplicate="bogus")
        mock_connect.assert_not_called()

    @pytest.mark.asyncio
    async def test_empty_rows_short_circuits(self):
        with patch.object(DbOpsService, "_connect", new=AsyncMock()) as mock_connect:
            n = await DbOpsService.bulk_insert(80, "t", ["id"], [])
        assert n == 0
        mock_connect.assert_not_called()

    @pytest.mark.asyncio
    async def test_rolls_back_and_raises_on_error(self):
        cur = MagicMock()
        cur.execute = AsyncMock(side_effect=RuntimeError("boom"))
        cur.rowcount = 0
        conn = _fake_conn(cur)
        with patch.object(DbOpsService, "_connect", new=AsyncMock(return_value=conn)):
            with pytest.raises(DbOpsError):
                await DbOpsService.bulk_insert(80, "t", ["id"], [[1]])
        conn.rollback.assert_awaited_once()
        conn.commit.assert_not_awaited()
        conn.close.assert_called_once()

    @pytest.mark.asyncio
    async def test_invalid_identifier_rejected(self):
        with patch.object(DbOpsService, "_connect", new=AsyncMock()) as mock_connect:
            with pytest.raises(DbOpsError):
                await DbOpsService.bulk_insert(80, "t; DROP TABLE x", ["id"], [[1]])
        mock_connect.assert_not_called()


# --- plan_csv_import on_duplicate passthrough ----------------------------------------

def _make_ticket_and_project():
    from app.models.ticket import Ticket, TicketStatus
    from app.models.project import Project
    ticket = MagicMock(spec=Ticket)
    ticket.id = 1; ticket.description = "시딩"; ticket.title = "시딩"
    ticket.status = TicketStatus.PROCESSING; ticket.failure_reason = None
    project = MagicMock(spec=Project); project.id = 80
    return ticket, project


def _make_db_session(csv_bytes=b"id,name\n1,foo\n2,bar\n"):
    att = MagicMock()
    att.original_filename = "data.csv"
    att.storage_path = "ticket_1/data.csv"
    scalars = MagicMock(); scalars.all.return_value = [att]
    execute_result = MagicMock(); execute_result.scalars.return_value = scalars
    db = AsyncMock(); db.execute = AsyncMock(return_value=execute_result); db.commit = AsyncMock()
    return db, csv_bytes


async def _run_csv_import(plan: dict, bulk_mock: AsyncMock):
    """Run the CSV plan+load path with a given plan dict and bulk_insert mock."""
    import sys, importlib
    from app.services.ticket_executor import TicketExecutor
    # app/services/__init__.py re-exports `ticket_executor` (the singleton), so
    # `import app.services.ticket_executor` resolves to the INSTANCE, not the module.
    # sys.modules always holds the actual module object.
    importlib.import_module("app.services.ticket_executor")
    te_mod = sys.modules["app.services.ticket_executor"]
    importlib.import_module("app.services.db_ops_service")
    dops_mod = sys.modules["app.services.db_ops_service"]

    ticket, project = _make_ticket_and_project()
    db, csv_bytes = _make_db_session()

    with patch.object(te_mod, "attachment_storage") as ats, \
         patch.object(te_mod, "claude_service") as cm, \
         patch.object(te_mod, "execution_logger") as lm, \
         patch.object(dops_mod, "db_ops_service") as dm:

        ats.get = AsyncMock(return_value=csv_bytes)
        cm.plan_csv_import = AsyncMock(return_value=plan)
        lm.log_ticket_info = AsyncMock()
        dm.get_schema_summary = AsyncMock(return_value="")
        dm.ON_DUPLICATE_MODES = DbOpsService.ON_DUPLICATE_MODES
        dm.nullable_columns = AsyncMock(return_value=set())
        dm.bulk_insert = bulk_mock

        executor = TicketExecutor.__new__(TicketExecutor)
        csv_atts = await executor._db_op_csv_attachments(db, ticket)
        plans = await executor._db_op_csv_plans(ticket, project, csv_atts)
        await executor._db_op_csv_load(ticket, project, plans)


class TestPlanCsvImportOnDuplicate:
    """Verify that the CSV load passes plan's on_duplicate to
    bulk_insert instead of hardcoding 'update'. Regression for the case where
    the original bulk_insert had no on_duplicate parameter and re-imports of
    master data (m_ tables) failed with 1062 PK duplicate."""

    def _called_on_duplicate(self, bulk_mock: AsyncMock) -> str:
        args, kwargs = bulk_mock.call_args
        return kwargs.get("on_duplicate") or (args[4] if len(args) > 4 else None)

    @pytest.mark.asyncio
    async def test_plan_update_passed_through(self):
        bulk_mock = AsyncMock(return_value=2)
        await _run_csv_import(
            {"table": "m_service_types", "column_map": {"id": "id", "name": "name"}, "on_duplicate": "update"},
            bulk_mock,
        )
        assert self._called_on_duplicate(bulk_mock) == "update"

    @pytest.mark.asyncio
    async def test_plan_ignore_passed_through(self):
        bulk_mock = AsyncMock(return_value=1)
        await _run_csv_import(
            {"table": "m_service_types", "column_map": {"id": "id"}, "on_duplicate": "ignore"},
            bulk_mock,
        )
        assert self._called_on_duplicate(bulk_mock) == "ignore"

    @pytest.mark.asyncio
    async def test_invalid_on_duplicate_falls_back_to_update(self):
        # Unrecognised mode → executor must clamp to "update" before calling bulk_insert.
        bulk_mock = AsyncMock(return_value=1)
        await _run_csv_import(
            {"table": "m_service_types", "column_map": {"id": "id"}, "on_duplicate": "bogus_mode"},
            bulk_mock,
        )
        assert self._called_on_duplicate(bulk_mock) == "update"

    @pytest.mark.asyncio
    async def test_missing_on_duplicate_falls_back_to_update(self):
        # plan_csv_import returns no on_duplicate key → default to "update".
        bulk_mock = AsyncMock(return_value=1)
        await _run_csv_import(
            {"table": "m_service_types", "column_map": {"id": "id"}},
            bulk_mock,
        )
        assert self._called_on_duplicate(bulk_mock) == "update"


# Ticket #2606, verbatim 手順 + 受け入れ条件 sections as stored in the factory DB.
# Four ```sql blocks. Only the FIRST used to run — the SELECT — so the DELETE that was
# the entire point of the ticket never executed, and the ticket still said COMPLETED.
# Kept verbatim on purpose: an earlier version of this test PARAPHRASED the ticket and
# that is exactly how the #2605 fixture below came to assert a fence reality lacked.
TICKET_2606_DESC = """## 2. 手順

1. 削除前の件数を記録：
```sql
SELECT COUNT(*) FROM municipalities;
```
2. 全行を削除（`DROP`/`TRUNCATE` は使わない）：
```sql
DELETE FROM municipalities;
```
3. 削除後の件数を確認：
```sql
SELECT COUNT(*) FROM municipalities;
```

## 3. 受け入れ条件（SELECT の結果で判定）

- 既存の他テーブルに変化がないこと：
```sql
SELECT COUNT(*) FROM facilities;
SELECT COUNT(*) FROM care_managers;
SELECT COUNT(*) FROM elderly_persons;
```
"""

# Ticket #2605, verbatim §4. THE POINT: this instruction states its clearing step in
# PROSE with inline backticks — the whole description contains ZERO ```sql fences. Any
# fixture that adds one is testing a ticket that never existed.
TICKET_2605_DESC = """## 4. 投入手順

1. **既存行を全削除**：`DELETE FROM municipalities;`（テーブル・PK・インデックスは残す。`DROP`/`TRUNCATE` は使わない）。
2. 添付 CSV の全行を投入する。`city_kanji`/`city_kana` の空欄は `NULL`（第3章）。
3. 投入は **`code` 主キーの upsert** とし、再実行しても件数が増えない（冪等）ようにする。
"""


class TestMultipleSqlBlocks:
    """Regression for Ticket #2606: every ```sql block runs, not just the first."""

    def test_all_blocks_extracted_in_order(self):
        stmts = DbOpsService.extract_sql_statements(TICKET_2606_DESC)
        assert stmts == [
            "SELECT COUNT(*) FROM municipalities",
            "DELETE FROM municipalities",
            "SELECT COUNT(*) FROM municipalities",
            "SELECT COUNT(*) FROM facilities",
            "SELECT COUNT(*) FROM care_managers",
            "SELECT COUNT(*) FROM elderly_persons",
        ]

    def test_acceptance_criteria_selects_pass_guardrails(self):
        """The real ticket's verification block counts a PROTECTED table
        (elderly_persons). Protection blocks DESTRUCTIVE statements only, so a
        SELECT against it must not reject the whole ticket."""
        analysis = DbOpsService.analyze(DbOpsService.extract_sql_statements(TICKET_2606_DESC))
        DbOpsService.check_guardrails(analysis)  # no raise

    def test_delete_is_not_dropped(self):
        """The whole point of #2606 — the DELETE must reach the analyzer."""
        stmts = DbOpsService.extract_sql_statements(TICKET_2606_DESC)
        analysis = DbOpsService.analyze(stmts)
        assert analysis.destructive is True
        assert "municipalities" in analysis.referenced_tables

    def test_statement_split_across_blocks_is_not_merged(self):
        """Blocks are joined with an explicit `;` so a block missing its trailing
        semicolon can't glue onto the next block's first statement."""
        desc = "```sql\nDELETE FROM a\n```\ntext\n```sql\nDELETE FROM b;\n```"
        assert DbOpsService.extract_sql_statements(desc) == [
            "DELETE FROM a",
            "DELETE FROM b",
        ]


# --- CSV + SQL orchestration (Ticket #2605) ----------------------------------------

async def _run_db_op_ticket(description: str, csv_atts: list, bulk_mock=None, gen_sql=""):
    """Drive _process_db_operation_ticket with mocked DB/AI.

    `gen_sql` is what the run-time SQL generator returns. Returns
    (ticket, executed, dm, cm, failed) where `failed` records the real
    (reason, failure_kind) passed to _set_ticket_failed_if_not_canceled."""
    import sys, importlib
    from app.services.ticket_executor import TicketExecutor

    importlib.import_module("app.services.ticket_executor")
    te_mod = sys.modules["app.services.ticket_executor"]
    importlib.import_module("app.services.db_ops_service")
    dops_mod = sys.modules["app.services.db_ops_service"]

    ticket, project = _make_ticket_and_project()
    ticket.description = description
    db = AsyncMock(); db.commit = AsyncMock()

    executed = {}

    async def _execute(pid, analysis):
        executed["sql"] = [s.sql for s in analysis.statements]
        return MagicMock(affected_rows=1, before={}, after={}, statements_run=len(analysis.statements))

    with patch.object(te_mod, "attachment_storage") as ats, \
         patch.object(te_mod, "claude_service") as cm, \
         patch.object(te_mod, "execution_logger") as lm, \
         patch.object(dops_mod, "db_ops_service") as dm:

        ats.get = AsyncMock(return_value=b"code,name\n011011,foo\n")
        cm.plan_csv_import = AsyncMock(
            return_value={"table": "municipalities", "column_map": {"code": "code", "name": "name"}}
        )
        cm.generate_db_operation_sql = AsyncMock(return_value=gen_sql)
        lm.log_ticket_info = AsyncMock(); lm.log_ticket_error = AsyncMock()
        lm.log_ticket_warning = AsyncMock()
        dm.get_schema_summary = AsyncMock(return_value="")
        dm.ON_DUPLICATE_MODES = DbOpsService.ON_DUPLICATE_MODES
        dm.nullable_columns = AsyncMock(return_value=set())
        dm.bulk_insert = bulk_mock or AsyncMock(return_value=1)
        dm.extract_sql_statements = DbOpsService.extract_sql_statements
        dm.analyze = DbOpsService.analyze
        dm.check_guardrails = DbOpsService.check_guardrails
        dm.validate_csv_preload = DbOpsService.validate_csv_preload
        dm.check_negated_blocks = DbOpsService.check_negated_blocks
        dm.dry_run = AsyncMock(return_value={})
        dm.build_plan_summary = MagicMock(return_value="plan")
        dm.build_result_summary = MagicMock(return_value="report")
        dm.execute = AsyncMock(side_effect=_execute)

        executor = TicketExecutor.__new__(TicketExecutor)
        executor._db_op_csv_attachments = AsyncMock(return_value=csv_atts)

        failed = {}

        async def _fail(db_, tk, reason, failure_kind=None, **kw):
            from app.models.ticket import TicketStatus as _TS
            tk.status = _TS.FAILED
            failed["reason"] = reason
            failed["failure_kind"] = failure_kind

        executor._set_ticket_failed_if_not_canceled = _fail
        await executor._process_db_operation_ticket(db, ticket, project)

    return ticket, executed, dm, cm, failed


def _csv_att():
    att = MagicMock()
    att.original_filename = "municipalities_seed_final.csv"
    att.storage_path = "ticket_1/municipalities_seed_final.csv"
    return att


class TestCsvAndSqlTogether:
    """Regression for Ticket #2605: a CSV attachment used to short-circuit the whole
    SQL path, so the clearing `DELETE` written in the same ticket never ran and old
    rows stayed mixed with the freshly upserted ones — while the ticket said COMPLETED."""

    @pytest.mark.asyncio
    async def test_real_2605_prose_clearing_step_is_executed(self):
        """THE #2605 case. The real ticket has ZERO ```sql fences — its "delete every
        existing row" step is prose. So the fix cannot rely on an explicit block: the
        run-time generator must be invoked (scoped to pre-load cleanup) and its DELETE
        must run before the CSV loads. Removing the early return alone did NOT do this.
        """
        bulk = AsyncMock(return_value=1945)
        ticket, executed, dm, cm, _ = await _run_db_op_ticket(
            TICKET_2605_DESC, [_csv_att()], bulk, gen_sql="DELETE FROM municipalities;"
        )

        cm.generate_db_operation_sql.assert_awaited_once()
        assert cm.generate_db_operation_sql.await_args.kwargs["csv_preload"] is True
        assert executed["sql"] == ["DELETE FROM municipalities"], "prose clearing step must run"
        bulk.assert_awaited_once()
        assert ticket.status.name == "COMPLETED"

    @pytest.mark.asyncio
    async def test_generated_insert_rejects_whole_plan_not_just_the_insert(self):
        """The loader owns row insertion. If the generator emits an INSERT anyway the
        WHOLE generated plan is refused — filtering it would run half a plan, and
        `INSERT INTO t_backup SELECT * FROM t; DELETE FROM t;` filtered down to just
        the DELETE is a delete that lost its backup."""
        ticket, executed, dm, _, failed = await _run_db_op_ticket(
            TICKET_2605_DESC, [_csv_att()], AsyncMock(return_value=1945),
            gen_sql="INSERT INTO municipalities_backup SELECT * FROM municipalities;"
                    " DELETE FROM municipalities;",
        )
        assert "sql" not in executed, "no half-plan may execute"
        dm.execute.assert_not_awaited()
        assert ticket.status.name == "FAILED"
        # Deterministic refusal: the same description re-generates the same plan, so the
        # hourly sweep must not retry it forever (and mail every hour).
        from app.services.ticket_executor import DB_OP_REJECTED_KIND
        assert failed["failure_kind"] == DB_OP_REJECTED_KIND

    @pytest.mark.asyncio
    async def test_generated_delete_on_unrelated_table_is_refused(self):
        """A work instruction mentions other tables in passing, and the model acts on it
        ("tidy up the related caches too"). Clearing a table the CSV does not repopulate
        destroys data with nothing to restore it, so it must be refused."""
        ticket, executed, dm, _, _ = await _run_db_op_ticket(
            TICKET_2605_DESC, [_csv_att()], AsyncMock(return_value=1945),
            gen_sql="DELETE FROM address_cache; DELETE FROM municipalities;",
        )
        assert "sql" not in executed
        dm.execute.assert_not_awaited()
        assert ticket.status.name == "FAILED"

    @pytest.mark.asyncio
    async def test_explicit_sql_runs_when_csv_attached(self):
        desc = "投入手順\n```sql\nDELETE FROM municipalities;\n```\nそのあと CSV を投入する。"
        bulk = AsyncMock(return_value=1945)
        ticket, executed, _, cm, _ = await _run_db_op_ticket(desc, [_csv_att()], bulk)

        assert executed["sql"] == ["DELETE FROM municipalities"]
        cm.generate_db_operation_sql.assert_not_awaited()  # explicit SQL wins
        bulk.assert_awaited_once()
        assert ticket.status.name == "COMPLETED"

    @pytest.mark.asyncio
    async def test_solution_reports_both_steps(self):
        desc = "```sql\nDELETE FROM municipalities;\n```"
        ticket, _, _, _, _ = await _run_db_op_ticket(desc, [_csv_att()], AsyncMock(return_value=1945))
        assert "실행한 SQL" in ticket.solution
        assert "CSV bulk upsert" in ticket.solution

    @pytest.mark.asyncio
    async def test_pure_additive_csv_load_needs_no_sql(self):
        """Generator returns nothing (no cleanup asked for) → CSV load is the whole op,
        and the empty-SQL guardrail must not fire."""
        ticket, executed, dm, _, _ = await _run_db_op_ticket(
            "この CSV を追加投入する。", [_csv_att()], AsyncMock(return_value=1945), gen_sql=""
        )
        assert "sql" not in executed
        dm.execute.assert_not_awaited()
        assert ticket.status.name == "COMPLETED"
        assert "CSV bulk upsert" in ticket.solution

    @pytest.mark.asyncio
    async def test_sql_only_ticket_unaffected(self):
        desc = "```sql\nDELETE FROM municipalities;\n```"
        ticket, executed, _, _, _ = await _run_db_op_ticket(desc, [])
        assert executed["sql"] == ["DELETE FROM municipalities"]
        assert "CSV bulk upsert" not in ticket.solution

    @pytest.mark.asyncio
    async def test_committed_sql_is_reported_and_not_auto_retried_when_csv_fails(self):
        """SQL and the CSV load commit on separate connections, so a failed load can
        leave the table cleared. The ticket must say the DELETE already committed AND
        be excluded from the hourly FAILED->REGISTERED sweep — replaying it would
        double-apply non-idempotent SQL."""
        from app.services.ticket_executor import DB_OP_PARTIAL_KIND, _NO_AUTO_RETRY_FAILURE_KINDS

        desc = "```sql\nDELETE FROM municipalities;\n```"
        failing_bulk = AsyncMock(side_effect=RuntimeError("connection lost mid-chunk"))
        ticket, executed, _, _, failed = await _run_db_op_ticket(desc, [_csv_att()], failing_bulk)

        assert executed["sql"] == ["DELETE FROM municipalities"]
        assert ticket.status.name == "FAILED"
        assert failed["failure_kind"] == DB_OP_PARTIAL_KIND
        assert DB_OP_PARTIAL_KIND in _NO_AUTO_RETRY_FAILURE_KINDS
        assert "이미 커밋" in ticket.solution
        assert "DELETE FROM municipalities" in ticket.solution

    @pytest.mark.asyncio
    async def test_transient_failure_is_still_auto_retryable(self):
        """A non-guardrail error (dropped connection) is NOT deterministic — nothing
        committed and no marker, so the hourly sweep can still retry it."""
        ticket, _, _, _, failed = await _run_db_op_ticket(
            "この CSV を追加投入する。", [_csv_att()],
            AsyncMock(side_effect=RuntimeError("boom")), gen_sql="",
        )
        assert failed["failure_kind"] is None


class TestBlockCommentGuardrailBypass:
    """`analyze` classifies on the LEADING keyword, so a /* comment */ prefix made a
    statement parse as keyword "" and slip past the DDL / protected-table guardrails.
    Latent while only the first ```sql block ran; live once every block executes."""

    def test_comment_prefixed_ddl_is_rejected(self):
        stmts = DbOpsService.extract_sql_statements(
            "```sql\n/* cleanup */ DROP TABLE municipalities;\n```"
        )
        assert stmts == ["DROP TABLE municipalities"]
        with pytest.raises(DbOpsError):
            DbOpsService.check_guardrails(DbOpsService.analyze(stmts))

    def test_comment_prefixed_delete_on_protected_table_is_rejected(self):
        stmts = DbOpsService.extract_sql_statements("```sql\n/* x */ DELETE FROM users;\n```")
        with pytest.raises(DbOpsError):
            DbOpsService.check_guardrails(DbOpsService.analyze(stmts))

    def test_multiline_block_comment_stripped(self):
        stmts = DbOpsService.extract_sql_statements(
            "```sql\n/* why\n   we do this */\nDELETE FROM t;\n```"
        )
        assert stmts == ["DELETE FROM t"]

    def test_trailing_comment_does_not_break_statement(self):
        stmts = DbOpsService.extract_sql_statements("```sql\nDELETE FROM t /* all rows */;\n```")
        assert DbOpsService.analyze(stmts).statements[0].keyword == "DELETE"


class TestNegatedBlocks:
    """Every ```sql block now runs, so a destructive counter-example would run too.
    Only an explicit SYMBOL marker refuses it — word-based prohibition detection was
    tried and removed for failing in both directions (see the false-positive tests)."""

    def test_real_2606_is_not_falsely_rejected(self):
        """The real #2606 writes `全行を削除（`DROP`/`TRUNCATE` は使わない）：` directly
        above its DELETE block — a prohibition sitting on top of SQL that must run."""
        DbOpsService.check_negated_blocks(TICKET_2606_DESC)  # no raise

    def test_korean_prohibit_one_use_another_is_not_rejected(self):
        """The most common phrasing in a work instruction names the destructive keyword
        it is about to run legitimately. A word-matching rule rejected this."""
        desc = "- 행 전체를 지운다 (TRUNCATE 금지, DELETE 사용):\n```sql\nDELETE FROM t;\n```"
        DbOpsService.check_negated_blocks(desc)  # no raise

    def test_english_prohibit_one_use_another_is_not_rejected(self):
        desc = "Do NOT use TRUNCATE or DROP; use DELETE only:\n```sql\nDELETE FROM t;\n```"
        DbOpsService.check_negated_blocks(desc)  # no raise

    def test_x_marked_truncate_example_is_refused(self):
        desc = "## ❌ 이렇게 하지 마세요\n```sql\nTRUNCATE TABLE municipalities;\n```"
        with pytest.raises(DbOpsError):
            DbOpsService.check_negated_blocks(desc)

    def test_marker_a_couple_of_lines_up_still_caught(self):
        desc = "## ❌ 나쁜 예\n\n아래는 참고용입니다:\n```sql\nDELETE FROM t;\n```"
        with pytest.raises(DbOpsError):
            DbOpsService.check_negated_blocks(desc)

    def test_strikethrough_revoking_a_prior_instruction_is_not_rejected(self):
        """`~~...~~` marks a SUPERSEDED INSTRUCTION, not a forbidden statement. A re-seed
        ticket revoking its predecessor is exactly this shape — real #2605 carries a
        `★ 前回指示からの明示的な変更` section — so strikethrough must not refuse."""
        desc = "~~前回：TRUNCATE を使う~~\n今回は DELETE で行だけ消す：\n```sql\nDELETE FROM t;\n```"
        DbOpsService.check_negated_blocks(desc)  # no raise

    def test_marked_non_destructive_block_is_allowed(self):
        desc = "## ❌ 이렇게 조회하지 마세요\n```sql\nSELECT COUNT(*) FROM t;\n```"
        DbOpsService.check_negated_blocks(desc)  # SELECT destroys nothing

    def test_marker_far_above_block_is_ignored(self):
        desc = "❌ 나쁜 예\n\nline\nline\nline\n삭제 절차:\n```sql\nDELETE FROM t;\n```"
        DbOpsService.check_negated_blocks(desc)  # no raise

    def test_plain_descriptions_unaffected(self):
        DbOpsService.check_negated_blocks(TICKET_2097_DESC)
        DbOpsService.check_negated_blocks(TICKET_2605_DESC)
        DbOpsService.check_negated_blocks("")


class TestValidateCsvPreload:
    """Generated pre-load SQL is bounded to DELETE/TRUNCATE of the CSV's own tables."""

    def test_delete_on_csv_table_allowed(self):
        DbOpsService.validate_csv_preload(["DELETE FROM municipalities"], ["municipalities"])

    def test_delete_on_other_table_refused(self):
        with pytest.raises(DbOpsError):
            DbOpsService.validate_csv_preload(["DELETE FROM address_cache"], ["municipalities"])

    def test_insert_refused(self):
        with pytest.raises(DbOpsError):
            DbOpsService.validate_csv_preload(["INSERT INTO municipalities (code) VALUES ('1')"],
                                              ["municipalities"])

    def test_update_refused(self):
        with pytest.raises(DbOpsError):
            DbOpsService.validate_csv_preload(["UPDATE municipalities SET code = '1'"],
                                              ["municipalities"])

    def test_case_insensitive_table_match(self):
        DbOpsService.validate_csv_preload(["DELETE FROM Municipalities"], ["municipalities"])

    def test_multi_file_tables_all_allowed(self):
        DbOpsService.validate_csv_preload(
            ["DELETE FROM a", "TRUNCATE TABLE b"], ["a", "b"])

    def test_multi_table_delete_using_is_refused(self):
        """`DELETE FROM a, b USING a JOIN b` is valid MySQL that deletes from BOTH,
        but parses as target `a` — naming the CSV's own table would otherwise smuggle
        a second table past the allow-list."""
        with pytest.raises(DbOpsError):
            DbOpsService.validate_csv_preload(
                ["DELETE FROM municipalities, address_cache USING municipalities JOIN address_cache"],
                ["municipalities"])

    def test_multi_table_delete_alias_form_is_refused(self):
        with pytest.raises(DbOpsError):
            DbOpsService.validate_csv_preload(
                ["DELETE municipalities, address_cache FROM municipalities JOIN address_cache"],
                ["municipalities"])

    def test_schema_qualified_table_is_refused(self):
        with pytest.raises(DbOpsError):
            DbOpsService.validate_csv_preload(["DELETE FROM p80_db.municipalities"],
                                              ["municipalities"])

    def test_join_form_is_refused(self):
        with pytest.raises(DbOpsError):
            DbOpsService.validate_csv_preload(
                ["DELETE FROM municipalities m JOIN address_cache a ON 1=1"], ["municipalities"])

    def test_where_clause_with_subquery_still_allowed(self):
        """A subquery only READS the other table — the delete is still single-target."""
        DbOpsService.validate_csv_preload(
            ["DELETE FROM municipalities WHERE code IN (SELECT code FROM address_cache)"],
            ["municipalities"])


class TestDeterministicRejectionIsNotRetried:
    """A guardrail verdict is deterministic: re-running the same description re-refuses
    it. Without a marker the hourly FAILED->REGISTERED sweep loops forever and mails a
    failure every hour."""

    def test_rejected_kind_is_excluded_from_auto_retry(self):
        from app.services.ticket_executor import DB_OP_REJECTED_KIND, _NO_AUTO_RETRY_FAILURE_KINDS
        assert DB_OP_REJECTED_KIND in _NO_AUTO_RETRY_FAILURE_KINDS

    @pytest.mark.asyncio
    async def test_ddl_in_description_is_rejected_without_retry(self):
        from app.services.ticket_executor import DB_OP_REJECTED_KIND
        ticket, executed, dm, _, failed = await _run_db_op_ticket(
            "```sql\nDROP TABLE municipalities;\n```", [])
        assert "sql" not in executed
        dm.execute.assert_not_awaited()
        assert failed["failure_kind"] == DB_OP_REJECTED_KIND

    @pytest.mark.asyncio
    async def test_counter_example_block_is_rejected_without_retry(self):
        from app.services.ticket_executor import DB_OP_REJECTED_KIND
        ticket, executed, dm, _, failed = await _run_db_op_ticket(
            "## ❌ 이렇게 하지 마세요\n```sql\nTRUNCATE TABLE municipalities;\n```", [])
        assert "sql" not in executed
        assert failed["failure_kind"] == DB_OP_REJECTED_KIND

    @pytest.mark.asyncio
    async def test_transient_dberror_stays_retryable(self):
        """`DbOpsError` covers BOTH a guardrail verdict and a rolled-back transaction.
        Only the deterministic subclass may suppress retry — marking a dropped
        connection non-retryable would be worse than the behaviour before this change."""
        from app.services.db_ops_service import DbOpsError as _E

        ticket, _, _, _, failed = await _run_db_op_ticket(
            "この CSV を追加投入する。", [_csv_att()],
            AsyncMock(side_effect=_E("CSV insert rolled back: connection lost")), gen_sql="",
        )
        assert failed["failure_kind"] is None

    def test_rejected_is_a_dberror_subclass(self):
        """Existing `except DbOpsError` handlers must keep catching refusals."""
        from app.services.db_ops_service import DbOpsRejected
        assert issubclass(DbOpsRejected, DbOpsError)

    def test_rollback_paths_are_not_deterministic_rejections(self):
        """Guard the classification at the source: a rolled-back transaction is
        transient and must never be raised as the deterministic subclass."""
        import inspect
        from app.services import db_ops_service as mod
        src = inspect.getsource(mod)
        for line in src.split("\n"):
            if "rolled back" in line and "raise" in line:
                assert "DbOpsRejected" not in line, line


class TestCsvEmptyCellBecomesNull:
    """An empty CSV cell means "no value". csv.reader yields "", and inserting that
    stores the EMPTY STRING — which `IS NULL` can never find. Ticket #2605 required
    NULL for its 47 prefecture rows and got '' instead, twice."""

    async def _plans(self, csv_bytes, colmap, nullable):
        import sys, importlib
        from app.services.ticket_executor import TicketExecutor

        importlib.import_module("app.services.ticket_executor")
        te_mod = sys.modules["app.services.ticket_executor"]
        importlib.import_module("app.services.db_ops_service")
        dops_mod = sys.modules["app.services.db_ops_service"]

        ticket, project = _make_ticket_and_project()
        att = MagicMock()
        att.original_filename = "seed.csv"
        att.storage_path = "ticket_1/seed.csv"

        with patch.object(te_mod, "attachment_storage") as ats, \
             patch.object(te_mod, "claude_service") as cm, \
             patch.object(te_mod, "execution_logger") as lm, \
             patch.object(dops_mod, "db_ops_service") as dm:
            ats.get = AsyncMock(return_value=csv_bytes)
            cm.plan_csv_import = AsyncMock(
                return_value={"table": "municipalities", "column_map": colmap})
            lm.log_ticket_info = AsyncMock()
            dm.get_schema_summary = AsyncMock(return_value="")
            dm.ON_DUPLICATE_MODES = DbOpsService.ON_DUPLICATE_MODES
            dm.nullable_columns = AsyncMock(return_value=nullable)

            executor = TicketExecutor.__new__(TicketExecutor)
            return await executor._db_op_csv_plans(ticket, project, [att])

    @pytest.mark.asyncio
    async def test_empty_cell_in_nullable_column_becomes_none(self):
        """The real #2605 shape: prefecture rows leave city_kanji/city_kana blank."""
        csv = b"code,city_kanji,city_kana\n010006,,\n011011,foo,bar\n"
        plans = await self._plans(
            csv, {"code": "code", "city_kanji": "city_kanji", "city_kana": "city_kana"},
            {"city_kanji", "city_kana"})
        assert plans[0]["rows"] == [["010006", None, None], ["011011", "foo", "bar"]]

    @pytest.mark.asyncio
    async def test_empty_cell_in_not_null_column_stays_empty_string(self):
        """Blanket ''->NULL would break a NOT NULL column that legitimately stores ''."""
        csv = b"code,city_kanji\n010006,\n"
        plans = await self._plans(
            csv, {"code": "code", "city_kanji": "city_kanji"}, set())  # nothing nullable
        assert plans[0]["rows"] == [["010006", ""]]

    @pytest.mark.asyncio
    async def test_non_empty_values_untouched(self):
        csv = "code,city_kanji\n011011,札幌市中央区\n".encode("utf-8")
        plans = await self._plans(
            csv, {"code": "code", "city_kanji": "city_kanji"}, {"city_kanji"})
        assert plans[0]["rows"] == [["011011", "札幌市中央区"]]

    @pytest.mark.asyncio
    async def test_whitespace_only_cell_is_not_treated_as_empty(self):
        """Only a truly empty cell converts — a space is a value the CSV author wrote."""
        csv = b"code,city_kanji\n011011, \n"
        plans = await self._plans(
            csv, {"code": "code", "city_kanji": "city_kanji"}, {"city_kanji"})
        assert plans[0]["rows"] == [["011011", " "]]
