"""정본 스키마 주입: 기본 활성 + 되돌림 수단 + 섹션 상한.

배경. 예전에는 `SCHEMA_INJECT_PROJECT_IDS = {80, 75}` 라는 손으로 관리하는 allowlist 였고,
그 결과 30일 티켓이 가장 많은 p90(158)·p91(166)이 이 기능을 한 번도 못 받고 있었다
(#80은 220). 명단을 손으로 넓히면 다음 프로젝트가 또 조용히 빠지므로 기본값을 뒤집었다.
이 파일이 고정하는 것은 세 가지다.

  1. 기본이 **켜짐**이다 (명단에 없어도 주입된다)      ← 회귀하면 p90 이 다시 조용히 빠진다
  2. 되돌릴 수단이 실제로 동작한다 (allow/deny env)
  3. 섹션이 무한정 자라지 않고, 잘릴 때 **몇 개를 뺐는지 말한다**

⚠️ import 함정: `from app.services import schema_registry_service as srs` 는 모듈이지만,
`claude_service` 처럼 같은 이름의 싱글턴을 export 하는 모듈도 있다. 여기서는 모듈이 맞다.
"""
import os
import re
from unittest.mock import patch

import pytest

from app.services import schema_registry_service as srs


# --------------------------------------------------------------------------
# 1. 기본값
# --------------------------------------------------------------------------

@pytest.fixture(autouse=True)
def _clean_env():
    """두 환경변수를 지운 상태에서 시작한다 — 실행 환경이 테스트 결과를 바꾸면 안 된다."""
    with patch.dict(os.environ, {}, clear=False):
        os.environ.pop(srs._ENV_ALLOWLIST, None)
        os.environ.pop(srs._ENV_DENYLIST, None)
        yield


def test_enabled_by_default_for_projects_that_were_previously_excluded():
    """구 allowlist {80, 75} 밖이던 프로젝트가 이제 켜져 있어야 한다.

    90/91 은 실제로 빠져 있던 그 프로젝트다. 이 테스트가 깨지면 회귀다.
    """
    for pid in (90, 91, 81, 89, 92, 70, 12345):
        assert srs.schema_inject_enabled(pid), f"p{pid} 가 꺼져 있다"


def test_previously_allowlisted_projects_stay_enabled():
    for pid in (80, 75):
        assert srs.schema_inject_enabled(pid)


def test_string_project_id_is_accepted():
    """호출부가 DB 컬럼값을 그대로 넘길 수 있다."""
    assert srs.schema_inject_enabled("90")


@pytest.mark.parametrize("bad", [None, "", "abc", object()])
def test_unusable_project_id_is_disabled_not_crashing(bad):
    assert srs.schema_inject_enabled(bad) is False


# --------------------------------------------------------------------------
# 2. 되돌림 수단
# --------------------------------------------------------------------------

def test_allowlist_env_restores_old_behaviour():
    os.environ[srs._ENV_ALLOWLIST] = "80,75"
    assert srs.schema_inject_enabled(80)
    assert srs.schema_inject_enabled(75)
    assert not srs.schema_inject_enabled(90), "allowlist 가 설정되면 명단 밖은 꺼져야 한다"


def test_denylist_env_disables_one_project_only():
    os.environ[srs._ENV_DENYLIST] = "91"
    assert not srs.schema_inject_enabled(91)
    assert srs.schema_inject_enabled(90), "다른 프로젝트까지 꺼지면 안 된다"


def test_allowlist_wins_over_denylist():
    """둘 다 설정된 경우의 우선순위를 못박는다 — allowlist 가 더 강한 제한이다."""
    os.environ[srs._ENV_ALLOWLIST] = "90"
    os.environ[srs._ENV_DENYLIST] = "90"
    assert srs.schema_inject_enabled(90)


def test_malformed_env_entries_are_ignored_not_fatal():
    """운영 중 오타 하나가 기능을 통째로 죽이면 안 된다."""
    os.environ[srs._ENV_ALLOWLIST] = "80, , oops ,90"
    assert srs.schema_inject_enabled(80)
    assert srs.schema_inject_enabled(90)
    assert not srs.schema_inject_enabled(75)


def test_whitespace_only_env_is_treated_as_unset():
    os.environ[srs._ENV_ALLOWLIST] = "   "
    assert srs.schema_inject_enabled(90), "공백뿐인 값은 미설정과 같아야 한다"


