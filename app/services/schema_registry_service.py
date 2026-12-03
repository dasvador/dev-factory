"""
Stage 1: 정본(正本) DB 스키마 주입.

백엔드 티켓 실행 전에 현재 dev DB에 **실제로 존재하는** 테이블/컬럼을 권위 있게
프롬프트에 주입해, AI가 같은 개념의 테이블을 새로 만들지 않고 기존 것을 재사용하게
유도한다. (테이블 중복 생성 문제 대응 — 백엔드판 #2099)

**기본 활성**이다. 예전에는 `SCHEMA_INJECT_PROJECT_IDS = {80, 75}` 라는 점진 롤아웃
allowlist 였는데, 그 명단이 손으로 관리되는 바람에 **30일 티켓이 가장 많은 p90(158)·
p91(166)이 이 기능을 한 번도 못 받고 있었다**(#80은 220). 명단을 손으로 넓히면 다음에
만들어지는 프로젝트가 또 조용히 빠지므로 기본값을 뒤집는다. 명단 방식으로 되돌려야 하면
`SCHEMA_INJECT_PROJECT_IDS` 환경변수(콤마 구분)로 allowlist 를 복원할 수 있고, 개별
프로젝트만 끄려면 `SCHEMA_INJECT_DENY_PROJECT_IDS` 를 쓴다.

**이 섹션이 담는 것과 못 담는 것**(2026-08-04 실측). 처음에는 `documents/database_schema.md`
대비 갭이 커 보였다 — p90 문서의 식별자 117종 중 102종(87%)만 덮이고 제약 82행·기본값
20행·관계 19행·의도 16행이 빠졌다. 그런데 그건 **라이브 DB의 한계가 아니라 SELECT 네
컬럼의 한계**였다: 실제 dev DB에 NOT NULL 94/311개, DEFAULT 23/147개, EXTRA 35/146개,
COMMENT 40/14개(p90/p80)가 있는데 조회하지 않고 있었고, UNIQUE 는 아예 **가져와 놓고**
태그 표에서 빠뜨려 버리고 있었다(p80·p75는 그때까지 유니크 제약을 한 번도 못 받았다).

조회를 넓힌 지금 남는 갭은 **테이블 간 관계(FK)** 뿐이다 — p90/p80/p91/p75 **전부 FK 0개,
CHECK 0개**로, 이 앱들이 FK를 선언하지 않기 때문에 관계는 코드와 문서에만 존재한다.
즉 "관계를 뺀 거의 전부"가 여기서 나온다. 대신 섹션이 커진다(실측 p80 22,440 → 31,286자,
+40%) — 그래서 `SCHEMA_SECTION_MAX_CHARS` 상한이 함께 있다.

비용도 재고 넓혔다: `_connect` 8ms + 조립 21ms + 참조 grep 22~55ms = **티켓당 ~80ms**.
`p{id}_db` 가 없는 프로젝트는 서버가 1049 로 즉시 끊어 11ms 에 빈 문자열이 된다(TCP
타임아웃까지 매달리지 않는다). 그래서 **프로젝트 타입으로 거르지 않는다** — "DB가 있느냐"
자체가 게이트이고, 그 판정은 11ms 이며 손으로 관리할 명단이 생기지 않는다. 명단 방식이
바로 p90/p91을 조용히 빠뜨린 원인이었다.

실패는 절대 티켓 실행을 막지 않는다(빈 문자열 반환).
"""
import logging
import os
import re
import subprocess

logger = logging.getLogger(__name__)

# 기본 활성. 아래 두 환경변수는 되돌림/차단 수단이며 평시에는 비어 있다.
#   SCHEMA_INJECT_PROJECT_IDS      = "80,75"  → allowlist 복원(이 명단만 주입)
#   SCHEMA_INJECT_DENY_PROJECT_IDS = "91"     → 해당 프로젝트만 제외
_ENV_ALLOWLIST = "SCHEMA_INJECT_PROJECT_IDS"
_ENV_DENYLIST = "SCHEMA_INJECT_DENY_PROJECT_IDS"

