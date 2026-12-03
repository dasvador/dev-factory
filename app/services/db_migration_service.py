"""DB Migration Service — 프로젝트 DB의 테이블 단위 데이터 마이그레이션.

목적: 프로젝트 설정 화면의 "마이그레이션" 탭에서 아래 두 방향을 지원한다.
  1) **같은 프로젝트 dev → prod** (기존): dev(BETA RDS)의 테이블을 prod(PROD RDS)로 복사.
  2) **다른 프로젝트 dev → dev** (신규): 같은 repo를 공유하는 서로 다른 프로젝트끼리
     (예: alpha #70/#80/#82) dev DB의 같은 테이블을 복사. 둘 다 BETA RDS라 host는
     같고 DB name(`p{id}_db`)만 다르다. prod는 개입하지 않는다.

- **허용 방향 가드**: `(dev→prod, 같은 pid)` 또는 `(dev→dev, 다른 pid)` 만 허용.
  prod를 source로 쓰거나, dev→dev를 같은 pid로 하는 것은 거부.
- **UPSERT**: `INSERT ... ON DUPLICATE KEY UPDATE` — 같은 PK는 source 값으로 갱신,
  dest-only row는 보존. (scripts/copy_p83_beta_to_prod.py 와 동일한 방식.)
- 접속 크리덴셜/스키마는 DbOpsService 와 동일하게 `CDClient.ENV_CONFIG` + `p{id}_db`.
  차이점은 env(dev/prod)와 project_id를 인자로 받는다는 것뿐.
- 적재 중 FOREIGN_KEY_CHECKS=0 (세션 한정) 으로 FK 순서 문제를 회피.
- 스키마 드리프트 방어: dest에 없는 컬럼/테이블은 건너뛴다.

⚠️ prod RDS에 직접 쓸 수 있다. dev→dev 경로는 prod를 절대 건드리지 않는다.
호출부(API)에서 단일 테이블·명시적 트리거로만 노출하고, dev→dev는 두 프로젝트가
같은 repository_url을 공유하는지 재검증한 뒤에만 호출한다.
"""
from __future__ import annotations

import logging
import re
from typing import Dict, List, Optional

import aiomysql

from app.services.cd_client_service import CDClient

logger = logging.getLogger(__name__)

# 단방향 마이그레이션의 고정 방향
SOURCE_ENV = "dev"   # BETA RDS
DEST_ENV = "prod"    # PROD RDS

_BATCH = 500  # executemany 배치 크기
_IDENT_RE = re.compile(r"^[A-Za-z0-9_]+$")


