"""spec_screen_service — 게이트·렌더러·라우트 스캔의 결정적 동작 고정.

이 모듈의 가치는 "모델이 낸 값을 코드가 판정한다"에 있으므로, 테스트도 게이트가
**무엇을 거부하는지**에 집중한다. 기준 샘플(spec_auth_onboarding)이 실제로 저지른
오기재("이메일 입력란: 라벨 없음" — 실제 코드에는 `<label>`이 있었다)가 이 게이트를
통과하지 못한다는 것이 핵심 회귀 테스트다.
"""

import json

import pytest

from app.services.spec_screen_service import (
    gate_screens,
    Screen,
    _is_redirect_only_source,
    _mm,
    count_unconfirmed,
    gate_screen,
    is_evidence_file,
    is_redirect_only_route,
    render_screen,
    render_screens_section,
    route_from_page_path,
    scan_routes,
)


# --- 라우트 스캔 -------------------------------------------------------------

@pytest.mark.parametrize("path,expected", [
    ("src/app/login/page.tsx", "/login"),
    ("src/app/page.tsx", "/"),
    ("src/app/(auth)/signup/page.tsx", "/signup"),          # route group은 URL에 안 나옴
    ("src/app/elderly/[id]/page.tsx", "/elderly/[id]"),
    ("src/app/login/LoginClient.tsx", None),                 # 페이지 파일이 아님
    ("src/components/Foo/page.tsx", None),                   # src/app 밖
])
def test_route_from_page_path(path, expected):
    assert route_from_page_path(path) == expected


def test_scan_routes_is_deterministic(tmp_path):
    for rel in ("src/app/login/page.tsx", "src/app/(auth)/signup/page.tsx",
                "src/app/page.tsx", "src/app/login/LoginClient.tsx"):
        p = tmp_path / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text("x", encoding="utf-8")
    assert scan_routes(str(tmp_path)) == ["/", "/login", "/signup"]


# --- 리다이렉트 전용 페이지 판정 (화면 아님) --------------------------------

# 실측에서 화면으로 오계상됐던 실제 형태(care-dev2 @ dev2).
_REDIRECT_PAGE = (
    "import { redirect } from 'next/navigation';\n\n"
    "export default function CarePlansPage() {\n  redirect('/');\n}\n"
)
_REDIRECT_PAGE_WITH_COMMENTS = (
    "import { redirect } from 'next/navigation';\n\n"
    "// middleware.ts 가 /login 으로 먼저 보내지만, 경계 복원을 위해\n"
    "// 이 페이지에서도 redirect 한다.\n"
    "export default function InterviewsIndexPage() {\n  redirect('/');\n}\n"
)


def test_is_redirect_only_source_detects_bare_redirect():
    assert _is_redirect_only_source(_REDIRECT_PAGE) is True


def test_is_redirect_only_source_ignores_comments():
    # 주석이 redirect 를 설명해도 판정은 코드 기준이어야 한다.
    assert _is_redirect_only_source(_REDIRECT_PAGE_WITH_COMMENTS) is True


def test_is_redirect_only_source_false_for_real_screen():
    # 화면을 렌더하는 페이지는 (조건부 redirect 가 있어도) 리다이렉트 전용이 아니다.
    src = (
        "import { redirect } from 'next/navigation';\n"
        "export default function P({ user }) {\n"
        "  if (!user) redirect('/login');\n"
        "  return <main><h1>ダッシュボード</h1></main>;\n}\n"
    )
    assert _is_redirect_only_source(src) is False


def test_is_redirect_only_source_false_without_redirect():
    src = "export default function P() { return <div>hi</div>; }\n"
    assert _is_redirect_only_source(src) is False


def test_is_redirect_only_route_reads_page_file(tmp_path):
    (tmp_path / "src/app/care-plans").mkdir(parents=True)
    (tmp_path / "src/app/care-plans/page.tsx").write_text(_REDIRECT_PAGE, encoding="utf-8")
    (tmp_path / "src/app/login").mkdir(parents=True)
    (tmp_path / "src/app/login/page.tsx").write_text(
        "export default () => <form/>;\n", encoding="utf-8")
    assert is_redirect_only_route(str(tmp_path), "/care-plans") is True
    assert is_redirect_only_route(str(tmp_path), "/login") is False
    assert is_redirect_only_route(str(tmp_path), "/missing") is False


# --- 근거 파일 판정 ----------------------------------------------------------

@pytest.mark.parametrize("path,ok", [
    ("src/app/login/LoginClient.tsx", True),
    ("src/test/app/login/LoginClient.test.tsx", False),      # 테스트는 낡은 값을 단언할 수 있다
    ("src/app/login/LoginClient.test.tsx", False),
    ("documents/feature_spec.md", False),
    ("README.md", False),
])
def test_is_evidence_file(path, ok):
    assert is_evidence_file(path) is ok


# --- 게이트 -----------------------------------------------------------------

@pytest.fixture
def clone(tmp_path):
    src = tmp_path / "src" / "app" / "login"
    src.mkdir(parents=True)
    (src / "LoginClient.tsx").write_text(
        '<h1 data-testid="loginTitle">ログイン</h1>\n'
        '<label htmlFor="loginEmailInput">メールアドレス</label>\n'
        "setError('ログインに失敗しました。')\n",
        encoding="utf-8",
    )
    test_dir = tmp_path / "src" / "test"
    test_dir.mkdir(parents=True)
    (test_dir / "LoginClient.test.tsx").write_text("expect('古いラベル')", encoding="utf-8")
    return str(tmp_path)


def _spec(**over):
    base = {
        "when_shown": ["미로그인 상태에서 접근"],
        "elements": [{"desc": "화면 제목", "text_ja": "ログイン",
                      "evidence_file": "src/app/login/LoginClient.tsx"}],
        "inputs": [],
        "errors": [],
        "unconfirmed": [],
    }
    base.update(over)
    return base


def test_gate_keeps_literal_that_exists_in_code(clone):
    out, demoted = gate_screen(_spec(), clone)
    assert demoted == []
    assert out["elements"][0]["text_ja"] == "ログイン"
    assert out["unconfirmed"] == []


def test_gate_demotes_invented_literal_but_keeps_the_item(clone):
    """지어낸 문구는 지우되 항목은 남긴다 — 조용히 사라지면 QA가 '그런 요소가 없다'로 오해한다."""
    spec = _spec(elements=[{"desc": "화면 제목", "text_ja": "存在しない見出し",
                            "evidence_file": "src/app/login/LoginClient.tsx"}])
    out, demoted = gate_screen(spec, clone)
    assert len(demoted) == 1 and "코드에 해당 문구 없음" in demoted[0]
    assert "text_ja" not in out["elements"][0]       # 문구만 제거
    assert out["elements"][0]["desc"] == "화면 제목"   # 항목은 생존
    assert len(out["unconfirmed"]) == 1


def test_rejected_literal_goes_to_the_log_never_to_the_document(clone):
    """폐기된 문구는 로그에만 남는다.

    「미확인」 딱지를 달고라도 문서에 인쇄되면, QA에게는 '확인 못 한 후보값'으로 읽혀
    그럴듯하게 세탁된다 — 기준 샘플이 저지른 오기재와 같은 종류의 사고다.
    """
    spec = _spec(elements=[{"desc": "화면 제목", "text_ja": "存在しない見出し",
                            "evidence_file": "src/app/login/LoginClient.tsx"}])
    out, demoted = gate_screen(spec, clone)
    assert "存在しない見出し" in demoted[0]                       # 로그에는 남고
    assert not any("存在しない見出し" in u for u in out["unconfirmed"])  # 문서에는 없다
    assert out["unconfirmed"] == ["화면 제목 — 화면 문구를 코드에서 확인하지 못함"]


def test_gate_rejects_test_file_as_evidence(clone):
    spec = _spec(elements=[{"desc": "라벨", "text_ja": "古いラベル",
                            "evidence_file": "src/test/LoginClient.test.tsx"}])
    out, demoted = gate_screen(spec, clone)
    assert len(demoted) == 1 and "근거 파일 없음/사용 불가" in demoted[0]


def test_gate_rejects_missing_evidence_file(clone):
    spec = _spec(elements=[{"desc": "제목", "text_ja": "ログイン",
                            "evidence_file": "src/app/nope/Ghost.tsx"}])
    _, demoted = gate_screen(spec, clone)
    assert len(demoted) == 1


def test_gate_rejects_path_escape(clone):
    spec = _spec(elements=[{"desc": "제목", "text_ja": "root",
                            "evidence_file": "../../../../etc/passwd"}])
    _, demoted = gate_screen(spec, clone)
    assert len(demoted) == 1


def test_gate_checks_errors_and_inputs_too(clone):
    spec = _spec(
        errors=[{"case": "로그인 실패", "text_ja": "ログインに失敗しました。",
                 "how": "오류 배너", "evidence_file": "src/app/login/LoginClient.tsx"},
                {"case": "정지", "text_ja": "でっちあげ", "how": "배너",
                 "evidence_file": "src/app/login/LoginClient.tsx"}],
    )
    out, demoted = gate_screen(spec, clone)
    assert len(demoted) == 1
    assert out["errors"][0]["text_ja"] == "ログインに失敗しました。"
    assert "text_ja" not in out["errors"][1]


def test_gate_does_not_mutate_input(clone):
    spec = _spec(elements=[{"desc": "제목", "text_ja": "うそ",
                            "evidence_file": "src/app/login/LoginClient.tsx"}])
    gate_screen(spec, clone)
    assert spec["elements"][0]["text_ja"] == "うそ"      # 원본 불변


def test_gate_caps_notes(clone):
    """※ 비고 상한은 코드가 강제한다.

    파일럿에서 화면당 9.4개(문서의 14%)가 나왔고 상당수가 화면에 그대로 보이는 사실의
    재서술이었다. 프롬프트로 부탁만 하면 지켜지지 않는다.
    """
    from app.services.spec_screen_service import MAX_NOTES
    out, _ = gate_screen(_spec(notes=[f"비고{i}" for i in range(MAX_NOTES + 4)]), clone)
    assert out["notes"] == [f"비고{i}" for i in range(MAX_NOTES)]


def test_survey_prompt_formats():
    """프롬프트의 JSON 예시에 중괄호가 있어 포맷 자리표시자가 깨지기 쉽다 — 실제로 채워본다."""
    from app.services.spec_screen_service import MAX_NOTES, SURVEY_PROMPT
    filled = SURVEY_PROMPT.format(project="p", screen="로그인 `/login`",
                                  max_notes=MAX_NOTES, screens="- 온보딩")
    assert "<<<SCREEN_JSON>>>" in filled and '"elements"' in filled
    assert "{project}" not in filled and "{max_notes}" not in filled
    assert "디자인은 대상이 아니다" in filled       # 범위 제한이 실제로 실려 나간다


def test_gate_survives_malformed_model_output(clone):
    """모델이 리스트 대신 문자열을 주는 등 형태가 깨져도 게이트가 죽지 않는다."""
    out, demoted = gate_screen({"elements": "not-a-list", "unconfirmed": None}, clone)
    assert out["elements"] == [] and demoted == []


# --- 인벤토리 게이트 ---------------------------------------------------------

@pytest.fixture
def signup_clone(tmp_path):
    """`/signup` 이 form/verify/done 3화면으로 갈리는 저장소를 흉내낸다."""
    d = tmp_path / "src" / "app" / "signup"
    d.mkdir(parents=True)
    (d / "SignupClient.tsx").write_text(
        "const [step, setStep] = useState<'form'|'verify'|'done'>('form')\n",
        encoding="utf-8",
    )
    return str(tmp_path)


def _cand(name, disc, ev="src/app/signup/SignupClient.tsx", kind="step"):
    return {"name": name, "discriminator": disc, "evidence_file": ev, "kind": kind}


def test_gate_screens_keeps_states_that_exist_in_code(signup_clone):
    kept, rejected = gate_screens(
        [_cand("가입 폼", "'form'"), _cand("이메일 인증", "'verify'"), _cand("완료", "'done'")],
        "/signup", signup_clone)
    assert [s.name for s in kept] == ["가입 폼", "이메일 인증", "완료"]
    assert rejected == []
    assert all(s.route == "/signup" and s.kind == "step" for s in kept)


def test_gate_screens_rejects_invented_screen(signup_clone):
    """지어낸 화면은 그것을 만들어내는 코드가 없으므로 식별 문자열에서 걸린다."""
    kept, rejected = gate_screens(
        [_cand("가입 폼", "'form'"), _cand("본인확인 서류 업로드", "'kyc'")],
        "/signup", signup_clone)
    assert [s.name for s in kept] == ["가입 폼"]
    assert len(rejected) == 1 and "코드에 없음" in rejected[0]


