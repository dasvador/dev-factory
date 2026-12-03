"""Tests for PostCommitPipeline (deploy routing, review guardrails, unit-test attribution)."""

import json

import pytest
from unittest.mock import AsyncMock, MagicMock, patch, call


@pytest.fixture
def pipeline():
    """Create a PostCommitPipeline instance for testing."""
    from app.services.post_commit_pipeline import PostCommitPipeline
    return PostCommitPipeline()


@pytest.fixture
def mock_ticket():
    """Create a mock ticket for evolution deploy."""
    ticket = MagicMock()
    ticket.id = 999
    return ticket


class TestFactoryProjectIsNotDeployedHere:
    """The factory's own repository ends at a PR; the deploy step must never pull + restart it."""

    @pytest.mark.asyncio
    async def test_a_factory_ticket_skips_deploy(self, pipeline, mock_ticket, monkeypatch):
        monkeypatch.setenv("FACTORY_PROJECT_ID", "7")
        project = MagicMock(id=7)
        with patch("app.services.post_commit_pipeline.execution_logger") as log, \
                patch.object(pipeline, "_deploy_local", AsyncMock()) as local, \
                patch.object(pipeline, "_deploy_remote", AsyncMock()) as remote:
            log.log_ticket_info = AsyncMock()
            result = await pipeline._create_deploy_request(MagicMock(), mock_ticket, project, "abc", None)
        assert result.skipped and result.success
        local.assert_not_awaited()
        remote.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_other_projects_still_deploy(self, pipeline, mock_ticket, monkeypatch):
        monkeypatch.setenv("FACTORY_PROJECT_ID", "7")
        monkeypatch.setenv("CD_MODE", "local")
        project = MagicMock(id=8)
        project.project_type.value = "web"
        with patch.object(pipeline, "_deploy_local", AsyncMock(return_value="deployed")) as local:
            assert await pipeline._create_deploy_request(MagicMock(), mock_ticket, project, "abc", None) == "deployed"
        local.assert_awaited_once()


class TestCodeReviewPromptGuardrails:
    """코드 리뷰가 **자기가 방금 만든 문서**를 계약으로 삼지 않아야 한다.

    실측 사고(프로젝트 233, 티켓 #99030): 이관 티켓이 원본 파이썬의 409를 그대로 옮겼는데,
    같은 파이프라인 실행에서 AI가 생성한 `documents/api_spec.md` 가 400 이라고 잘못 적었다.
    코드 리뷰는 `cwd` 에서 그 문서를 읽고 정상 코드를 "심각한 이슈"로 판정했고, Auto-Bug
    티켓 #99032 가 409 를 400 으로 되돌렸다 — 파이프라인이 스스로 원본과 어긋나는 결과를
    만들었다. 게다가 상태코드 의미 차이는 프롬프트가 정한 심각도 기준(런타임 오류·보안·
    데이터 손실)에 애초에 해당하지 않는다.
    """

    def _prompt(self):
        """_run_code_review 가 만드는 프롬프트를 실행 없이 꺼낸다."""
        import asyncio
        from unittest.mock import AsyncMock, MagicMock, patch

        from app.services.post_commit_pipeline import PostCommitPipeline

        ticket = MagicMock()
        ticket.id = 1
        ticket.title = "t"
        ticket.description = "d"

        captured = {}

        async def fake_phase(**kwargs):
            captured["prompt"] = kwargs["prompt"]
            phase = MagicMock()
            phase.timed_out = False
            phase.idle_timed_out = False
            phase.status = "success"
            phase.session_id = "s"
            return "[코드 리뷰 결과]\n\n심각한 이슈:\n- 없음\n\n결론: 이슈 없음", phase

        import sys

        # app/services/__init__.py 가 패키지 속성 `claude_service` 를 **인스턴스**로 덮어써서
        # `import app.services.claude_service as cs` 는 모듈이 아니라 인스턴스를 준다.
        import app.services.post_commit_pipeline as pcp  # noqa: F401
        cs = sys.modules["app.services.claude_service"]

        with patch.object(cs.claude_service, "_run_text_phase_via_pty", AsyncMock(side_effect=fake_phase)):
            with patch.object(pcp, "execution_logger", MagicMock(
                log_ticket_info=AsyncMock(), log_ticket_warning=AsyncMock(),
                log_ticket_error=AsyncMock(),
            )):
                asyncio.run(PostCommitPipeline()._run_code_review(ticket, "/tmp", "abc123"))
        return captured.get("prompt", "")

    def test_generated_documents_are_declared_non_authoritative(self):
        prompt = self._prompt()
        assert "documents/" in prompt
        assert "계약이 아니다" in prompt
        assert "코드가 기준" in prompt

    def test_status_code_semantics_are_not_critical(self):
        """400 vs 409 는 런타임 오류도 보안도 데이터 손실도 아니다."""
        prompt = self._prompt()
        assert "400 vs 409" in prompt


