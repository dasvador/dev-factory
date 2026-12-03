"""Tests for Next.js migration ticket creation.

핵심 계약:
- 자동 생성은 allow-list 스택에만. 그 외는 사유만 남기고 티켓을 만들지 않는다.
- 중복/규모 가드가 자동 생성을 막는다 (수동 force는 allow-list·규모를 무시하되 중복은 유지).
- 실패해도 예외를 던지지 않는다 (인테이크를 되돌리지 않기 위해).
"""

import json
from unittest.mock import AsyncMock

import pytest

from app.services import migration_ticket_service as mts
from app.services import stack_detector as sd

import sys

# Windows 에서만 실패하는 테스트에 붙인다. 팩토리는 리눅스에서 돌고, 이 실패들은
# `/bin/bash` 없음 · POSIX `ioctl` · 파일명 인코딩 같은 **플랫폼 아티팩트**다.
# ⚠️ 이걸 명시하지 않으면 "상시 빨간 기준선"이 되고, 그 안에 진짜 회귀가 숨는다 —
# 실제로 PR #201 에서 진짜 실패 4건 + 계약 감시 1건이 몇 주간 그렇게 묻혀 있었다.
_WIN_SKIP = "리눅스에서만 유효 — 팩토리는 리눅스에서 돈다 (PR #201 에서 플랫폼 분리 확인)"


@pytest.fixture
def flask_repo(tmp_path):
    """requirements.txt 없는 소형 Flask 앱 (household-ledger 실제 형태)."""
    (tmp_path / ".gitignore").write_text("data.json\n__pycache__/\n")
    (tmp_path / "app.py").write_text(
        "import os\nfrom flask import Flask, jsonify\napp = Flask(__name__)\n"
    )
    static = tmp_path / "static"
    static.mkdir()
    (static / "index.html").write_text("<html></html>")
    return str(tmp_path)


@pytest.fixture
def no_open_ticket(monkeypatch):
    monkeypatch.setattr(mts, "has_open_migration_ticket", AsyncMock(return_value=False))


@pytest.fixture
def captured_ticket(monkeypatch):
    """DB 대신 생성 인자를 잡아두는 세션 목."""
    box = {}

    class _Session:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        def add(self, obj):
            box["ticket"] = obj
            obj.id = 4242

        async def commit(self):
            return None

    monkeypatch.setattr(mts, "async_session_maker", lambda: _Session())
    return box