def test_gate_screens_strips_quote_styles(signup_clone):
    """모델이 따옴표를 붙였다 뗐다 하는 것 때문에 실재하는 화면을 잃지 않는다."""
    for disc in ("'verify'", '"verify"', "`verify`", "verify"):
        kept, _ = gate_screens([_cand("인증", disc)], "/signup", signup_clone)
        assert len(kept) == 1, disc


def test_gate_screens_rejects_test_file_evidence(signup_clone):
    _, rejected = gate_screens(
        [_cand("가입 폼", "'form'", ev="src/test/SignupClient.test.tsx")],
        "/signup", signup_clone)
    assert len(rejected) == 1 and "근거 파일 없음/사용 불가" in rejected[0]


def test_gate_screens_dedupes_and_skips_nameless(signup_clone):
    kept, _ = gate_screens(
        [_cand("가입 폼", "'form'"), _cand("가입 폼", "'form'"), _cand("", "'verify'")],
        "/signup", signup_clone)
    assert len(kept) == 1


def test_gate_screens_ids_are_unique_across_routes(signup_clone):
    a, _ = gate_screens([_cand("가입 폼", "'form'")], "/signup", signup_clone)
    b, _ = gate_screens([_cand("가입 폼", "'form'")], "/login", signup_clone)
    assert a[0].id != b[0].id


# --- 렌더링 -----------------------------------------------------------------

SCREEN = Screen(id="login", name="로그인", route="/login",
                component_files=["src/app/login/LoginClient.tsx"], area="인증")


def test_render_marks_missing_literal_as_unconfirmed(clone):
    """게이트에서 떨어진 문구는 본문에 '(문구 미확인)'으로 드러난다 — 조용히 빠지지 않는다."""
    spec = _spec(elements=[{"desc": "화면 제목", "text_ja": "でっちあげ",
                            "evidence_file": "src/app/login/LoginClient.tsx"}])
    gated, _ = gate_screen(spec, clone)
    md = render_screen(gated, SCREEN, "A")
    assert "화면 제목：(문구 미확인)" in md
    assert "**미확인**" in md
    assert "でっちあげ" not in md            # 지어낸 값이 문서에 남으면 안 된다


def test_render_shape_matches_sample_format(clone):
    spec = _spec(
        inputs=[{"name": "이메일", "required": True, "constraint": "올바른 이메일 형식"}],
        proceed_condition="이메일·비밀번호를 모두 입력",
        next=[{"when": "성공 + 온보딩 미완료", "to": "/onboarding"}],
        notes=["세션은 30일 유지된다."],
    )
    gated, _ = gate_screen(spec, clone)
    md = render_screen(gated, SCREEN, "A")
    assert md.startswith("#### 화면 A. 로그인 `/login`")
    assert "<sub>(원전 없음 · 화면 읽기)</sub>" in md   # 지시서 2-8 원전 병기(2-7로 파일경로 금지)
    for heading in ("**언제 표시되는가**", "**표시되는 요소**", "**입력 항목**",
                    "**진행 조건**", "**진행 선**"):
        assert heading in md
    assert "| 이메일 | 필수 | 올바른 이메일 형식 |" in md
    assert "- 성공 + 온보딩 미완료 → /onboarding" in md
    assert "※ 세션은 30일 유지된다." in md
    assert "「ログイン」" in md


def test_render_section_labels_beyond_z(clone):
    """화면이 26개를 넘어도 라벨이 겹치지 않는다(전 서비스는 약 70화면)."""
    gated, _ = gate_screen(_spec(), clone)
    pairs = [(SCREEN, gated) for _ in range(28)]
    md = render_screens_section(pairs)
    assert "#### 화면 A." in md and "#### 화면 Z." in md
    assert "#### 화면 AA." in md and "#### 화면 AB." in md
    assert md.startswith("## 화면별 사양")


def test_count_unconfirmed_is_the_acceptance_metric(clone):
    bad = _spec(elements=[{"desc": "제목", "text_ja": "ない", "evidence_file": "ghost.tsx"}])
    gated_bad, _ = gate_screen(bad, clone)
    gated_ok, _ = gate_screen(_spec(), clone)
    assert count_unconfirmed([(SCREEN, gated_ok)]) == 0
    assert count_unconfirmed([(SCREEN, gated_ok), (SCREEN, gated_bad)]) == 1


# --- 커버리지 (빠뜨린 값 검출) -----------------------------------------------

def test_coverage_finds_literals_the_spec_missed(clone):
    """게이트는 지어낸 값을 막고, 커버리지는 빠뜨린 값을 잡는다.

    실측 사건: 같은 화면을 두 번 조사했더니 2차에서 `ログインに失敗しました。` 가 사라졌다.
    게이트는 이걸 못 잡는다(없는 것은 검증할 대상이 아니므로).
    """
    from app.services.spec_screen_service import coverage
    spec = _spec()          # 「ログイン」만 담고 있다
    c = coverage(spec, clone, ["src/app/login/LoginClient.tsx"])
    assert "ログインに失敗しました。" in c["missing"]
    assert "メールアドレス" in c["missing"]
    assert c["reported"] == 1 and c["available"] == 3
    assert c["ratio"] == pytest.approx(1 / 3)


def test_coverage_is_full_when_everything_is_reported(clone):
    from app.services.spec_screen_service import coverage
    ev = "src/app/login/LoginClient.tsx"
    spec = _spec(elements=[
        {"desc": "제목", "text_ja": "ログイン", "evidence_file": ev},
        {"desc": "라벨", "text_ja": "メールアドレス", "evidence_file": ev},
        {"desc": "오류", "text_ja": "ログインに失敗しました。", "evidence_file": ev},
    ])
    c = coverage(spec, clone)
    assert c["missing"] == [] and c["ratio"] == 1.0


def test_coverage_ignores_non_japanese_and_missing_files(clone):
    from app.services.spec_screen_service import code_literals, coverage
    assert code_literals(clone, "src/app/nope.tsx") == set()
    assert coverage(_spec(), clone, [])["ratio"] == 1.0        # 근거 없으면 0 나누기 없이 1.0


# --- 보정 패스 병합 규칙 -----------------------------------------------------

@pytest.mark.asyncio
async def test_remediation_merges_gates_and_dedupes(clone, monkeypatch):
    """보정분도 반드시 게이트를 다시 통과해야 하고, 이미 실린 문구는 중복 추가하지 않는다."""
    import app.services.spec_screen_service as svc

    async def fake(prompt, model=None, cwd=None):
        return ("<<<ADD_JSON>>>" + json.dumps({"additions": [
            # 실존 문구 → 채택
            {"target": "errors", "case": "로그인 실패", "text_ja": "ログインに失敗しました。",
             "how": "오류 배너", "evidence_file": "src/app/login/LoginClient.tsx"},
            # 코드에 없는 값 → 게이트가 문구를 떨어뜨린다
            {"target": "elements", "desc": "가짜", "text_ja": "ないもじ",
             "evidence_file": "src/app/login/LoginClient.tsx"},
            # 이미 실려 있는 문구 → 중복 추가 안 함
            {"target": "elements", "desc": "제목 중복", "text_ja": "ログイン",
             "evidence_file": "src/app/login/LoginClient.tsx"},
        ]}) + "<<<END_ADD_JSON>>>")

    monkeypatch.setattr(svc.claude_service, "_run_claude", fake)
    spec, _ = svc.gate_screen(_spec(), clone)
    out, rep = await svc.remediate_screen("p", clone, SCREEN, spec)

    assert rep["added"] == 2                       # 중복 1건은 제외됨
    assert rep["after"] > rep["before"]
    texts = svc.reported_literals(out)
    assert "ログインに失敗しました。" in texts        # 실존 문구는 실렸다
    assert "ないもじ" not in texts                  # 지어낸 값은 게이트가 막았다
    assert len([e for e in out["elements"] if e.get("desc") == "제목 중복"]) == 0


@pytest.mark.asyncio
async def test_remediation_never_damages_the_spec_on_failure(clone, monkeypatch):
    """보정이 실패해도 이미 만든 사양은 그대로다 — 보정은 부가 기능이다."""
    import app.services.spec_screen_service as svc

    async def boom(prompt, model=None, cwd=None):
        raise RuntimeError("CLI 죽음")

    monkeypatch.setattr(svc.claude_service, "_run_claude", boom)
    spec, _ = svc.gate_screen(_spec(), clone)
    out, rep = await svc.remediate_screen("p", clone, SCREEN, spec)
    assert out == spec and rep["added"] == 0


# --- 템플릿 리터럴 -----------------------------------------------------------

@pytest.fixture
def tmpl_clone(tmp_path):
    """`再送（${cooldown}秒後に可能）` 처럼 값이 끼워넣어지는 문구를 가진 저장소."""
    d = tmp_path / "src" / "app" / "signup"
    d.mkdir(parents=True)
    (d / "SignupClient.tsx").write_text(
        "const label = `再送（${cooldown}秒後に可能）`\n"
        "const title = `${PLAN_DOC_NAMES.plan1}（新規作成）`\n"
        "<h1>新規登録</h1>\n",
        encoding="utf-8",
    )
    return str(tmp_path)


EV = "src/app/signup/SignupClient.tsx"


def test_gate_accepts_the_value_the_user_actually_sees(tmpl_clone):
    """화면에는 `再送（60秒後に可能）` 이 뜬다. 문자열 포함 검사만으로는 영원히 통과 못 한다."""
    spec = _spec(elements=[{"desc": "재발송 버튼", "text_ja": "再送（60秒後に可能）",
                            "evidence_file": EV}])
    out, demoted = gate_screen(spec, tmpl_clone)
    assert demoted == []
    # 검증한 것은 패턴이므로 문서에는 자리표시자로 적는다 — `60` 이라 단정하지 않는다.
    assert out["elements"][0]["text_ja"] == "再送（{…}秒後に可能）"


def test_gate_accepts_placeholder_form_too(tmpl_clone):
    spec = _spec(elements=[{"desc": "재발송 버튼", "text_ja": "再送（{…}秒後に可能）",
                            "evidence_file": EV}])
    out, demoted = gate_screen(spec, tmpl_clone)
    assert demoted == [] and out["elements"][0]["text_ja"] == "再送（{…}秒後に可能）"


def test_template_gate_still_rejects_invention(tmpl_clone):
    """와일드카드가 게이트를 무르게 만들면 안 된다 — 고정부가 다르면 여전히 폐기."""
    spec = _spec(elements=[{"desc": "재발송", "text_ja": "再送（60分後に可能）",  # 秒→分
                            "evidence_file": EV}])
    _, demoted = gate_screen(spec, tmpl_clone)
    assert len(demoted) == 1


def test_template_gate_does_not_match_across_unrelated_text(tmpl_clone):
    spec = _spec(elements=[{"desc": "가짜", "text_ja": "全く関係のない文言です",
                            "evidence_file": EV}])
    _, demoted = gate_screen(spec, tmpl_clone)
    assert len(demoted) == 1


def test_coverage_counts_templates_in_display_form(tmpl_clone):
    """코드 쪽도 자리표시자 표기로 맞춰야, 제대로 실은 문구가 '누락'으로 집계되지 않는다."""
    from app.services.spec_screen_service import code_literals, coverage
    lits = code_literals(tmpl_clone, EV)
    assert "再送（{…}秒後に可能）" in lits
    assert "{…}（新規作成）" in lits          # 구현 식별자는 노출되지 않는다
    spec = _spec(elements=[{"desc": "재발송 버튼", "text_ja": "再送（60秒後に可能）",
                            "evidence_file": EV}])
    gated, _ = gate_screen(spec, tmpl_clone)
    assert "再送（{…}秒後に可能）" not in coverage(gated, tmpl_clone)["missing"]


def test_gate_never_prints_implementation_identifiers(tmpl_clone):
    """코드 원문을 그대로 베껴 오면 문자열 검사는 통과한다 — 그래도 문서에 나가면 안 된다.

    실측 2건: `再送（${cooldown}秒後に可能）`, `パスワードは${PASSWORD_MIN_LENGTH}文字以上…`.
    화면에 그런 글자는 없고, QA는 그 문자열을 영원히 찾지 못한다.
    """
    spec = _spec(elements=[{"desc": "재발송", "text_ja": "再送（${cooldown}秒後に可能）",
                            "evidence_file": EV}])
    out, demoted = gate_screen(spec, tmpl_clone)
    assert demoted == []                                    # 근거는 있으므로 폐기하지 않는다
    assert out["elements"][0]["text_ja"] == "再送（{…}秒後に可能）"
    assert "${" not in json.dumps(out, ensure_ascii=False)  # 어떤 필드로도 새 나가지 않는다


# --- Part A: 화면 맵 / 대표 플로우 -------------------------------------------

