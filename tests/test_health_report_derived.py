"""일일 리포트의 **재작업(파생) 정의가 한 곳에서만 나오는지** 고정한다.

막으려는 실패는 "코드가 틀렸다"가 아니라 **같은 이름의 지표가 두 정의를 갖는 것**이었다.
24시간 섹션은 접두사 9종을 열거해 셌는데 일자별 추이의 SQL 만 `title LIKE '[%'` 라,
사람이 손으로 쓴 `[결제]` / `[OnboardingFlow]` 같은 제목까지 파생으로 세었다.

실측(2026-08-21, 최근 30일): 느슨 444건 vs 엄격 347건. 그리고 스킬의 20% 판정선을
뒤집는 날이 **4일/30일** — 2026-08-20 은 63.6% vs 12.7% 로 5배였다. 즉 8일에 하루꼴로
"재작업 급증 = 자기증식 의심" 오판을 만들었다.

⚠️ 그래서 여기서 고정하는 것은 값이 아니라 **출처가 하나라는 사실**이다. SQL 을
`DERIVED_PREFIXES` 에서 생성하므로 목록을 고치면 두 집계가 함께 움직인다.
"""

import importlib.util
import re
import sys
from pathlib import Path

_PATH = Path(__file__).resolve().parent.parent / "scripts" / "factory_health_report.py"
_SPEC = importlib.util.spec_from_file_location("health_report", _PATH)
health_report = importlib.util.module_from_spec(_SPEC)
sys.modules["health_report"] = health_report
_SPEC.loader.exec_module(health_report)


# 실측에서 뽑은 표본. 앞 4개는 팩토리가 만든 것, 뒤 4개는 사람이 쓴 제목이다
# (2026-08-20 등록 55건 중 28건이 뒤쪽 모양이었다).
DERIVED_TITLES = [
    "[Browser Test] Write-action buttons are not disabled",
    "[Auto-Bug] Unit Test failure: Ticket #3521",
    "[CODE REVIEW] safeRedirect 백슬래시 우회",
    "[RCA:factory_issue] 워크스페이스 정리 실패",
    # ⚠️ `[RCA` 를 닫는 대괄호 없이 둔 덕에 갈라진 형태도 잡힌다.
    "[RCA-Fix] 배포 산출물 재검증",
    # `app/api/deploy.py` 의 `_auto_dev_build_fix` 가 만든다 — 리뷰에서 누락이 잡혔다.
    "[Build Fix] dev 배포 빌드 에러 수정",
]
HUMAN_TITLES = [
    "[결제] past_due 하드캡 21일 추가",
    "[결제 게이팅] 이용자·케어플랜 저장/수정/삭제 차단",
    "[OnboardingFlow] 완료 슬라이드 버튼 단일화",
    "ElderlyTabs 보험정보 누락 배너에서 미인정 이용자 제외",
    # ⚠️ `[Admin]` 은 파이프라인도 쓰고 사람도 쓴다 — 제목만으로 구분이 안 되므로
    # 목록에서 뺐다. 실측(2026-08-21) DB 의 `[Admin]` 8건은 전부 사람 작업지시였다.
    "[Admin] 회원 정지 화면에 사유 입력 추가",
]


def _py_is_derived(title):
    """24시간 섹션이 쓰는 판정."""
    return title.startswith(health_report.DERIVED_PREFIXES)


def _sql_is_derived(title):
    """추이표 SQL 이 쓰는 판정을 파이썬으로 재현한다.

    `derived_sql_expr()` 는 `title LIKE '<접두사>%'` 를 OR 로 이은 문자열이라,
    각 항의 접두사를 되꺼내 `startswith` 로 확인하면 SQL 과 같은 판정이 된다.
    """
    expr = health_report.derived_sql_expr()
    prefixes = []
    for term in expr.split(" OR "):
        lit = term.split("LIKE '", 1)[1].rsplit("%'", 1)[0]
        prefixes.append(lit.replace("''", "'"))
    return title.startswith(tuple(prefixes))


def test_sql_expr_is_built_from_the_prefix_constant():
    expr = health_report.derived_sql_expr()
    for prefix in health_report.DERIVED_PREFIXES:
        assert "title LIKE '{}%'".format(prefix) in expr
    # 항 개수가 접두사 개수와 같아야 한다 — 하나라도 빠지면 두 집계가 갈라진다.
    assert expr.count(" OR ") == len(health_report.DERIVED_PREFIXES) - 1


def test_sql_expr_honours_the_column_argument():
    assert health_report.derived_sql_expr("t.title").startswith("t.title LIKE '[Browser Test]%'")


def test_two_sections_agree_on_every_sample():
    for title in DERIVED_TITLES + HUMAN_TITLES:
        assert _py_is_derived(title) == _sql_is_derived(title), title


