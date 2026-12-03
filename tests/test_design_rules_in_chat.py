"""대화하기에 디자인 규율을 2단으로 주입하는 배선 테스트.

**왜 2단인가** (실측): 채팅 시스템 컨텍스트는 10~11KB 인데 디자인 규율 전체가 10KB 라,
매 턴 통째로 넣으면 **두 배**가 된다. 채팅은 티켓과 달리 매 턴 왕복하는 대화형이라 그 비용이
응답 지연과 rate limit 으로 바로 돌아온다. 그래서

    항상        토큰 + 우선순위 조항 (2.6KB)
    디자인 대화  + 정량 상한 11개 · 판단형 원칙 22개 (7.2KB)

키워드가 새도 손실은 작다 — 토큰은 이미 들어가 있고, 초안이 티켓이 되면 실행 단계에서 전체
규율이 다시 걸린다.
"""

from types import SimpleNamespace

import pytest

from app.services import conversation_service as cs
from app.services import design_rules_service as svc

TOKENS_CSS = ":root {\n  --accent: #226E75;\n  --s-4: 16px;\n}\n"


# --------------------------------------------------------------------------
# 키워드 게이트 (AI 호출 0)
# --------------------------------------------------------------------------


@pytest.mark.parametrize("text", [
    "메인 색이 뭐야?",
    "버튼 스타일 알려줘",
    "카드 여백을 좀 넓히고 싶은데",
    "이 화면 레이아웃 바꿔줘",
    "폰트가 이상해요",
    "border-radius 는 몇이야",
    "#FFD400 써도 돼?",
    "모바일에서 깨져요",
    # 실측(대화 8)으로 샜던 것 — `파비콘` 은 `아이콘` 을 포함하지 않는다
    "이 이미지로 파비콘 적용해줘. 사이즈는 알아서 맞춰서 줄여서 사용해",
    "로고 좀 바꿔줘",
    "OG 이미지 넣어줘",
    "스크린샷 보고 만들어줘",
])
def test_design_talk_is_detected(text):
    assert svc.looks_design_related(text)


@pytest.mark.parametrize("text", [
    "이 프로젝트 테이블 구조 알려줘",
    "로그인 로직 어디 있어?",
    "어제 완료된 티켓 뭐 있어",
    "동기화가 왜 실패했지",
    "",
    None,
])
def test_non_design_talk_is_not_detected(text):
    assert not svc.looks_design_related(text)


# --------------------------------------------------------------------------
# 섹션 조립 — include_rules / context / css_text
# --------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_tokens_only_tier_omits_the_caps(tmp_path):
    (tmp_path / "src/app").mkdir(parents=True)
    (tmp_path / "src/app/globals.css").write_text(TOKENS_CSS, encoding="utf-8")

    section = await svc.build_design_rules_section(
        "web", str(tmp_path), include_rules=False, context="chat")

    assert "--accent: #226E75" in section, "토큰은 항상 들어간다"
    assert "letter-spacing" not in section, "정량 상한은 빠져야 한다"
    assert "판단형 원칙" not in section
    assert len(section) < 4000, f"1단은 작아야 한다 (실제 {len(section)})"


@pytest.mark.asyncio
async def test_chat_context_uses_chat_wording(tmp_path):
    """채팅은 코드를 쓰지 않는다 — '이 티켓이 UI를 건드리면' 은 맞지 않는 문장이다."""
    section = await svc.build_design_rules_section(
        "web", str(tmp_path), include_rules=False, context="chat")

    assert "이 티켓이 UI를 건드리지 않으면" not in section
    assert "추측하지 말고 아래 토큰에서" in section
    assert "그 파일을 티켓에 첨부" in section, "원본이 있으면 첨부하도록 안내해야 한다"


@pytest.mark.asyncio
async def test_ticket_context_is_unchanged_by_default(tmp_path):
    """기본 인자는 종전 그대로 — 티켓 경로가 흔들리면 안 된다."""
    section = await svc.build_design_rules_section("web", str(tmp_path))

    assert "이 티켓이 UI를 건드리지 않으면" in section
    assert "letter-spacing" in section
    assert "판단형 원칙" in section


@pytest.mark.asyncio
async def test_css_text_is_used_when_there_is_no_clone():
    """lightweight 모드 — 클론 없이 gh api 로 받아온 CSS 로 토큰을 만든다."""
    section = await svc.build_design_rules_section(
        "web", None, css_text=TOKENS_CSS, css_label="src/app/globals.css",
        include_rules=False, context="chat")

    assert "--accent: #226E75" in section
    assert "src/app/globals.css" in section, "출처를 밝혀야 사용자가 확인할 수 있다"


@pytest.mark.asyncio
async def test_css_text_without_tokens_falls_back():
    section = await svc.build_design_rules_section(
        "web", None, css_text="body { margin: 0 }", css_label="src/app/globals.css",
        include_rules=False, context="chat")

    assert "찾지 못했다" in section
    assert "발명하지 말고" in section