def test_empty_allowlist_env_disables_everything():
    """빈 명단은 '아무도 안 함'이라는 뜻이어야 한다 — 긴급 차단 수단."""
    os.environ[srs._ENV_ALLOWLIST] = ","
    assert not srs.schema_inject_enabled(80)
    assert not srs.schema_inject_enabled(90)


# --------------------------------------------------------------------------
# 3. 섹션 상한
# --------------------------------------------------------------------------

def test_fit_lines_is_a_noop_under_budget():
    lines = ["- `a`(x)", "- `b`(y)"]
    kept, dropped = srs._fit_lines(lines, 10_000)
    assert kept == lines and dropped == 0


def test_fit_lines_reports_how_many_it_dropped():
    lines = [f"- `t{i}`({'c' * 90})" for i in range(100)]
    kept, dropped = srs._fit_lines(lines, 1_000)
    assert dropped > 0
    assert len(kept) + dropped == len(lines), "센 개수와 실제가 어긋나면 보고가 거짓말이다"
    assert sum(len(x) + 1 for x in kept) <= 1_000


def test_fit_lines_sacrifices_orphan_tables_first():
    """버려야 한다면 '새로 쓰지 말 것' 이라고 적힌 줄부터 버린다.

    살아 있는 테이블 목록이 재사용 판단의 본체이고, 고아 의심 줄은 그 판단에 가장 덜
    필요하다. 순서를 정하지 않으면 하필 중요한 테이블이 잘릴 수 있다.
    """
    live = [f"- `live{i}`(id)" for i in range(5)]
    orphan = [f"- `dead{i}`(id){srs._ORPHAN_HINT}" for i in range(5)]
    kept, dropped = srs._fit_lines(orphan + live, sum(len(x) + 1 for x in live))
    assert dropped == 5
    assert all(srs._ORPHAN_HINT not in x for x in kept), "고아 줄이 살아남았다"
    assert set(kept) == set(live)


def test_fit_lines_keeps_earliest_lines_when_all_are_equal():
    """동급이면 앞쪽(먼저 나온 테이블)을 남긴다 — 순서가 결정적이어야 재현된다."""
    lines = [f"- `t{i}`(id)" for i in range(10)]
    budget = sum(len(x) + 1 for x in lines[:4])
    kept, dropped = srs._fit_lines(lines, budget)
    assert dropped == 6
    assert kept == lines[:4]


def test_fit_lines_is_deterministic():
    lines = [f"- `t{i}`({'c' * (i * 3)})" for i in range(40)]
    a = srs._fit_lines(list(lines), 300)
    b = srs._fit_lines(list(lines), 300)
    assert a == b


@pytest.mark.asyncio
async def test_section_states_the_omission_instead_of_truncating_silently():
    """상한에 걸리면 '몇 개 생략'을 본문에 적어야 한다.

    조용히 자르면 AI 는 목록이 전부인 줄 알고 없는 테이블을 새로 만든다 — 이 기능이
    막으려던 바로 그 사고다.
    """
    cols = {f"t{i}": [f"c{j} int" for j in range(20)] for i in range(200)}
    with patch.object(srs, "_fetch_schema_cols", return_value=cols), \
         patch.object(srs, "SCHEMA_SECTION_MAX_CHARS", 5_000):
        section = await srs.build_schema_section(90)
    assert section
    # ⚠️ `"생략" in section` 으로 보면 안 된다 — 표기 범례에도 "생략했다"가 들어 있어서
    #    고지를 지워도 통과한다(범례를 추가하자 실제로 이 테스트가 무의미해졌다).
    #    고지에만 있는 문구로 본다.
    assert srs.TRUNCATED_MARKER in section, "잘림 고지가 없다"
    assert "새 테이블을 만들기 전에" in section