class DbMigrationService:
    """dev → prod 테이블 단위 데이터 마이그레이션."""

    # ---- connection ---------------------------------------------------------------

    @staticmethod
    async def _connect(project_id: int, env: str):
        if env not in CDClient.ENV_CONFIG:
            raise ValueError(f"알 수 없는 환경: {env}")
        cfg = CDClient.ENV_CONFIG[env]
        return await aiomysql.connect(
            host=cfg["DB_HOST"],
            port=int(cfg["DB_PORT"]),
            user=cfg["DB_USER"],
            password=cfg["DB_PASSWORD"],
            db=f"p{project_id}_db",
            autocommit=False,
            charset="utf8mb4",
        )

    @staticmethod
    def _validate_identifier(name: str) -> str:
        if not name or not _IDENT_RE.match(name):
            raise ValueError(f"허용되지 않는 테이블명: {name!r}")
        return name

    # ---- listing ------------------------------------------------------------------

    @classmethod
    async def list_tables(cls, project_id: int, env: str) -> List[Dict[str, Optional[int]]]:
        """해당 env의 `p{id}_db` BASE TABLE 목록 + row 수.

        DB/스키마가 아직 없으면 빈 목록을 반환한다 (에러 아님).
        """
        try:
            conn = await cls._connect(project_id, env)
        except Exception as e:  # noqa: BLE001 — DB가 아직 없을 수 있음
            logger.info("[db-migration] %s 연결/DB 없음 (p%s_db): %s", env, project_id, e)
            return []
        try:
            async with conn.cursor() as cur:
                await cur.execute(
                    "SELECT table_name FROM information_schema.tables "
                    "WHERE table_schema = %s AND table_type = 'BASE TABLE' "
                    "ORDER BY table_name",
                    (f"p{project_id}_db",),
                )
                tables = [r[0] for r in await cur.fetchall()]
                out: List[Dict[str, Optional[int]]] = []
                for t in tables:
                    rows: Optional[int]
                    try:
                        await cur.execute(f"SELECT COUNT(*) FROM `{t}`")
                        row = await cur.fetchone()
                        rows = int(row[0]) if row else None
                    except Exception:  # noqa: BLE001
                        rows = None
                    out.append({"name": t, "rows": rows})
                return out
        finally:
            conn.close()

    # ---- introspection helpers ----------------------------------------------------

    @staticmethod
    async def _columns(cur, project_id: int, table: str) -> List[str]:
        await cur.execute(
            "SELECT column_name FROM information_schema.columns "
            "WHERE table_schema = %s AND table_name = %s ORDER BY ordinal_position",
            (f"p{project_id}_db", table),
        )
        return [r[0] for r in await cur.fetchall()]

    @staticmethod
    async def _unique_key_columns(cur, project_id: int, table: str) -> set:
        """PRIMARY/UNIQUE 인덱스에 참여하는 컬럼 집합.

        ON DUPLICATE KEY UPDATE 의 SET 절에서 제외해야 하는 컬럼(키 컬럼을
        VALUES(col)로 옮기면 다른 유니크키로 매칭된 row에서 1062 충돌 유발).
        """
        try:
            await cur.execute(
                "SELECT COLUMN_NAME FROM information_schema.statistics "
                "WHERE TABLE_SCHEMA = %s AND TABLE_NAME = %s AND NON_UNIQUE = 0",
                (f"p{project_id}_db", table),
            )
            return {r[0] for r in await cur.fetchall()}
        except Exception:  # noqa: BLE001
            return set()

    # ---- migrate ------------------------------------------------------------------

    @classmethod
    async def migrate_table(
        cls, project_id: int, table: str,
        source_env: str = SOURCE_ENV, dest_env: str = DEST_ENV,
        source_project_id: Optional[int] = None,
        dest_project_id: Optional[int] = None,
    ) -> Dict[str, object]:
        """`table` 데이터를 source → dest 로 UPSERT 복사.

        - 기본값(project_id만 전달): 같은 프로젝트 dev → prod.
        - source_project_id/dest_project_id 지정: 다른 프로젝트 dev → dev.

        Returns: {table, source_project_id, dest_project_id, source_rows,
                  dest_before, dest_after, affected, skipped_columns}
        Raises: ValueError (방향 위반/식별자/테이블 없음 등)
        """
        src_pid = source_project_id if source_project_id is not None else project_id
        dst_pid = dest_project_id if dest_project_id is not None else project_id

        # 방향 가드 — (dev→prod, 같은 pid) 또는 (dev→dev, 다른 pid) 만 허용
        is_dev_to_prod = (
            source_env == "dev" and dest_env == "prod" and src_pid == dst_pid
        )
        is_dev_to_dev = (
            source_env == "dev" and dest_env == "dev" and src_pid != dst_pid
        )
        if not (is_dev_to_prod or is_dev_to_dev):
            raise ValueError(
                "허용된 마이그레이션은 같은 프로젝트 dev → prod, 또는 "
                "다른 프로젝트 dev → dev 만 가능합니다."
            )
        table = cls._validate_identifier(table)

        src = await cls._connect(src_pid, source_env)
        try:
            dst = await cls._connect(dst_pid, dest_env)
        except Exception as e:  # noqa: BLE001
            src.close()
            raise ValueError(f"대상(p{dst_pid}_db/{dest_env}) DB 연결 실패: {e}") from e

        try:
            async with src.cursor() as scur, dst.cursor() as dcur:
                src_cols = await cls._columns(scur, src_pid, table)
                if not src_cols:
                    raise ValueError(f"출처(p{src_pid}_db)에 테이블이 없습니다: {table}")
                dst_cols = await cls._columns(dcur, dst_pid, table)
                if not dst_cols:
                    raise ValueError(
                        f"대상(p{dst_pid}_db)에 테이블이 없습니다: {table} "
                        "(대상 배포로 스키마가 먼저 생성돼야 합니다)"
                    )
                dst_set = set(dst_cols)
                cols = [c for c in src_cols if c in dst_set]
                skipped = [c for c in src_cols if c not in dst_set]
                if not cols:
                    raise ValueError(f"대상과 공통 컬럼이 없습니다: {table}")

                key_cols = await cls._unique_key_columns(dcur, dst_pid, table)
                upd_cols = [c for c in cols if c not in key_cols] or cols

                col_list = ", ".join(f"`{c}`" for c in cols)
                placeholders = ", ".join(["%s"] * len(cols))
                upd = ", ".join(f"`{c}`=VALUES(`{c}`)" for c in upd_cols)
                upsert_sql = (
                    f"INSERT INTO `{table}` ({col_list}) VALUES ({placeholders}) "
                    f"ON DUPLICATE KEY UPDATE {upd}"
                )

                # before counts
                await dcur.execute(f"SELECT COUNT(*) FROM `{table}`")
                dest_before = int((await dcur.fetchone())[0])

                # FK 체크 완화 (dest 세션 한정)
                await dcur.execute("SET SESSION FOREIGN_KEY_CHECKS = 0")

                # source 읽기 (배치 fetch)
                await scur.execute(f"SELECT {col_list} FROM `{table}`")
                source_rows = 0
                affected = 0
                while True:
                    batch = await scur.fetchmany(_BATCH)
                    if not batch:
                        break
                    source_rows += len(batch)
                    await dcur.executemany(upsert_sql, batch)
                    affected += dcur.rowcount

                await dcur.execute("SET SESSION FOREIGN_KEY_CHECKS = 1")
                await dcur.execute(f"SELECT COUNT(*) FROM `{table}`")
                dest_after = int((await dcur.fetchone())[0])

            await dst.commit()
            logger.info(
                "[db-migration] %s.%s p%s(%s)→p%s(%s): src=%s before=%s after=%s affected=%s",
                table, table, src_pid, source_env, dst_pid, dest_env,
                source_rows, dest_before, dest_after, affected,
            )
            return {
                "table": table,
                "source_project_id": src_pid,
                "dest_project_id": dst_pid,
                "source_rows": source_rows,
                "dest_before": dest_before,
                "dest_after": dest_after,
                "affected": affected,
                "skipped_columns": skipped,
            }
        except Exception:
            await dst.rollback()
            raise
        finally:
            src.close()
            dst.close()


db_migration_service = DbMigrationService()