def test_factory_made_titles_count_as_derived():
    for title in DERIVED_TITLES:
        assert _py_is_derived(title), title


def test_human_written_bracket_titles_do_not_count():
    """이것이 회귀의 본체다 — `LIKE '[%'` 는 이 4건을 전부 파생으로 셌다."""
    for title in HUMAN_TITLES:
        assert not _py_is_derived(title), title
        assert not _sql_is_derived(title), title


def test_db_rows_does_not_pass_raw_to_mysql():
    """`--raw` 는 달에 한 번꼴로 아침 루틴을 통째로 죽인다.

    `--batch` 는 값 안의 개행을 이스케이프하는데 `--raw` 가 그걸 끈다. 그러면 제목에
    개행이 든 티켓 하나가 여러 행으로 쪼개져 키 일부만 가진 행이 생기고, 호출부의
    `t["status"]` 가 KeyError 로 죽는다. 실측(2026-08-21): 그런 티켓이 6건 있고
    3행을 요청하면 `--raw` 는 4행을 돌려주며 그중 1행의 키가 `['id']` 뿐이다.
    """
    src = _PATH.read_text(encoding="utf-8")
    assert '"--batch"' in src, "`--batch` 가 사라지면 탭 구분 파싱 자체가 성립하지 않는다"
    assert '"--raw"' not in src, "`--raw` 가 돌아왔다 — 개행 든 제목에서 리포트가 죽는다"


def test_trend_sql_actually_uses_the_shared_expression():
    """⚠️ 글루 — 순수 함수가 맞아도 추이표가 그걸 **안 쓰면** 위 테스트는 전부 통과한다.

    이 저장소에서 반복된 실패 형태가 그것이라(`test_compact_script_glue.py` 참조)
    소스에서 배선을 직접 고정한다.
    """
    src = _PATH.read_text(encoding="utf-8")
    assert "SUM({}) derived" in src, "추이표 SQL 이 derived 를 자리표시자로 만들지 않는다"
    assert "derived_sql_expr()" in src, "추이표 SQL 이 공유 표현식을 부르지 않는다"
    # 되돌림 방지. ⚠️ 문자열을 `LIKE '[%'` 로 잡으면 **회귀를 설명하는 주석**에 걸려
    # 정상 코드에서도 실패한다(실제로 그렇게 썼다가 잡혔다). 회귀의 실제 형태인
    # 집계식으로 좁힌다.
    assert "SUM(title LIKE '[%')" not in src, "느슨한 집계가 남아 있다 — 두 정의가 갈라진다"


# ─────────────────────────────────────────────────────────────────────────────
# PR #228 배포 태그 — 5갈래 × 「미해결로 세어지는가」
# ─────────────────────────────────────────────────────────────────────────────
# 고정하는 것은 값이 아니라 **가르는 규칙**이다. `deploy_warmup_service` 의 배포 실패 종결
# 경로는 5개이고, 그중 4개는 사람이 필요하다. 초판은 알람을 2개만 알아서 **결정적 실패**와
# **재배포 요청 실패**를 「완전히 복구된 재시도」와 바이트 동일하게 찍었다 — 아래 표본은 그
# 서비스의 실제 emit 문자열을 옮긴 것이다.
#
# ⚠️ **옮긴 리터럴은 스스로 깨지지 않는다.** 초판 주석은 "문구가 바뀌면 여기서 먼저 깨진다"고
# 적었는데 거짓이었다 — 리뷰가 서비스에서 `DEPLOY_NO_RETRY:` → `DEPLOY_SKIPPED_RETRY:` 로
# 바꿔 돌리니 **22 passed**. 그 상태의 리포트는 결정적 실패를 다시 못 세므로, 방금 고친 결함이
# 그대로 돌아왔는데 테스트는 초록이었다. 실제로 이미 어긋나 있기도 했다(픽스처 `≥900초` vs
# `DEPLOY_BUDGET_SECONDS = 1200`). 태그 이름의 실재는 아래 글루 테스트가 소스에서 잠근다.
def _count_deploy_tags(lines):
    from collections import Counter
    c = Counter()
    for line in lines:
        for t in health_report.DEPLOY_TAGS:
            if t + ":" in line:
                c[t] += 1
    return c


def _alarm(lines):
    c = _count_deploy_tags(lines)
    return sum(c[t] for t in health_report.DEPLOY_ALARM)


