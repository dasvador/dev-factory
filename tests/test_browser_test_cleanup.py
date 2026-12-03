"""브라우저 검수 종료 후 정리 단계가 실제 회원 계정/데이터를 지우는 버그(#1499) 회귀 테스트.

실사고 2건 (둘 다 dev DB, p70):
- 2026-08-10: leedw1977@naver.com 삭제.
- 2026-09-02: 16:17:33 검수 시작(스냅샷 users.MAX(id)=1134) → 16:19:34 사람 가입
  (users.id=1137) → 16:27:15 `id > 1134` 매칭으로 users/auth_tokens/care_managers/
  interviews 4행 삭제.

원인은 분류 규칙이 "테스트가 만든 행인가"가 아니라 "스냅샷보다 나중에 생겼나" 뿐이었던
것 — 종전 `_snapshot_table_ids`/`_cleanup_test_data`는 테이블당 정수 하나(MAX id)만
기록하고 `DELETE FROM t WHERE id > snapshot`으로 지웠다. 로그인 지시문이 가입을 금지하므로
(`_login_section`) 테스트가 만드는 행의 소유자는 반드시 사전 발급 E2E 계정이다 — 그래서
이 수정은 (1) 계정 테이블 자체를 스냅샷 대상에서 빼고 (2) 나머지 테이블은 소유자 컬럼이
있으면 `AND <owner> = <e2e 계정 id>`를 추가로 요구한다.
"""

from unittest.mock import AsyncMock, MagicMock

import logging

import pytest


import app.services.browser_test_service as browser_test_module
from app.services.browser_test_service import BrowserTestService


# ---------- fake aiomysql plumbing (db_ops_service 테스트 스타일 재사용) ----------

class _FakeCursorCM:
    def __init__(self, cur):
        self._cur = cur

    async def __aenter__(self):
        return self._cur

    async def __aexit__(self, *exc):
        return False


class _ScriptedCursor:
    """SQL 문자열의 특징적인 부분으로 분기하는 최소한의 가짜 커서.

    실제 introspection 쿼리 형태(정보스키마 2번 + 테이블당 조회)를 그대로 흉내내
    구현이 실제로 무엇을 쿼리하는지를 테스트가 검증하게 한다.
    """

    def __init__(self, id_tables, string_cols, account_matches, owner_col_rows,
                 max_ids, cleanup_ids):
        self.id_tables = id_tables
        self.string_cols = string_cols  # {table: [col, ...]}
        self.account_matches = account_matches  # {table: e2e_row_id}
        self.owner_col_rows = owner_col_rows  # [(table, col), ...]
        self.max_ids = max_ids  # {table: max_id}
        self.cleanup_ids = cleanup_ids  # {table: [id, ...]} returned for the scoped SELECT
        self.deleted = {}  # table -> tuple of ids actually deleted
        self.executed = []
        self._pending = []

    async def execute(self, sql, params=None):
        s = sql.strip()
        self.executed.append((s, params))
        if "COLUMN_NAME = 'id'" in s:
            self._pending = [(t,) for t in self.id_tables]
        elif "DATA_TYPE IN" in s:
            self._pending = [
                (t, c) for t, cols in self.string_cols.items() for c in cols
            ]
        elif s.startswith("SELECT id FROM `") and "LIMIT 1" in s:
            tbl = s.split("`")[1]
            match = self.account_matches.get(tbl)
            self._pending = [(match,)] if match is not None else []
        elif "COLUMN_NAME IN (" in s:
            self._pending = list(self.owner_col_rows)
        elif s.startswith("SELECT COALESCE(MAX(id)"):
            tbl = s.split("`")[1]
            self._pending = [(self.max_ids.get(tbl, 0),)]
        elif s.startswith("SELECT id FROM `") and "WHERE id >" in s:
            tbl = s.split("`")[1]
            self._pending = [(i,) for i in self.cleanup_ids.get(tbl, [])]
        elif s.startswith("DELETE FROM `"):
            tbl = s.split("`")[1]
            self.deleted[tbl] = tuple(params)
            self._pending = []
        else:
            self._pending = []

    async def fetchall(self):
        return list(self._pending)

    async def fetchone(self):
        return self._pending[0] if self._pending else None