# 섹션 상한. 이 값이 **티켓마다** 프롬프트에 실리고 스키마는 단조 증가하므로 상한이
# 필요하다 — 무한정 자라는 문서 하나 때문에 컨텍스트가 터지는 게 이 시리즈가 다루는 문제
# 그 자체다. 넘치면 조용히 자르지 않고 몇 개를 뺐는지 적는다.
# 실측(2026-08-04) 최대는 p80 = 32,418자(테이블 56 / 컬럼 806).
#
# ⚠️ 처음엔 40,000 으로 잡았는데, PK auto_increment 표기를 되살리자 p80 이 81% 가 되어
#    **경고가 매 티켓 울렸다.** 그건 조기 경보가 아니라 이미 늦은 것이고, 매번 울리는
#    경고는 아무도 안 본다. 상한이 실제 위험(프롬프트가 창의 25%)보다 훨씬 빡빡했다는
#    뜻이므로 50,000 으로 올린다 — p80 이 65% 가 되어 _WARN_RATIO 가 다시 **예고** 기능을
#    한다. 오늘 이 상한에 닿는 프로젝트는 없으므로 실제 프롬프트 증가는 0 이다.
SCHEMA_SECTION_MAX_CHARS = 50_000
_WARN_RATIO = 0.8


def _parse_id_env(name: str):
    """콤마 구분 정수 목록 환경변수 → set[int]. 미설정이면 None, 파싱 실패는 무시."""
    raw = os.environ.get(name, "").strip()
    if not raw:
        return None
    ids = set()
    for part in raw.split(","):
        part = part.strip()
        if not part:
            continue
        try:
            ids.add(int(part))
        except ValueError:
            logger.warning("[SchemaRegistry] %s 의 '%s' 를 정수로 읽을 수 없어 무시", name, part)
    return ids


def schema_inject_enabled(project_id) -> bool:
    """이 프로젝트에 정본 스키마를 주입할지. 기본 True."""
    if project_id is None:
        return False
    try:
        pid = int(project_id)
    except (TypeError, ValueError):
        return False
    allow = _parse_id_env(_ENV_ALLOWLIST)
    if allow is not None:                      # allowlist 가 설정되면 그 명단만
        return pid in allow
    deny = _parse_id_env(_ENV_DENYLIST) or set()
    return pid not in deny


def _referenced_tables(working_dir: str, table_names: list) -> set:
    """클론의 src/ 에서 테이블명이 등장하는지 1회 grep → 참조되는 테이블 집합.
    실패하면 '전부 참조됨'으로 간주해 거짓 고아 경고를 내지 않는다."""
    if not table_names:
        return set()
    base = os.path.join(working_dir, "src")
    if not os.path.isdir(base):
        base = working_dir
    try:
        pattern = "|".join(re.escape(t) for t in table_names)
        r = subprocess.run(
            ["grep", "-rIhoE", pattern, base],
            capture_output=True, text=True, timeout=20,
        )
        found = {m.strip() for m in r.stdout.split() if m.strip() in set(table_names)}
        return found or set(table_names)
    except Exception as e:  # noqa: BLE001
        logger.debug("[SchemaRegistry] 참조 grep 실패(무시): %s", e)
        return set(table_names)


_DEFAULT_MAX_CHARS = 40      # 긴 기본값(JSON 블롭 등)은 잘라 적는다
_COMMENT_MAX_CHARS = 60


