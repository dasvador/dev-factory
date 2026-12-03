"""Stage 2: needs-source-table 파싱 + 부모 티켓 자동생성 가드 테스트 (#2521 대응)."""

import pytest
from types import SimpleNamespace

from app.services.source_table_request_service import (
    parse_needs_source_table,
    create_source_table_tickets,
)


class TestParseNeedsSourceTable:
    def test_single_valid_block(self):
        text = (
            "작업 완료.\n\n"
            '```needs-source-table\n'
            '{"table":"legal_commerce_documents","ddl":"CREATE TABLE IF NOT EXISTS legal_commerce_documents (id BIGINT)","render":true,"reason":"특상법 노출"}\n'
            '```\n'
        )
        reqs = parse_needs_source_table(text)
        assert len(reqs) == 1
        r = reqs[0]
        assert r["table"] == "legal_commerce_documents"
        assert "CREATE TABLE" in r["ddl"]
        assert r["render"] is True
        assert r["reason"] == "특상법 노출"

    def test_multiple_blocks_dedup_by_table(self):
        text = (
            '```needs-source-table\n{"table":"a","ddl":"X"}\n```\n'
            '```needs-source-table\n{"table":"b","ddl":"Y"}\n```\n'
            '```needs-source-table\n{"table":"a","ddl":"DUP"}\n```\n'
        )
        reqs = parse_needs_source_table(text)
        tables = sorted(r["table"] for r in reqs)
        assert tables == ["a", "b"]  # a 중복 제거
        a = next(r for r in reqs if r["table"] == "a")
        assert a["ddl"] == "X"  # 첫 등장 우선

    def test_invalid_json_and_missing_table_skipped(self):
        text = (
            '```needs-source-table\n{not json}\n```\n'
            '```needs-source-table\n{"ddl":"no table key"}\n```\n'
            '```needs-source-table\n{"table":"  "}\n```\n'
        )
        assert parse_needs_source_table(text) == []

    def test_no_block_returns_empty(self):
        assert parse_needs_source_table("그냥 평범한 작업 요약") == []
        assert parse_needs_source_table("") == []
        assert parse_needs_source_table(None) == []


class TestBuildSourceTicketDescription:
    """부모 [Source Schema] 티켓은 DB 테이블만 — 홈페이지 렌더는 범위 밖."""

    def test_render_flag_becomes_separate_ticket_note_not_task(self):
        from types import SimpleNamespace
        from app.services.source_table_request_service import _build_source_ticket_description

        admin_project = SimpleNamespace(id=81, name="admin")
        admin_ticket = SimpleNamespace(id=100, title="[Admin] 회사개요 관리")
        req = {"table": "company_profile", "ddl": "CREATE TABLE IF NOT EXISTS company_profile (id BIGINT)",
               "seed": "", "render": True, "reason": "홈페이지 노출"}

        desc = _build_source_ticket_description(admin_project, admin_ticket, req)
        assert "CREATE TABLE" in desc                 # 테이블 생성은 포함
        assert "별도 티켓" in desc                     # 노출은 별도 티켓이라는 안내
        assert "렌더링하라" not in desc                # 렌더링을 지시하지 않음
        assert "DB 테이블 생성" in desc                # 범위 = DB까지


@pytest.mark.asyncio
class TestCreateGuards:
    """DB를 건드리기 전에 조기 종료되는 가드들 (세션 불필요)."""

    async def test_chain_prevented_for_source_schema_ticket(self):
        admin_ticket = SimpleNamespace(id=1, title="[Source Schema] `x` 테이블 추가")
        admin_project = SimpleNamespace(id=81, name="admin", db_source_project_id=80)
        out = '```needs-source-table\n{"table":"x","ddl":"X"}\n```'
        assert await create_source_table_tickets(admin_ticket, admin_project, out) == []

    async def test_chain_prevented_for_admin_sync_ticket(self):
        admin_ticket = SimpleNamespace(id=1, title="[Admin Sync] #80 스키마 변경")
        admin_project = SimpleNamespace(id=81, name="admin", db_source_project_id=80)
        out = '```needs-source-table\n{"table":"x","ddl":"X"}\n```'
        assert await create_source_table_tickets(admin_ticket, admin_project, out) == []

    async def test_non_admin_project_returns_empty(self):
        admin_ticket = SimpleNamespace(id=1, title="일반 티켓")
        non_admin = SimpleNamespace(id=5, name="p", db_source_project_id=None)
        out = '```needs-source-table\n{"table":"x","ddl":"X"}\n```'
        assert await create_source_table_tickets(admin_ticket, non_admin, out) == []

    async def test_no_block_returns_empty_even_for_admin(self):
        admin_ticket = SimpleNamespace(id=1, title="일반 티켓")
        admin_project = SimpleNamespace(id=81, name="admin", db_source_project_id=80)
        assert await create_source_table_tickets(admin_ticket, admin_project, "블록 없음") == []