@pytest.mark.asyncio
async def test_legend_never_speaks_of_omission_so_it_cannot_be_mistaken_for_truncation():
    """범례와 잘림 고지는 **다른 것**을 말해야 한다.

    범례 = "표기 없는 컬럼은 nullable" 같은 읽는 규칙(항상 참).
    잘림 고지 = "이번 출력에서 실제로 테이블이 빠졌다"는 사실 보고(드물게 참).

    범례에 '생략했다'를 넣었더니 두 어서션이 같은 문자열을 두고 부딪혔고, 그 순간
    **잘림 고지 테스트가 통째로 무의미해졌다**(고지를 지워도 범례 덕에 통과). 테스트가
    둘을 구분 못 한다는 건 모델도 구분 못 한다는 뜻이라, 어휘를 갈라 놓는다.
    """
    with patch.object(srs, "_fetch_schema_cols", return_value={"users": ["id int [PK]"]}):
        section = await srs.build_schema_section(90)

    legend = [l for l in section.splitlines() if "표기 범례" in l]
    assert legend, "범례가 없다"
    for word in ("생략", "잘렸", "빠져"):
        assert word not in legend[0], \
            f"범례가 '{word}' 를 말하면 매 출력이 잘린 것처럼 읽힌다: {legend[0]}"
    assert "nullable" in legend[0], "범례는 부재를 해석하는 규칙을 진술해야 한다"


@pytest.mark.asyncio
async def test_warns_before_the_cap_starts_dropping_tables(caplog):
    """상한에 **닿기 전에** 알아야 한다.

    실측 p80 은 31,286자로 상한(40,000)의 78% — 여유가 22%뿐이다. 생략이 시작된 뒤에야
    로그가 나오면 이미 프롬프트에서 테이블이 빠진 다음이고, 그게 이 기능이 막으려던
    '없는 줄 알고 새로 만든다' 사고다.
    """
    cols = {f"t{i}": [f"c{j} int" for j in range(10)] for i in range(20)}
    # 상한을 눈대중으로 고르면 안 된다 — 처음엔 3,000으로 잡았다가 본문이 1,560자라
    # 경고 구간(80~100%)에 아예 들어가지도 않았다. 실제 길이에서 역산한다.
    body_len = sum(len(f"- `{t}`({', '.join(cs)})") + 1 for t, cs in cols.items())
    cap = int(body_len / 0.9)                     # 본문 = 상한의 90% → 경고O, 생략X
    assert srs._WARN_RATIO < 0.9 < 1.0

    with patch.object(srs, "_fetch_schema_cols", return_value=cols), \
         patch.object(srs, "SCHEMA_SECTION_MAX_CHARS", cap), \
         caplog.at_level("WARNING", logger=srs.__name__):
        section = await srs.build_schema_section(90)

    assert srs.TRUNCATED_MARKER not in section, "이 크기에서는 아직 자르지 않아야 한다(경고만)"
    assert any("상한의" in r.getMessage() for r in caplog.records), \
        f"근접 경고가 없다: {[r.getMessage() for r in caplog.records]}"


@pytest.mark.asyncio
async def test_no_warning_when_comfortably_under_the_cap(caplog):
    """평시에 경고가 울리면 아무도 안 본다."""
    with patch.object(srs, "_fetch_schema_cols", return_value={"users": ["id int"]}), \
         caplog.at_level("WARNING", logger=srs.__name__):
        await srs.build_schema_section(90)
    assert not [r for r in caplog.records if "상한" in r.getMessage()]


@pytest.mark.asyncio
async def test_section_has_no_omission_notice_when_it_fits():
    cols = {"users": ["id int", "email varchar"]}
    with patch.object(srs, "_fetch_schema_cols", return_value=cols):
        section = await srs.build_schema_section(90)
    assert "`users`" in section
    assert srs.TRUNCATED_MARKER not in section


@pytest.mark.asyncio
async def test_disabled_project_gets_nothing_and_never_hits_the_db():
    """꺼진 프로젝트는 DB 조회조차 하지 않아야 한다(비용·연결 낭비)."""
    calls = []

    async def _spy(pid):
        calls.append(pid)
        return {"users": ["id int"]}

    os.environ[srs._ENV_DENYLIST] = "90"
    with patch.object(srs, "_fetch_schema_cols", _spy):
        assert await srs.build_schema_section(90) == ""
    assert calls == []


@pytest.mark.asyncio
async def test_db_failure_returns_empty_and_never_raises():
    """실패가 티켓을 막지 않는다는 계약.

    실측: `p{id}_db` 가 없으면 서버가 1049 로 즉시 끊어 11ms 에 여기 도달한다.
    이 빠른 실패가 '프로젝트 타입으로 거르지 않는다'는 결정의 근거다.
    """
    async def _boom(pid):
        raise RuntimeError("(1049, \"Unknown database 'p70_db'\")")

    with patch.object(srs, "_fetch_schema_cols", _boom):
        assert await srs.build_schema_section(70) == ""