class TestTitleAndDescription:
    def test_title_includes_framework(self, flask_repo):
        title = mts.build_title(flask_repo, sd.STACK_PYTHON)
        assert title.startswith("[Migration]")
        assert "Python(Flask)" in title
        assert "Next.js" in title

    def test_description_has_common_and_stack_guide(self, flask_repo):
        d = mts.build_description(flask_repo, sd.STACK_PYTHON)
        assert "Next.js 전체 이관 지침" in d          # 공통 가이드
        assert "Python → Next.js 이관 보충" in d      # 스택별 보충 가이드

    def test_description_lists_delete_targets(self, flask_repo):
        """구 스택 파일 삭제는 이 기능의 핵심 규칙 — 설명에 반드시 실려야 한다."""
        d = mts.build_description(flask_repo, sd.STACK_PYTHON)
        assert "삭제 대상 빌드 마커" in d
        assert "requirements.txt" in d

    @pytest.mark.skipif(sys.platform == "win32", reason=_WIN_SKIP)
    def test_description_includes_repo_inventory(self, flask_repo):
        d = mts.build_description(flask_repo, sd.STACK_PYTHON)
        assert "app.py" in d
        assert "static/index.html" in d

    def test_description_defers_to_web_dev_guide(self, flask_repo):
        """Next.js 표준을 복제하면 두 문서가 갈라진다 — 참조만 해야 한다."""
        d = mts.build_description(flask_repo, sd.STACK_PYTHON)
        assert "web_dev_guide.md" in d

    def test_description_carries_nonnegotiable_checklist(self, flask_repo):
        """가이드 원문은 AI에게 **요약본으로만** 도달한다 (팩토리가 읽어서 요약 후 주입).

        따라서 "web_dev_guide.md를 따르라"는 문장만으로는, 요약이 특정 규칙을 떨어뜨렸을 때
        AI에게 남는 근거가 없다. 코드 예시는 복제하지 않되 **규칙 이름만은** 이관 지침에
        직접 실어 안전망을 만든다.
        """
        d = mts.build_description(flask_repo, sd.STACK_PYTHON)
        for rule in ("await initDb()", "ensureSchema()", "/api/health", "src/test/"):
            assert rule in d, f"양보 불가 규칙 누락: {rule}"

    def test_missing_stack_guide_is_not_fatal(self, tmp_path):
        """보충 가이드가 없는 스택(ruby 등)도 공통 가이드만으로 설명이 만들어진다."""
        (tmp_path / "Gemfile").write_text("gem 'rails'")
        d = mts.build_description(str(tmp_path), sd.STACK_RUBY)
        assert "Next.js 전체 이관 지침" in d
        assert "Gemfile" in d

    def test_java_guide_covers_both_persistence_styles(self, tmp_path):
        """java 저장소는 JPA와 MyBatis 두 형태로 오고, **이관 접근이 반대다**.

        JPA는 스키마가 `@Entity`에 선언적으로 있고 쿼리는 메서드명 규약뿐이라 SQL을 새로
        지어야 한다. MyBatis는 SQL이 Mapper에 완성형으로 있는 대신 **스키마가 저장소에 없을
        수 있다**. 방식을 먼저 판별하지 않으면 AI가 한쪽 접근을 다른 쪽에 적용한다.
        """
        (tmp_path / "pom.xml").write_text("<project/>")
        d = mts.build_description(str(tmp_path), sd.STACK_JAVA)
        assert "Java → Next.js 이관 보충" in d
        for token in ("@Entity", "Mapper.xml", "<if", "<foreach"):
            assert token in d, f"영속성 방식 판별 근거 누락: {token}"

    def test_java_guide_keeps_conditional_update_concurrency(self, tmp_path):
        """조건부 단일 UPDATE를 SELECT 후 UPDATE로 바꾸면 동시 출고에서 재고가 음수가 된다.
        실측 저장소(inventory-mybatis)가 정확히 그 형태였다."""
        (tmp_path / "pom.xml").write_text("<project/>")
        d = mts.build_description(str(tmp_path), sd.STACK_JAVA)
        assert "SELECT-후-UPDATE" in d or "SELECT`로 확인한 뒤" in d


class TestGuards:
    @pytest.mark.asyncio
    async def test_non_allowlisted_stack_is_skipped(self, tmp_path, no_open_ticket):
        """allow-list 밖 스택은 자동 생성하지 않는다 — 수동 트리거는 가능.

        ruby/go 를 실측 후 열었으므로(2026-07-22), 이제 남은 예시는 node 다.
        """
        (tmp_path / "package.json").write_text('{"dependencies":{"express":"^4"}}')
        ticket_id, why = await mts.create_migration_ticket(1, str(tmp_path), sd.STACK_NODE)
        assert ticket_id is None
        assert "자동 이관 대상이 아닙니다" in why

    @pytest.mark.asyncio
    async def test_duplicate_open_ticket_is_skipped(self, flask_repo, monkeypatch):
        monkeypatch.setattr(mts, "has_open_migration_ticket", AsyncMock(return_value=True))
        ticket_id, why = await mts.create_migration_ticket(1, flask_repo, sd.STACK_PYTHON)
        assert ticket_id is None
        assert "이미 열린" in why

    @pytest.mark.asyncio
    async def test_oversized_repo_is_skipped(self, flask_repo, no_open_ticket, monkeypatch):
        monkeypatch.setattr(sd, "count_source_files", lambda d, s: mts.MAX_SOURCE_FILES + 1)
        ticket_id, why = await mts.create_migration_ticket(1, flask_repo, sd.STACK_PYTHON)
        assert ticket_id is None
        assert "상한" in why

    @pytest.mark.asyncio
    async def test_force_overrides_allowlist_and_size(self, tmp_path, no_open_ticket, captured_ticket, monkeypatch):
        """수동 트리거는 allow-list와 규모 가드를 무시한다 (아직 안 연 스택도 진행 가능)."""
        (tmp_path / "Gemfile").write_text("gem 'rails'")
        monkeypatch.setattr(sd, "count_source_files", lambda d, s: mts.MAX_SOURCE_FILES + 999)
        ticket_id, why = await mts.create_migration_ticket(1, str(tmp_path), sd.STACK_RUBY, force=True)
        assert ticket_id == 4242
        assert "Ruby(Rails)" in captured_ticket["ticket"].title

    @pytest.mark.asyncio
    async def test_force_still_respects_duplicate_guard(self, flask_repo, monkeypatch):
        monkeypatch.setattr(mts, "has_open_migration_ticket", AsyncMock(return_value=True))
        ticket_id, _ = await mts.create_migration_ticket(1, flask_repo, sd.STACK_PYTHON, force=True)
        assert ticket_id is None


