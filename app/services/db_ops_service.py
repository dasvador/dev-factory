"""System-side dev-DB operation executor.

Runs SQL data operations (DELETE/cleanup, bulk INSERT, etc.) directly against a
project's **dev** database from the factory process — NOT through the deployed
web app and NOT as a script in the isolated workspace (which has no DB access).

Why this exists
---------------
The factory's ticket-execution workspace inherits no DB credentials, so a
one-off DB script written by the AI silently no-ops there (see Ticket #2097: a
`DELETE` cleanup script exited at its `DB_NAME` check and deleted nothing, yet
the ticket was marked completed from a string-level test). The deployed app CAN
reach the live dev DB, but wiring a destructive op into its boot path (`_doInit`)
would also fire on prod deploys (the per-DB migration ledger starts empty on
prod too). This service sidesteps both: the factory already knows the dev DB
credentials (`CDClient.ENV_CONFIG["dev"]`) and the schema name (`p{id}_db`), so
it connects directly, **dev-only**, with guardrails.

Hybrid safety model
-------------------
- Non-destructive statements (INSERT/CREATE/SELECT/SET) → auto-execute.
- Destructive statements (DELETE/TRUNCATE/DROP/ALTER/UPDATE/REPLACE) → require a
  human approval gate (dry-run first, then explicit approval before commit).
The caller (ticket executor / admin endpoint) enforces the gate; this service
exposes `analyze`, `dry_run`, and `execute` as the building blocks.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Tuple

import aiomysql

from app.services.cd_client_service import CDClient
from app.services.execution_logger import execution_logger

import logging

logger = logging.getLogger(__name__)


# Statements that mutate/destroy existing data or schema → human-approval gate.
DESTRUCTIVE_KEYWORDS = {"DELETE", "TRUNCATE", "DROP", "ALTER", "UPDATE", "REPLACE"}
# Transaction-control statements are stripped — this service manages its own txn.
TXN_CONTROL_KEYWORDS = {"START", "BEGIN", "COMMIT", "ROLLBACK"}

# Schema-changing (DDL) statements are REFUSED: db_operation is DML-only.
# Schema changes must go through the app's lib/db.ts `ensureSchema()` migrations
# so they apply on every deploy boot (dev AND prod) and stay in sync with code.
# Doing schema changes here would mutate only the dev DB → dev/prod drift and
# break the already-running app. (TRUNCATE is intentionally NOT here — it empties
# data but leaves the schema intact, so it's a data op, not a schema change.)
DDL_KEYWORDS = {"CREATE", "ALTER", "DROP", "RENAME"}

# Tables that must never be targeted by a destructive statement. A destructive
# op against any of these (exact name or matching a protected prefix) is refused.
PROTECTED_TABLES = {"users", "accounts", "elderly_persons"}
PROTECTED_PREFIXES = ("m_",)  # master/reference tables


class DbOpsError(Exception):
    """Raised when a DB operation cannot run. Retryable by default — a dropped
    connection or a rolled-back transaction is a transient condition."""


class DbOpsRejected(DbOpsError):
    """A DETERMINISTIC refusal: the ticket as written will never be accepted (DDL,
    protected table, counter-example block, out-of-scope generated SQL, empty/unreadable
    CSV). Re-running the identical description reproduces the identical verdict, so the
    caller marks these `db_op_rejected` and keeps them out of the hourly retry sweep —
    otherwise they re-fail forever and mail a failure every hour. Kept as a SUBCLASS so
    existing `except DbOpsError` handlers are unaffected."""

    def __init__(self, message: str):
        super().__init__(message)


@dataclass
class StatementInfo:
    sql: str
    keyword: str            # leading keyword, uppercased (e.g. "DELETE")
    table: Optional[str]    # primary target table, if parseable
    destructive: bool


@dataclass
class OpAnalysis:
    statements: List[StatementInfo]
    destructive: bool                       # True if ANY statement is destructive
    referenced_tables: List[str] = field(default_factory=list)

    @property
    def requires_approval(self) -> bool:
        return self.destructive


@dataclass
class OpResult:
    before: Dict[str, Optional[int]]
    after: Dict[str, Optional[int]]
    statements_run: int
    affected_rows: int


_SQL_FENCE_RE = re.compile(r"```sql\s*(.*?)```", re.IGNORECASE | re.DOTALL)
_BLOCK_COMMENT_RE = re.compile(r"/\*.*?\*/", re.DOTALL)
# A plain single-target DELETE/TRUNCATE: exactly one table, optional WHERE. Excludes
# MySQL's multi-table delete forms (`DELETE FROM a, b USING …`, `DELETE a, b FROM …`),
# which touch tables the single-table parse never reports.
_SIMPLE_TARGET_RE = re.compile(
    r"^\s*(?:DELETE\s+FROM|TRUNCATE(?:\s+TABLE)?)\s+`?[A-Za-z0-9_]+`?\s*(?:WHERE\b.*)?$",
    re.IGNORECASE | re.DOTALL,
)
# An UNAMBIGUOUS counter-example marker above a ```sql block. Symbols only, on purpose:
# nobody puts ❌ next to a block they want executed, whereas prose prohibitions
# ("TRUNCATE 금지, DELETE 사용") routinely sit above SQL that SHOULD run.
# `~~strikethrough~~` is deliberately NOT here: it marks a superseded INSTRUCTION, not a
# forbidden statement — and a re-seed ticket revoking its predecessor ("★ 前回指示からの
# 明示的な変更") is exactly the shape that would then be refused.
_COUNTEREXAMPLE_MARKER_RE = re.compile(r"(❌|🚫|⛔)")
_LEADING_KW_RE = re.compile(r"^\s*([A-Za-z_]+)")
# target table for DELETE FROM t / TRUNCATE [TABLE] t / DROP TABLE t /
# UPDATE t / INSERT [IGNORE] INTO t / REPLACE [INTO] t
_TABLE_RE = re.compile(
    r"^\s*(?:DELETE\s+FROM|TRUNCATE(?:\s+TABLE)?|DROP\s+TABLE(?:\s+IF\s+EXISTS)?|"
    r"UPDATE|INSERT(?:\s+IGNORE)?\s+INTO|REPLACE(?:\s+INTO)?|ALTER\s+TABLE)\s+`?([A-Za-z0-9_]+)`?",
    re.IGNORECASE,
)


class DbOpsService:
    """Execute SQL data operations against a project's dev database."""

    ENVIRONMENT = "dev"  # hardcoded — this service NEVER touches rc/prod DBs.

    # ---- parsing / classification -------------------------------------------------

    @staticmethod
    def extract_sql_statements(description: str) -> List[str]:
        """Pull SQL statements from ALL ```sql fenced blocks in `description`, in order.

        Work instructions numbering a procedure ("1. count, 2. delete, 3. re-count")
        put each step in its own fenced block. Reading only the FIRST block ran the
        leading `SELECT COUNT(*)` and silently dropped the `DELETE` that was the whole
        point of the ticket — which still reported COMPLETED (Ticket #2606). Every
        block runs, concatenated, so the ticket does what it says.

        Transaction-control statements (START TRANSACTION/BEGIN/COMMIT/ROLLBACK),
        blank lines, and `-- comments` are dropped — the service wraps execution
        in its own transaction.
        """
        if not description:
            return []
        blocks = [m.group(1) for m in _SQL_FENCE_RE.finditer(description)]
        block = "\n;\n".join(blocks) if blocks else description
        # Strip /* block comments */ BEFORE classification. `analyze` reads the leading
        # keyword to decide destructive/DDL, and a comment-prefixed statement parses to
        # keyword "" — so `/* cleanup */ DROP TABLE t` slipped past the DDL guardrail
        # entirely. Harmless while only one block ran; now that every block executes,
        # such a statement is far likelier to reach the DB.
        block = _BLOCK_COMMENT_RE.sub(" ", block)
        statements: List[str] = []
        for raw in block.split(";"):
            # strip line comments
            lines = [ln for ln in raw.splitlines() if not ln.strip().startswith("--")]
            stmt = " ".join(lines).strip()
            if not stmt:
                continue
            kw_match = _LEADING_KW_RE.match(stmt)
            kw = kw_match.group(1).upper() if kw_match else ""
            if kw in TXN_CONTROL_KEYWORDS:
                continue
            statements.append(stmt)
        return statements

    @classmethod
    def check_negated_blocks(cls, description: str) -> None:
        """Refuse a destructive ```sql block explicitly marked as a counter-example.

        Now that every block executes, a "don't do this" example runs too. A DDL
        counter-example at least fails loudly on the DDL guardrail, but `TRUNCATE`/
        `DELETE` are ordinary data ops — one would silently empty a table.

        ONLY an explicit symbol marker (❌ 🚫 ~~) in the couple of lines above the fence
        counts. Word-based prohibitions were tried and removed: they read intent from
        prose and got it wrong in both directions. "TRUNCATE 금지, DELETE 사용" — the most
        common way an instruction phrases this — names the very keyword it is about to
        run legitimately, so a word rule REJECTS working tickets, while the counter-
        examples people actually write (a `## ❌ 나쁜 예` heading, the marker three lines
        up, a prohibition that never names a keyword) slipped through anyway. A guard
        that fails the common case and misses the intended one is worse than none.

        This is a narrow backstop, not a substitute for the rule: non-executable SQL
        does not belong in a ```sql fence, because every ```sql block runs.
        """
        if not description:
            return
        for match in _SQL_FENCE_RE.finditer(description):
            context = " ".join(description[:match.start()].splitlines()[-3:])
            if not _COUNTEREXAMPLE_MARKER_RE.search(context):
                continue
            body = _BLOCK_COMMENT_RE.sub(" ", match.group(1))
            for raw in body.split(";"):
                kw_match = _LEADING_KW_RE.match(raw.strip())
                kw = kw_match.group(1).upper() if kw_match else ""
                if kw in DESTRUCTIVE_KEYWORDS:
                    raise DbOpsRejected(
                        f"Refusing to run a `{kw}` block marked as a counter-example "
                        f"({context.strip()[:120]!r}). Every ```sql block in a ticket runs, "
                        f"so take the example out of the fence — or remove the marker if it "
                        f"really is meant to execute."
                    )

    @classmethod
    def validate_csv_preload(cls, statements: List[str], allowed_tables: List[str]) -> None:
        """Validate run-time-generated PRE-LOAD SQL for a ticket that carries a CSV.

        Two rules, both enforced by REFUSING the whole ticket rather than by editing the
        model's plan. Dropping the offending statement and running the rest executes half
        a plan, which is worse than running none of it: a model that writes
        `INSERT INTO t_backup SELECT * FROM t; DELETE FROM t;` has written a backup-then-
        delete plan, and filtering the INSERT leaves the delete without its backup.

        1. Only DELETE/TRUNCATE — the CSV loader owns row insertion.
        2. Only the table(s) the CSV actually loads into — its DIRECT targets. This
           bound is syntactic, so it cannot see an `ON DELETE CASCADE` that carries the
           delete into child tables; the explicit-SQL path has the same property. The
           intent is a prose work
           instruction that routinely mentions other tables in passing (acceptance
           criteria, context), and a model asked to "tidy up related caches too" will
           happily emit `DELETE FROM address_cache` — a table the CSV never touches.
        """
        allowed = {t.lower() for t in allowed_tables}
        for info in cls.analyze(statements).statements:
            # `_TABLE_RE` reports ONE target table, but MySQL's multi-table delete
            # (`DELETE FROM a, b USING a JOIN b`) deletes from several — it parses as
            # just `a`, so naming the CSV's own table would smuggle a second table past
            # the allow-list. Require a plain single-target shape and refuse the rest;
            # a pre-load cleanup never needs a join.
            if not _SIMPLE_TARGET_RE.match(info.sql):
                raise DbOpsRejected(
                    f"Refusing generated pre-load SQL that is not a plain single-table "
                    f"statement: `{info.sql[:80]}`. Multi-table forms can delete from "
                    f"tables outside the CSV's own. Write it explicitly in a ```sql block "
                    f"if that is really intended."
                )
            # ⚠️ **오늘 이 검사는 도달 불가능하다 — 그래도 남긴다.** 바로 위
            # `_SIMPLE_TARGET_RE` 가 `DELETE FROM x` / `TRUNCATE [TABLE] x` 만 통과시키므로
            # 여기 오는 문장의 키워드는 이미 둘 중 하나다(변이 테스트로 확인: 이 블록을
            # 통째로 지워도 어떤 테스트도 깨지지 않는다).
            #
            # 지우지 않는 이유는 **정규식이 느슨해지는 날 이게 유일한 방어가 되기 때문**이다.
            # 규칙 자체는 CLAUDE.md 가 load-bearing 이라고 못박은 것이다("오직 DELETE/
            # TRUNCATE 만"). 즉 여기 빨간 줄이 안 서는 건 규칙이 약해서가 아니라 위에서
            # 이미 걸러서다 — 정규식을 고칠 때 이 주석을 먼저 읽을 것.
            if info.keyword not in {"DELETE", "TRUNCATE"}:
                raise DbOpsRejected(
                    f"Refusing generated pre-load SQL: only DELETE/TRUNCATE may prepare a "
                    f"CSV load, got `{info.keyword or info.sql[:40]}`. The CSV loader "
                    f"inserts the rows. Write the SQL explicitly in a ```sql block if this "
                    f"operation is really intended."
                )
            if not info.table or info.table.lower() not in allowed:
                raise DbOpsRejected(
                    f"Refusing generated pre-load SQL targeting `{info.table or '?'}`: the "
                    f"CSV loads into {sorted(allowed) or '(none)'}. Clearing a table the CSV "
                    f"does not repopulate would destroy data with nothing to restore it. "
                    f"Write it explicitly in a ```sql block if that is really intended."
                )

    @classmethod
    def analyze(cls, statements: List[str]) -> OpAnalysis:
        infos: List[StatementInfo] = []
        tables: List[str] = []
        for stmt in statements:
            kw_match = _LEADING_KW_RE.match(stmt)
            kw = kw_match.group(1).upper() if kw_match else ""
            table = None
            tbl_match = _TABLE_RE.match(stmt)
            if tbl_match:
                table = tbl_match.group(1)
                if table not in tables:
                    tables.append(table)
            infos.append(StatementInfo(
                sql=stmt, keyword=kw, table=table,
                destructive=kw in DESTRUCTIVE_KEYWORDS,
            ))
        return OpAnalysis(
            statements=infos,
            destructive=any(i.destructive for i in infos),
            referenced_tables=tables,
        )

    @staticmethod
    def _is_protected(table: str) -> bool:
        t = table.lower()
        return t in PROTECTED_TABLES or any(t.startswith(p) for p in PROTECTED_PREFIXES)

    @classmethod
    def check_guardrails(cls, analysis: OpAnalysis) -> None:
        """Validate the operation before any DB connection.

        Raises DbOpsError if there are no statements, if a schema-changing (DDL)
        statement is present (db_operation is DML-only), or if a destructive
        statement targets a protected table.
        """
        if not analysis.statements:
            raise DbOpsRejected("No executable SQL statements found in the ticket.")
        for info in analysis.statements:
            if info.keyword in DDL_KEYWORDS:
                raise DbOpsRejected(
                    f"Refusing schema change `{info.keyword}`"
                    f"{f' on `{info.table}`' if info.table else ''}: db_operation is DML-only. "
                    f"Make schema changes in the app's `lib/db.ts` ensureSchema() migrations "
                    f"(a normal ticket) so they apply on every deploy boot (dev AND prod) "
                    f"and stay in sync with code — doing them here would touch only the dev DB."
                )
            if info.destructive and info.table and cls._is_protected(info.table):
                raise DbOpsRejected(
                    f"Refusing destructive `{info.keyword}` on protected table "
                    f"`{info.table}` (protected: {sorted(PROTECTED_TABLES)} + prefixes {PROTECTED_PREFIXES})."
                )

    # ---- connection ---------------------------------------------------------------

    # 접속 타임아웃. aiomysql 기본값은 **무제한**이라, RDS 가 응답하지 않는 상황(보안그룹
    # 변경·네트워크 분리)에서 호출자가 영원히 매달린다. 이 커넥션은 티켓 프롬프트 조립
    # 안에서도 열리는데(schema_registry_service), 거기는 저장소 락 안이라 한 번 매달리면
    # 그 저장소의 티켓이 통째로 멈춘다. 실측 정상치는 8ms 이므로 10초면 충분히 넉넉하다.
    CONNECT_TIMEOUT_SECONDS = 10

    @classmethod
    async def _connect(cls, project_id: int):
        cfg = CDClient.ENV_CONFIG[cls.ENVIRONMENT]
        return await aiomysql.connect(
            host=cfg["DB_HOST"],
            port=int(cfg["DB_PORT"]),
            user=cfg["DB_USER"],
            password=cfg["DB_PASSWORD"],
            db=f"p{project_id}_db",
            autocommit=False,
            charset="utf8mb4",
            connect_timeout=cls.CONNECT_TIMEOUT_SECONDS,
        )

    @staticmethod
    async def _count(cur, table: str) -> Optional[int]:
        try:
            await cur.execute(f"SELECT COUNT(*) FROM `{table}`")
            row = await cur.fetchone()
            return int(row[0]) if row else None
        except Exception:  # noqa: BLE001 — table may not exist (e.g. after DROP)
            return None

    @staticmethod
    async def _unique_key_columns(cur, table: str) -> set:
        """Return the set of column names that participate in the table's PRIMARY
        KEY or any UNIQUE index (best-effort; empty set on any failure).

        These columns must be EXCLUDED from an `ON DUPLICATE KEY UPDATE` SET clause:
        updating a key column to `VALUES(col)` on a row matched via a *second*
        unique key moves that row's key, which can collide with another existing
        row and raise errno 1062 (the very "Duplicate entry" failure this upsert
        is meant to prevent). Non-key data columns are safe to refresh.
        """
        try:
            await cur.execute(
                "SELECT COLUMN_NAME FROM information_schema.statistics "
                "WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = %s AND NON_UNIQUE = 0",
                (table,),
            )
            return {r[0] for r in await cur.fetchall()}
        except Exception:  # noqa: BLE001 — introspection is best-effort
            return set()

    # ---- dry run / execute --------------------------------------------------------

    @classmethod
    async def dry_run(cls, project_id: int, analysis: OpAnalysis) -> Dict[str, Optional[int]]:
        """Return current row counts of all referenced tables WITHOUT mutating.

        For unconditional DELETE/TRUNCATE the current count is the number of rows
        the operation would remove.
        """
        cls.check_guardrails(analysis)
        conn = await cls._connect(project_id)
        try:
            async with conn.cursor() as cur:
                return {t: await cls._count(cur, t) for t in analysis.referenced_tables}
        finally:
            conn.close()

    @classmethod
    async def execute(cls, project_id: int, analysis: OpAnalysis) -> OpResult:
        """Run all statements in a single transaction (rollback on any error)."""
        cls.check_guardrails(analysis)
        conn = await cls._connect(project_id)
        try:
            async with conn.cursor() as cur:
                before = {t: await cls._count(cur, t) for t in analysis.referenced_tables}
                affected = 0
                try:
                    await conn.begin()
                    for info in analysis.statements:
                        await cur.execute(info.sql)
                        affected += cur.rowcount if cur.rowcount and cur.rowcount > 0 else 0
                    await conn.commit()
                except Exception as exc:
                    await conn.rollback()
                    logger.error("[DbOps] project=%s rolled back: %s", project_id, exc)
                    raise DbOpsError(f"Operation rolled back: {exc}") from exc
                after = {t: await cls._count(cur, t) for t in analysis.referenced_tables}
            logger.info(
                "[DbOps] project=%s executed %d statement(s), affected=%d, before=%s after=%s",
                project_id, len(analysis.statements), affected, before, after,
            )
            return OpResult(
                before=before, after=after,
                statements_run=len(analysis.statements), affected_rows=affected,
            )
        finally:
            conn.close()

    # ---- reporting ----------------------------------------------------------------

    _IDENT_RE = re.compile(r"^[A-Za-z0-9_]+$")

    @classmethod
    def _validate_identifier(cls, name: str) -> str:
        if not name or not cls._IDENT_RE.match(name):
            raise DbOpsRejected(f"Unsafe SQL identifier: {name!r}")
        return name

    # CSV/bulk imports of master/reference data are routinely re-run (re-uploaded
    # file, partially-applied prior run). A plain INSERT aborts the WHOLE chunk on
    # the first pre-existing row (MySQL errno 1062, "Duplicate entry"), rolling the
    # transaction back so even the new rows are lost — the same db_operation ticket
    # then re-runs and fails again, dragging the success rate down. Defaulting to an
    # idempotent upsert makes re-imports safe.
    ON_DUPLICATE_MODES = ("update", "ignore", "error")

    @classmethod
    async def bulk_insert(cls, project_id: int, table: str, columns: List[str],
                          rows: List[list], chunk_size: int = 500,
                          on_duplicate: str = "update") -> int:
        """Chunked, transactional INSERT of `rows` into dev `table` (handles large
        data by batching). `columns` are the table column names matching each row.

        `on_duplicate` controls how an existing-key collision (errno 1062) is handled
        so re-imports are idempotent instead of rolling the whole load back:
          - "update" (default): `ON DUPLICATE KEY UPDATE col=VALUES(col)` for the
            NON-key columns only — upsert that refreshes existing rows + inserts new
            ones (re-import-safe). Key columns (PRIMARY/UNIQUE) are excluded from the
            SET clause because updating a key on a row matched via a second unique
            index can move that key onto another row and itself raise errno 1062. If
            every inserted column is a key column (nothing to refresh), this degrades
            to `INSERT IGNORE`.
          - "ignore": `INSERT IGNORE` — keep existing rows, only add new ones.
          - "error": plain INSERT — fail (rollback) on any duplicate key.

        Last-resort 1062 safety net (modes "update"/"ignore"): `ON DUPLICATE KEY UPDATE`
        cannot resolve EVERY duplicate-key collision — e.g. an AUTO_INCREMENT primary
        key whose counter lags an explicitly-seeded row (a newly generated id collides
        with an existing one even though the supplied unique value is new), or a row
        matching two unique indexes at once. Because a 1062 is statement-level in InnoDB
        (the surrounding transaction stays usable), a chunk that still raises 1062 is
        retried as `INSERT IGNORE` so the conflicting rows are skipped instead of rolling
        the whole load back and FAILING the ticket (the recurring immune anomaly). Only
        "error" mode keeps the strict fail-on-duplicate behaviour.

        Returns the number of affected rows (insert=1, update=2 per MySQL semantics).
        Rolls back on any non-duplicate error."""
        cls._validate_identifier(table)
        for c in columns:
            cls._validate_identifier(c)
        if on_duplicate not in cls.ON_DUPLICATE_MODES:
            raise DbOpsRejected(
                f"Unknown on_duplicate mode {on_duplicate!r} (expected one of {cls.ON_DUPLICATE_MODES})."
            )
        if not rows:
            return 0
        conn = await cls._connect(project_id)
        try:
            collist = ", ".join(f"`{c}`" for c in columns)
            ph = "(" + ", ".join(["%s"] * len(columns)) + ")"
            # VALUES(col) is supported on both MySQL 5.7 and 8.0 (deprecated but
            # functional on 8.0.20+), so it stays portable across RDS versions.
            dup_clause = ""
            insert_kw = "INSERT IGNORE" if on_duplicate == "ignore" else "INSERT"
            if on_duplicate == "update":
                async with conn.cursor() as kcur:
                    key_cols = await cls._unique_key_columns(kcur, table)
                # Compare case-insensitively: the AI CSV→table column mapping may emit a
                # key column in different casing than information_schema returns (e.g.
                # "ID" vs "id"), which would otherwise leak the key into the SET clause,
                # move the key, and re-introduce the very 1062 this exclusion prevents.
                key_cols_lower = {k.lower() for k in key_cols}
                update_cols = [c for c in columns if c.lower() not in key_cols_lower]
                if update_cols:
                    dup_clause = " ON DUPLICATE KEY UPDATE " + ", ".join(
                        f"`{c}`=VALUES(`{c}`)" for c in update_cols
                    )
                else:
                    # Nothing safe to refresh (all inserted columns are keys) →
                    # skip conflicting rows entirely instead of risking a 1062.
                    insert_kw = "INSERT IGNORE"
            affected = 0
            ignore_fallbacks = 0  # chunks that 1062'd and were retried as INSERT IGNORE
            try:
                await conn.begin()
                async with conn.cursor() as cur:
                    for i in range(0, len(rows), chunk_size):
                        chunk = rows[i:i + chunk_size]
                        values_sql = ", ".join([ph] * len(chunk))
                        flat = [v for row in chunk for v in row]
                        try:
                            await cur.execute(
                                f"{insert_kw} INTO `{table}` ({collist}) VALUES {values_sql}{dup_clause}",
                                flat,
                            )
                        except Exception as dup:  # noqa: BLE001
                            # errno 1062 = duplicate key. ON DUPLICATE KEY UPDATE cannot
                            # resolve every 1062 (AUTO_INCREMENT PK colliding with a
                            # seeded id; a row matching two unique indexes). A 1062 is
                            # statement-level in InnoDB, so the txn is still usable —
                            # retry just this chunk as INSERT IGNORE to skip the
                            # conflicting row(s) rather than roll the whole load back and
                            # fail the ticket. Any other error propagates → full rollback.
                            errno = dup.args[0] if getattr(dup, "args", None) else None
                            if errno == 1062 and on_duplicate != "error":
                                logger.warning(
                                    "[DbOps] project=%s %s chunk hit 1062 (%s); retrying chunk as INSERT IGNORE",
                                    project_id, table, dup,
                                )
                                await cur.execute(
                                    f"INSERT IGNORE INTO `{table}` ({collist}) VALUES {values_sql}",
                                    flat,
                                )
                                ignore_fallbacks += 1
                            else:
                                raise
                        affected += cur.rowcount if cur.rowcount and cur.rowcount > 0 else 0
                await conn.commit()
            except Exception as exc:
                await conn.rollback()
                logger.error("[DbOps] project=%s CSV insert rolled back: %s", project_id, exc)
                raise DbOpsError(f"CSV insert rolled back: {exc}") from exc
            logger.info(
                "[DbOps] project=%s bulk_insert into %s: %d affected (chunk=%d, on_duplicate=%s, ignore_fallbacks=%d)",
                project_id, table, affected, chunk_size, on_duplicate, ignore_fallbacks,
            )
            return affected
        finally:
            conn.close()

    @classmethod
    async def nullable_columns(cls, project_id: int, table: str) -> set:
        """Names of `table`'s columns that accept NULL.

        Used to decide which empty CSV cells mean "no value" (→ NULL) rather than
        "the empty string". Restricted to nullable columns on purpose: blanket
        ''→NULL would break a NOT NULL column that legitimately stores ''.
        """
        cls._validate_identifier(table)
        conn = await cls._connect(project_id)
        try:
            async with conn.cursor() as cur:
                await cur.execute(
                    "SELECT COLUMN_NAME FROM information_schema.columns "
                    "WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = %s "
                    "AND IS_NULLABLE = 'YES'",
                    (table,),
                )
                return {r[0] for r in await cur.fetchall()}
        finally:
            conn.close()

    @classmethod
    async def get_schema_summary(cls, project_id: int, max_tables: int = 300) -> str:
        """Return a compact `table(col, col, ...)` summary of the project's dev DB,
        so SQL can be generated at execution time against the REAL schema."""
        conn = await cls._connect(project_id)
        try:
            async with conn.cursor() as cur:
                await cur.execute(
                    "SELECT TABLE_NAME, COLUMN_NAME, COLUMN_TYPE, IS_NULLABLE, "
                    "COLUMN_KEY, EXTRA, COLUMN_DEFAULT FROM information_schema.columns "
                    "WHERE TABLE_SCHEMA = DATABASE() ORDER BY TABLE_NAME, ORDINAL_POSITION"
                )
                rows = await cur.fetchall()
        finally:
            conn.close()
        cols: Dict[str, List[str]] = {}
        for tname, cname, ctype, nullable, ckey, extra, cdefault in rows:
            desc = f"{cname} {ctype}"
            if ckey == "PRI" and extra and "auto_increment" in extra:
                desc += " PK auto"
            elif nullable == "NO":
                desc += " NOT NULL"
            if cdefault is not None:
                desc += f" DEFAULT {str(cdefault)[:24]}"
            cols.setdefault(tname, []).append(desc)
        lines = [f"{t}({', '.join(c)})" for t, c in list(cols.items())[:max_tables]]
        return "\n".join(lines)

    @staticmethod
    def build_plan_summary(analysis: OpAnalysis, counts: Dict[str, Optional[int]]) -> str:
        lines = ["## DB 작업 계획 (dry-run)", ""]
        lines.append("- 대상: dev DB (`p{id}_db`) — 시스템단 직접 실행")
        lines.append(f"- 파괴적 작업: {'예' if analysis.destructive else '아니오'}")
        lines.append(f"- 실행 구문: {len(analysis.statements)}개")
        lines.append("")
        lines.append("### 실행 직전 영향 테이블 행수")
        for t in analysis.referenced_tables:
            c = counts.get(t)
            lines.append(f"- `{t}`: {'?' if c is None else c}건")
        return "\n".join(lines)

    @staticmethod
    def build_result_summary(result: OpResult) -> str:
        lines = ["## DB 작업 실행 완료", ""]
        lines.append(f"- 실행 구문: {result.statements_run}개")
        lines.append(f"- 영향 행수(affected): {result.affected_rows}")
        lines.append("")
        lines.append("### 테이블 전/후 행수")
        for t in result.before:
            b = result.before.get(t)
            a = result.after.get(t)
            lines.append(f"- `{t}`: {('?' if b is None else b)} → {('삭제됨' if a is None else a)}")
        return "\n".join(lines)


db_ops_service = DbOpsService()