def _fake_conn(cur):
    conn = MagicMock()
    conn.cursor = MagicMock(return_value=_FakeCursorCM(cur))
    conn.begin = AsyncMock()
    conn.commit = AsyncMock()
    conn.rollback = AsyncMock()
    conn.close = MagicMock()
    return conn


def _patch_connect(monkeypatch, cur):
    conn = _fake_conn(cur)

    async def _connect(project_id):
        return conn

    monkeypatch.setattr(
        "app.services.db_ops_service.DbOpsService._connect", _connect
    )
    return conn



# ---------- 1. 계정 테이블 배제 ----------

async def _run_snapshot(monkeypatch, id_tables, string_cols, account_matches,
                         owner_col_rows=(), max_ids=None, cred=("e2e@example.com", "pw")):
    if cred:
        monkeypatch.setattr(
            browser_test_module, "_load_test_credentials", lambda pid: cred
        )
    else:
        monkeypatch.setattr(
            browser_test_module, "_load_test_credentials", lambda pid: None
        )
    cur = _ScriptedCursor(
        id_tables=id_tables,
        string_cols=string_cols,
        account_matches=account_matches,
        owner_col_rows=list(owner_col_rows),
        max_ids=max_ids or {},
        cleanup_ids={},
    )
    _patch_connect(monkeypatch, cur)
    svc = BrowserTestService()
    result = await svc._snapshot_table_ids(70)
    return result, cur


@pytest.mark.asyncio
async def test_account_table_is_excluded_from_snapshot(monkeypatch):
    """이메일이 실제 DATA 로 매칭되는 테이블(users)은 max_ids 에 아예 없어야 한다."""
    result, _ = await _run_snapshot(
        monkeypatch,
        id_tables=["users", "auth_tokens"],
        string_cols={"users": ["email", "name"], "auth_tokens": ["token"]},
        account_matches={"users": 5},  # e2e 계정 자신의 id = 5
        max_ids={"auth_tokens": 900},
    )
    assert result is not None
    assert "users" not in result["max_ids"]
    assert result["account_ids"] == {"users": 5}


@pytest.mark.asyncio
async def test_account_table_detection_ignores_column_name_email(monkeypatch):
    """⚠️ 요구사항: `email` 컬럼 유무로 계정 테이블을 판별하지 말 것 — 값으로만 판별한다.

    `crm_send_log` 는 email 컬럼이 있지만 e2e 계정의 이메일이 그 안에 없다(다른 사람에게
    보낸 메일 로그) → 계정 테이블로 오판되면 안 된다. `care_managers` 는 email 컬럼이
    없지만 실제로 e2e 계정의 이메일을 담고 있다(사고 당사자) → 계정 테이블로 잡혀야 한다.
    """
    result, cur = await _run_snapshot(
        monkeypatch,
        id_tables=["crm_send_log", "care_managers"],
        string_cols={
            "crm_send_log": ["email", "subject"],
            "care_managers": ["contact_address", "name"],
        },
        account_matches={"care_managers": 7},  # crm_send_log 는 매칭 없음
        max_ids={"crm_send_log": 300},
    )
    assert "care_managers" not in result["max_ids"]
    assert "crm_send_log" in result["max_ids"]
    assert result["account_ids"] == {"care_managers": 7}


@pytest.mark.asyncio
async def test_no_credentials_means_no_account_table_excluded(monkeypatch):
    """자격 정보가 없으면 매칭 근거가 없다 — 아무 테이블도 배제하지 않는다(기존 동작 유지)."""
    result, _ = await _run_snapshot(
        monkeypatch,
        id_tables=["users"],
        string_cols={"users": ["email"]},
        account_matches={"users": 5},
        max_ids={"users": 1134},
        cred=None,
    )
    assert result["account_ids"] == {}
    assert result["max_ids"] == {"users": 1134}


