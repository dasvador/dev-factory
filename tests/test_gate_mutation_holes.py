"""변이 하네스가 찾은 **검증 밖 판정 로직**을 덮는다.

## 왜 이 파일이 있나

게이트·판정 코드 13개 함수에 변이 하네스를 돌렸다(운영 코드를 한 곳씩 망가뜨리고 관련
테스트가 잡는지 본다). **85 변이 중 17이 생존** = 그 줄들은 검증 밖이었다.

⚠️ 생존한 것들의 공통점: **CLAUDE.md 에 근거와 사고 이력이 적혀 있는 규칙인데 테스트가
없었다.** 문서에는 있고 코드로는 안 지켜지는 상태였다 — 규칙이 조용히 사라져도 아무도
모른다. 이 파일은 그 넷을 못박는다.

측정 방법과 나머지 생존 목록은 [[factory-regression-baseline]] 참조.
"""

import pytest

from app.services.db_ops_service import DbOpsService, DbOpsRejected


# ─────────────────────────────────────────────────────────────────────────────
# 1. validate_csv_preload — DELETE/TRUNCATE 만 허용
#
# 변이: `if info.keyword not in {"DELETE", "TRUNCATE"}:` 가드를 통째로 지워도 통과했다.
#
# CLAUDE.md 가 load-bearing 이라고 못박은 규칙이다:
#   "생성된 pre-load SQL 은 validate_csv_preload 가 전체 plan 을 거부한다(절대 편집하지
#    않는다): 오직 DELETE/TRUNCATE 만, 그리고 CSV 가 실제로 다시 채우는 테이블에 대해서만."
# 근거 실측: `INSERT INTO t_backup SELECT * FROM t; DELETE FROM t;` 에서 INSERT 를
# 걸러내면 **백업을 잃은 삭제**가 된다. 그래서 필터가 아니라 전체 거부여야 한다.
# ─────────────────────────────────────────────────────────────────────────────

class TestCsvPreloadKeywordAllowlist:
    ALLOWED = ["municipalities"]

    def test_delete_and_truncate_pass(self):
        DbOpsService.validate_csv_preload(["DELETE FROM municipalities"], self.ALLOWED)
        DbOpsService.validate_csv_preload(["TRUNCATE TABLE municipalities"], self.ALLOWED)

    @pytest.mark.parametrize("sql", [
        "INSERT INTO municipalities (code) VALUES ('x')",
        "UPDATE municipalities SET code = 'x'",
        "REPLACE INTO municipalities (code) VALUES ('x')",
        "SELECT * FROM municipalities",
    ])
    def test_any_other_keyword_is_refused_even_on_the_csv_target(self, sql):
        """대상 테이블이 허용목록에 있어도 키워드가 아니면 거부다.

        ⚠️ 이게 이 가드의 요점이다 — 테이블 검사만으로는 `INSERT`/`UPDATE` 가 통과한다.
        """
        with pytest.raises(DbOpsRejected):
            DbOpsService.validate_csv_preload([sql], self.ALLOWED)

    def test_the_backup_then_delete_plan_is_refused_whole(self):
        """CLAUDE.md 의 근거 사례. **부분 통과가 없어야 한다** — INSERT 만 빼고 DELETE 를
        실행하면 백업 없는 삭제가 된다."""
        plan = ["INSERT INTO t_backup SELECT * FROM municipalities",
                "DELETE FROM municipalities"]
        with pytest.raises(DbOpsRejected):
            DbOpsService.validate_csv_preload(plan, self.ALLOWED)

    def test_a_table_the_csv_never_repopulates_is_refused(self):
        """키워드가 맞아도 CSV 가 다시 채우지 않는 테이블이면 거부(같은 함수의 3번째 가드)."""
        with pytest.raises(DbOpsRejected):
            DbOpsService.validate_csv_preload(["DELETE FROM address_cache"], self.ALLOWED)