class TestUnitTestFailureFilterKeepsCollectionErrors:
    """`_run_step` must not filter away the lines the baseline parser needs.

    Ticket #3156: 7 pytest suites failed to COLLECT on a missing `authlib`. pytest names
    such a suite only as `ERROR <file>` in its short summary — a line that contains
    neither `FAIL` nor `Error:`, so the stdout filter dropped every one of them. Only the
    `E   ModuleNotFoundError:` tracebacks survived, `test_baseline.extract_failing_suites`
    could not identify a single failing FILE, returned None, and the step fell back to
    plain pass/fail: no baseline was ever written and the identical FAIL was re-filed on
    every run.
    """

    PYTEST_OUTPUT = "\n".join([
        "ImportError while importing test module 'tests/test_auth_domain.py'.",
        "E   ModuleNotFoundError: No module named 'authlib'",
        "=========================== short test summary info ============================",
        "ERROR tests/test_auth_domain.py",
        "ERROR tests/test_admin_user_upsert.py",
        "FAILED tests/test_questions.py::test_answer - AssertionError",
        "!!!!!!!!!!!!!!!! Interrupted: 2 errors during collection !!!!!!!!!!!!!!!!!!!!!!!",
    ])

    def _run(self, stdout_text, returncode=1):
        import asyncio

        import app.services.post_commit_pipeline as pcp

        class _FakeProc:
            def __init__(self):
                self.returncode = returncode

            async def communicate(self):
                return stdout_text.encode(), b""

        with patch.object(pcp.asyncio, "create_subprocess_exec",
                          AsyncMock(return_value=_FakeProc())), \
             patch.object(pcp, "execution_logger", MagicMock(
                 log_ticket_info=AsyncMock(), log_ticket_warning=AsyncMock(),
                 log_ticket_error=AsyncMock(),
             )):
            return asyncio.run(pcp.PostCommitPipeline()._run_step(
                1, "/tmp", "Unit Test", ["pytest", "-q", "--tb=short"], 60,
            ))

    def test_collection_error_lines_survive_the_filter(self):
        result = self._run(self.PYTEST_OUTPUT)
        assert result.success is False
        assert "ERROR tests/test_auth_domain.py" in result.output
        assert "ERROR tests/test_admin_user_upsert.py" in result.output

    def test_filtered_output_is_parseable_by_the_baseline(self):
        """The end that actually matters: a baseline can now be built from this run."""
        from app.services import test_baseline

        result = self._run(self.PYTEST_OUTPUT)
        suites = test_baseline.extract_failing_suites("python_api", result.output)

        assert suites is not None, "collection errors must not fall back to plain pass/fail"
        assert suites == [
            "tests/test_admin_user_upsert.py",
            "tests/test_auth_domain.py",
            "tests/test_questions.py",
        ]

    def test_ordinary_failures_are_still_kept(self):
        """Widening the filter must not lose what it already captured."""
        result = self._run("FAILED tests/test_x.py::test_y - AssertionError\nnoise line")
        assert "FAILED tests/test_x.py::test_y" in result.output