_PRE = "2026-08-23 18:05:26 | INFO | execution | [TICKET][Ticket#3535] "
# 실측(2026-08-23 18:05, #3535 minnanocare-jp): 이 두 줄 뒤 18:09 warm-up 200 으로 복구됐다.
_FAILED = _PRE + 'DEPLOY_FAILED: … | Details: {"verdict": "retryable", "attempt": 0}'
_RETRY = _PRE + "DEPLOY_RETRY: 60초 뒤 재배포합니다 (1/3) | Details: {}"
_RETRY_FAILED = _PRE + "DEPLOY_RETRY_FAILED: 재배포 요청을 보내지 못했습니다 (timeout) | Details: {}"
_EXHAUSTED = _PRE + "DEPLOY_RETRY_EXHAUSTED: 자동 재배포 3회가 모두 실패했습니다 | Details: {}"
_NO_RETRY = _PRE + "DEPLOY_NO_RETRY: 재배포하지 않습니다 (다시 해도 같은 결과인 실패) | Details: {}"
_UNRESOLVED = _PRE + "DEPLOY_UNRESOLVED: 배포가 종결 상태에 닿지 않았습니다 (≥1200초). | Details: {}"

# (이름, 그 갈래가 남기는 줄, 미해결로 세어져야 하는가)
DEPLOY_PATHS = [
    ("재시도 성공", [_FAILED, _RETRY], False),
    ("결정적 실패", [_FAILED, _NO_RETRY], True),
    ("재배포 요청 실패", [_FAILED, _RETRY, _RETRY_FAILED], True),
    ("재시도 소진", [_FAILED, _FAILED, _EXHAUSTED], True),
    ("종결 미도달", [_UNRESOLVED], True),
]


def test_every_deploy_path_is_classified_correctly():
    for name, lines, expect_alarm in DEPLOY_PATHS:
        got = _alarm(lines) > 0
        assert got == expect_alarm, "{}: 미해결={} 기대={}".format(name, got, expect_alarm)


def test_recovered_retry_is_the_only_silent_path():
    # 「완전히 복구된 재시도」와 출력이 같아지는 갈래가 하나라도 더 있으면 안 된다 —
    # 그게 PR #229 리뷰가 잡은 결함의 정확한 형태다(결정적 실패 · 재배포 요청 실패 2건).
    silent = [n for n, lines, _ in DEPLOY_PATHS if _alarm(lines) == 0]
    assert silent == ["재시도 성공"]


def test_prefix_collisions_do_not_double_count():
    # 태그 이름이 서로의 접두사다: DEPLOY_RETRY ⊂ DEPLOY_RETRY_EXHAUSTED / DEPLOY_RETRY_FAILED,
    # 그리고 DEPLOY_FAILED 는 DEPLOY_RETRY_FAILED 안에 들어 있는 것처럼 보인다.
    # 소박한 `if tag in line` 이면 한 줄이 두 태그로 세어져 "재시도 = 정상 동작"으로 읽히고
    # 미해결이 요약에서 사라진다. 태그는 항상 `TAG:` 꼴이라 콜론이 셋을 동시에 가른다.
    for line, expect in [
        (_RETRY, {"DEPLOY_RETRY": 1}),
        (_EXHAUSTED, {"DEPLOY_RETRY_EXHAUSTED": 1}),
        (_RETRY_FAILED, {"DEPLOY_RETRY_FAILED": 1}),
        (_NO_RETRY, {"DEPLOY_NO_RETRY": 1}),
        (_FAILED, {"DEPLOY_FAILED": 1}),
    ]:
        assert dict(_count_deploy_tags([line])) == expect


def test_deterministic_failure_leaves_exactly_one_failure_trace():
    # `DEPLOY_NO_RETRY` 이전에는 이 갈래가 `DEPLOY_FAILED:` 를 재사용해서 **한 번의 실패가
    # 흔적 2건**으로 부풀었다 — 「흔적 수 = 실패 수」가 깨진다.
    assert _count_deploy_tags([_FAILED, _NO_RETRY])["DEPLOY_FAILED"] == 1


def test_alarm_set_excludes_recovered_failures():
    # `DEPLOY_FAILED`/`DEPLOY_RETRY` 는 **자동 복구에 성공해도 남는다** = 흔적이지 알람이 아니다.
    # 실측(2026-08-23 18:05 #3535): FAILED → RETRY → 18:09 warm-up 200 으로 3분 43초에 복구.
    assert "DEPLOY_FAILED" not in health_report.DEPLOY_ALARM
    assert "DEPLOY_RETRY" not in health_report.DEPLOY_ALARM
    assert set(health_report.DEPLOY_ALARM) == {
        "DEPLOY_RETRY_FAILED", "DEPLOY_RETRY_EXHAUSTED",
        "DEPLOY_NO_RETRY", "DEPLOY_UNRESOLVED",
    }
    assert set(health_report.DEPLOY_ALARM) <= set(health_report.DEPLOY_TAGS)


def test_stall_pattern_matches_real_log_shape():
    # `e2e_stall_monitor` 의 실제 포맷 문자열에서 그대로 온 모양.
    line = "2026-08-24 03:10:00 | WARNING | app.services.e2e_stall_monitor | " \
           "[E2EStall] 정체 알림 project=70 reason=deploy_failed"
    m = health_report.P_STALL.search(line)
    assert m and m.group(1) == "정체 알림" and m.group(2) == "70"
    assert m.group(3) == "deploy_failed"


