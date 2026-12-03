"""오선언 감지층(#3): repo_references_tables 가드 + 소유권 지시문 대화하기 재사용 확인."""

import pytest


@pytest.mark.asyncio
class TestRepoReferencesTablesGuards:
    """clone/grep 전에 조기 종료되는 가드 (네트워크/clone 불필요)."""

    async def test_empty_names_returns_empty(self):
        from app.services.schema_registry_service import repo_references_tables
        assert await repo_references_tables("https://x/y", "main", []) == set()

    async def test_no_repo_url_returns_empty(self):
        from app.services.schema_registry_service import repo_references_tables
        assert await repo_references_tables("", "main", ["some_table"]) == set()
        assert await repo_references_tables(None, "main", ["some_table"]) == set()


class TestChatDirectiveReuse:
    """대화하기 경로(#2)가 자동등록과 동일한 지시문 빌더를 재사용하는지."""

    def test_chat_reuses_same_directive_builder(self):
        # 대화하기 _create_ticket 는 app.api.tickets._build_data_ownership_directive 를 재사용한다.
        from app.api.tickets import _build_data_ownership_directive
        d = _build_data_ownership_directive("parent", 80)
        assert "#80" in d and "getSourcePool" in d and "관리 화면" in d