def _pair(sid, name, route, nexts=None, kind="page"):
    return (Screen(id=sid, name=name, route=route, kind=kind),
            {"next": nexts or [], "elements": [], "errors": [], "inputs": []})


def test_screen_map_is_built_from_the_screen_specs(clone):
    """전이도는 각 화면의 '진행 선'을 모아 그린다 — 3-2와 3-4가 어긋날 수 없다."""
    from app.services.spec_screen_service import render_screen_map
    pairs = [
        _pair("login", "로그인", "/login",
              [{"when": "성공 + 온보딩 미완료", "to": "/onboarding"},
               {"when": "「新規登録」 클릭", "to": "/signup"}]),
        _pair("onb", "온보딩", "/onboarding", [{"when": "완료", "to": "/elderly"}]),
        _pair("signup", "회원가입", "/signup", []),
    ]
    md = render_screen_map(pairs)
    assert "| 로그인 | `/login` | 페이지 |" in md
    assert "flowchart TD" in md
    assert "S0 -->|\"성공 + 온보딩 미완료\"| S1" in md      # 영역 안 화면끼리 연결
    assert "S0 -->|\"「新規登録」 클릭\"| S2" in md
    assert '(["/elderly"])' in md                          # 영역 밖은 외부 노드로


def test_screen_map_labels_survive_mermaid(clone):
    """따옴표·괄호·개행이 라벨에 들어가면 mermaid 파싱이 깨진다."""
    from app.services.spec_screen_service import render_screen_map
    pairs = [_pair("a", '온보딩 (2단계) "선택"', "/onboarding",
                   [{"when": 'A "B"\n(C)', "to": "/x"}])]
    md = render_screen_map(pairs)
    body = md.split("```mermaid")[1]
    # 라벨 구분자(["..."], |"..."|)를 걷어내면 mermaid 안에 따옴표가 남아 있으면 안 된다.
    assert '"' not in body.replace('["', "").replace('"]', "").replace('|"', "").replace('"|', "")
    assert "\n" not in _mm('A "B"\n(C)')
    assert "(2단계)" not in body and "［2단계］" in body     # 표(마크다운)에는 원문 그대로 둔다
    assert "| 온보딩 (2단계) \"선택\" |" in md.split("```mermaid")[0]


def test_mm_neutralizes_mermaid_breaking_chars():
    """mermaid 11.x 는 따옴표 안이라도 대괄호·중괄호·백틱·샵·파이프·꺾쇠에서
    "Syntax error in text" 를 낸다(실측: v18 사양서 27곳). _mm 이 라벨에서 이들을
    전부 걷어내야 한다 — 산문 스텝의 원문 값은 이 함수를 안 타므로 영향 없다."""
    BAD = set('[]{}`<>|#')
    samples = [
        "/elderly/[id] 利用者詳細",                 # 동적 라우트 세그먼트
        "「パスワードは{…}文字以上で入力」",           # {…} 자리표시자
        "`/` 미로그인 홈 랜딩",                       # 라벨에 샌 백틱
        "「ユーザー#{…}」 등록",                      # # + {}
        "a|b <c> [d]",                               # 파이프·꺾쇠·대괄호 혼합
    ]
    for s in samples:
        out = _mm(s, 60)
        assert not (BAD & set(out)), f"위험문자 잔존: {out!r}"
    # 자리표시자·라우트는 산문에는 원문 그대로 남아야 한다(회귀 방지).
    from app.services.spec_screen_service import render_flows
    prose = render_flows({"normal": [{"title": "t", "steps": ["/elderly/[id]", "「{…}」"]}]},
                         prefix="z").split("```mermaid")[0]
    assert "/elderly/[id]" in prose and "{…}" in prose


def test_gate_flows_drops_only_the_bad_flow(clone):
    """한 줄기가 틀렸다고 나머지까지 버리면 문서가 통째로 빈다."""
    from app.services.spec_screen_service import gate_flows
    allowed = {"ログイン", "新規登録"}
    flows = {"normal": [
        {"title": "정상", "steps": ["/login", "「ログイン」 클릭"]},
        {"title": "지어냄", "steps": ["/login", "「存在しない」 클릭"]},
    ], "exception": [{"title": "예외", "steps": ["「新規登録」 클릭"]}]}
    out, rejected = gate_flows(flows, allowed)
    assert [f["title"] for f in out["normal"]] == ["정상"]
    assert [f["title"] for f in out["exception"]] == ["예외"]
    assert len(rejected) == 1 and "지어냄" in rejected[0]


def test_render_flows_separates_normal_and_exception(clone):
    from app.services.spec_screen_service import render_flows
    md = render_flows({"normal": [{"title": "가입", "steps": ["/login", "「新規登録」 클릭"]}],
                       "exception": [{"title": "가입 실패", "steps": ["/signup", "오류"]}]})
    assert "### 정상 플로우" in md and "### 예외·실패·재개 플로우" in md
    assert md.index("### 정상 플로우") < md.index("### 예외·실패·재개 플로우")
    assert "→ 「新規登録」 클릭" in md          # 화살표 스텝
    assert "flowchart LR" in md                # 같은 내용의 다이어그램 병기


def test_screen_map_skips_targets_it_cannot_pin_down(clone):
    """서술문 `to` 를 노드로 만들면 영역 안 화면이 외부 노드로 튀어나온다(실측 15개).

    특정 못 하는 이동은 그리지 않는다 — 그 이동은 3-4 진행 선에 문장으로 남아 있다.
    """
    from app.services.spec_screen_service import render_screen_map
    pairs = [
        _pair("login", "로그인", "/login", [
            {"when": "성공", "to": "온보딩 스텝 1"},                       # 화면 이름 → 연결
            {"when": "가입", "to": "/signup"},                            # 라우트에 화면 1개 → 연결
            {"when": "완료", "to": "/elderly"},                           # 영역 밖 경로 → 외부 노드
            {"when": "재전송", "to": "화면 이동 없음 — 같은 자리에 머무른다"},  # 이동 아님 → 제외
            {"when": "인증", "to": "/onboarding 의 어느 단계로 전환되며 …"},  # 라우트에 화면 2개 → 모호
        ]),
        _pair("onb1", "온보딩 스텝 1", "/onboarding"),
        _pair("onb2", "온보딩 스텝 2", "/onboarding"),
        _pair("signup", "회원가입", "/signup"),
    ]
    md = render_screen_map(pairs)
    body = md.split("```mermaid")[1]
    assert 'S0 -->|"성공"| S1' in body                 # 이름으로 특정됨
    assert 'S0 -->|"가입"| S3' in body                 # 라우트가 유일해 특정됨
    assert '(["/elderly"])' in body                    # 영역 밖은 외부 노드
    assert "머무른다" not in body                       # 이동이 아닌 것은 안 그린다
    assert "어느 단계로 전환" not in body                # 모호한 것은 안 그린다
    assert body.count("-->") == 3


def test_survey_prompt_carries_sibling_screens():
    from app.services.spec_screen_service import MAX_NOTES, SURVEY_PROMPT
    filled = SURVEY_PROMPT.format(project="p", screen="로그인 `/login`",
                                  max_notes=MAX_NOTES, screens="- 온보딩 (`/onboarding`)")
    assert "### 같은 영역의 화면" in filled and "온보딩 (`/onboarding`)" in filled
    assert "{screens}" not in filled


def test_map_edge_stats_exposes_an_incomplete_diagram(clone):
    """특정 못 하는 이동을 빼기로 한 순간 전이도는 조용히 반쪽이 될 수 있다 — 비율로 드러낸다."""
    from app.services.spec_screen_service import map_edge_stats
    pairs = [
        _pair("a", "로그인", "/login", [
            {"when": "가입", "to": "/signup"},                          # 라우트에 화면 1개 → 특정 가능
            {"when": "인증", "to": "/onboarding 의 어느 단계로 바뀌며 …"},  # 화면 2개 → 모호
        ]),
        _pair("b", "회원가입", "/signup"),
        _pair("c", "온보딩 1", "/onboarding"),
        _pair("d", "온보딩 2", "/onboarding"),
    ]
    assert map_edge_stats(pairs) == (1, 2)
    assert map_edge_stats([_pair("a", "로그인", "/login")]) == (0, 0)


def test_prose_target_still_resolves_when_the_route_is_unique(clone):
    """서술문이라고 무조건 버리지는 않는다 — 라우트가 유일하면 그 화면으로 특정된다."""
    from app.services.spec_screen_service import map_edge_stats
    pairs = [
        _pair("a", "로그인", "/login",
              [{"when": "가입", "to": "/signup 의 입력 폼으로 화면이 바뀐다"}]),
        _pair("b", "회원가입", "/signup"),
    ]
    assert map_edge_stats(pairs) == (1, 1)


def test_screen_map_folds_repeated_edges_into_a_sentence(clone):
    """되돌아가기·세션만료는 화면마다 반복되는 공통 규칙 — 화살표로 그리면 그림이 헤어볼이 된다.

    실측(13화면): 화살표 28개 중 주요 진행 이동은 12개뿐이고 나머지 16개가 같은 말이었다.
    """
    from app.services.spec_screen_service import edge_class, render_screen_map
    assert edge_class("「戻る」를 누름") == "back"
    assert edge_class("세션이 만료된 경우") == "expired"
    assert edge_class("「次へ」를 눌러 저장 성공") == "main"

    pairs = [
        _pair("a", "로그인", "/login", [{"when": "「新規登録」 클릭", "to": "회원가입"}]),
        _pair("b", "회원가입", "/signup", [
            {"when": "「戻る」를 누름", "to": "로그인"},
            {"when": "세션이 만료되어 인증 실패", "to": "로그인"},
        ]),
    ]
    md = render_screen_map(pairs)
    body = md.split("```mermaid")[1].split("```")[0]
    assert body.count("-->") == 1                    # 주요 이동만 그린다
    assert "戻る" not in body and "세션" not in body
    assert "(1건, 위 그림에서는 생략)" in md          # 대신 문장으로, 건수까지 밝힌다
    assert md.count("위 그림에서는 생략") == 2


# --- 생성 오케스트레이터 (DB·UI 연결) ---------------------------------------

def test_assemble_screen_document_builds_full_doc(clone):
    """작업지시서 2층 구조 — Part A(1~3) + 영역마다 Part B(N-1~N-8)."""
    from app.services.spec_screen_service import assemble_screen_document
    pairs = [(SCREEN, _spec())]
    flows = {"__global__": {"normal": [], "exception": []}, "인증": {"normal": [], "exception": []}}
    area_info = {"order": ["인증"], "route_area": {"/login": "인증"},
                 "overview": {"인증": "로그인·인증"}}
    sections = {"인증": {"overview": "로그인해 서비스에 들어간다.", "entry": "로그인 화면",
                         "exit": "로그인 완료", "states": [], "impacts": []}}
    doc = assemble_screen_document("care", area_info, pairs, flows, sections)
    assert doc.strip()
    assert "# 통합 사양서: care" in doc
    # Part A — 전체 조망 3장
    assert "## 목차" in doc
    assert "## 1. 기능영역 일람" in doc
    assert "## 2. 서비스 전체 화면 맵" in doc
    assert "## 3. 서비스 전체 대표 플로우" in doc
    # Part B — 영역 장은 4부터, B-1~B-8 한 세트
    assert "## 4. 인증" in doc
    for sub in ("### 4-1. 개요", "### 4-2. 화면 맵", "### 4-3. 대표 플로우",
                "### 4-4. 화면별 사양", "### 4-5. 상태에 따른 차이", "### 4-6. 오류 정리",
                "### 4-7. 다른 기능에 미치는 영향", "### 4-8. 미확인"):
        assert sub in doc, sub
    assert "#### 화면 A. 로그인 `/login`" in doc   # 화면은 영역 장 아래 4단계
    assert "로그인해 서비스에 들어간다." in doc      # 영역 요약(B-1)이 실린다
    assert "ログイン" in doc                        # 게이트 통과 문구가 실려야 한다
    assert "[1. 기능영역 일람](#1-기능영역-일람)" in doc   # 목차 앵커(프론트 슬러그 일치)
    assert "[4. 인증](#4-인증)" in doc                     # 일람 → 영역 장 링크


def test_assemble_accepts_legacy_single_area_flows(clone):
    """옛 형식({normal,exception})의 flows 도 받아야 한다(직전 버전 source_data 호환)."""
    from app.services.spec_screen_service import assemble_screen_document
    area_info = {"order": ["인증"], "route_area": {"/login": "인증"}, "overview": {}}
    doc = assemble_screen_document(
        "care", area_info, [(SCREEN, _spec())],
        {"normal": [{"title": "가입", "steps": ["/login"]}], "exception": []})
    assert "### 4-3. 대표 플로우" in doc and "가입" in doc