class TestUnitTestRegressionAttribution:
    """Unit Test 단계가 회귀를 *이 티켓 탓*으로 돌릴 때만 Auto-Bug 를 만든다.

    2026-08-06: #80 dev → #70 main 머지(1,286커밋) 직후 첫 티켓 #3209 의 파이프라인이
    new_failing 51건을 보고하고 [Auto-Bug] #3210 을 만들었다. 실제로 #3209 가 깬 것은
    1개 파일뿐 — 50/51 이 머지가 데려온 상속 부채였다. 게다가 열린 auto-bug 는 배포를
    미루므로 원 티켓 커밋까지 22분 막혔다.

    여기서 검증하는 계약은 "티켓을 만들지 않는다" = `success is True` 다. `run()` 이
    `not success` 일 때만 `_create_bug_ticket` 을 부르기 때문이다.
    """

    JEST_51 = "\n".join(
        [f"FAIL src/test/s{i}.test.tsx" for i in range(51)]
        + ["Test Suites: 51 failed, 200 passed, 251 total"]
    )
    JEST_1 = "FAIL src/test/only.test.tsx\nTest Suites: 1 failed, 250 passed, 251 total"

    def _run(self, tmp_path, jest_output, commit_subjects, baseline, head_commit="h0"):
        import asyncio

        import app.services.post_commit_pipeline as pcp

        base_dir = tmp_path / "baselines"
        base_dir.mkdir()
        (base_dir / "p70.json").write_text(json.dumps(baseline), encoding="utf-8")

        (tmp_path / "src" / "test").mkdir(parents=True)
        (tmp_path / "package.json").write_text(
            json.dumps({"scripts": {"test": "jest"}}), encoding="utf-8"
        )

        ticket = MagicMock(id=3209)
        project = MagicMock(id=70)

        pipeline = pcp.PostCommitPipeline()
        with patch.object(pcp, "TEST_BASELINE_DIR", base_dir), \
             patch.object(pipeline, "_run_step",
                          AsyncMock(return_value=pcp.StepResult(success=False, output=jest_output))), \
             patch.object(pipeline, "_recent_commits",
                          AsyncMock(return_value=[(f"h{i}", s)
                                                  for i, s in enumerate(commit_subjects)])), \
             patch.object(pcp, "execution_logger", MagicMock(
                 log_ticket_info=AsyncMock(), log_ticket_warning=AsyncMock(),
                 log_ticket_error=AsyncMock(),
             )):
            result = asyncio.run(pipeline._run_unit_tests(
                ticket, project, str(tmp_path), "react", {"test": ["npm", "test"]},
                commit_hash=head_commit,
            ))
        return result, json.loads((base_dir / "p70.json").read_text(encoding="utf-8"))

    def test_merge_inherited_failures_do_not_create_a_bug_ticket(self, tmp_path):
        """실제 #3209 배치 — 커밋 제목은 전부 minnanocare-jp 실측값이다."""
        result, _ = self._run(
            tmp_path, self.JEST_51,
            ["[Ticket #3209] LP 로그인 진입점 복구 — ログイン 링크 노출 + 준비중 모달 인터셉트 해제(로그인만)",
             "Merge pull request #14 from WooDangTT/main_copy",
             "정리: dev→main 승격 전 리허설 유입 파일 제거",
             "origin/main 머지 (#3198~#3208)",
             "[Ticket #3208] minnanocare-jp 웹: '무료로 시작하기' 버튼 레이블 변경"],
            ["src/test/old.test.tsx"],
        )

        assert result.success is True, "Auto-Bug 를 만들면 안 된다"
        assert "NOT attributed" in result.output
        assert "Merge pull request #14 from WooDangTT/main_copy" in result.output

    def test_own_cache_commit_never_absolves_the_ticket(self, tmp_path):
        """🔴 회귀 방지 — 구조/문서 캐시 커밋은 이 티켓이 만든 것이다.

        이 배선이 깨지면 티켓 절반가량(실측 main 44%·dev 55%)이 진짜 회귀를 안고도
        Auto-Bug 없이 통과한다. 캐시 커밋은 본 커밋 뒤에 푸시되어 HEAD 에 있다.
        """
        result, _ = self._run(
            tmp_path, self.JEST_1,
            ["Update project structure and development documents (Ticket #3209)",
             "[Ticket #3209] LP 로그인 진입점 복구",
             "[Ticket #3208] 이전 티켓"],
            [],
        )

        assert result.success is False, "자기 캐시 커밋이 자기를 면죄하면 안 된다"
        assert "NEW failing suites" in result.output

    def test_absorbed_failures_still_ratchet_the_baseline(self, tmp_path):
        """티켓을 안 만드는 대신 베이스라인은 전진한다 — 사람이 손으로 하던 그 조치다.

        전진하지 않으면 다음 티켓이 같은 51건을 다시 만나고, 상한이 매번 걸려
        그 위에 쌓이는 **진짜** 회귀까지 영원히 묻힌다.
        """
        _, baseline = self._run(
            tmp_path, self.JEST_51,
            ["[Ticket #3209] x", "Merge branch 'dev' into main", "[Ticket #3208] y"],
            ["src/test/old.test.tsx"],
        )

        assert len(baseline) == 51
        assert "src/test/s0.test.tsx" in baseline
        assert "src/test/old.test.tsx" not in baseline, "고쳐진 것은 빠진다(래칫)"

    def test_a_real_single_regression_still_files_a_bug(self, tmp_path):
        """이게 죽으면 기능 자체가 꺼진 것이다 — 실측 코퍼스의 정상값은 N=1·N=2 뿐이다."""
        result, _ = self._run(
            tmp_path, self.JEST_1,
            ["[Ticket #3209] 진짜 회귀", "[Ticket #3208] 이전 티켓"],
            [],
        )

        assert result.success is False, "정상 회귀는 여전히 Auto-Bug 로 가야 한다"
        assert "NEW failing suites" in result.output

    def test_mass_regression_is_capped_when_history_is_too_shallow(self, tmp_path):
        """--depth=10 이라 직전 실행이 안 보일 수 있다. 그때는 물량 백스톱이 받는다."""
        result, _ = self._run(
            tmp_path, self.JEST_51,
            ["[Ticket #3209] x", "chore: 손으로 올린 커밋"],  # 직전 티켓 커밋이 시야 밖
            ["src/test/old.test.tsx"],
        )

        assert result.success is True
        assert "plausibility cap" in result.output