# --------------------------------------------------------------------------
# 4. 스키마 문서를 대체하지 않는다는 사실을 프롬프트가 말하게 한다
# --------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_section_declares_its_scope_and_names_the_one_real_gap():
    """이 섹션이 무엇을 담고 **무엇만** 못 담는지 스스로 말해야 한다.

    처음엔 갭이 커 보였다(문서 대비 제약 82행·기본값 20행 누락). 그런데 그건 라이브 DB의
    한계가 아니라 SELECT 네 컬럼의 한계였고, 넓히니 남는 건 **FK 관계뿐**이다
    (p90/p80/p91/p75 전부 FK 0개). 그 하나를 이름으로 말해야 AI 가 조인 상대를 추측하지
    않고 코드·문서를 본다.

    ⚠️ 어서션이 `"제약" in section` 같은 흔한 단어면 무의미하다 — 고지 세 줄 중 한 줄만
    지우는 변이를 못 잡았다(나머지 줄에도 그 단어가 있다). **선언 문장 자체**를 파싱한다.
    """
    with patch.object(srs, "_fetch_schema_cols", return_value={"users": ["id int [PK]"]}):
        section = await srs.build_schema_section(90)

    scope = [l for l in section.splitlines() if "를 담는다" in l]
    assert scope, "이 목록이 무엇을 담는지 선언하는 줄이 없다"
    line = scope[0]

    # ⚠️ `"키" in line` 으로 보면 안 된다 — **"스키마"** 에 '키'가 들어 있어서 범위에서
    #    '키'를 빼는 변이를 못 잡았다. 굵게 표시된 열거 구간만 떼어 항목으로 쪼갠다.
    span = re.search(r"\*\*([^*]+)\*\*를 담는다", line)
    assert span, f"범위가 굵게 열거돼 있지 않다: {line}"
    items = {x.strip() for x in span.group(1).split("·")}
    assert items == {"테이블", "컬럼", "타입", "키", "UNIQUE", "NOT NULL", "기본값", "코멘트"}, \
        f"범위 열거가 달라졌다: {items}"

    gap = [l for l in section.splitlines() if "FK" in l]
    assert gap, "못 담는 것(FK 관계)을 이름으로 말해야 한다"
    assert "documents/" in " ".join(gap), "어디를 봐야 하는지 가리켜야 한다"


@pytest.mark.asyncio
async def test_section_header_says_whose_db_it_is():
    """어드민 프로젝트는 이 섹션(자기 DB)과 SOURCE_DB 섹션을 **둘 다** 받는다
    (claude_service 8.5 + 8.6). '현재 DB' 만으로는 어느 쪽인지 모호하다.
    """
    with patch.object(srs, "_fetch_schema_cols", return_value={"admin_users": ["id int"]}):
        section = await srs.build_schema_section(81)
    assert "이 프로젝트 자신의 DB" in section
    assert "SOURCE_DB" not in section.splitlines()[0]


def _fmt(name, ctype, key="", nullable="YES", default=None, extra="", comment=""):
    return srs._format_column(name, ctype, key, nullable, default, extra, comment)


def test_unique_is_marked():
    """UNI 는 **이미 조회되고 있었는데** 태그 표가 PRI/MUL 만 처리해 조용히 버려졌다.
    p80·p75는 그때까지 유니크 제약을 한 번도 못 받았다(실측 UNIQUE 5개·2개)."""
    assert "[UNIQUE]" in _fmt("email", "varchar(255)", "UNI")
    assert "[PK]" in _fmt("id", "int", "PRI")
    assert "[idx]" in _fmt("team_id", "int", "MUL")
    assert "[" not in _fmt("nickname", "varchar(50)", "")


def test_not_null_is_emitted_but_not_for_primary_keys():
    """드문 쪽을 적는다(실측 p80: NOT NULL 311 vs nullable 495). PK 는 자명하므로 뺀다 —
    806컬럼짜리 프로젝트에서 자명한 정보 한 조각이 곧 수 KB 다."""
    assert "NOT NULL" in _fmt("email", "varchar(255)", "", "NO")
    assert "NOT NULL" not in _fmt("email", "varchar(255)", "", "YES")
    assert "NOT NULL" not in _fmt("id", "int", "PRI", "NO")