def _format_column(cname, ctype, ckey, nullable, default, extra, comment) -> str:
    """한 컬럼을 프롬프트 한 줄 조각으로. **정보가 있을 때만** 덧붙인다.

    ⚠️ 예전에는 `SELECT TABLE_NAME, COLUMN_NAME, COLUMN_TYPE, COLUMN_KEY` 네 개만 뽑아서,
    문서에만 있는 줄 알았던 것들이 사실은 **가져오지 않았을 뿐**이었다. 실측(p90/p80):
    NOT NULL 94/311개, DEFAULT 23/147개, EXTRA 35/146개, COMMENT 40/14개가 라이브 DB에
    있는데 전부 버려지고 있었다. UNI 는 아예 **뽑아놓고** 태그 표에서 빠뜨려 유니크 제약이
    평범한 컬럼으로 보였다(p80·p75는 지금까지 한 번도 못 받았다).

    길이가 관심사다 — p80은 806컬럼이라 컬럼마다 몇 글자만 늘어도 섹션이 눈에 띄게 커진다.
    그래서 (a) 흔한 쪽이 아니라 **드문 쪽**을 적고(nullable 495 vs NOT NULL 311 → NOT NULL을
    적는다), (b) 값이 없거나 자명하면 생략하며, (c) 긴 값은 자른다.
    """
    parts = [f"{cname} {ctype}"]
    tag = {"PRI": "[PK]", "UNI": "[UNIQUE]", "MUL": "[idx]"}.get(ckey or "")
    if tag:
        parts.append(tag)
    # PK 는 MySQL 이 **항상** NOT NULL 로 강제하므로 부재의 원인이 하나뿐 → 생략 가능.
    if str(nullable or "").upper() == "NO" and ckey != "PRI":
        parts.append("NOT NULL")
    if default is not None:
        d = str(default)
        if len(d) > _DEFAULT_MAX_CHARS:
            d = d[:_DEFAULT_MAX_CHARS] + "…"
        parts.append(f"DEFAULT {d}")
    if extra:
        # ⚠️ PK 라고 auto_increment 를 생략하면 안 된다. 생략은 **부재의 원인이 하나일
        #    때만** 복호화된다 — nullable 은 "안 적힘 = nullable" 로 범례가 정의로 닫지만,
        #    PK 에 auto_increment 표기가 없으면 '자명해서 뺐다'와 '실제로 아니다'가
        #    구분되지 않는다. 실측(2026-08-04) 비-auto PK 컬럼: p90 5 · p80 6 · p91 3 ·
        #    p75 1 — 복합 PK(`nurse_group.group_id`+`nurse_id`), 자연키
        #    (`municipalities.code`), 토큰 PK(`revoked_tokens.jti`) 등 전부 INSERT 에
        #    값을 넣어야 하는 것들이다. "PK 니까 auto" 로 읽고 값을 빼면 런타임에 깨진다 —
        #    추측을 막으려는 섹션이 추측을 만드는 자리가 된다.
        #    비용은 원래 작다(p80 +750자, 2.4%): 이 절약은 컬럼당이 아니라 테이블당이다.
        parts.append(str(extra).strip())
    if comment:
        c = " ".join(str(comment).split())
        if len(c) > _COMMENT_MAX_CHARS:
            c = c[:_COMMENT_MAX_CHARS] + "…"
        parts.append(f"— {c}")
    return " ".join(parts)


async def _fetch_schema_cols(project_id) -> dict:
    """dev p{id}_db의 information_schema introspection → {table: [컬럼 문자열, ...]}.
    컬럼은 ORDINAL_POSITION 순서로 유지(결정적). 연결/조회 실패는 호출자가 처리."""
    from app.services.db_ops_service import DbOpsService

    conn = await DbOpsService._connect(int(project_id))  # dev p{id}_db
    try:
        async with conn.cursor() as cur:
            await cur.execute(
                "SELECT TABLE_NAME, COLUMN_NAME, COLUMN_TYPE, COLUMN_KEY, "
                "IS_NULLABLE, COLUMN_DEFAULT, EXTRA, COLUMN_COMMENT "
                "FROM information_schema.columns WHERE TABLE_SCHEMA = DATABASE() "
                "ORDER BY TABLE_NAME, ORDINAL_POSITION"
            )
            rows = await cur.fetchall()
    finally:
        conn.close()

    cols = {}
    for tname, cname, ctype, ckey, nullable, default, extra, comment in rows:
        cols.setdefault(tname, []).append(
            _format_column(cname, ctype, ckey, nullable, default, extra, comment)
        )
    return cols