_WARMUP_PATH = Path(__file__).resolve().parent.parent / "app" / "services" / "deploy_warmup_service.py"

# 소스에서 태그를 뽑는 규칙. 앞에 식별자 문자가 붙은 것(`REASON_DEPLOY_FAILED`)은 태그가
# 아니므로 제외하고, 뒤에 콜론이 오는 것만 태그로 본다 — 집계 규칙(`TAG:`)과 같은 정의다.
_EMITTED_TAG_RE = re.compile(r"(?<![A-Za-z0-9_])DEPLOY_[A-Z_]+(?=:)")


def test_report_tags_match_the_service_emit_strings():
    """⚠️ 글루 — 표본이 서비스와 끊겨 있으면 위 테스트 전부가 거짓 초록이 된다.

    리뷰가 실증한 형태: 서비스에서 `DEPLOY_NO_RETRY:` 를 다른 이름으로 바꿔도 22 passed.
    리포트는 그 갈래를 못 세게 되는데(= 결정적 실패가 다시 조용해진다) 아무도 안 깨진다.

    그래서 **양방향**으로 잠근다. 소스에 없는 태그를 리포트가 세는 것도, 소스가 찍는데
    리포트가 모르는 태그도 둘 다 실패다 — 후자가 이 PR 이 고친 결함의 원래 모양이다.
    """
    emitted = set(_EMITTED_TAG_RE.findall(_WARMUP_PATH.read_text(encoding="utf-8")))
    assert emitted == set(health_report.DEPLOY_TAGS), (
        "서비스 emit={} vs 리포트 DEPLOY_TAGS={}".format(
            sorted(emitted), sorted(health_report.DEPLOY_TAGS))
    )


def test_every_sample_line_is_an_emitted_tag():
    """픽스처가 지어낸 태그를 쓰고 있지 않은지 — 갈래 표가 실재하는 갈래인지 고정한다."""
    emitted = set(_EMITTED_TAG_RE.findall(_WARMUP_PATH.read_text(encoding="utf-8")))
    for _name, lines, _ in DEPLOY_PATHS:
        for line in lines:
            found = _EMITTED_TAG_RE.findall(line)
            assert found and set(found) <= emitted, "표본에 없는 태그: {}".format(line[:80])


# ─────────────────────────────────────────────────────────────────────────────
# stall 헤드라인 — 해소된 정체를 조치 대상으로 읽지 않는다
# ─────────────────────────────────────────────────────────────────────────────
# 복구된 `DEPLOY_FAILED` 를 미해결로 읽던 것과 **같은 오독**이 stall 줄에 남아 있었다.
# 원래는 정체·해소를 합쳐 세어 「완전히 해소된 사건 1건」이 "2건", ✅ 도 없이 찍혔다.
def _stall_headline(stall_lines):
    """리포트 §3 의 헤드라인 계산과 같은 규칙 (프로젝트별 정체↔해소 짝짓기)."""
    blocked = {}
    for _ts, kind, pid, _reason in stall_lines:
        blocked[pid] = (kind == "정체 알림")
    unresolved = sum(1 for v in blocked.values() if v)
    resolved = sum(1 for s in stall_lines if s[1] != "정체 알림")
    return unresolved, resolved


_T = "2026-08-24 03:10"
_ALERT70 = (_T, "정체 알림", "70", "deploy_failed")
_RESOLVED70 = (_T, "해소 알림", "70", "deploy_failed")
_ALERT91 = (_T, "정체 알림", "91", "deploy_unresolved")


def test_resolved_stall_is_not_an_action_item():
    # 리뷰가 든 예: 완전히 해소된 사건 1건 → 헤드라인 0, 해소 1.
    assert _stall_headline([_ALERT70, _RESOLVED70]) == (0, 1)
    # 창 안에 해소만 있는 경우(정체는 창 이전)도 같다.
    assert _stall_headline([_RESOLVED70]) == (0, 1)


def test_open_stall_is_counted():
    assert _stall_headline([_ALERT70]) == (1, 0)
    assert _stall_headline([_ALERT70, _ALERT91]) == (2, 0)
    # 한 프로젝트가 풀렸다 다시 막히면 미해소다.
    assert _stall_headline([_ALERT70, _RESOLVED70, _ALERT70]) == (1, 1)
    # 프로젝트별로 짝짓는다 — #70 은 풀렸고 #91 은 안 풀렸다.
    assert _stall_headline([_ALERT70, _ALERT91, _RESOLVED70]) == (1, 1)


def test_no_stall_lines_is_clean():
    assert _stall_headline([]) == (0, 0)