# ─────────────────────────────────────────────────────────────────────────────
# 2. check_negated_blocks — 마커는 "위 3줄" 안에서만 센다
#
# 변이: `splitlines()[-3:]` 의 3 을 4 로 바꿔도 통과했다. 빈 설명 가드 삭제도 생존.
#
# CLAUDE.md: "❌/🚫/⛔ 를 **블록 위 3줄** 안에 두지 말 것." 범위가 넓어지면 무관한
# 앞 문단의 마커가 정상 블록을 거부시키고, 좁아지면 진짜 반례를 놓친다.
# ─────────────────────────────────────────────────────────────────────────────

def _fence(sql):
    return "```sql\n" + sql + "\n```"


class TestCounterExampleContextWindow:
    def test_marker_directly_above_rejects(self):
        desc = "❌ 나쁜 예\n" + _fence("TRUNCATE TABLE users")
        with pytest.raises(DbOpsRejected):
            DbOpsService.check_negated_blocks(desc)

    def test_marker_three_lines_above_still_rejects(self):
        """경계 안쪽 — 3줄째까지는 잡아야 한다."""
        desc = "❌ 나쁜 예\n설명 한 줄\n설명 두 줄\n" + _fence("TRUNCATE TABLE users")
        with pytest.raises(DbOpsRejected):
            DbOpsService.check_negated_blocks(desc)

    def test_marker_just_outside_the_window_does_not_reject(self):
        """⚠️ **경계 바로 바깥**이어야 창 크기가 고정된다.

        마커와 펜스 사이에 채움 줄이 **정확히 3줄**이면, 창 3 에서는 마커가 밖이라 통과하고
        창 4 로 넓히는 순간 안으로 들어와 거부된다. 채움을 4줄 이상 두면 두 창 모두에서
        밖이라 3 -> 4 변이를 못 죽인다(처음에 그렇게 써서 변이가 살아남았다).

        창이 넓어지면 무관한 앞 문단의 ❌ 가 정상 블록을 죽인다 — 그게 막으려는 것이다.
        """
        desc = ("❌ 이건 데이터가 나쁘다는 뜻이지 SQL 얘기가 아니다\n"
                "무관한 줄 1\n무관한 줄 2\n무관한 줄 3\n"
                + _fence("TRUNCATE TABLE users"))
        DbOpsService.check_negated_blocks(desc)      # 예외 없이 통과해야 한다

    def test_empty_description_is_a_no_op(self):
        """가드 삭제 변이가 생존했던 자리 — 빈 설명에서 조용히 반환해야 한다."""
        DbOpsService.check_negated_blocks("")
        DbOpsService.check_negated_blocks(None)

    def test_a_prohibition_in_words_does_not_reject(self):
        """CLAUDE.md 가 명시적으로 기각한 단어 기반 판정이 되살아나지 않게 고정한다.

        'TRUNCATE 금지, DELETE 사용' 은 실제 티켓(#2606)이 쓰는 가장 흔한 표현이고,
        실행돼야 하는 블록이다. 단어 규칙이 들어오면 여기서 깨진다.
        """
        desc = "TRUNCATE 금지, DELETE 사용\n" + _fence("DELETE FROM care_plans")
        DbOpsService.check_negated_blocks(desc)


# ─────────────────────────────────────────────────────────────────────────────
# 3. gate_corrections — 필수 필드 5개가 **전부** 있어야 한다
#
# 변이: `if not (wrong and correct and stale and token and evidence)` 의 and -> or 가
# 생존했다. 하나만 있어도 통과하게 되는데, 그러면 "모델은 제안하고 코드가 판정한다"의
# 입력 검증이 통째로 무너진다. 경계(MIN/MAX_SPAN_CHARS)도 미검증이었다.
# ─────────────────────────────────────────────────────────────────────────────