async def snapshot_text(project_id) -> str:
    """diff/베이스라인용 결정적 스키마 텍스트 스냅샷(플래그 무관). 실패 시 ''.
    테이블은 이름순 정렬, 컬럼은 정의 순서 → 안정적 diff."""
    try:
        cols = await _fetch_schema_cols(project_id)
    except Exception as e:  # noqa: BLE001
        logger.warning("[SchemaRegistry] snapshot project=%s 실패(무시): %s", project_id, e)
        return ""
    return "\n".join(f"{t}: {', '.join(cols[t])}" for t in sorted(cols))


async def _fetch_schema_struct(project_id) -> dict:
    """dev p{id}_db introspection → {table: {col_name: col_type}} (태그 제외, 결정적).
    변경 분류용 구조 표현. 연결/조회 실패는 호출자가 처리."""
    from app.services.db_ops_service import DbOpsService

    conn = await DbOpsService._connect(int(project_id))  # dev p{id}_db
    try:
        async with conn.cursor() as cur:
            await cur.execute(
                "SELECT TABLE_NAME, COLUMN_NAME, COLUMN_TYPE "
                "FROM information_schema.columns WHERE TABLE_SCHEMA = DATABASE() "
                "ORDER BY TABLE_NAME, ORDINAL_POSITION"
            )
            rows = await cur.fetchall()
    finally:
        conn.close()

    out = {}
    for tname, cname, ctype in rows:
        out.setdefault(tname, {})[cname] = ctype
    return out


async def snapshot_struct(project_id) -> dict:
    """구조적 스냅샷 {table: {col: type}}. 베이스라인 diff/변경분류용. 실패 시 {}."""
    try:
        return await _fetch_schema_struct(project_id)
    except Exception as e:  # noqa: BLE001
        logger.warning("[SchemaRegistry] snapshot_struct project=%s 실패(무시): %s", project_id, e)
        return {}


def changed_tables(baseline: dict, current: dict) -> dict:
    """두 구조 스냅샷({table:{col:type}})을 비교해 **변경된 테이블만** 반환.

    반환: {table: {"breaking": bool, "summary": [str, ...], "breaking_ids": {식별자: 요약줄}}}
    - 어드민(읽기 전용)을 깨뜨릴 수 있는 변경 = **파괴형**(breaking=True):
      테이블 삭제 / 컬럼 삭제 / 컬럼 타입 변경.
    - 깨뜨리지 않는 변경 = **추가형**(breaking=False):
      테이블 추가 / 컬럼 추가.
    - 컬럼 순서변경·인덱스/키 변경은 (이름·타입이 같으므로) 변경으로 잡히지 않는다 → 스킵.

    `breaking_ids` 는 "어드민이 이 변경의 영향을 받는가"를 **컬럼 단위로** 판정하기 위한
    것이다(호출부: `post_commit_pipeline._propagate_schema_change_to_admins`). 파괴형 변경
    하나하나를 **어드민 소스에서 grep할 식별자**(테이블 삭제→테이블명, 컬럼 삭제/타입변경
    →컬럼명)에 매달아, 실제로 참조되는 항목의 요약줄만 티켓에 싣는다.

    ⚠️ 추가형 줄은 담지 않는다. 티켓은 "무엇이 깨질 수 있는가"만 지시해야 하고,
    추가형은 어드민의 패시브 레이어(매 티켓 SOURCE 스키마 주입 + 방어적 쿼리)로 흡수된다.
    """
    result = {}
    b_tables, c_tables = set(baseline), set(current)

    for t in sorted(b_tables - c_tables):
        line = f"테이블 삭제: `{t}`"
        result[t] = {"breaking": True, "summary": [line], "breaking_ids": {t: line}}
    for t in sorted(c_tables - b_tables):
        result[t] = {
            "breaking": False,
            "summary": [f"테이블 추가(additive): `{t}`"],
            "breaking_ids": {},
        }

    for t in sorted(b_tables & c_tables):
        bcols, ccols = baseline[t], current[t]
        dropped = [c for c in bcols if c not in ccols]
        added = [c for c in ccols if c not in bcols]
        modified = [c for c in bcols if c in ccols and bcols[c] != ccols[c]]
        if not (dropped or added or modified):
            continue
        summary = []
        breaking_ids = {}
        for c in sorted(dropped):
            line = f"컬럼 삭제: `{t}`.`{c}`"
            summary.append(line)
            breaking_ids[c] = line
        for c in sorted(modified):
            line = f"컬럼 타입 변경: `{t}`.`{c}` ({bcols[c]} → {ccols[c]})"
            summary.append(line)
            breaking_ids[c] = line
        for c in sorted(added):
            summary.append(f"컬럼 추가(additive): `{t}`.`{c}` {ccols[c]}")
        result[t] = {
            "breaking": bool(dropped or modified),
            "summary": summary,
            "breaking_ids": breaking_ids,
        }

    return result