class TestCreation:
    @pytest.mark.asyncio
    async def test_creates_registered_spec_ticket_with_opus(self, flask_repo, no_open_ticket, captured_ticket):
        from app.models.ticket import TicketCategory, TicketStatus

        ticket_id, why = await mts.create_migration_ticket(7, flask_repo, sd.STACK_PYTHON)
        t = captured_ticket["ticket"]
        assert ticket_id == 4242 and "#4242" in why
        assert t.project_id == 7
        assert t.category == TicketCategory.SPEC
        assert t.status == TicketStatus.REGISTERED
        assert t.recommended_model == "opus"
        assert t.title.startswith("[Migration]")

    @pytest.mark.asyncio
    async def test_db_failure_is_swallowed(self, flask_repo, no_open_ticket, monkeypatch):
        def _boom():
            raise RuntimeError("db down")

        monkeypatch.setattr(mts, "async_session_maker", _boom)
        ticket_id, why = await mts.create_migration_ticket(1, flask_repo, sd.STACK_PYTHON)
        assert ticket_id is None
        assert "실패" in why


class TestStackExtensibility:
    """java(SpringBoot)/php(Laravel) 확장이 상수 한 줄로 끝나는지 — 설계 회귀 방지."""

    def test_adding_stack_to_allowlist_is_sufficient(self, tmp_path, monkeypatch):
        (tmp_path / "pom.xml").write_text("<project>spring-boot-starter-web</project>")
        monkeypatch.setattr(mts, "AUTO_MIGRATE_STACKS", {sd.STACK_PYTHON, sd.STACK_JAVA})
        # allow-list만 넓히면 제목/설명/삭제대상이 레지스트리에서 자동 파생된다
        assert "Java(Spring)" in mts.build_title(str(tmp_path), sd.STACK_JAVA)
        d = mts.build_description(str(tmp_path), sd.STACK_JAVA)
        assert "gradlew" in d and "mvnw" in d

    def test_delete_targets_come_from_registry(self):
        for stack, expected in (
            (sd.STACK_PYTHON, "requirements.txt"),
            (sd.STACK_JAVA, "pom.xml"),
            (sd.STACK_PHP, "composer.json"),
            (sd.STACK_RUBY, "Gemfile"),
        ):
            assert expected in sd.build_markers(stack)


class TestAutoMigrateScope:
    """자동 대상 범위 — 실측으로 검증한 스택만 연다는 원칙을 고정한다.

    각 스택은 실제 저장소로 이관을 완주시켜 본 뒤에 열었다:
      python → household-ledger(Flask),      java → book-loan-service(Spring/JPA),
      php    → meeting-room-booking(Laravel),
      ruby   → subscription-rails(Rails 7.1), go → coupon-go(gorilla/mux)
    """

    def test_verified_stacks_are_enabled(self):
        assert mts.AUTO_MIGRATE_STACKS == {
            sd.STACK_PYTHON, sd.STACK_JAVA, sd.STACK_PHP, sd.STACK_RUBY, sd.STACK_GO,
        }

    @pytest.mark.parametrize("stack", [sd.STACK_NODE])
    def test_unverified_stacks_stay_manual(self, stack):
        """실측하지 않은 스택은 자동으로 열지 않는다 — 수동 버튼은 남아 있다."""
        assert stack not in mts.AUTO_MIGRATE_STACKS

    @pytest.mark.parametrize("stack", [sd.STACK_NEXTJS, sd.STACK_FLUTTER,
                                       sd.STACK_REACT_NATIVE, sd.STACK_STATIC, sd.STACK_UNKNOWN])
    def test_non_migration_targets_never_auto(self, stack):
        """Next.js는 이관 대상이 아니고, 모바일/정적/판별불가도 자동 대상이 아니다."""
        assert stack not in mts.AUTO_MIGRATE_STACKS

    @pytest.mark.parametrize("stack,expected", [
        (sd.STACK_JAVA, "pom.xml"),
        (sd.STACK_PHP, "composer.json"),
    ])
    def test_newly_enabled_stacks_have_delete_targets(self, tmp_path, stack, expected):
        """자동으로 열린 스택은 삭제 대상 목록이 반드시 있어야 한다 — 없으면 두 스택
        마커가 공존해 Nixpacks가 provider를 잘못 고른다."""
        assert expected in sd.build_markers(stack)