class TestMeasuredCommitAnchor:
    """직전에 **실제로 측정한** 커밋을 앵커로 쓴다 — 표식이 아니라.

    2026-08-23~30 실측: CI 워커가 큐가 빈 프로젝트에만 파이프라인을 열어서 실행률이
    p70 77% · p71 54% 였고, 한 실행이 최대 11티켓을 물려받았다. 물려받은 커밋도 팩토리가
    만든 것이라 **표식을 달고 있어서** 귀속 가드가 거기서 멈추고 「깨끗함」을 답했다.
    실제 피해: Auto-Bug #3724 는 자기 해결문에 원인을 #3721/#3722 라고 적고 #3723 에,
    #3794 는 #3787 이라고 적고 #3792 에 청구됐다.

    ⚠️ **11티켓 사례는 앵커 단독으로는 안 잡힌다 — 클론 깊이 30 과 세트다.** 그 배치는
    커밋이 18개(`66a350d6..5fbf40f7`)라 옛 `--depth=10` 에서는 앵커가 바닥 아래였고,
    walk 가 None 을 내면 물량 캡이 4건을 그대로 #3665 에 통과시킨다. 아래 케이스들이
    깊이 안이라는 전제로 쓰였으므로, 깊이를 낮추면 가드는 그대로인 채 사고만 돌아온다.
    """

    JEST_1 = "FAIL src/test/only.test.tsx\nTest Suites: 1 failed, 250 passed, 251 total"

    def _run(self, tmp_path, commit_subjects, measured=None, head_commit="h0",
             measured_raw=None):
        import asyncio

        import app.services.post_commit_pipeline as pcp

        # ⚠️ `exist_ok` 는 편의가 아니라 필수다 — pytest 는 긴 테스트 이름을 잘라 tmp_path
        # 를 만들어서, parametrize 한 케이스들이 **같은 디렉토리**를 받는다.
        base_dir = tmp_path / "baselines"
        base_dir.mkdir(exist_ok=True)
        (base_dir / "p70.json").write_text(json.dumps([]), encoding="utf-8")
        (base_dir / "p70.measured.json").unlink(missing_ok=True)
        if measured_raw is not None:
            (base_dir / "p70.measured.json").write_text(measured_raw, encoding="utf-8")
        elif measured is not None:
            (base_dir / "p70.measured.json").write_text(
                json.dumps({"commit": measured}), encoding="utf-8"
            )

        (tmp_path / "src" / "test").mkdir(parents=True, exist_ok=True)
        (tmp_path / "package.json").write_text(
            json.dumps({"scripts": {"test": "jest"}}), encoding="utf-8"
        )

        pipeline = pcp.PostCommitPipeline()
        with patch.object(pcp, "TEST_BASELINE_DIR", base_dir), \
             patch.object(pipeline, "_run_step",
                          AsyncMock(return_value=pcp.StepResult(success=False,
                                                                output=self.JEST_1))), \
             patch.object(pipeline, "_recent_commits",
                          AsyncMock(return_value=[(f"h{i}", s)
                                                  for i, s in enumerate(commit_subjects)])), \
             patch.object(pcp, "execution_logger", MagicMock(
                 log_ticket_info=AsyncMock(), log_ticket_warning=AsyncMock(),
                 log_ticket_error=AsyncMock(),
             )) as logger:
            result = asyncio.run(pipeline._run_unit_tests(
                MagicMock(id=3723), MagicMock(id=70), str(tmp_path), "react",
                {"test": ["npm", "test"]}, commit_hash=head_commit,
            ))
        self.warnings = [str(c) for c in logger.log_ticket_warning.call_args_list]
        return result, base_dir

    BATCH = ["[Ticket #3723] 홈화면 최근 문서 섹션을 테이블형 행 레이아웃으로 변경",
             "[Ticket #3722] 서비스 전체 <button> 요소를 공통 Button 컴포넌트로 교체",
             "[Ticket #3721] 공통 Button 컴포넌트 신규 추가"]

    def test_an_unmeasured_factory_commit_stops_the_bug_ticket(self, tmp_path):
        """🔴 본론. #3722 가 측정 없이 들어갔으면 그 파손은 #3723 것이 아니다."""
        result, _ = self._run(tmp_path, self.BATCH, measured="h2")

        assert result.success is True, "청구하면 안 된다(=Auto-Bug 를 만들면 안 된다)"
        assert "NOT attributed" in result.output
        assert "#3722" in result.output

    def test_without_the_anchor_the_same_batch_files_a_bug(self, tmp_path):
        """🔴 이 테스트가 사고 그 자체다 — 앵커가 없으면 표식 폴백이 #3722 에서 멈춘다.

        이게 계속 초록이면 앵커가 배선되지 않은 것이고, 그때 돌아오는 것은 이 PR 이
        고친 오귀속이다.
        """
        result, _ = self._run(tmp_path, self.BATCH, measured=None)

        assert result.success is False
        assert "NEW failing suites" in result.output

    def test_a_clean_run_next_to_its_anchor_still_files_a_bug(self, tmp_path):
        """앵커가 바로 아래면 사이에 아무것도 없다 — 정상 회귀는 그대로 잡아야 한다."""
        result, _ = self._run(
            tmp_path, [self.BATCH[0], self.BATCH[2]], measured="h1",
        )

        assert result.success is False
        assert "NEW failing suites" in result.output

    def test_the_run_records_the_commit_it_measured(self, tmp_path):
        """다음 실행의 앵커는 이번 실행이 남긴다 — 안 남기면 영원히 폴백으로 돈다."""
        _, base_dir = self._run(tmp_path, self.BATCH, measured="h2", head_commit="h0")

        saved = json.loads((base_dir / "p70.measured.json").read_text(encoding="utf-8"))
        assert saved["commit"] == "h0"
        assert saved["ticket_id"] == 3723

    def test_the_anchor_file_never_lands_in_the_baseline_file(self, tmp_path):
        """베이스라인은 **리스트**로 읽힌다 — 여기에 dict 를 섞으면 전 스위트가 NEW 가 된다."""
        _, base_dir = self._run(tmp_path, self.BATCH, measured="h2")

        assert isinstance(
            json.loads((base_dir / "p70.json").read_text(encoding="utf-8")), list
        )

    def test_the_log_window_never_falls_below_the_clone_depth(self):
        """🔴 두 숫자는 **같이** 움직여야 한다 — 갈라지면 가드가 조용히 눈이 먼다.

        위 케이스들은 git 을 목킹하므로 실제 `--depth` / `-n` 값은 어떤 행동 테스트에도
        안 걸린다(실제로 `-n` 을 20 으로 되돌려도 전부 초록이었다). 그래서 값 자체가
        아니라 **관계**를 잠근다 — `_MAX_FILE_DIFF_CHARS < _MAX_DIFF_CHARS` 를 잠그는
        것과 같은 이유이고, 그 관계가 깨졌을 때 나오는 것도 같은 종류의 침묵이다.

        깊이 30 의 근거: 2026-08-23~30 의 3티켓 이상 배치 16건이 3~7커밋이고,
        11티켓 배치 하나만 18커밋(`66a350d6..5fbf40f7`)이다. 정상 최대 7 · 사고 18.
        """
        import re
        from pathlib import Path

        root = Path(__file__).resolve().parents[1]
        depth = int(re.search(
            r'"git",\s*"clone",\s*"--depth=(\d+)"',
            (root / "app/services/ci_worker_service.py").read_text(encoding="utf-8"),
        ).group(1))
        window = int(re.search(
            r'"git",\s*"log",\s*"--format=%H%x1f%s",\s*"-n",\s*"(\d+)"',
            (root / "app/services/post_commit_pipeline.py").read_text(encoding="utf-8"),
        ).group(1))

        assert depth >= 18, "관측된 최대 배치(18커밋)를 못 담으면 앵커가 바닥 아래로 간다"
        assert window >= depth, "창이 클론보다 좁으면 있는 히스토리를 안 읽는다"

    def test_an_anchor_below_the_clone_floor_says_so(self, tmp_path):
        """🔴 창 밖 기권은 **이름을 남겨야 한다** — 그게 깊이를 다시 만질 유일한 계측기다.

        앵커가 안 보이면 walk 가 None 을 내고 물량 캡이 판정한다(= 4건짜리 회귀는 그대로
        통과). 그 자체는 의도된 동작이지만, 조용히 지나가면 「깊이가 모자란다」와 「진짜
        이 티켓이 깼다」가 로그에서 구분되지 않는다. 경고 블록을 지워도 초록이면 그 계측기가
        없는 것이고, 그건 이 파일이 이미 한 번 기록한 실수다
        (`test_deploy_gate_snapshot.py` — 헬퍼만 잠그면 호출부는 아무것도 안 잠긴다).
        """
        result, _ = self._run(tmp_path, self.BATCH, measured="없는-해시")

        assert result.success is False, "판정 불가는 캡이 받는다 — 동작 자체는 그대로"
        assert any("outside the clone's history" in w for w in self.warnings), \
            "기권했으면 그 사실을 남겨야 한다"

    def test_a_reachable_anchor_does_not_cry_wolf(self, tmp_path):
        """정상 경로에서는 그 경고가 뜨면 안 된다 — 매번 울면 배경 소음이 된다."""
        self._run(tmp_path, self.BATCH, measured="h2")

        assert not any("outside the clone's history" in w for w in self.warnings)

    @pytest.mark.parametrize("raw", ["{ not json", "[]", "{}", ""])
    def test_a_corrupt_anchor_falls_back_instead_of_absolving(self, tmp_path, raw):
        """앵커 파일이 깨졌으면 폴백으로 내려간다 — 「깨끗함」으로 기울면 안 된다.

        `[]` 는 `.get` 이 없어 AttributeError, `{}` 는 `commit` 이 None 이다. 셋 다
        「앵커 없음」으로 떨어져야 하고, 어느 쪽도 예외로 티켓을 죽여선 안 된다.
        """
        result, _ = self._run(tmp_path, self.BATCH, measured_raw=raw)

        assert result.success is False