async def referenced_source_identifiers(admin, identifiers) -> set:
    """어드민 프로젝트의 소스가 주어진 식별자 중 **실제로 참조하는** 것들의 집합.

    어드민 repo를 shallow clone(depth=1)해서 src/를 grep한다. 어드민이 SOURCE_DB를
    SQL 문자열로 참조하므로 식별자 등장 여부로 판정한다.

    ⚠️ 식별자는 **테이블명일 수도 컬럼명일 수도 있다**(이름 무관). [Admin Sync] 트리거는
    컬럼명을 넘긴다 — 테이블명으로 판정하면 어드민이 그 테이블을 한 줄이라도 언급하는 한
    **어떤 컬럼이 바뀌어도** 티켓이 나가기 때문이다(실측: p71은 `elderly_persons` 에서
    조인키 2개만 읽는데, 무관한 컬럼 5개 변경으로 티켓 3건 #3378·#3381·#3385 이 발화해
    전부 '고칠 것 없음'으로 끝났다).

    ⚠️ `_referenced_tables`(고아 힌트용)는 'grep 빈 결과 → 전부 참조'로 보수화돼 있어
    스코프 용도엔 정반대다(미참조인데 전부 참조로 보고 → 불필요 티켓). 그래서 여기서는
    **자체 grep**을 돌려 'grep이 정상 실행됐는데 못 찾음'(rc 0/1)과 '실패'(rc>=2/예외/clone실패)를
    구분한다:
      - 정상 실행 → 실제로 찾은 집합 반환(없으면 **빈 set = 미참조**).
      - 실패만 **fail-safe**: 전체 identifiers 반환(=참조 간주 → 티켓 생성).
        (어드민이 조용히 깨지는 것보다 불필요한 티켓이 낫다.)
    일시적 clone/grep 실패가 곧장 fail-safe로 가지 않게 최대 3회 재시도.

    ⚠️ 부분일치다(단어경계 앵커 없음) — 앵커를 붙이면 `ep.contract_date` 같은 실제 참조를
    놓칠 위험이 생기므로 일부러 안 붙인다. 다만 `grep -o` 는 leftmost-longest 로 매치를
    **소비**하므로 "흔한 이름은 항상 매치된다"가 무조건은 아니다: 같은 배치에 `status` 와
    `contract_status` 가 함께 있고 소스에는 `contract_status` 만 있으면, 긴 쪽이 먼저
    소비돼 `status` 는 미참조로 판정된다(그리고 그 판정이 맞다 — 어드민이 읽는 건
    `contract_status` 다). 반대로 배치에 `status` 만 있으면 `contract_status` 안에서도
    매치돼 과발화한다. **어느 쪽도 실제 참조를 놓치는 방향은 아니다.**"""
    names = list(identifiers)
    if not names:
        return set()
    import tempfile
    import shutil as _shutil
    from pathlib import Path
    from app.services.isolated_git_service import IsolatedGitService

    nameset = set(names)
    pattern = "|".join(re.escape(t) for t in names)
    attempts = 3
    aid = getattr(admin, "id", "?")
    for attempt in range(1, attempts + 1):
        tmp = tempfile.mkdtemp(prefix="adminref_")
        try:
            repo_dir = Path(tmp) / "repo"
            ok = IsolatedGitService()._clone_repo(
                admin.repository_url, repo_dir, getattr(admin, "repository_branch", None)
            )
            if ok:
                base = os.path.join(str(repo_dir), "src")
                if not os.path.isdir(base):
                    base = str(repo_dir)
                r = subprocess.run(
                    ["grep", "-rIhoE", pattern, base],
                    capture_output=True, text=True, timeout=20,
                )
                if r.returncode in (0, 1):  # 0=찾음, 1=정상실행·못찾음 → 둘 다 신뢰
                    return {m.strip() for m in r.stdout.split() if m.strip() in nameset}
                logger.warning(
                    "[SchemaRegistry] admin#%s grep 오류 rc=%s(시도 %d/%d)",
                    aid, r.returncode, attempt, attempts,
                )
            else:
                logger.warning(
                    "[SchemaRegistry] admin#%s 참조 grep용 clone 실패(시도 %d/%d)",
                    aid, attempt, attempts,
                )
        except Exception as e:  # noqa: BLE001
            logger.warning(
                "[SchemaRegistry] admin#%s 참조 판정 예외(시도 %d/%d): %s",
                aid, attempt, attempts, e,
            )
        finally:
            _shutil.rmtree(tmp, ignore_errors=True)

    logger.warning(
        "[SchemaRegistry] admin#%s 참조 grep %d회 모두 실패 → fail-safe(전체 참조 간주 → 티켓 생성)",
        aid, attempts,
    )
    return set(names)