def test_default_and_extra_and_comment_are_carried():
    """이 넷은 라이브 DB 에 있는데 조회하지 않아 '문서에만 있는 정보'로 보이던 것들이다
    (실측 p90/p80: DEFAULT 23/147, EXTRA 35/146, COMMENT 40/14)."""
    s = _fmt("created_at", "datetime", "", "NO", "CURRENT_TIMESTAMP",
             "on update CURRENT_TIMESTAMP", "생성 시각")
    assert "DEFAULT CURRENT_TIMESTAMP" in s
    assert "on update CURRENT_TIMESTAMP" in s
    assert "생성 시각" in s


def test_auto_increment_is_always_shown_even_on_a_primary_key():
    """생략은 **부재의 원인이 하나일 때만** 복호화된다.

    `NOT NULL` 은 성립한다 — 안 적히면 nullable, 범례가 정의로 닫는다. PK 의
    `auto_increment` 는 다르다: 표기가 없을 때 '자명해서 뺐다'와 '실제로 아니다'가
    구분되지 않는다. 그래서 초판은 범례에도 "보통 auto_increment 다"라고밖에 못 썼다.

    실측(2026-08-04) 비-auto PK 컬럼: p90 5 · p80 6 · p91 3 · p75 1. 복합 PK
    (`nurse_group.group_id`+`nurse_id`), 자연키(`municipalities.code`), 토큰 PK
    (`revoked_tokens.jti`) — 전부 INSERT 에 값을 넣어야 하는 것들이라, "PK 니까 auto"로
    읽고 빼면 런타임에 깨진다. 추측을 막으려는 섹션이 추측을 만드는 자리였다.
    """
    assert "auto_increment" in _fmt("id", "bigint", "PRI", "NO", None, "auto_increment")
    assert "auto_increment" in _fmt("seq", "bigint", "MUL", "NO", None, "auto_increment")
    # 비-auto PK 는 EXTRA 가 비어 있고, 이제 그 부재가 곧 "자동 증가 아님"을 뜻한다
    natural = _fmt("code", "varchar(8)", "PRI", "NO", None, "")
    assert "auto_increment" not in natural and natural == "code varchar(8) [PK]"


def test_primary_key_not_null_is_omitted_because_mysql_guarantees_it():
    """PK 의 NOT NULL 은 부재의 원인이 하나다(MySQL 이 항상 강제) → 생략해도 복호화된다."""
    assert "NOT NULL" not in _fmt("id", "bigint", "PRI", "NO")


def test_legend_tells_the_reader_how_to_decode_a_primary_key_without_auto_increment():
    """압축 규칙은 범례가 명시돼야 성립한다 — 사람은 추론하지만 모델은 추측한다."""
    import asyncio

    async def _run():
        with patch.object(srs, "_fetch_schema_cols", return_value={"t": ["id int [PK]"]}):
            return await srs.build_schema_section(90)

    section = asyncio.run(_run())
    legend = [l for l in section.splitlines() if "표기 범례" in l]
    assert legend, "범례가 없다"
    line = legend[0]
    assert "nullable" in line

    # ⚠️ `"auto_increment" in line` 로는 부족하다 — 복호화 규칙 문장을 지워도 뒤쪽 설명에
    #    그 단어가 남아 통과했다(부분문자열 매칭 다섯 번째). **부재를 어떻게 읽는지**와
    #    **그래서 무엇을 해야 하는지**가 둘 다 있어야 규칙이다.
    assert "PK 라도" in line and "그대로 적는다" in line, \
        f"PK 에도 auto_increment 를 적는다는 규칙이 없다: {line}"
    assert "없으면" in line and "값을 넣어야" in line, \
        f"부재를 어떻게 읽고 무엇을 해야 하는지가 없다: {line}"
    assert "보통" not in line, "'보통 auto_increment 다' 는 복호화 규칙이 아니라 추측 유도다"


def test_long_default_and_comment_are_truncated_not_dropped():
    """JSON 블롭 기본값 하나가 섹션을 통째로 밀어내면 안 된다. 버리지는 않는다 —
    값이 있다는 사실 자체가 정보다."""
    s = _fmt("cfg", "json", "", "YES", "x" * 500, "", "설" * 500)
    assert "DEFAULT xxx" in s and "…" in s
    assert len(s) < 250