class TestGateCorrectionsRequiredFields:
    @staticmethod
    def _gate(candidates, tmp_path, spec="# S\n\n## A\n\n계약 상태는 「利用中」이다.\n"):
        from app.services.spec_code_verifier import gate_corrections
        return gate_corrections(spec, candidates, tmp_path)

    @pytest.mark.parametrize("missing", ["wrong", "correct", "stale_token",
                                         "code_token", "evidence_file"])
    def test_every_field_is_required_individually(self, missing, tmp_path):
        """⚠️ 하나씩 빼서 **각각** 거부되는지 본다. 통짜로 하나만 빼면 and -> or 변이를
        못 잡는다 — 나머지가 채워져 있으면 or 는 참이 되기 때문이다."""
        cand = {
            "op": "replace",
            "wrong": "계약 상태는 「利用中」이다.",
            "correct": "계약 상태는 「サービス提供中」이다.",
            "stale_token": "利用中",
            "code_token": "サービス提供中",
            "evidence_file": "src/app/page.tsx",
        }
        cand.pop(missing)
        res = self._gate([cand], tmp_path)
        assert res.applied == [], f"{missing} 없이 통과했다"
        assert res.rejected and "missing field" in res.rejected[0][1]

    def test_empty_candidate_list_returns_the_spec_untouched(self):
        """가드 삭제 변이가 생존했던 자리."""
        from app.services.spec_code_verifier import gate_corrections
        from pathlib import Path
        spec = "# S\n\n## A\n\n본문\n"
        res = gate_corrections(spec, [], Path("."))
        assert res.spec_markdown == spec and res.applied == [] and res.rejected == []

    @staticmethod
    def _evidence(tmp_path, content="const label = 'NEW';\n"):
        d = tmp_path / "src" / "app"
        d.mkdir(parents=True, exist_ok=True)
        (d / "page.tsx").write_text(content, encoding="utf-8")
        return tmp_path

    def test_a_span_exactly_at_the_minimum_is_accepted(self, tmp_path):
        """⚠️ **경계값 자체**가 통과해야 `<=` -> `<` 변이가 죽는다.

        처음엔 `lo - 1`(너무 짧음)만 넣었는데, 그건 두 판 모두에서 거부돼 변이가 살아남았다.
        경계를 고정하려면 **경계에서 성공하는** 표본이 있어야 한다.
        """
        from app.services import spec_code_verifier as V
        from app.services.spec_code_verifier import gate_corrections
        repo = self._evidence(tmp_path)

        wrong = "a OLD bb"                       # 정확히 MIN_SPAN_CHARS(8)
        assert len(wrong) == V.MIN_SPAN_CHARS
        cand = {"op": "replace", "wrong": wrong, "correct": "a NEW bb",
                "stale_token": "OLD", "code_token": "NEW",
                "evidence_file": "src/app/page.tsx"}
        res = gate_corrections(f"# S\n\n## A\n\n{wrong}\n", [cand], repo)
        assert res.applied, f"경계값이 거부됐다: {res.rejected}"
        assert "a NEW bb" in res.spec_markdown

    def test_a_span_below_the_minimum_is_rejected(self, tmp_path):
        from app.services import spec_code_verifier as V
        short = "a" * (V.MIN_SPAN_CHARS - 1)
        res = self._gate([{"op": "replace", "wrong": short, "correct": short + "X",
                           "stale_token": "a", "code_token": "X",
                           "evidence_file": "src/app/page.tsx"}],
                         tmp_path, spec=f"# S\n\n## A\n\n{short}\n")
        assert res.applied == [] and "span length" in res.rejected[0][1]

    def test_replacements_are_applied_before_adds(self, tmp_path):
        """정렬 키(`op == "add"` -> 1)를 고정한다. `==` -> `!=` 변이가 생존했었다.

        순서가 뒤집히면 add 가 먼저 들어가 replace 의 `wrong` 스팬이 **중복**이 되고,
        replace 가 '모호함'으로 기각된다. 코드 주석이 정확히 그 이유를 적고 있다:
        "Replacements first: they anchor on a unique span, so applying adds first could
        make a span ambiguous."
        """
        from app.services.spec_code_verifier import gate_corrections
        repo = self._evidence(tmp_path)
        spec = "# S\n\n## A\n\n계약 상태는 a OLD bb 이다.\n"

        replace = {"op": "replace", "wrong": "a OLD bb", "correct": "a NEW bb",
                   "stale_token": "OLD", "code_token": "NEW",
                   "evidence_file": "src/app/page.tsx"}
        # 이 add 가 먼저 들어가면 "a OLD bb" 가 문서에 두 번 나오게 된다.
        add = {"op": "add", "section": "A",
               "text": "예외 경로에서도 a OLD bb 로 표시된다 NEW",
               "code_tokens": ["NEW"], "evidence_file": "src/app/page.tsx"}

        res = gate_corrections(spec, [add, replace], repo)   # 입력 순서는 일부러 뒤집어 준다
        ops = [c.op for c in res.applied]
        assert ops.count("replace") == 1, (
            f"replace 가 add 뒤로 밀려 기각됐다 (applied={ops}, rejected={res.rejected})")