# ---------- 2. 소유자 컬럼 스코프 ----------

@pytest.mark.asyncio
async def test_owner_column_is_detected_by_naming_convention(monkeypatch):
    result, _ = await _run_snapshot(
        monkeypatch,
        id_tables=["users", "auth_tokens"],
        string_cols={"users": ["email"], "auth_tokens": ["token"]},
        account_matches={"users": 5},
        owner_col_rows=[("auth_tokens", "user_id")],
        max_ids={"auth_tokens": 900},
    )
    assert result["owner_columns"] == {"auth_tokens": "user_id"}
    assert result["owner_account_table"] == {"auth_tokens": "users"}


@pytest.mark.asyncio
async def test_table_without_owner_column_keeps_time_based_rule(monkeypatch):
    """소유자 컬럼이 없는 테이블은 스냅샷에 max_id 와 텍스트 컬럼이 남는다 — 정리 때는
    `id > snapshot` 에 더해 이번 실행의 표지가 든 행만 지운다(아래 marker 테스트)."""
    result, _ = await _run_snapshot(
        monkeypatch,
        id_tables=["users", "crm_segments"],
        string_cols={"users": ["email"], "crm_segments": ["name"]},
        account_matches={"users": 5},
        owner_col_rows=[],  # crm_segments 는 소유자 컬럼 없음
        max_ids={"crm_segments": 40},
    )
    assert "crm_segments" not in result["owner_columns"]
    assert result["max_ids"]["crm_segments"] == 40


@pytest.mark.asyncio
async def test_cleanup_only_deletes_rows_owned_by_the_e2e_account(monkeypatch):
    """소유자가 다른(사람이 만든) 신규 행은, 소유자 컬럼이 있으면 지워지지 않는다."""
    cur = _ScriptedCursor(
        id_tables=[],
        string_cols={},
        account_matches={},
        owner_col_rows=[],
        max_ids={},
        cleanup_ids={"auth_tokens": [901]},  # 사람 행(1137)은 owner 불일치로 스코프에서 빠진다
    )
    _patch_connect(monkeypatch, cur)
    svc = BrowserTestService()
    snapshot = {
        "max_ids": {"auth_tokens": 900},
        "owner_columns": {"auth_tokens": "user_id"},
        "owner_account_table": {"auth_tokens": "users"},
        "account_ids": {"users": 5},
    }
    await svc._cleanup_test_data(70, snapshot)

    # WHERE 절에 owner 조건이 실제로 들어갔는지 확인 (id > 900 AND user_id = 5)
    select_calls = [
        (sql, params) for sql, params in cur.executed
        if sql.startswith("SELECT id FROM `auth_tokens`")
    ]
    assert len(select_calls) == 1
    sql, params = select_calls[0]
    assert "user_id" in sql and "id >" in sql
    assert params == (900, 5)
    assert cur.deleted["auth_tokens"] == (901,)


@pytest.mark.asyncio
async def test_owner_column_without_a_resolvable_account_id_is_skipped(monkeypatch):
    """owner 컬럼은 있는데 이번 판에 그 계정 id 를 모르면(자격정보 없음 등) 추측하지 않고 건너뛴다."""
    cur = _ScriptedCursor(
        id_tables=[], string_cols={}, account_matches={}, owner_col_rows=[],
        max_ids={}, cleanup_ids={"auth_tokens": [901]},
    )
    _patch_connect(monkeypatch, cur)
    svc = BrowserTestService()
    snapshot = {
        "max_ids": {"auth_tokens": 900},
        "owner_columns": {"auth_tokens": "user_id"},
        "owner_account_table": {"auth_tokens": "users"},
        "account_ids": {},  # 알 수 없음
    }
    await svc._cleanup_test_data(70, snapshot)

    assert not any(sql.startswith("SELECT id FROM `auth_tokens`") for sql, _ in cur.executed)
    assert "auth_tokens" not in cur.deleted