class TestAutoBugBodyCarriesTheCulpritsOutput:
    """Auto-Bug 본문이 **범인 스위트의 출력**을 담는가 (배선).

    순수 함수만 잠그면 `_run_unit_tests` 가 그 함수를 **쓰는지**는 아무것도 안 잠긴다 —
    이 저장소가 배포 게이트 스냅샷·코드리뷰 dedup 에서 이미 두 번 겪은 함정이다.

    실측 배경: 라이브 DB 의 `[Auto-Bug] Unit Test` 78건 중 본문 발췌가 NEW 스위트의 출력을
    담은 것은 **24건(31%)**, baseline 백로그가 20 → 60건대로 커진 08-09 이후로는
    **48건 중 3건(6%)** 이다. 수정 티켓은 워크스페이스에 `node_modules` 가 없어 jest 를
    못 돌리므로 이 본문이 **유일한 증거**다.
    """

    # 범인(NEW)은 `culprit`, 꼬리를 차지하는 것은 baseline 에 이미 있는 `backlog` 다.
    # 순서가 요점 — 종전 구현(`[-4000:]`)은 **끝에 있는 것**을 골랐다.
    JEST = "\n".join([
        "FAIL src/test/culprit.test.ts",
        "  ● 푸터 › 수신거부 안내는 한 개다",
        "    expect(received).toBe(expected)",
        "      at Object.toBe (src/test/culprit.test.ts:12:20)",
        "FAIL src/test/backlog.test.ts",
        "  ● 회원 검색 감사 › search 액션을 기록한다",
        "    expect(jest.fn()).toHaveBeenCalledTimes(1)",
        "      at Object.toHaveBeenCalledTimes (src/test/backlog.test.ts:38:27)",
        "Test Suites: 2 failed, 200 passed, 202 total",
    ])

    def _run(self, tmp_path, jest_output):
        import asyncio

        import app.services.post_commit_pipeline as pcp

        base_dir = tmp_path / "baselines"
        base_dir.mkdir()
        # backlog 는 이미 baseline 에 있으므로 NEW 는 culprit 하나다.
        (base_dir / "p70.json").write_text(
            json.dumps(["src/test/backlog.test.ts"]), encoding="utf-8")

        (tmp_path / "src" / "test").mkdir(parents=True)
        (tmp_path / "package.json").write_text(
            json.dumps({"scripts": {"test": "jest"}}), encoding="utf-8")

        pipeline = pcp.PostCommitPipeline()
        with patch.object(pcp, "TEST_BASELINE_DIR", base_dir), \
             patch.object(pipeline, "_run_step",
                          AsyncMock(return_value=pcp.StepResult(success=False, output=jest_output))), \
             patch.object(pipeline, "_recent_commits",
                          AsyncMock(return_value=[("h0", "[Ticket #3209] 본 커밋")])), \
             patch.object(pcp, "execution_logger", MagicMock(
                 log_ticket_info=AsyncMock(), log_ticket_warning=AsyncMock(),
                 log_ticket_error=AsyncMock(),
             )) as logger:
            result = asyncio.run(pipeline._run_unit_tests(
                MagicMock(id=3209), MagicMock(id=70), str(tmp_path), "react",
                {"test": ["npm", "test"]}, commit_hash="h0",
            ))
        return result, logger

    def test_the_body_carries_the_new_suites_stack_not_the_backlogs(self, tmp_path):
        """🔴 이 PR 의 헤드라인 — #3820 이 정확히 반대 상태였다."""
        result, _ = self._run(tmp_path, self.JEST)

        assert result.success is False
        assert "NEW suites only" in result.output
        assert "src/test/culprit.test.ts:12:20" in result.output, "범인의 스택이 없다"
        assert "backlog.test.ts:38:27" not in result.output, "기존 실패 스택이 섞였다"

    def test_it_falls_back_to_the_tail_and_says_so_when_the_block_is_missing(self, tmp_path):
        """범인 블록을 못 찾으면 꼬리를 붙이되 **범인이 아닐 수 있다고 적는다.**
        조용히 붙이면 이 수정 이전 상태 그대로다.

        ⚠️ **이 경로를 러너 출력만으로는 만들 수 없다 — 그게 정상이다.** `delta.new` 는
        같은 출력에서 `extract_failing_suites` 가 뽑은 이름이므로, 이름이 목록에 있으면
        그 출력 어딘가에 `FAIL <이름>` 줄이 반드시 있다. 그래서 폴백은 운영에서 사실상
        발화하지 않는 **안전망**이고, 여기서는 추출기를 직접 눌러 그 else 가지가 실제로
        무엇을 쓰는지만 본다(가지 자체를 안 잠그면 지워져도 초록이다).
        """
        import app.services.post_commit_pipeline as pcp

        with patch.object(pcp.test_baseline, "extract_suite_failures", return_value=None):
            result, logger = self._run(tmp_path, self.JEST)

        assert result.success is False
        assert "찾지 못했습니다" in result.output
        assert "backlog.test.ts:38:27" in result.output, "폴백은 종전대로 꼬리를 붙인다"
        logger.log_ticket_warning.assert_awaited()

    def test_a_clean_delta_body_is_unchanged(self, tmp_path):
        """NEW 가 없으면 본문에 러너 출력 절 자체가 없다(종전과 동일)."""
        jest = "Test Suites: 0 failed, 202 passed, 202 total"
        result, _ = self._run(tmp_path, jest)

        assert "runner output" not in result.output