async def build_source_schema_section(project_id) -> str:
    """admin 티켓용: 이 프로젝트의 db_source_project_id가 있으면 그 관리 대상 DB
    (p{source}_db)의 스키마를 'SOURCE_DB' 섹션으로 주입한다. 일반 프로젝트는 ''.
    어떤 실패에도 ''(티켓 진행 보장)."""
    try:
        from app.models.database import async_session_maker
        from app.models.project import Project
        from sqlalchemy import select

        async with async_session_maker() as db:
            r = await db.execute(
                select(Project.db_source_project_id).where(Project.id == project_id)
            )
            source_id = r.scalar_one_or_none()
        if not source_id:
            return ""

        cols = await _fetch_schema_cols(source_id)
        if not cols:
            return ""
        body = "\n".join(f"- `{t}`({', '.join(cs)})" for t, cs in cols.items())
        return (
            f"## 관리 대상 프로젝트(#{source_id}) DB 스키마 (SOURCE_DB — 읽기/관리 대상, MUST READ)\n"
            "이 프로젝트는 **어드민**이며, 아래 스키마를 가진 대상 프로젝트의 DB를 `SOURCE_DB_*` 환경변수로 연결한다.\n"
            "- 어드민 화면/쿼리는 **이 스키마에 정확히 맞춰** 작성하라. 컬럼명/타입을 추측하지 말 것.\n"
            "- 이 스키마의 **소유자는 대상 프로젝트**다. 어드민은 여기에 테이블/컬럼 생성·마이그레이션 금지 "
            "(어드민 자기 테이블은 자기 DB `DB_*`에).\n"
            "- **방어적 쿼리**: 필요한 컬럼만 명시 SELECT + try/catch. 스키마 변경으로 컬럼/테이블이 없으면 "
            "500 대신 해당 패널을 비활성/경고로 degrade.\n\n"
            f"{body}\n"
        )
    except Exception as e:  # noqa: BLE001
        logger.warning("[SchemaRegistry] source schema project=%s 실패(무시): %s", project_id, e)
        return ""