# ---------- 3. 09-02 사고 재현 ----------

@pytest.mark.asyncio
async def test_2026_09_02_incident_is_reproduced_and_survives(monkeypatch):
    """스냅샷 MAX(id)=1134, 창 안에 소유자가 다른 신규 계정 1137 과 그 자식 행 생성.

    수정 전에는 이 4행(users/auth_tokens/care_managers/interviews)이 전부 삭제됐다
    (실사고 로그: `cleaned up 4 E2E test row(s): {auth_tokens:1, care_managers:1,
    interviews:1, users:1}`). 수정 후에는 전부 살아남아야 한다.
    """
    e2e_account_id = 42  # e2e 테스트 계정 자신의 users.id (사람 계정 1137 과 다름)

    snap_cur = _ScriptedCursor(
        id_tables=["users", "auth_tokens", "care_managers", "interviews"],
        string_cols={
            "users": ["email", "name"],
            "care_managers": ["email"],
        },
        account_matches={"users": e2e_account_id},
        owner_col_rows=[
            ("auth_tokens", "user_id"),
            ("care_managers", "user_id"),
            ("interviews", "user_id"),
        ],
        max_ids={"auth_tokens": 1134, "care_managers": 1134, "interviews": 1134},
        cleanup_ids={},
    )
    _patch_connect(monkeypatch, snap_cur)
    monkeypatch.setattr(
        browser_test_module, "_load_test_credentials", lambda pid: ("e2e@example.com", "pw")
    )
    svc = BrowserTestService()
    snapshot = await svc._snapshot_table_ids(70)

    # users(사람 계정 1137 이 사는 곳)는 애초에 스냅샷 대상에서 빠진다.
    assert "users" not in snapshot["max_ids"]
    assert snapshot["account_ids"] == {"users": e2e_account_id}
    for tbl in ("auth_tokens", "care_managers", "interviews"):
        assert snapshot["owner_columns"][tbl] == "user_id"

    # 정리 단계: 사람이 만든 자식 행(소유자=1137)은 소유자 불일치라 cleanup_ids 에 없다
    # (실제 DB 라면 `WHERE id > 1134 AND user_id = 42` 매칭이 0건이라는 뜻).
    clean_cur = _ScriptedCursor(
        id_tables=[], string_cols={}, account_matches={}, owner_col_rows=[],
        max_ids={}, cleanup_ids={},  # 세 테이블 다 매칭 없음 = 아무것도 안 지워짐
    )
    _patch_connect(monkeypatch, clean_cur)
    await svc._cleanup_test_data(70, snapshot)

    assert clean_cur.deleted == {}
    for tbl in ("auth_tokens", "care_managers", "interviews"):
        select_calls = [
            (sql, params) for sql, params in clean_cur.executed
            if sql.startswith(f"SELECT id FROM `{tbl}`")
        ]
        assert len(select_calls) == 1
        sql, params = select_calls[0]
        assert params == (1134, e2e_account_id)


# ---------- 4. 삭제 전 id 로그 ----------

@pytest.mark.asyncio
async def test_deleted_row_ids_are_logged_before_deletion(monkeypatch, caplog):
    cur = _ScriptedCursor(
        id_tables=[], string_cols={}, account_matches={}, owner_col_rows=[],
        max_ids={}, cleanup_ids={"elderly_persons": [501, 502]},
    )
    _patch_connect(monkeypatch, cur)
    svc = BrowserTestService()
    snapshot = {
        "max_ids": {"elderly_persons": 500},
        "owner_columns": {},
        "owner_account_table": {},
        "account_ids": {},
        "text_columns": {"elderly_persons": ["name"]},
        "marker": "e2eabc123",
    }
    with caplog.at_level(logging.INFO, logger="app.services.browser_test_service"):
        await svc._cleanup_test_data(70, snapshot)

    msg = "\n".join(r.getMessage() for r in caplog.records)
    assert "elderly_persons" in msg
    assert "501" in msg and "502" in msg
    assert cur.deleted["elderly_persons"] == (501, 502)