def test_screen_dict_roundtrip():
    """source_data 저장을 위한 Screen↔dict 왕복이 손실 없어야 한다."""
    from app.services.spec_screen_service import _screen_to_dict, _screen_from_dict
    sc = Screen(id="s1", name="로그인", route="/login", kind="page",
                area="인증", discriminator="'loginPage'",
                component_files=["src/app/login/LoginClient.tsx"])
    back = _screen_from_dict(_screen_to_dict(sc))
    for f in ("id", "name", "route", "kind", "area", "discriminator", "component_files"):
        assert getattr(back, f) == getattr(sc, f)


@pytest.mark.asyncio
async def test_generate_screen_spec_seed_skips_survey(clone, monkeypatch):
    """seed(이미 조사된 스펙)를 주면 인벤토리·조사(opus)를 건너뛰고 조립만 한다."""
    import app.services.spec_screen_service as svc

    # 조사·인벤토리·플로우(=opus)를 감시/차단: seed 경로는 이들을 부르면 안 된다.
    called = {"survey": 0, "inventory": 0}

    async def _no_survey(*a, **k):
        called["survey"] += 1
        return None

    async def _no_inventory(*a, **k):
        called["inventory"] += 1
        return []

    async def _flows(project, clone_, area, pairs):
        return {"normal": [], "exception": []}, []

    _stub_area_artifacts(monkeypatch, svc)
    monkeypatch.setattr(svc, "survey_screen", _no_survey)
    monkeypatch.setattr(svc, "_inventory_all_screens", _no_inventory)
    monkeypatch.setattr(svc, "build_flows", _flows)
    # generate_screen_spec 은 ensure_spec_clone 을 함수 안에서 원본 모듈로부터 import 한다.
    import app.services.spec_code_verifier as scv
    monkeypatch.setattr(scv, "ensure_spec_clone", _async_return(clone))

    saved = {}
    _install_fake_db(monkeypatch, svc, saved)

    project = _FakeProject(id=218, name="care", repository_url="x", repository_branch="dev2")
    seed = {
        "screens": [{"id": "login", "name": "로그인", "route": "/login", "kind": "page",
                     "component_files": ["src/app/login/LoginClient.tsx"]}],
        "specs": {"login": _spec()},
        # areas 를 실어 두면 derive_areas(AI) 를 부르지 않는다(테스트가 opus 안 탐).
        "areas": {"order": ["인증"], "route_area": {"/login": "인증"}, "overview": {"인증": "x"}},
    }
    await svc.generate_screen_spec(1, project, seed=seed)

    assert called["survey"] == 0 and called["inventory"] == 0   # opus 조사 경로 안 탐
    assert saved.get("status") == "completed"
    assert "### 4-4. 화면별 사양" in (saved.get("spec_markdown") or "")
    assert saved.get("kind_written") is True                    # source_data/커밋도 기록됨
    assert (saved.get("source_data") or {}).get("specs", {}).get("login")


@pytest.mark.asyncio
async def test_generate_screen_spec_attaches_ticket_change_log(clone, monkeypatch):
    """v2 사양에도 변경이력(완료 SPEC 티켓 파생)을 결정적으로 붙인다.

    변경이력은 사양 본문(코드 기반)과 무관한 티켓 파생물이므로, 엔진이 v1/v2 로 갈려도
    오른쪽 변경이력 패널이 v2 에서도 떠야 한다. v1 의 `_build_change_log` 를 재사용한다.
    """
    import datetime as _dt
    import app.services.spec_screen_service as svc
    import app.services.project_spec_service as v1

    async def _no_survey(*a, **k): return None
    async def _no_inventory(*a, **k): return []
    async def _flows(project, clone_, area, pairs): return {"normal": [], "exception": []}, []
    _stub_area_artifacts(monkeypatch, svc)
    monkeypatch.setattr(svc, "survey_screen", _no_survey)
    monkeypatch.setattr(svc, "_inventory_all_screens", _no_inventory)
    monkeypatch.setattr(svc, "build_flows", _flows)
    import app.services.spec_code_verifier as scv
    monkeypatch.setattr(scv, "ensure_spec_clone", _async_return(clone))

    # 완료 SPEC 티켓 하나를 돌려주도록 v1 의 티켓 조회를 대체(실 DB 없이 부착 경로만 검증).
    class _Cat:
        value = "spec"
    class _Ticket:
        id = 42
        title = "로그인 안내 문구 변경"
        commit_url = "http://example/commit/42"
        created_time = _dt.datetime(2026, 7, 1)
        category = _Cat()
    async def _fake_fetch(pid):
        return [_Ticket()]
    monkeypatch.setattr(v1, "_fetch_completed_tickets", _fake_fetch)

    saved = {}
    _install_fake_db(monkeypatch, svc, saved)
    project = _FakeProject(id=218, name="care", repository_url="x", repository_branch="dev2")
    seed = {
        "screens": [{"id": "login", "name": "로그인", "route": "/login", "kind": "page",
                     "component_files": ["src/app/login/LoginClient.tsx"]}],
        "specs": {"login": _spec()},
        "areas": {"order": ["인증"], "route_area": {"/login": "인증"}, "overview": {"인증": "x"}},
    }
    await svc.generate_screen_spec(1, project, seed=seed)

    cl = saved.get("change_log")
    assert isinstance(cl, list) and len(cl) == 1          # SPEC 티켓 1건이 변경이력에 실림
    assert cl[0]["id"] == 42 and cl[0]["title"] == "로그인 안내 문구 변경"
    assert cl[0]["commit_url"] == "http://example/commit/42"


@pytest.mark.asyncio
async def test_change_log_failure_does_not_break_generation(clone, monkeypatch):
    """변경이력 생성이 실패해도(예외) 사양 생성은 완료되어야 한다(빈 배열로 폴백)."""
    import app.services.spec_screen_service as svc
    import app.services.project_spec_service as v1

    async def _no_survey(*a, **k): return None
    async def _no_inventory(*a, **k): return []
    async def _flows(project, clone_, area, pairs): return {"normal": [], "exception": []}, []
    _stub_area_artifacts(monkeypatch, svc)
    monkeypatch.setattr(svc, "survey_screen", _no_survey)
    monkeypatch.setattr(svc, "_inventory_all_screens", _no_inventory)
    monkeypatch.setattr(svc, "build_flows", _flows)
    import app.services.spec_code_verifier as scv
    monkeypatch.setattr(scv, "ensure_spec_clone", _async_return(clone))

    async def _boom(pid):
        raise RuntimeError("DB down")
    monkeypatch.setattr(v1, "_fetch_completed_tickets", _boom)

    saved = {}
    _install_fake_db(monkeypatch, svc, saved)
    project = _FakeProject(id=218, name="care", repository_url="x", repository_branch="dev2")
    seed = {
        "screens": [{"id": "login", "name": "로그인", "route": "/login", "kind": "page",
                     "component_files": ["src/app/login/LoginClient.tsx"]}],
        "specs": {"login": _spec()},
        "areas": {"order": ["인증"], "route_area": {"/login": "인증"}, "overview": {"인증": "x"}},
    }
    await svc.generate_screen_spec(1, project, seed=seed)

    assert saved.get("status") == "completed"             # 생성은 막히지 않음
    assert saved.get("change_log") == []                  # 실패 → 빈 배열 폴백


def test_v2_migration_columns_registered():
    """기동 마이그레이션에 v2 3컬럼이 등록되어 있어야 한다(없으면 프로덕션에서 조용히 실패)."""
    from app.models.database import _COLUMN_MIGRATIONS
    cols = {(t, c) for t, c, _ in _COLUMN_MIGRATIONS}
    for c in ("source_data", "last_surveyed_commit", "kind"):
        assert ("project_specs", c) in cols


# ---- 위 테스트용 최소 헬퍼 ----

def _stub_area_artifacts(monkeypatch, svc, calls=None):
    """영역 요약·영역횡단 플로우(=opus)를 막는다. `calls` 를 주면 호출 영역을 기록한다.

    이걸 빼먹으면 파이프라인 테스트가 **실제 Claude CLI를 호출**한다(느리고 비결정적).
    """
    async def _synth(project, clone_, area, area_pairs):
        if calls is not None:
            calls.setdefault("synth", []).append(area)
        return {"overview": f"{area} 개요"}

    async def _gflows(project, clone_, pairs, area_info):
        if calls is not None:
            calls.setdefault("global", []).append(True)
        return {"normal": [], "exception": []}, []

    monkeypatch.setattr(svc, "build_area_synthesis", _synth)
    monkeypatch.setattr(svc, "build_global_flows", _gflows)


def _async_return(value):
    async def _f(*a, **k):
        return value
    return _f


class _FakeProject:
    def __init__(self, **kw):
        self.__dict__.update(kw)


def _install_fake_db(monkeypatch, svc, saved):
    """generate_screen_spec 안에서 여는 async_session_maker + ProjectSpec 조회/저장을 가로챈다."""
    class _Row:
        def __init__(self):
            self.id = 1
            self.status = "generating"
            self.kind = "screen"
            self.source_data = None
        def _capture(self):
            saved["status"] = self.status
            saved["spec_markdown"] = getattr(self, "spec_markdown", None)
            saved["source_data"] = getattr(self, "source_data", None)
            saved["change_log"] = getattr(self, "change_log", "__unset__")
            saved["kind_written"] = getattr(self, "last_surveyed_commit", "__unset__") != "__unset__"

    row = _Row()

    class _Result:
        def scalar_one_or_none(self):
            return row

    class _Session:
        async def __aenter__(self): return self
        async def __aexit__(self, *a): return False
        async def execute(self, *a, **k): return _Result()
        async def commit(self):
            row._capture()

    import app.models.database as dbmod
    monkeypatch.setattr(dbmod, "async_session_maker", lambda: _Session())
    import app.services.project_spec_service as pss
    monkeypatch.setattr(pss, "async_session_maker", lambda: _Session())


# --- 증분 갱신 (§6.5) --------------------------------------------------------

def test_affected_screen_ids_by_evidence_overlap():
    """변경 파일을 근거/컴포넌트로 쓰는 화면만 영향으로 잡는다."""
    from app.services.spec_screen_service import _affected_screen_ids
    sd = {
        "screens": [
            {"id": "login", "component_files": ["src/app/login/LoginClient.tsx"]},
            {"id": "signup", "component_files": ["src/app/signup/SignupClient.tsx"]},
            {"id": "onboarding", "component_files": []},
        ],
        "specs": {
            # onboarding 은 component_files 는 없지만 gated 스펙 근거파일로 걸린다
            "onboarding": _spec(elements=[{"desc": "제목", "text_ja": "ログイン",
                                           "evidence_file": "src/components/onboarding/OnboardingFlow.tsx"}]),
        },
    }
    changed = {"src/app/login/LoginClient.tsx", "src/components/onboarding/OnboardingFlow.tsx"}
    assert _affected_screen_ids(sd, changed) == {"login", "onboarding"}   # signup 은 안 걸림
    assert _affected_screen_ids(sd, {"src/lib/unrelated.ts"}) == set()


def test_changed_routes_picks_page_files_only():
    from app.services.spec_screen_service import _changed_routes
    changed = {
        "src/app/billing/page.tsx",              # → /billing
        "src/app/(auth)/signup/page.tsx",        # → /signup (route group 제거)
        "src/components/Foo.tsx",                # 페이지 아님
        "src/app/login/LoginClient.tsx",         # 페이지 아님
    }
    assert _changed_routes(changed) == {"/billing", "/signup"}


def test_changed_files_since_none_without_base():
    """base 가 없으면(첫 생성) None → 전체 조사 폴백 신호."""
    from app.services.spec_screen_service import _changed_files_since
    assert _changed_files_since("/tmp/whatever", None) is None