async def repo_references_tables(repo_url, repo_branch, table_names) -> set:
    """임의 repo의 src/ 를 grep해 table_names 중 **실제로 등장하는** 테이블 집합을 반환.

    오배치 감지(부모가 어드민-DB 테이블을 참조하는지 판정)용. `referenced_source_identifiers`
    (어드민 대상, 실패 시 '전부 참조'로 보수화)와 달리 **실패 시 빈 set**(=미참조 간주)로
    보수화한다 — 감지는 잘못된 점검 티켓(거짓양성)을 만들지 않는 게 더 중요하기 때문."""
    names = list(table_names)
    if not names or not repo_url:
        return set()
    import tempfile
    import shutil as _shutil
    from pathlib import Path
    from app.services.isolated_git_service import IsolatedGitService

    nameset = set(names)
    pattern = "|".join(re.escape(t) for t in names)
    tmp = tempfile.mkdtemp(prefix="srcref_")
    try:
        repo_dir = Path(tmp) / "repo"
        if not IsolatedGitService()._clone_repo(repo_url, repo_dir, repo_branch):
            return set()
        base = os.path.join(str(repo_dir), "src")
        if not os.path.isdir(base):
            base = str(repo_dir)
        r = subprocess.run(
            ["grep", "-rIhoE", pattern, base],
            capture_output=True, text=True, timeout=20,
        )
        if r.returncode in (0, 1):  # 0=찾음, 1=정상실행·못찾음
            return {m.strip() for m in r.stdout.split() if m.strip() in nameset}
        return set()
    except Exception as e:  # noqa: BLE001
        logger.debug("[SchemaRegistry] repo_references_tables 실패(무시): %s", e)
        return set()
    finally:
        _shutil.rmtree(tmp, ignore_errors=True)


_ORPHAN_HINT = "   ⚠️[코드 참조 0 — 미사용/고아 의심: 새로 쓰지 말 것]"

# 실제로 잘렸을 때만 나오는 **안정적 마커**. 문구 일치로 단언하지 않기 위해 둔다 —
# 이 시리즈에서 경계 없는 부분문자열 매칭이 세 번 물었다(#191 startswith, 하네스의
# `"키" in line`("스키마" 때문에 항상 참), 그리고 범례에 "생략했다"를 넣었더니 생략
# 고지 테스트가 통째로 무의미해진 것). 문구는 다듬어도 이 마커는 바뀌지 않는다.
#
# ⚠️ 범례와 이 고지는 **다른 것을 말한다**: 범례는 "표기가 없으면 nullable" 같은 읽는
#    규칙(항상 참)이고, 이 고지는 "이번 출력에서 실제로 테이블이 빠졌다"는 사실 보고다.
#    범례 쪽에 '생략/잘림' 어휘를 쓰면 모델도 매번 뭔가 잘린 줄 알아 둘을 구분 못 한다.
TRUNCATED_MARKER = "<!-- schema-truncated -->"


def _fit_lines(lines: list, budget: int) -> tuple:
    """상한 안에 들어가도록 줄을 고른다. 잘라야 하면 **고아 의심 줄부터** 버린다
    (그 줄들은 '새로 쓰지 말 것' 이라고 적힌, 재사용 판단에 가장 덜 필요한 정보다).
    반환: (남긴 줄, 버린 개수). 조용히 자르지 않기 위해 개수를 돌려준다."""
    total = sum(len(x) + 1 for x in lines)
    if total <= budget:
        return lines, 0
    # 버릴 후보를 뒤에서부터 고른다 — 고아 의심 먼저, 그 다음 목록 끝쪽.
    order = sorted(range(len(lines)), key=lambda i: (_ORPHAN_HINT not in lines[i], -i))
    drop = set()
    for i in order:
        if total <= budget:
            break
        total -= len(lines[i]) + 1
        drop.add(i)
    return [x for i, x in enumerate(lines) if i not in drop], len(drop)