# --------------------------------------------------------------------------
# 대화하기 배선
#
# `_build_system_context` 는 DB(프로젝트·최근 티켓)와 gh·라이브 DB 스키마를 탄다.
# 여기서 보려는 건 그게 아니라 **디자인 절을 어떤 인자로 부르는가** 이므로 전부 스텁한다.
# --------------------------------------------------------------------------


class _Scalars:
    def __init__(self, rows): self._rows = rows
    def first(self): return self._rows[0] if self._rows else None
    def all(self): return self._rows


class _Result:
    def __init__(self, rows): self._rows = rows
    def scalars(self): return _Scalars(self._rows)


class _FakeSession:
    """1번째 execute = 프로젝트, 2번째 = 최근 티켓."""
    def __init__(self, project): self._project, self._n = project, 0
    async def __aenter__(self): return self
    async def __aexit__(self, *exc): return False
    async def execute(self, _stmt):
        self._n += 1
        return _Result([self._project] if self._n == 1 else [])


class _StubProject:
    id, name = 7, "테스트프로젝트"
    db_source_project_id = None
    repository_url = "https://github.com/WooDangTT/jang2su-prototype"
    repository_branch = "project_7"

    def __init__(self, ptype="web"):
        self.project_type = SimpleNamespace(value=ptype)


async def _none(*a, **k):
    return None


@pytest.fixture
def chat_ctx(monkeypatch):
    """디자인 절 호출 인자를 잡아 돌려준다."""
    def _setup(ptype="web", tokens=(TOKENS_CSS, "src/app/globals.css")):
        captured = {}

        async def fake_build(project_type, working_directory=None, **kw):
            captured.update(kw, project_type=project_type,
                            working_directory=working_directory)
            return "## 🎨 디자인 규율 (스텁)"

        async def fake_tokens(project_id, repo_url, branch):
            captured["gh_called"] = captured.get("gh_called", 0) + 1
            return tokens

        monkeypatch.setattr(cs, "async_session_maker",
                            lambda: _FakeSession(_StubProject(ptype)))
        monkeypatch.setattr(cs, "_fetch_project_structure", _none)
        monkeypatch.setattr(cs, "_fetch_db_schema", _none)
        monkeypatch.setattr(cs, "_fetch_design_tokens_css", fake_tokens)
        monkeypatch.setattr(svc, "build_design_rules_section", fake_build)
        return captured
    return _setup


@pytest.mark.asyncio
async def test_design_turn_asks_for_the_full_rules(chat_ctx):
    cap = chat_ctx()
    ctx = await cs._build_system_context(7, user_text="버튼 색 바꾸고 싶어")

    assert cap["include_rules"] is True
    assert cap["context"] == "chat"
    assert "디자인 규율" in ctx


@pytest.mark.asyncio
async def test_plain_turn_asks_for_tokens_only(chat_ctx):
    cap = chat_ctx()
    await cs._build_system_context(7, user_text="테이블 구조 알려줘")

    assert cap["include_rules"] is False, "일반 대화엔 상한 7.2KB 를 싣지 않는다"
    assert cap["css_text"] == TOKENS_CSS, "토큰은 그래도 실린다"


@pytest.mark.asyncio
async def test_lightweight_fetches_css_over_gh(chat_ctx):
    cap = chat_ctx()
    await cs._build_system_context(7, user_text="색 알려줘")

    assert cap.get("gh_called") == 1
    assert cap["css_label"] == "src/app/globals.css"
    assert cap["working_directory"] is None


@pytest.mark.asyncio
async def test_code_mode_reads_the_clone_not_github(chat_ctx, tmp_path):
    """클론이 있으면 gh api 를 부르지 않는다 — 요청 낭비이고 클론이 더 최신이다."""
    cap = chat_ctx()
    await cs._build_system_context(7, code_mode=True, cwd=str(tmp_path),
                                   user_text="여백 좀 넓혀줘")

    assert cap.get("gh_called") is None, "code_mode 에서는 gh api 를 부르지 않는다"
    assert cap["working_directory"] == str(tmp_path)
    assert cap["css_text"] is None


@pytest.mark.asyncio
async def test_non_web_project_is_skipped_by_the_service(chat_ctx):
    """web 판정은 서비스가 한다 — 배선은 project_type 을 그대로 넘기기만 하면 된다."""
    cap = chat_ctx(ptype="api")
    await cs._build_system_context(7, user_text="색 알려줘")

    assert cap["project_type"] == "api"


@pytest.mark.asyncio
async def test_design_section_failure_never_breaks_the_turn(monkeypatch):
    async def boom(*a, **k):
        raise RuntimeError("gh exploded")

    monkeypatch.setattr(cs, "async_session_maker",
                        lambda: _FakeSession(_StubProject("web")))
    monkeypatch.setattr(cs, "_fetch_project_structure", _none)
    monkeypatch.setattr(cs, "_fetch_db_schema", _none)
    monkeypatch.setattr(cs, "_fetch_design_tokens_css", boom)

    ctx = await cs._build_system_context(7, user_text="색 알려줘")

    assert ctx, "예외가 나도 시스템 컨텍스트는 정상 반환돼야 한다"
    assert "티켓 등록 규약" in ctx