@pytest.mark.asyncio
async def test_generate_incremental_resurveys_only_affected(clone, monkeypatch):
    """직전 v2 스펙 + 변경파일이 있으면, 인벤토리 전체 재실행 없이 영향 화면만 재조사한다."""
    import app.services.spec_screen_service as svc

    surveyed = []

    async def fake_survey(project, clone_, sc, siblings=None):
        surveyed.append(sc.id)
        return {"when_shown": [], "elements": [], "inputs": [], "errors": [], "unconfirmed": []}

    async def fake_remediate(project, clone_, sc, gated):
        return gated, {"before": 1, "after": 1, "added": 0}

    async def fake_flows(project, clone_, area, pairs):
        return {"normal": [], "exception": []}, []

    inventory_called = {"n": 0}

    async def fake_inventory(project, clone_):
        inventory_called["n"] += 1
        return []

    monkeypatch.setattr(svc, "survey_screen", fake_survey)
    monkeypatch.setattr(svc, "remediate_screen", fake_remediate)
    monkeypatch.setattr(svc, "build_flows", fake_flows)
    _stub_area_artifacts(monkeypatch, svc)
    monkeypatch.setattr(svc, "_inventory_all_screens", fake_inventory)
    # 변경 파일: login 의 근거파일만
    monkeypatch.setattr(svc, "_changed_files_since",
                        lambda c, b: {"src/app/login/LoginClient.tsx"})
    # 변경 라우트 없음(page.tsx 아님)
    import app.services.spec_code_verifier as scv
    monkeypatch.setattr(scv, "ensure_spec_clone", _async_return(clone))

    prior_sd = {
        "screens": [
            {"id": "login", "name": "로그인", "route": "/login", "kind": "page",
             "component_files": ["src/app/login/LoginClient.tsx"]},
            {"id": "signup", "name": "회원가입", "route": "/signup", "kind": "page",
             "component_files": ["src/app/signup/SignupClient.tsx"]},
        ],
        "specs": {
            "login": _spec(),                 # 근거 = login 파일(변경됨) → 영향
            "signup": _spec(elements=[]),      # 근거파일 없음 → component(signup) 만 → 미영향
        },
        # areas 재사용 → derive_areas(AI) 안 부름.
        "areas": {"order": ["인증"],
                  "route_area": {"/login": "인증", "/signup": "인증"},
                  "overview": {"인증": "x"}},
    }
    saved = {}
    _install_prior_and_capture(monkeypatch, svc, prior_sd, "OLDBASE", saved)

    project = _FakeProject(id=218, name="care", repository_url="x", repository_branch="dev2")
    await svc.generate_screen_spec(2, project)   # seed 없음 → 증분 경로

    assert inventory_called["n"] == 0            # 전체 인벤토리 재실행 안 함
    assert surveyed == ["login"]                 # 영향받은 login 만 재조사, signup 은 캐시 재사용
    assert saved.get("status") == "completed"
    assert "### 4-4. 화면별 사양" in (saved.get("spec_markdown") or "")


def _install_prior_and_capture(monkeypatch, svc, prior_source_data, prior_commit, saved):
    """직전 완료 v2 스펙 조회 + 저장을 가로챈다(증분 테스트용)."""
    class _Prior:
        source_data = prior_source_data
        last_surveyed_commit = prior_commit
    class _Row:
        def __init__(self):
            self.id = 2; self.status = "generating"
        def _capture(self):
            saved["status"] = self.status
            saved["spec_markdown"] = getattr(self, "spec_markdown", None)
            saved["source_data"] = getattr(self, "source_data", None)

    row = _Row()
    state = {"calls": 0}   # 세션이 여러 번 열려도 공유(첫 execute=prior, 이후=row)
    class _Result:
        def __init__(self, val): self._val = val
        def scalar_one_or_none(self): return self._val
    class _Session:
        async def __aenter__(self): return self
        async def __aexit__(self, *a): return False
        async def execute(self, *a, **k):
            state["calls"] += 1
            return _Result(_Prior() if state["calls"] == 1 else row)
        async def commit(self): row._capture()
    import app.models.database as dbmod
    monkeypatch.setattr(dbmod, "async_session_maker", lambda: _Session())
    import app.services.project_spec_service as pss
    monkeypatch.setattr(pss, "async_session_maker", lambda: _Session())


# --- 3-0/3-1 기능영역 + 목차 (§6.3) -----------------------------------------

def test_fallback_areas_groups_by_segment():
    """AI 없이 라우트 상위 세그먼트로 묶고, 모든 라우트가 배정된다."""
    from app.services.spec_screen_service import _fallback_areas
    a = _fallback_areas(["/login", "/elderly", "/elderly/x", "/billing"])
    assert a["route_area"]["/login"] == "login"
    assert a["route_area"]["/elderly"] == "elderly"
    assert a["route_area"]["/elderly/x"] == "elderly"     # 같은 세그먼트 → 같은 영역
    assert a["route_area"]["/billing"] == "billing"
    assert set(a["order"]) == {"login", "elderly", "billing"}


@pytest.mark.asyncio
async def test_derive_areas_falls_back_when_ai_fails(monkeypatch, clone):
    """AI 응답이 마커 없음이면 결정적 폴백."""
    import app.services.spec_screen_service as svc
    async def bad(*a, **k): return "no markers here"
    monkeypatch.setattr(svc.claude_service, "_run_claude", bad)
    screens = [Screen("s1", "로그인", "/login", "page"),
               Screen("s2", "결제", "/billing", "page")]
    a = await svc.derive_areas("care", clone, screens)
    assert set(a["route_area"]) == {"/login", "/billing"}   # 전부 배정


@pytest.mark.asyncio
async def test_derive_areas_uses_ai_grouping(monkeypatch, clone):
    """AI 가 낸 영역/개요를 파싱하고, 누락 라우트는 '기타'로 마무리한다."""
    import app.services.spec_screen_service as svc, json as _json
    async def ai(*a, **k):
        return ("<<<AREAS_JSON>>>" + _json.dumps({"areas": [
            {"name": "인증·온보딩", "routes": ["/login", "/signup"], "overview": "로그인·가입"},
        ]}) + "<<<END_AREAS_JSON>>>")
    monkeypatch.setattr(svc.claude_service, "_run_claude", ai)
    screens = [Screen("a", "로그인", "/login", "page"),
               Screen("b", "가입", "/signup", "page"),
               Screen("c", "결제", "/billing", "page")]   # AI 가 빠뜨림 → 기타
    a = await svc.derive_areas("care", clone, screens)
    assert a["route_area"]["/login"] == "인증·온보딩"
    assert a["route_area"]["/billing"] == "기타"
    assert a["overview"]["인증·온보딩"] == "로그인·가입"


def test_build_toc_lists_every_screen_under_its_area():
    """목차는 QA가 **테스트할 그 화면으로 바로 뛰게** 해야 한다 — 상위 몇 줄로는 못 한다."""
    from app.services.spec_screen_service import _build_toc
    pairs = [
        (Screen("a", "로그인", "/login", "page"), {"elements": [], "errors": [], "inputs": []}),
        (Screen("b", "회원가입", "/signup", "page"), {"elements": [], "errors": [], "inputs": []}),
        (Screen("c", "청구", "/billing", "page"), {"elements": [], "errors": [], "inputs": []}),
    ]
    area_info = {"order": ["인증", "결제"],
                 "route_area": {"/login": "인증", "/signup": "인증", "/billing": "결제"},
                 "overview": {}}
    toc = _build_toc(pairs, area_info)
    assert toc.startswith("## 목차")
    # Part A
    assert "- [1. 기능영역 일람](#1-기능영역-일람)" in toc
    assert "- [2. 서비스 전체 화면 맵](#2-서비스-전체-화면-맵)" in toc
    assert "- [3. 서비스 전체 대표 플로우](#3-서비스-전체-대표-플로우)" in toc
    # Part B — 영역 장(0단) → 소절(1단) → 화면(2단)
    assert "- [4. 인증](#4-인증)" in toc
    assert "  - [4-6. 오류 정리](#4-6-오류-정리)" in toc
    assert "    - [화면 A. 로그인 `/login`](#화면-a-로그인-login)" in toc
    assert "    - [화면 B. 회원가입 `/signup`](#화면-b-회원가입-signup)" in toc
    # 영역이 바뀌면 화면 라벨이 다시 A부터 — 5장 첫 화면은 A다
    assert "- [5. 결제](#5-결제)" in toc
    assert "    - [화면 A. 청구 `/billing`](#화면-a-청구-billing)" in toc


def test_build_toc_dedupes_repeated_slugs_like_the_frontend():
    """같은 제목이 두 번 나오면 프론트가 -1 을 붙인다 — 목차도 같은 규칙이어야 점프한다."""
    from app.services.spec_screen_service import _build_toc
    pairs = [(Screen("a", "목록", "/x", "page"), {}), (Screen("b", "목록", "/y", "page"), {})]
    area_info = {"order": ["A", "B"], "route_area": {"/x": "A", "/y": "B"}, "overview": {}}
    toc = _build_toc(pairs, area_info)
    assert "    - [화면 A. 목록 `/x`](#화면-a-목록-x)" in toc
    assert "    - [화면 A. 목록 `/y`](#화면-a-목록-y)" in toc
    assert "  - [4-1. 개요](#4-1-개요)" in toc and "  - [5-1. 개요](#5-1-개요)" in toc


def test_toc_slug_matches_frontend_rule():
    """목차 슬러그가 프론트 slugifyHeading(구두점 제거·공백→하이픈)과 같아야 링크가 점프한다."""
    from app.services.spec_screen_service import _toc_slug
    assert _toc_slug("1. 기능영역 일람") == "1-기능영역-일람"     # '.' 제거, 공백→'-'
    assert _toc_slug("인증·온보딩") == "인증온보딩"                    # '·' 제거


def test_area_chapters_follow_saved_order_and_restart_letters(clone):
    """영역 장은 저장된 순서대로 4,5,… 이고 화면 라벨은 **영역마다 A부터** 다시 시작한다."""
    from app.services.spec_screen_service import assemble_screen_document
    pairs = [
        (Screen("a", "로그인", "/login", "page"), _spec()),
        (Screen("b", "청구", "/billing", "page"), _spec(elements=[])),
    ]
    area_info = {"order": ["인증", "결제"],
                 "route_area": {"/login": "인증", "/billing": "결제"}, "overview": {}}
    doc = assemble_screen_document("care", area_info, pairs, {}, {})
    assert doc.index("## 4. 인증") < doc.index("## 5. 결제")      # order 존중
    assert "#### 화면 A. 로그인 `/login`" in doc
    assert "#### 화면 A. 청구 `/billing`" in doc                  # B 가 아니라 다시 A


# --- Part A / Part B 결정적 렌더러 -------------------------------------------

def test_area_index_links_each_area_to_its_chapter():
    """1. 기능영역 일람은 표가 아니라 **색인**이다 — 링크가 없으면 존재 이유가 없다."""
    from app.services.spec_screen_service import render_area_index
    pairs = [(Screen("a", "로그인", "/login", "page"), {}),
             (Screen("b", "청구", "/billing", "page"), {})]
    area_info = {"order": ["인증", "결제"],
                 "route_area": {"/login": "인증", "/billing": "결제"}, "overview": {}}
    md = render_area_index(pairs, area_info)
    assert "## 1. 기능영역 일람" in md
    assert "[4. 인증](#4-인증)" in md and "[5. 결제](#5-결제)" in md
    assert "원전 없음 · 화면 읽기" in md          # 지시서 3-0: 원전 유무를 병기한다
    assert "| 인증 | 1 |" in md                     # 화면 수


def test_global_map_draws_only_cross_area_moves():
    """전체 화면 맵은 **영역 간** 이동만 그린다(영역 안 이동은 그 영역 장의 전이도)."""
    from app.services.spec_screen_service import render_global_map
    pairs = [
        (Screen("a", "로그인", "/login", "page"),
         {"next": [{"when": "성공", "to": "/elderly"},          # 영역 밖 → 그린다
                   {"when": "가입", "to": "/signup"}]}),        # 같은 영역 → 안 그린다
        (Screen("b", "회원가입", "/signup", "page"), {}),
        (Screen("c", "이용자 목록", "/elderly", "page"), {}),
    ]
    area_info = {"order": ["인증", "이용자"],
                 "route_area": {"/login": "인증", "/signup": "인증", "/elderly": "이용자"},
                 "overview": {}}
    md = render_global_map(pairs, area_info)
    body = md.split("```mermaid")[1].split("```")[0]
    assert 'A0 -->|"성공"| A1' in body               # 인증 → 이용자
    assert body.count("-->") == 1                    # 영역 내 이동은 그리지 않는다
    assert "| 로그인 | 인증 | 성공 | 이용자 |" in md   # 상세 표


def test_errors_summary_collects_every_screen_error():
    """B-6 오류 정리는 화면별 사양의 errors 집계 — 원리적으로 어긋날 수 없다."""
    from app.services.spec_screen_service import render_errors_summary
    pairs = [(Screen("a", "로그인", "/login", "page"),
              {"errors": [{"case": "비밀번호 불일치", "text_ja": "ログインに失敗しました。",
                           "how": "오류 배너"},
                          {"case": "문구 폐기됨", "how": "배너"}]})]
    md = render_errors_summary(pairs, "### 4-6. 오류 정리")
    assert "| 로그인 | 비밀번호 불일치 | 「ログインに失敗しました。」 | 오류 배너 |" in md
    assert "(문구 미확인)" in md                     # 게이트 탈락도 숨기지 않는다