async def build_schema_section(project_id, working_dir: str = None) -> str:
    """현재 dev DB의 테이블·컬럼을 '정본 스키마' 마크다운 섹션으로 생성.
    기본 활성이며 allow/deny 환경변수로 조정한다(`schema_inject_enabled`).
    어떤 실패에도 빈 문자열(티켓 진행 보장)."""
    if not schema_inject_enabled(project_id):
        return ""
    try:
        cols = await _fetch_schema_cols(project_id)
        if not cols:
            return ""

        referenced = _referenced_tables(working_dir, list(cols.keys())) if working_dir else None

        lines = []
        for t, cs in cols.items():
            hint = ""
            if referenced is not None and t not in referenced:
                hint = _ORPHAN_HINT
            lines.append(f"- `{t}`({', '.join(cs)}){hint}")

        raw_len = sum(len(x) + 1 for x in lines)
        if raw_len > SCHEMA_SECTION_MAX_CHARS * _WARN_RATIO:
            logger.warning(
                "[SchemaRegistry] project=%s 스키마 섹션이 상한의 %d%% (%d/%d자) — "
                "곧 테이블이 생략되기 시작한다",
                project_id, 100 * raw_len // SCHEMA_SECTION_MAX_CHARS,
                raw_len, SCHEMA_SECTION_MAX_CHARS,
            )
        lines, dropped = _fit_lines(lines, SCHEMA_SECTION_MAX_CHARS)
        body = "\n".join(lines)
        if dropped:
            logger.warning(
                "[SchemaRegistry] project=%s 스키마 섹션이 상한(%d자)을 넘어 테이블 %d개를 생략",
                project_id, SCHEMA_SECTION_MAX_CHARS, dropped,
            )
            body += (
                f"\n\n{TRUNCATED_MARKER}\n"
                f"> ⚠️ 이 목록은 상한({SCHEMA_SECTION_MAX_CHARS:,}자) 때문에 **테이블 "
                f"{dropped}개가 빠져 있다**. 여기 없다고 해서 존재하지 않는 것이 아니므로, "
                f"새 테이블을 만들기 전에 실제 스키마를 확인하라."
            )

        return (
            "## 현재 DB 스키마 (정본 — **이 프로젝트 자신의 DB**, 이미 존재함, MUST READ)\n"
            "아래는 이 프로젝트 dev DB에 **실제로 존재하는** 테이블/컬럼이다. 이것이 정본이다.\n"
            "- 이 목록은 **테이블·컬럼·타입·키·UNIQUE·NOT NULL·기본값·코멘트**를 담는다. "
            "다만 **테이블 간 관계(FK)는 담기지 않는다** — 이 프로젝트들의 DB는 FK를 선언하지 "
            "않으므로(실측 0개) 관계는 코드와 `documents/` 의 스키마 문서에만 있다. "
            "조인 상대를 추측하지 말고 그쪽을 확인하라.\n"
            "- **표기 범례**(부피를 줄이려고 드문 쪽만 적으므로, 표기의 부재도 정보다): "
            "`NOT NULL` 표기가 **없는 컬럼은 nullable**이다. `[PK]` 는 항상 NOT NULL 이라 "
            "그것만 따로 적지 않는다 — 그러나 **`auto_increment` 는 PK 라도 그대로 적는다. "
            "즉 `[PK]` 인데 `auto_increment` 가 없으면 실제로 자동 증가가 아니므로 INSERT 에 "
            "값을 넣어야 한다**(복합 PK·자연키·토큰 PK). 값 뒤의 `…` 는 긴 `DEFAULT`·코멘트를 "
            "줄여 적었다는 뜻이니 전체 값이 필요하면 코드나 DB에서 확인하라. 여기 적힌 것은 "
            "추측이 아니라 실제 DB 조회 결과다.\n"
            "- **새 테이블을 만들기 전에 위 목록을 반드시 확인**하고, 같은 개념이면 **기존 테이블을 재사용**하라.\n"
            "- 구조를 바꿔야 하면 **ALTER**로. 갈아엎어야 하면 **새 이름의 평행 테이블 생성 금지** — "
            "정식 rename(`ALTER TABLE … RENAME`, 또는 신규생성→데이터복사→옛것 DROP을 한 마이그레이션 안에서)으로.\n"
            "- **한 개념 = 한 테이블.** 비슷한 이름의 중복 테이블을 만들지 마라 "
            "(예: 같은 개념을 `xxx`와 `xxx2`/`new_xxx`로 쪼개지 말 것).\n\n"
            f"{body}\n"
        )
    except Exception as e:  # noqa: BLE001 — 실패가 티켓을 막지 않게
        logger.warning("[SchemaRegistry] project=%s 정본 스키마 생성 실패(무시): %s", project_id, e)
        return ""