# ---------- 5. 소유자 컬럼 후보 함수 ----------

def test_owner_column_candidates_for_users():
    assert BrowserTestService._owner_column_candidates("users") == ["user_id"]


def test_owner_column_candidates_for_admin_users():
    candidates = BrowserTestService._owner_column_candidates("admin_users")
    assert "admin_user_id" in candidates
    assert "admin_id" in candidates
    assert "user_id" in candidates


def test_owner_column_candidates_for_non_user_account_table():
    """계정 테이블 이름에 'user' 가 없으면 일반 `user_id` 폴백을 추가하지 않는다."""
    candidates = BrowserTestService._owner_column_candidates("members")
    assert candidates == ["member_id"]


# ---------- 6. 실행 표지 — 소유자 컬럼이 없는 테이블 (2026-10-09) ----------

def _no_owner_snapshot(marker="e2eabc123", cols=("content",)):
    return {"max_ids": {"memos": 0}, "owner_columns": {}, "owner_account_table": {}, "account_ids": {},
            "text_columns": {"memos": list(cols)}, "marker": marker}


@pytest.mark.asyncio
async def test_without_an_owner_column_only_rows_carrying_the_marker_go(monkeypatch):
    """실측(2026-10-09): 검수 중 사람이 넣은 메모가 `id > snapshot` 으로 함께 지워졌다."""
    cur = _ScriptedCursor(id_tables=[], string_cols={}, account_matches={}, owner_col_rows=[],
                          max_ids={}, cleanup_ids={"memos": [2, 3]})
    _patch_connect(monkeypatch, cur)
    await BrowserTestService()._cleanup_test_data(1, _no_owner_snapshot(cols=("content", "title")))
    select = next((sql, p) for sql, p in cur.executed if sql.startswith("SELECT id FROM `memos`"))
    assert "`content` LIKE %s OR `title` LIKE %s" in select[0]
    assert select[1] == (0, "%e2eabc123%", "%e2eabc123%")
    assert cur.deleted["memos"] == (2, 3)


@pytest.mark.asyncio
@pytest.mark.parametrize("marker, cols, why", [(None, ("content",), "no marker"), ("e2eabc123", (), "no text column")])
async def test_without_a_marker_or_text_column_nothing_is_deleted(monkeypatch, caplog, marker, cols, why):
    cur = _ScriptedCursor(id_tables=[], string_cols={}, account_matches={}, owner_col_rows=[],
                          max_ids={}, cleanup_ids={"memos": [1, 2, 3]})
    _patch_connect(monkeypatch, cur)
    with caplog.at_level(logging.INFO, logger="app.services.browser_test_service"):
        await BrowserTestService()._cleanup_test_data(1, _no_owner_snapshot(marker, cols))
    assert "memos" not in cur.deleted
    assert why in caplog.text


@pytest.mark.asyncio
async def test_the_snapshot_records_each_tables_text_columns(monkeypatch):
    cur = _ScriptedCursor(id_tables=["memos"], string_cols={"memos": ["content"]}, account_matches={},
                          owner_col_rows=[], max_ids={"memos": 7}, cleanup_ids={})
    _patch_connect(monkeypatch, cur)
    snap = await BrowserTestService()._snapshot_table_ids(1)
    assert snap["text_columns"] == {"memos": ["content"]} and snap["max_ids"] == {"memos": 7}


def test_the_prompt_asks_for_the_marker_and_the_run_records_it():
    from app.services import browser_test_service as bts
    m = bts.new_data_marker()
    assert m.startswith("e2e") and len(m) == 9 and m != bts.new_data_marker()
    section = bts.data_marker_section(m)
    assert m in section and "MANDATORY" in section
    import inspect
    src = inspect.getsource(bts.BrowserTestService)
    assert "data_marker_section(data_marker)" in src and 'cleanup_snapshot["marker"] = data_marker' in src