def test_errors_and_unconfirmed_say_none_instead_of_blank():
    """지시서: 해당 없음은 **공란으로 넘기지 말고** 그렇게 적는다."""
    from app.services.spec_screen_service import render_errors_summary, render_unconfirmed_summary
    pairs = [(Screen("a", "로그인", "/login", "page"), {})]
    assert "해당 없음." in render_errors_summary(pairs, "### 4-6. 오류 정리")
    assert "해당 없음." in render_unconfirmed_summary(pairs, "### 4-8. 미확인")


def test_unconfirmed_summary_prefixes_screen_name():
    from app.services.spec_screen_service import render_unconfirmed_summary
    pairs = [(Screen("a", "로그인", "/login", "page"),
              {"unconfirmed": ["재발송 횟수 제한을 코드에서 확인하지 못함"]})]
    md = render_unconfirmed_summary(pairs, "### 4-8. 미확인")
    assert "- (로그인) 재발송 횟수 제한을 코드에서 확인하지 못함" in md


def test_area_overview_marks_missing_synthesis_as_unconfirmed():
    """영역 요약이 실패해도 그 절만 「미확인」이고 문서는 살아야 한다."""
    from app.services.spec_screen_service import render_area_overview
    md = render_area_overview({}, "### 4-1. 개요")
    assert "미확인" in md and md.startswith("### 4-1. 개요")


# --- 영역 요약 게이트 (모델은 제안하고, 코드가 판정한다) ----------------------

def test_area_synthesis_gate_drops_unverified_quote():
    from app.services.spec_screen_service import gate_area_synthesis
    out, rejected = gate_area_synthesis(
        {"overview": "「存在しない」 라고 표시된다", "entry": "로그인 화면", "exit": "완료",
         "states": [{"state": "미인증", "effect": "「ログイン」 화면에 머문다"}],
         "impacts": ["「でっちあげ」 에 쓰인다"]},
        {"ログイン"})
    assert out["overview"] == ""                 # 미검증 인용 → 비운다
    assert out["entry"] == "로그인 화면"          # 인용 없는 문장은 그대로
    assert [s["state"] for s in out["states"]] == ["미인증"]
    assert out["impacts"] == []
    assert len(rejected) == 2


def test_area_synthesis_gate_rejects_implementation_terms():
    """지시서 2-7: 파일명·API 경로·환경변수는 본문에 내보내지 않는다. 화면 경로는 허용."""
    from app.services.spec_screen_service import gate_area_synthesis
    out, rejected = gate_area_synthesis(
        {"overview": "src/app/login/LoginClient.tsx 에서 처리한다",
         "entry": "`/login` 화면에서 시작한다",
         "exit": "/api/auth/login 을 호출하면 끝난다",
         "states": [], "impacts": ["process.env.NEXT_PUBLIC_X 를 쓴다"]},
        set())
    assert out["overview"] == "" and out["exit"] == ""
    assert out["entry"] == "`/login` 화면에서 시작한다"     # 화면 경로는 남는다
    assert out["impacts"] == []
    assert len(rejected) == 3


# --- 플로우·영역요약 캐시 (매 생성마다 다시 만들면 문서가 흔들린다) ------------

@pytest.mark.asyncio
async def test_area_artifacts_reuse_cache_when_nothing_was_resurveyed(monkeypatch, clone):
    """재조사가 없으면 플로우·영역요약을 **다시 만들지 않는다**.

    매번 다시 만들면 같은 코드에서 같은 문서가 안 나온다 — 실측으로 대표 플로우가
    28개에서 20개로 얇아졌다(파일럿 대비 절반). 화면 사양 캐시와 같은 원리로 고정한다.
    """
    import app.services.spec_screen_service as svc
    calls = {}

    async def _flows(project, clone_, area, pairs):
        calls.setdefault("flows", []).append(area)
        return {"normal": [{"title": "새로", "steps": ["/x"]}], "exception": []}, []

    monkeypatch.setattr(svc, "build_flows", _flows)
    _stub_area_artifacts(monkeypatch, svc, calls)

    pairs = [(Screen("a", "로그인", "/login", "page"), _spec())]
    area_info = {"order": ["인증"], "route_area": {"/login": "인증"}, "overview": {}}
    prior_flows = {"인증": {"normal": [{"title": "기존", "steps": ["/login"]}], "exception": []},
                   svc.GLOBAL_FLOW_KEY: {"normal": [{"title": "전체", "steps": ["/login"]}],
                                         "exception": []}}
    prior_sections = {"인증": {"overview": "기존 개요"}}

    flows, sections = await svc._build_area_artifacts(
        "care", clone, area_info, pairs, prior_flows, prior_sections, dirty_areas=set())

    assert calls == {}                                        # AI 호출 0
    assert flows["인증"]["normal"][0]["title"] == "기존"        # 그대로 재사용
    assert flows[svc.GLOBAL_FLOW_KEY]["normal"][0]["title"] == "전체"
    assert sections["인증"]["overview"] == "기존 개요"


@pytest.mark.asyncio
async def test_area_artifacts_regenerate_only_the_dirty_area(monkeypatch, clone):
    """재조사된 화면이 있는 영역만 다시 만든다 — 나머지는 캐시 그대로."""
    import app.services.spec_screen_service as svc
    calls = {}

    async def _flows(project, clone_, area, pairs):
        calls.setdefault("flows", []).append(area)
        return {"normal": [{"title": f"{area} 새로", "steps": ["/x"]}], "exception": []}, []

    monkeypatch.setattr(svc, "build_flows", _flows)
    _stub_area_artifacts(monkeypatch, svc, calls)

    pairs = [(Screen("a", "로그인", "/login", "page"), _spec()),
             (Screen("b", "청구", "/billing", "page"), _spec())]
    area_info = {"order": ["인증", "결제"],
                 "route_area": {"/login": "인증", "/billing": "결제"}, "overview": {}}
    prior_flows = {"인증": {"normal": [{"title": "기존인증", "steps": ["/login"]}], "exception": []},
                   "결제": {"normal": [{"title": "기존결제", "steps": ["/billing"]}], "exception": []},
                   svc.GLOBAL_FLOW_KEY: {"normal": [{"title": "전체", "steps": ["/login"]}],
                                         "exception": []}}
    prior_sections = {"인증": {"overview": "A"}, "결제": {"overview": "B"}}

    flows, sections = await svc._build_area_artifacts(
        "care", clone, area_info, pairs, prior_flows, prior_sections, dirty_areas={"결제"})

    assert calls.get("flows") == ["결제"] and calls.get("synth") == ["결제"]
    assert flows["인증"]["normal"][0]["title"] == "기존인증"      # 캐시
    assert flows["결제"]["normal"][0]["title"] == "결제 새로"      # 재생성
    assert "global" not in calls                                  # 영역 구성 그대로 → 전체 플로우 재사용


@pytest.mark.asyncio
async def test_global_flows_regenerate_when_the_area_set_changes(monkeypatch, clone):
    """영역이 새로 생기면 영역 횡단 플로우는 낡은다 — 그때만 다시 만든다."""
    import app.services.spec_screen_service as svc
    calls = {}

    async def _flows(project, clone_, area, pairs):
        return {"normal": [{"title": "f", "steps": ["/x"]}], "exception": []}, []

    async def _global(project, clone_, pairs, ai):
        calls.setdefault("global", []).append(True)
        return {"normal": [{"title": "새 전체", "steps": ["/login"]}], "exception": []}, []

    async def _synth(project, clone_, area, area_pairs):
        return {"overview": f"{area} 개요"}

    monkeypatch.setattr(svc, "build_flows", _flows)
    monkeypatch.setattr(svc, "build_global_flows", _global)   # 재생성 성공(비어있지 않음)
    monkeypatch.setattr(svc, "build_area_synthesis", _synth)

    pairs = [(Screen("a", "로그인", "/login", "page"), _spec()),
             (Screen("b", "청구", "/billing", "page"), _spec())]
    area_info = {"order": ["인증", "결제"],
                 "route_area": {"/login": "인증", "/billing": "결제"}, "overview": {}}
    prior_flows = {"인증": {"normal": [{"title": "기존", "steps": ["/login"]}], "exception": []},
                   svc.GLOBAL_FLOW_KEY: {"normal": [{"title": "전체", "steps": ["/login"]}],
                                         "exception": []}}     # '결제' 가 없다 = 영역 구성이 바뀜
    flows, _ = await svc._build_area_artifacts(
        "care", clone, area_info, pairs, prior_flows, {}, dirty_areas=set())
    assert calls.get("global") == [True]
    assert flows[svc.GLOBAL_FLOW_KEY]["normal"][0]["title"] == "새 전체"   # 새로 만든 결과로 대체


# --- 증분 커버리지 홀 + force_full (이번 사건의 재발 방지) --------------------

@pytest.fixture
def routed_clone(tmp_path):
    """page.tsx 가 두 개(=라우트 2개) 있는 클론."""
    for route in ("login", "billing"):
        d = tmp_path / "src" / "app" / route
        d.mkdir(parents=True)
        (d / "page.tsx").write_text("export default function P(){return <div>x</div>}",
                                    encoding="utf-8")
    return str(tmp_path)


@pytest.mark.asyncio
async def test_incremental_picks_up_routes_never_surveyed(routed_clone, monkeypatch):
    """직전 목록이 **불완전**하면 증분은 그 구멍을 영원히 못 메운다 — 매번 미조사 라우트를 편입한다.

    이번 사건의 직접 원인: 인증 한 영역만 담긴 파일럿을 시드로 물려받아, 이후 모든
    재생성이 '직전 목록 + 변경분'만 봐서 나머지 영역이 통째로 빠진 채 굳었다.
    """
    import app.services.spec_screen_service as svc
    detected = []

    async def fake_detect(project, clone_, route):
        detected.append(route)
        return [Screen(id=f"s_{route.strip('/')}", name=route, route=route, kind="page")]

    async def fake_survey(project, clone_, sc, siblings=None):
        return {"when_shown": [], "elements": [], "inputs": [], "errors": [], "unconfirmed": []}

    async def fake_remediate(project, clone_, sc, gated):
        return gated, {}

    async def fake_flows(project, clone_, area, pairs):
        return {"normal": [], "exception": []}, []

    monkeypatch.setattr(svc, "detect_screens", fake_detect)
    monkeypatch.setattr(svc, "survey_screen", fake_survey)
    monkeypatch.setattr(svc, "remediate_screen", fake_remediate)
    monkeypatch.setattr(svc, "build_flows", fake_flows)
    _stub_area_artifacts(monkeypatch, svc)
    monkeypatch.setattr(svc, "_changed_files_since", lambda c, b: set())   # 변경 없음
    import app.services.spec_code_verifier as scv
    monkeypatch.setattr(scv, "ensure_spec_clone", _async_return(routed_clone))

    prior_sd = {
        "screens": [{"id": "login", "name": "로그인", "route": "/login", "kind": "page",
                     "component_files": []}],
        "specs": {"login": _spec()},
        "areas": {"order": ["인증"], "route_area": {"/login": "인증"}, "overview": {}},
    }
    saved = {}
    _install_prior_and_capture(monkeypatch, svc, prior_sd, "BASE", saved)
    project = _FakeProject(id=218, name="care", repository_url="x", repository_branch="dev2")
    await svc.generate_screen_spec(2, project)

    assert detected == ["/billing"]                     # 한 번도 조사 안 된 라우트를 편입
    assert saved.get("status") == "completed"
    routes = {s["route"] for s in (saved.get("source_data") or {})["screens"]}
    assert routes == {"/login", "/billing"}


@pytest.mark.asyncio
async def test_force_full_ignores_prior_and_reinventories(clone, monkeypatch):
    """force_full 은 직전 결과·시드를 전부 무시하고 전체 인벤토리부터 다시 돈다."""
    import app.services.spec_screen_service as svc
    inventory = {"n": 0}

    async def fake_inventory(project, clone_):
        inventory["n"] += 1
        return [Screen(id="login", name="로그인", route="/login", kind="page")]

    async def fake_survey(project, clone_, sc, siblings=None):
        return {"when_shown": [], "elements": [], "inputs": [], "errors": [], "unconfirmed": []}

    async def fake_remediate(project, clone_, sc, gated):
        return gated, {}

    async def fake_flows(project, clone_, area, pairs):
        return {"normal": [], "exception": []}, []

    async def fake_areas(project, clone_, screens):
        return {"order": ["인증"], "route_area": {"/login": "인증"}, "overview": {}}

    monkeypatch.setattr(svc, "_inventory_all_screens", fake_inventory)
    monkeypatch.setattr(svc, "survey_screen", fake_survey)
    monkeypatch.setattr(svc, "remediate_screen", fake_remediate)
    monkeypatch.setattr(svc, "build_flows", fake_flows)
    monkeypatch.setattr(svc, "derive_areas", fake_areas)
    async def _no_flows(project, clone_, area, pairs):
        return {"normal": [], "exception": []}, []
    monkeypatch.setattr(svc, "build_flows", _no_flows)
    _stub_area_artifacts(monkeypatch, svc)
    import app.services.spec_code_verifier as scv
    monkeypatch.setattr(scv, "ensure_spec_clone", _async_return(clone))

    saved = {}
    _install_fake_db(monkeypatch, svc, saved)
    project = _FakeProject(id=218, name="care", repository_url="x", repository_branch="dev2")
    seed = {"screens": [{"id": "ghost", "name": "유령", "route": "/ghost", "kind": "page"}],
            "specs": {"ghost": _spec()}}
    await svc.generate_screen_spec(1, project, seed=seed, force_full=True)

    assert inventory["n"] == 1                                   # 시드를 무시하고 인벤토리 실행
    routes = {s["route"] for s in (saved.get("source_data") or {})["screens"]}
    assert routes == {"/login"} and "/ghost" not in routes