# ─────────────────────────────────────────────────────────────────────────────
# 4. gate_issues — 부재 주장(`claim_type == "absent"`)일 때만 저장소를 훑는다
#
# 변이: `== "absent"` -> `!=` 와 `and` -> `or` 가 둘 다 생존했다.
#
# 이 분기가 #3133 사고 대응의 핵심이다 — "권한 검사가 없다"는 신고를 diff 로는 판정할 수
# 없어서, 저장소 전체를 훑어 `absent_pattern` 이 정말 없는지 확인한다. 있으면 방어가 이미
# 존재하므로 기각. 그 사고는 존재하는 `assertNurseRole` 을 "없다"고 신고해 프로젝트를
# '개발실패'로 만들고 prod 게이트를 닫았다.
# ─────────────────────────────────────────────────────────────────────────────

class TestGateIssuesAbsentClaim:
    @staticmethod
    def _repo(tmp_path, src="export function assertNurseRole() {}\n"):
        d = tmp_path / "src" / "lib"
        d.mkdir(parents=True)
        (d / "auth.ts").write_text(src, encoding="utf-8")
        return tmp_path

    def test_absent_claim_is_rejected_when_the_defense_exists(self, tmp_path):
        """#3133 그 자체. 방어가 저장소에 있으면 '없다'는 신고는 기각돼야 한다."""
        from app.services.code_review_service import gate_issues
        repo = self._repo(tmp_path)
        issue = {
            "file": "src/lib/auth.ts",
            "evidence": "export function assertNurseRole() {}",
            "claim_type": "absent",
            "absent_pattern": "assertNurseRole",
            "summary": "권한 검사가 없다",
        }
        accepted, rejected = gate_issues(str(repo), [issue])
        assert accepted == [], "존재하는 방어를 '없다'고 신고했는데 통과했다"
        assert rejected

    def test_absent_claim_is_accepted_when_the_pattern_is_really_missing(self, tmp_path):
        """반대 방향 — 게이트가 진짜 부재까지 막아버리면 보안 신고를 잃는다."""
        from app.services.code_review_service import gate_issues
        repo = self._repo(tmp_path)
        issue = {
            "file": "src/lib/auth.ts",
            "evidence": "export function assertNurseRole() {}",
            "claim_type": "absent",
            "absent_pattern": "assertAdminRole",      # 저장소에 없다
            "summary": "관리자 권한 검사가 없다",
        }
        accepted, rejected = gate_issues(str(repo), [issue])
        assert accepted, f"진짜 부재 신고가 기각됐다: {rejected}"

    def test_a_present_claim_never_triggers_the_repo_scan(self, tmp_path, monkeypatch):
        """`claim_type` 분기를 직접 고정한다.

        `== "absent"` 를 `!=` 로 뒤집으면 present 주장에서 스캔이 돌아버린다. 결과가
        같아 보여도 **비용이 다르고**(저장소 전수 훑기), 부재 판정이 엉뚱한 곳에 걸린다.
        """
        from app.services import code_review_service as C
        repo = self._repo(tmp_path)
        calls = []
        real = C._production_sources
        monkeypatch.setattr(C, "_production_sources",
                            lambda d: (calls.append(d), real(d))[1])

        issue = {"file": "src/lib/auth.ts",
                 "evidence": "export function assertNurseRole() {}",
                 "claim_type": "present", "summary": "여기 버그가 있다"}
        C.gate_issues(str(repo), [issue])
        assert calls == [], "present 주장인데 저장소를 훑었다"