def test_every_omission_has_a_single_cause():
    """압축 규칙 전수 점검 — 이 파일이 지키는 일반 원칙.

    "드문 쪽만 적는다"는 **부재의 원인이 하나일 때만** 복호화된다. PK 의 auto_increment 가
    원인 둘(자명해서 뺐다 / 실제로 아니다)이라 차단됐으므로, 나머지 항목도 같은 잣대로
    한 번씩 훑는다. 각 항목에 대해 "이 표기가 없는 두 가지 다른 컬럼"이 **서로 다른**
    출력을 내는지 본다 — 같은 출력이 나오면 그 자리는 복호화 불가다.
    """
    cases = {
        "auto_increment": (_fmt("id", "bigint", "PRI", "NO", None, "auto_increment"),
                           _fmt("id", "bigint", "PRI", "NO", None, "")),
        "NOT NULL": (_fmt("a", "int", "", "NO"), _fmt("a", "int", "", "YES")),
        "UNIQUE": (_fmt("a", "int", "UNI"), _fmt("a", "int", "")),
        "DEFAULT": (_fmt("a", "int", "", "YES", "0"), _fmt("a", "int", "", "YES", None)),
        "코멘트": (_fmt("a", "int", "", "YES", None, "", "설명"),
                 _fmt("a", "int", "", "YES", None, "", "")),
        "잘림(…)": (_fmt("a", "int", "", "YES", None, "", "설" * 200),
                  _fmt("a", "int", "", "YES", None, "", "설")),
    }
    for label, (present, absent) in cases.items():
        assert present != absent, f"'{label}' 의 유무가 출력에서 구분되지 않는다"

    # PK 의 NOT NULL 만은 의도적으로 구분되지 않는다 — MySQL 이 PK 를 항상 NOT NULL 로
    # 강제하므로 "PK 인데 nullable" 인 컬럼은 존재할 수 없다(원인이 하나뿐).
    assert _fmt("id", "int", "PRI", "NO") == _fmt("id", "int", "PRI", "YES")


def test_empty_values_add_nothing():
    """빈 코멘트·빈 EXTRA 가 구분자만 남기면 806컬럼에서 그것도 부피가 된다."""
    assert _fmt("nickname", "varchar(50)") == "nickname varchar(50)"


@pytest.mark.asyncio
async def test_fetch_selects_the_widened_column_set():
    """포맷터만 고치고 SELECT 를 안 넓히면 아무 일도 일어나지 않는다."""
    captured = {}

    class _Cur:
        async def execute(self, sql, *a, **k): captured["sql"] = sql
        async def fetchall(self):
            return [("users", "email", "varchar(255)", "UNI", "NO", None, "", "메일")]
        async def __aenter__(self): return self
        async def __aexit__(self, *a): return False

    class _Conn:
        def cursor(self): return _Cur()
        def close(self): captured["closed"] = True

    async def _fake_connect(pid): return _Conn()

    from app.services.db_ops_service import DbOpsService
    with patch.object(DbOpsService, "_connect", _fake_connect):
        cols = await srs._fetch_schema_cols(90)

    for col in ("IS_NULLABLE", "COLUMN_DEFAULT", "EXTRA", "COLUMN_COMMENT", "COLUMN_KEY"):
        assert col in captured["sql"], f"{col} 을 조회하지 않는다"
    assert captured.get("closed"), "커넥션을 닫아야 한다(티켓마다 열린다)"
    assert cols["users"] == ["email varchar(255) [UNIQUE] NOT NULL — 메일"]


def test_connect_has_a_bounded_timeout():
    """aiomysql 기본 접속 타임아웃은 무제한이다. 이 커넥션은 티켓 프롬프트 조립 안,
    즉 **저장소 락 안**에서 열리므로 한 번 매달리면 그 저장소가 통째로 멈춘다.
    """
    from app.services.db_ops_service import DbOpsService

    assert isinstance(DbOpsService.CONNECT_TIMEOUT_SECONDS, (int, float))
    assert 0 < DbOpsService.CONNECT_TIMEOUT_SECONDS <= 60


@pytest.mark.asyncio
async def test_connect_passes_the_timeout_through():
    """상수만 두고 넘기지 않으면 아무 일도 안 한다."""
    import app.services.db_ops_service as dbo

    captured = {}

    async def _fake_connect(**kw):
        captured.update(kw)
        return object()

    with patch.object(dbo.aiomysql, "connect", _fake_connect):
        await dbo.DbOpsService._connect(90)
    assert captured.get("connect_timeout") == dbo.DbOpsService.CONNECT_TIMEOUT_SECONDS
    assert captured.get("db") == "p90_db", "dev 스키마 규약이 바뀌면 알아야 한다"