def test_areas_are_rederived_when_saved_map_cannot_place_a_new_screen():
    """저장된 영역맵이 새 화면을 못 담으면 그대로 쓰면 안 된다(전부 '기타'로 떨어진다)."""
    from app.services.spec_screen_service import _screen_area
    saved = {"/login": "인증"}
    assert _screen_area(Screen("a", "로그인", "/login", "page"), saved) == "인증"
    assert _screen_area(Screen("b", "청구", "/billing", "page"), saved) == "기타"


def test_generate_request_schema_has_force_full():
    from app.api.schemas import ProjectSpecGenerateRequest
    assert ProjectSpecGenerateRequest(project_id=1).force_full is False
    assert ProjectSpecGenerateRequest(project_id=1, force_full=True).force_full is True


# --- 인용 게이트: 중첩 「」 오검출 (옳은 값을 거부하면 안 된다) ----------------

def test_quote_gate_accepts_nested_bracket_fragment():
    """일본어 화면 문구 **자체가** 「」를 품는다 — 그걸 다시 인용하면 중첩이 된다.

    실측(영역 요약 폐기 6건 중 5건): `まだケアマネジャーが登録されていません。「追加」から
    登録してください。` 를 인용했더니 정규식이 `まだケアマネジャーが登録されていません。「追加`
    까지만 집어, 코드에 실재하는 문구인데도 통째로 폐기됐다.
    """
    from app.services.spec_screen_service import quote_verified
    allowed = {"まだケアマネジャーが登録されていません。「追加」から登録してください。"}
    assert quote_verified("まだケアマネジャーが登録されていません。「追加", allowed)
    # 딸려 나온 여는 괄호를 떼면 실재하는 문구의 일부다 → 통과(부분 인용은 허용).
    assert quote_verified("「認定日", {"認定日を入力してください"})
    # 어느 문구에도 없는 조각은 여전히 탈락한다.
    assert quote_verified("「有効期限", {"認定日を入力してください"}) is False


def test_quote_gate_still_rejects_invention():
    """느슨해져도 **지어낸 문구**는 여전히 막아야 한다 — 게이트의 존재 이유다."""
    from app.services.spec_screen_service import quote_verified
    assert quote_verified("存在しないボタン", {"ログイン", "新規登録"}) is False


def test_quote_gate_does_not_allow_splicing_two_literals():
    """두 문구를 이어 붙인 것은 어느 화면에도 그렇게 안 보인다 — 통과시키면 안 된다."""
    from app.services.spec_screen_service import quote_verified
    assert quote_verified("ログイン新規登録", {"ログイン", "新規登録"}) is False


def test_area_synthesis_keeps_nested_quote_sentence():
    """게이트 수정이 실제 영역 요약 경로에 걸려 있어야 한다(단위 함수만 고치면 소용없다)."""
    from app.services.spec_screen_service import gate_area_synthesis
    allowed = {"まだ「一緒に働く施設」に登録がありません"}
    out, rejected = gate_area_synthesis(
        {"overview": "「まだ「一緒に働く施設」に登録がありません」 라고 안내된다",
         "entry": "", "exit": "", "states": [], "impacts": []}, allowed)
    assert out["overview"] and rejected == []


@pytest.mark.asyncio
async def test_force_artifacts_rebuilds_prose_without_resurveying(clone, monkeypatch):
    """force_artifacts 는 화면 조사 캐시를 그대로 두고 플로우·영역 요약만 다시 만든다."""
    import app.services.spec_screen_service as svc
    surveyed, calls = [], {}

    async def fake_survey(project, clone_, sc, siblings=None):
        surveyed.append(sc.id)
        return {"elements": [], "inputs": [], "errors": [], "unconfirmed": []}

    async def fake_flows(project, clone_, area, pairs):
        calls.setdefault("flows", []).append(area)
        return {"normal": [{"title": "새 플로우", "steps": ["/login"]}], "exception": []}, []

    monkeypatch.setattr(svc, "survey_screen", fake_survey)
    monkeypatch.setattr(svc, "remediate_screen",
                        lambda p, c, s, g: _async_return((g, {}))())
    monkeypatch.setattr(svc, "build_flows", fake_flows)
    _stub_area_artifacts(monkeypatch, svc, calls)
    monkeypatch.setattr(svc, "_changed_files_since", lambda c, b: set())
    import app.services.spec_code_verifier as scv
    monkeypatch.setattr(scv, "ensure_spec_clone", _async_return(clone))

    prior_sd = {
        "screens": [{"id": "login", "name": "로그인", "route": "/login", "kind": "page",
                     "component_files": []}],
        "specs": {"login": _spec()},
        "areas": {"order": ["인증"], "route_area": {"/login": "인증"}, "overview": {}},
        # 낡은 기준으로 만들어진 산출물 — force_artifacts 면 이걸 믿지 않는다.
        "flows": {"인증": {"normal": [{"title": "낡은 플로우", "steps": ["/x"]}], "exception": []},
                  svc.GLOBAL_FLOW_KEY: {"normal": [{"title": "낡은 전체", "steps": ["/x"]}],
                                        "exception": []}},
        "area_sections": {"인증": {"overview": "낡은 개요"}},
    }
    saved = {}
    _install_prior_and_capture(monkeypatch, svc, prior_sd, "BASE", saved)
    project = _FakeProject(id=218, name="care", repository_url="x", repository_branch="dev2")
    await svc.generate_screen_spec(2, project, force_artifacts=True)

    assert surveyed == []                                  # 화면은 다시 조사하지 않는다
    assert calls.get("flows") == ["인증"] and calls.get("synth") == ["인증"]
    sd = saved.get("source_data") or {}
    assert sd["flows"]["인증"]["normal"][0]["title"] == "새 플로우"
    assert sd["area_sections"]["인증"]["overview"] == "인증 개요"


def test_generate_request_schema_has_force_artifacts():
    from app.api.schemas import ProjectSpecGenerateRequest
    assert ProjectSpecGenerateRequest(project_id=1).force_artifacts is False
    assert ProjectSpecGenerateRequest(project_id=1, force_artifacts=True).force_artifacts is True


# --- 검수 지적 반영: 원전 병기 · 전역 맵 -------------------------------------

def test_screen_section_carries_origin_note_not_file_paths(clone):
    """지시서 2-7(구현 식별자 금지) + 2-8(원전 병기) — 그 자리는 원전 표기 자리다.

    검수 실측: 101/101 화면이 `<sub>근거: src/app/...tsx, src/app/api/...</sub>` 라서
    두 요건을 동시에 어기고 있었다. 근거 파일은 source_data 에 남으므로 추적성은 유지된다.
    """
    gated, _ = gate_screen(_spec(), clone)
    md = render_screen(gated, SCREEN, "A")
    assert "<sub>(원전 없음 · 화면 읽기)</sub>" in md
    assert "src/app" not in md and "근거:" not in md
    # 추적성은 데이터 쪽에 남아 있어야 한다.
    from app.services.spec_screen_service import verified_evidence_files
    assert verified_evidence_files(gated) == ["src/app/login/LoginClient.tsx"]


@pytest.mark.parametrize("route,path,ok", [
    ("/elderly/[id]", "/elderly/{id}", True),
    ("/elderly/[id]", "/elderly/123", True),
    ("/elderly/[id]", "/elderly", False),
    ("/elderly/[id]", "/elderly/1/care-plans", False),
    ("/elderly/[id]/care-plans/[planId]", "/elderly/9/care-plans/3", True),
    ("/login", "/login", True),
])
def test_resolve_route_area_matches_dynamic_routes(route, path, ok):
    """파라미터 경로가 정확 일치만으로는 탈락해 전역 맵에서 정상 동선이 통째로 사라졌다."""
    from app.services.spec_screen_service import resolve_route_area
    assert (resolve_route_area(path, {route: "이용자"}) == "이용자") is ok


def test_global_map_draws_normal_moves_and_folds_session_edges():
    """세션 만료는 모든 화면에 붙는 공통 규칙이라 그림을 덮는다 — 접고 문장으로 한 번만."""
    from app.services.spec_screen_service import render_global_map
    pairs = [
        (Screen("a", "이용자 일람", "/", "page"),
         {"next": [{"when": "「詳細を見る」를 누름", "to": "/elderly/{id}"},        # 정상 → 그린다
                   {"when": "세션이 만료되었다", "to": "/login"},                   # 공통 → 접는다
                   {"when": "401 로 인증 실패", "to": "/login"}]}),                 # 공통 → 접는다
        (Screen("b", "이용자 상세", "/elderly/[id]", "page"), {}),
        (Screen("c", "로그인", "/login", "page"), {}),
    ]
    area_info = {"order": ["홈", "이용자", "인증"],
                 "route_area": {"/": "홈", "/elderly/[id]": "이용자", "/login": "인증"},
                 "overview": {}}
    md = render_global_map(pairs, area_info)
    body = md.split("```mermaid")[1].split("```")[0]
    assert 'A0 -->|"「詳細を見る」를 누름"| A1' in body     # 파라미터 경로도 영역으로 해석된다
    assert body.count("-->") == 1                          # 세션 계열은 그리지 않는다
    assert "세션이 만료되면" in md and "(2건" in md          # 대신 문장으로 한 번
    assert "| 이용자 일람 | 홈 | 「詳細を見る」를 누름 | 이용자 |" in md
    assert "세션" not in md.split("### 영역을 넘나드는 이동")[1]   # 표에도 안 들어간다


# --- 검수 지적: 줄인 인용 복원 · 전이순 배열 ---------------------------------

def test_expand_truncated_restores_the_full_sentence():
    """지시서 2-2 "省略しない" — 줄여 적은 인용은 원문으로 되살린다."""
    from app.services.spec_screen_service import expand_truncated
    corpus = {"サービスエラーが発生しました。しばらくしてからお試しください。", "ログイン"}
    assert expand_truncated("サービスエラー…", corpus) == \
        "サービスエラーが発生しました。しばらくしてからお試しください。"
    assert expand_truncated("サービスエラー...", corpus) == \
        "サービスエラーが発生しました。しばらくしてからお試しください。"


def test_expand_truncated_leaves_real_ellipsis_alone():
    """말줄임표가 **원문인** 경우가 많다(`AI反映中…`) — 손대면 안 된다."""
    from app.services.spec_screen_service import expand_truncated
    assert expand_truncated("AI反映中…", {"AI反映中…"}) is None


def test_expand_truncated_refuses_when_ambiguous():
    """후보가 여럿이면 어느 것인지 알 수 없다 — 지어내지 않는다."""
    from app.services.spec_screen_service import expand_truncated
    corpus = {"保存に失敗しました。もう一度お試しください。", "保存に失敗しました。管理者にご連絡ください。"}
    assert expand_truncated("保存に失敗…", corpus) is None
    assert expand_truncated("保…", corpus) is None          # 너무 짧으면 아무거나 걸린다


def test_prose_quotes_are_restored_too(tmp_path):
    """※비고·표시조건은 문구 대조 대상이 아니라 절단된 채 실려 왔다(실측 19건)."""
    from app.services.spec_screen_service import restore_prose_quotes
    corpus = {"サービスエラーが発生しました。しばらくしてからお試しください。"}
    spec = {"notes": ["서버 오류는 전부 「サービスエラー…」 하나로 합쳐진다"],
            "next": [{"when": "「サービスエラー…」 가 뜨면", "to": "/x"}],
            "errors": [{"case": "실패", "how": "「サービスエラー…」 배너"}]}
    out, n = restore_prose_quotes(spec, corpus)
    assert n == 3
    assert "「サービスエラーが発生しました。しばらくしてからお試しください。」" in out["notes"][0]
    assert "…" not in out["next"][0]["when"] and "…" not in out["errors"][0]["how"]