class TestUnsupportedStackHandling:
    """스택/프레임워크를 못 짚었을 때의 처리.

    이관은 opus 로 길게 도는 작업이라, 근거가 없는 채로 조용히 진행시키면 비용만 쓰고
    쓸모없는 결과가 나온다. 두 경우를 구분한다:

      (a) 스택 자체를 모름(Rust 등 STACK_SPECS 에 없는 언어) → 티켓을 **만들지 않는다**.
          build_markers·source_extensions 가 비어 있어 삭제 대상 0건 + 인벤토리 0건이 되고,
          제목마저 "[Migration] 판별 불가 → Next.js 전체 이관"이 된다. 구 스택 파일이 남으면
          Nixpacks 가 provider 를 잘못 고른다.
      (b) 스택은 알지만 프레임워크를 모름 → 진행하되 **모른다는 사실을 티켓에 적는다**.
          라우팅·설정·ORM 규약이 프레임워크마다 달라, 스택만 적어두면 AI 가 추측으로 옮긴다.
    """

    @pytest.fixture()
    def rust_repo(self, tmp_path):
        (tmp_path / "Cargo.toml").write_text('[package]\nname = "x"\n\n[dependencies]\naxum = "0.7"\n')
        src = tmp_path / "src"
        src.mkdir()
        (src / "main.rs").write_text("fn main() {}\n")
        return str(tmp_path)

    def test_rust_is_detected_as_unknown(self, rust_repo):
        assert sd.detect_stack(rust_repo) == sd.STACK_UNKNOWN

    @pytest.mark.asyncio
    async def test_unknown_stack_is_refused_even_with_force(self, rust_repo, no_open_ticket):
        """force 는 'allow-list 무시'지 '스택 없이 진행'이 아니다."""
        ticket_id, why = await mts.create_migration_ticket(1, rust_repo, sd.STACK_UNKNOWN, force=True)
        assert ticket_id is None
        assert "판별하지 못했습니다" in why
        assert "STACK_SPECS" in why, "다음 수단(스택 추가)을 알려야 한다"

    @pytest.mark.asyncio
    async def test_unknown_stack_is_refused_automatically(self, rust_repo, no_open_ticket):
        ticket_id, _ = await mts.create_migration_ticket(1, rust_repo, sd.STACK_UNKNOWN)
        assert ticket_id is None

    def test_known_stack_unknown_framework_warns_in_description(self, tmp_path):
        """python 인 것은 알지만 flask/django/fastapi 어느 것도 아닌 경우."""
        (tmp_path / "requirements.txt").write_text("requests==2.32.0\n")
        pkg = tmp_path / "svc"
        pkg.mkdir()
        (pkg / "handler.py").write_text("def handle():\n    return 1\n")

        assert sd.detect_framework(str(tmp_path), sd.STACK_PYTHON) == sd.STACK_UNKNOWN
        d = mts.build_description(str(tmp_path), sd.STACK_PYTHON)
        assert "프레임워크는 판별하지 못했다" in d
        assert "추측해서 옮기지 말 것" in d

    def test_known_framework_does_not_warn(self, flask_repo):
        """판별된 경우에는 불필요한 경고를 넣지 않는다."""
        d = mts.build_description(flask_repo, sd.STACK_PYTHON)
        assert "프레임워크는 판별하지 못했다" not in d