def test_gate_restores_truncated_quote_instead_of_demoting(tmp_path):
    """게이트가 절단된 인용을 「미확인」으로 떨구는 대신 원문으로 되살린다."""
    src = tmp_path / "src" / "app" / "x"
    src.mkdir(parents=True)
    (src / "C.tsx").write_text(
        "setError('サービスエラーが発生しました。しばらくしてからお試しください。')\n",
        encoding="utf-8")
    spec = {"elements": [{"desc": "오류", "text_ja": "サービスエラー…",
                          "evidence_file": "src/app/x/C.tsx"}],
            "inputs": [], "errors": [], "unconfirmed": []}
    out, demoted = gate_screen(spec, str(tmp_path))
    assert demoted == []
    assert out["elements"][0]["text_ja"].endswith("お試しください。")


def test_screens_are_ordered_by_transition_not_alphabet():
    """지시서 2-1 — 화면은 **전이 순서**로. 알파벳순이면 문서가 자기 플로우와 모순된다."""
    from app.services.spec_screen_service import order_by_transition
    pairs = [
        (Screen("forgot", "비번분실", "/forgot-password", "page"), {"next": []}),
        (Screen("login", "로그인", "/login", "page"),
         {"next": [{"when": "온보딩 미완료", "to": "/onboarding"}]}),
        (Screen("onb", "온보딩", "/onboarding", "page"), {"next": []}),
        (Screen("signup", "회원가입", "/signup", "page"),
         {"next": [{"when": "가입 완료", "to": "/login"}]}),
    ]
    out = [sc.id for sc, _ in order_by_transition(pairs)]
    assert out.index("signup") < out.index("login") < out.index("onb")   # 실제 동선 순
    assert "forgot" in out and len(out) == 4                             # 고립 화면도 남는다


def test_transition_order_survives_a_cycle():
    """순환이 있어도 화면이 사라지면 안 된다."""
    from app.services.spec_screen_service import order_by_transition
    pairs = [(Screen("a", "A", "/a", "page"), {"next": [{"when": "x", "to": "/b"}]}),
             (Screen("b", "B", "/b", "page"), {"next": [{"when": "y", "to": "/a"}]})]
    out = [sc.id for sc, _ in order_by_transition(pairs)]
    assert sorted(out) == ["a", "b"]


def test_transition_order_starts_at_a_hub_not_a_dead_end():
    """종착 화면도 '들어오는 화살표 없음'이라 입구로 보인다 — 장 첫머리에 놓으면 순서가 거꾸로다.

    실측: 인증 장이 「退会手続きが完了しました」(다른 영역에서 넘어와 끝나는 화면)로 시작했다.
    """
    from app.services.spec_screen_service import order_by_transition
    pairs = [
        (Screen("done", "퇴회 완료", "/withdraw-complete", "page"), {"next": []}),
        (Screen("login", "로그인", "/login", "page"),
         {"next": [{"when": "가입", "to": "/signup"},
                   {"when": "온보딩 미완료", "to": "/onboarding"}]}),
        (Screen("signup", "회원가입", "/signup", "page"), {"next": []}),
        (Screen("onb", "온보딩", "/onboarding", "page"), {"next": []}),
    ]
    out = [sc.id for sc, _ in order_by_transition(pairs)]
    assert out[0] == "login"          # 나가는 길이 많은 쪽이 먼저
    assert out[-1] == "done"          # 종착 화면은 뒤로


# --- force_full 이어받기(resume) — 레이트리밋으로 중단된 조사 재개 --------------

@pytest.mark.asyncio
async def test_resume_reuses_stable_screen_list_and_resurveys_stale(clone, monkeypatch):
    """resume 은 **재인벤토리하지 않고** 직전 화면 목록을 고정한 채, 새 프롬프트로 아직
    조사 안 된 화면(_pv < 현재)만 다시 조사한다. 인벤토리(AI)는 실행마다 화면 수가
    흔들려서(66~101), 다시 돌리면 커버리지가 줄고 캐시가 어긋난다."""
    import app.services.spec_screen_service as svc
    surveyed, inv = [], {"n": 0}

    async def fake_inventory(project, clone_):
        inv["n"] += 1
        return []

    async def fake_survey(project, clone_, sc, siblings=None):
        surveyed.append(sc.id)
        return {"elements": [], "inputs": [], "errors": [], "unconfirmed": []}

    async def fake_areas(project, clone_, screens):
        return {"order": ["인증"], "overview": {},
                "route_area": {"/login": "인증", "/signup": "인증"}}

    async def _no_flows(project, clone_, area, pairs):
        return {"normal": [], "exception": []}, []

    monkeypatch.setattr(svc, "_inventory_all_screens", fake_inventory)
    monkeypatch.setattr(svc, "survey_screen", fake_survey)
    monkeypatch.setattr(svc, "remediate_screen", lambda p, c, s, g: _async_return((g, {}))())
    monkeypatch.setattr(svc, "derive_areas", fake_areas)
    monkeypatch.setattr(svc, "build_flows", _no_flows)
    _stub_area_artifacts(monkeypatch, svc)
    import app.services.spec_code_verifier as scv
    monkeypatch.setattr(scv, "ensure_spec_clone", _async_return(clone))

    # 직전 완성본: 2화면. login 은 이미 새 프롬프트(_pv=현재), signup 은 낡음(_pv 없음).
    fresh = dict(_spec()); fresh["_pv"] = svc.SURVEY_PROMPT_VERSION
    prior_sd = {
        "screens": [{"id": "login", "name": "로그인", "route": "/login", "kind": "page"},
                    {"id": "signup", "name": "회원가입", "route": "/signup", "kind": "page"}],
        "specs": {"login": fresh, "signup": _spec()},
        "areas": {"order": ["인증"], "overview": {},
                  "route_area": {"/login": "인증", "/signup": "인증"}},
    }
    saved = {}
    _install_prior_and_capture(monkeypatch, svc, prior_sd, "BASE", saved)
    project = _FakeProject(id=218, name="care", repository_url="x", repository_branch="dev2")
    await svc.generate_screen_spec(2, project, force_full=True, resume=True)

    assert inv["n"] == 0                        # 재인벤토리 안 함
    assert surveyed == ["signup"]               # 낡은 것만 다시 조사, login 은 재사용
    routes = {s["route"] for s in (saved.get("source_data") or {})["screens"]}
    assert routes == {"/login", "/signup"}      # 화면 목록 그대로(줄지 않음)


@pytest.mark.asyncio
async def test_resume_keeps_screen_when_fresh_survey_fails(clone, monkeypatch):
    """새 조사가 레이트리밋으로 실패해도 직전 조사로 대체해 화면이 문서에서 사라지지 않는다."""
    import app.services.spec_screen_service as svc

    async def failing_survey(project, clone_, sc, siblings=None):
        return None                              # 레이트리밋 = 빈 응답

    async def fake_areas(project, clone_, screens):
        return {"order": ["인증"], "overview": {}, "route_area": {"/signup": "인증"}}

    async def _no_flows(project, clone_, area, pairs):
        return {"normal": [], "exception": []}, []

    monkeypatch.setattr(svc, "survey_screen", failing_survey)
    monkeypatch.setattr(svc, "remediate_screen", lambda p, c, s, g: _async_return((g, {}))())
    monkeypatch.setattr(svc, "derive_areas", fake_areas)
    monkeypatch.setattr(svc, "build_flows", _no_flows)
    _stub_area_artifacts(monkeypatch, svc)
    import app.services.spec_code_verifier as scv
    monkeypatch.setattr(scv, "ensure_spec_clone", _async_return(clone))

    prior_sd = {
        "screens": [{"id": "signup", "name": "회원가입", "route": "/signup", "kind": "page"}],
        "specs": {"signup": _spec()},           # _pv 없음(낡음) → 재조사 대상
        "areas": {"order": ["인증"], "overview": {}, "route_area": {"/signup": "인증"}},
    }
    saved = {}
    _install_prior_and_capture(monkeypatch, svc, prior_sd, "BASE", saved)
    project = _FakeProject(id=218, name="care", repository_url="x", repository_branch="dev2")
    await svc.generate_screen_spec(2, project, force_full=True, resume=True)

    assert saved.get("status") == "completed"
    scr = (saved.get("source_data") or {})["screens"]
    assert [s["route"] for s in scr] == ["/signup"]   # 조사 실패했지만 화면은 남았다


@pytest.mark.asyncio
async def test_force_full_without_resume_resurveys_everything(clone, monkeypatch):
    """resume 없는 force_full 은 캐시를 버리고 전 화면을 다시 조사한다(프롬프트 전면 적용)."""
    import app.services.spec_screen_service as svc
    surveyed = []

    async def fake_inventory(project, clone_):
        return [Screen("login", "로그인", "/login", "page")]

    async def fake_survey(project, clone_, sc, siblings=None):
        surveyed.append(sc.id)
        return {"elements": [], "inputs": [], "errors": [], "unconfirmed": []}

    async def fake_areas(project, clone_, screens):
        return {"order": ["인증"], "route_area": {"/login": "인증"}, "overview": {}}

    async def _no_flows(project, clone_, area, pairs):
        return {"normal": [], "exception": []}, []

    monkeypatch.setattr(svc, "_inventory_all_screens", fake_inventory)
    monkeypatch.setattr(svc, "survey_screen", fake_survey)
    monkeypatch.setattr(svc, "remediate_screen", lambda p, c, s, g: _async_return((g, {}))())
    monkeypatch.setattr(svc, "derive_areas", fake_areas)
    monkeypatch.setattr(svc, "build_flows", _no_flows)
    _stub_area_artifacts(monkeypatch, svc)
    import app.services.spec_code_verifier as scv
    monkeypatch.setattr(scv, "ensure_spec_clone", _async_return(clone))

    prior_sd = {"screens": [{"id": "login", "name": "로그인", "route": "/login", "kind": "page"}],
                "specs": {"login": _spec()},
                "areas": {"order": ["인증"], "route_area": {"/login": "인증"}, "overview": {}}}
    saved = {}
    _install_prior_and_capture(monkeypatch, svc, prior_sd, "BASE", saved)
    project = _FakeProject(id=218, name="care", repository_url="x", repository_branch="dev2")
    await svc.generate_screen_spec(2, project, force_full=True, resume=False)

    assert surveyed == ["login"]                       # 캐시 무시하고 다시 조사


def test_generate_request_schema_has_resume():
    from app.api.schemas import ProjectSpecGenerateRequest
    assert ProjectSpecGenerateRequest(project_id=1).resume is False
    assert ProjectSpecGenerateRequest(project_id=1, resume=True).resume is True


@pytest.mark.asyncio
async def test_area_artifacts_keep_prior_when_rebuild_fails(monkeypatch, clone):
    """재생성이 레이트리밋으로 빈 결과를 내면 직전의 멀쩡한 산출물을 지킨다(덮지 않는다).

    실측: resume 이 조사 후 영역 산출물 단계에서 리밋에 걸려 12개 영역 요약이 전부 빈
    결과로 덮여 문서가 63만→44만 자로 쪼그라들었다.
    """
    import app.services.spec_screen_service as svc

    async def failed_flows(project, clone_, area, pairs):
        return {"normal": [], "exception": []}, []           # 리밋 = 빈 결과

    async def failed_synth(project, clone_, area, pairs):
        return {}

    monkeypatch.setattr(svc, "build_flows", failed_flows)
    monkeypatch.setattr(svc, "build_area_synthesis", failed_synth)
    async def _gf(project, clone_, pairs, ai): return {"normal": [], "exception": []}, []
    monkeypatch.setattr(svc, "build_global_flows", _gf)

    pairs = [(Screen("a", "로그인", "/login", "page"), _spec())]
    area_info = {"order": ["인증"], "route_area": {"/login": "인증"}, "overview": {}}
    prior_flows = {"인증": {"normal": [{"title": "기존", "steps": ["/login"]}], "exception": []},
                   svc.GLOBAL_FLOW_KEY: {"normal": [{"title": "전체", "steps": ["/x"]}], "exception": []}}
    prior_sections = {"인증": {"overview": "기존 개요"}}

    # 인증 영역이 dirty(재조사됨) → 재생성 시도 → 실패 → 직전 유지되어야 한다.
    flows, sections = await svc._build_area_artifacts(
        "care", clone, area_info, pairs, prior_flows, prior_sections, dirty_areas={"인증"})

    assert flows["인증"]["normal"][0]["title"] == "기존"       # 빈 결과로 안 덮음
    assert sections["인증"]["overview"] == "기존 개요"
    assert flows[svc.GLOBAL_FLOW_KEY]["normal"][0]["title"] == "전체"
