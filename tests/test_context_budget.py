"""`context_budget` — cwd 메모리 자동로드가 창을 먹는 경우의 판정.

실측 근거는 `app/services/context_budget.py` 의 모듈 독스트링에 있다.
"""

import pytest

from app.services import context_budget
from app.services.context_budget import (
    DEFAULT_LONG_CONTEXT_MODEL,
    LONG_CONTEXT_MODELS,
    MEMORY_CHAR_THRESHOLD,
    memory_file_chars,
    needs_long_context,
    resolve_execution_model,
)


def _write(tmp_path, name, chars):
    (tmp_path / name).write_text("가" * chars, encoding="utf-8")


class TestMemoryFileChars:
    def test_no_memory_file_is_zero(self, tmp_path):
        assert memory_file_chars(str(tmp_path)) == 0

    def test_missing_dir_is_zero_not_an_error(self, tmp_path):
        # 판정은 최적화이지 안전장치가 아니다 — 여기서 터지면 티켓 실행을 못 한다.
        assert memory_file_chars(str(tmp_path / "nope")) == 0

    def test_none_working_dir_is_zero(self):
        assert memory_file_chars(None) == 0

    def test_local_memory_file_counts_too(self, tmp_path):
        _write(tmp_path, "CLAUDE.md", 10)
        _write(tmp_path, "CLAUDE.local.md", 5)
        assert memory_file_chars(str(tmp_path)) == 15

    def test_counts_characters_not_bytes(self, tmp_path):
        # 한글은 UTF-8 3바이트다. 바이트로 세면 임계가 사실상 1/3 로 내려가
        # 의도보다 훨씬 넓게 발화한다.
        _write(tmp_path, "CLAUDE.md", 1000)
        assert memory_file_chars(str(tmp_path)) == 1000


class TestNeedsLongContext:
    def test_below_threshold_is_left_alone(self, tmp_path):
        _write(tmp_path, "CLAUDE.md", MEMORY_CHAR_THRESHOLD - 1)
        assert needs_long_context(str(tmp_path)) is False

    def test_at_threshold_triggers(self, tmp_path):
        _write(tmp_path, "CLAUDE.md", MEMORY_CHAR_THRESHOLD)
        assert needs_long_context(str(tmp_path)) is True

    def test_the_measured_factory_claude_md_triggers(self, tmp_path):
        """실측: dev-factory CLAUDE.md 222,067자 = 120,297토큰 = 창의 60%."""
        _write(tmp_path, "CLAUDE.md", 222_067)
        assert needs_long_context(str(tmp_path)) is True

    def test_the_measured_next_largest_repo_does_not(self, tmp_path):
        """실측: jangisu-ci 38,752바이트. 이 기능은 그 저장소를 건드리면 안 된다."""
        _write(tmp_path, "CLAUDE.md", 38_752)
        assert needs_long_context(str(tmp_path)) is False

    def test_repos_without_claude_md_are_untouched(self, tmp_path):
        """minnanocare-jp / -admin / jang2su-prototype = 파일 자체가 없다."""
        assert needs_long_context(str(tmp_path)) is False


class TestResolveExecutionModel:
    def test_normal_project_keeps_its_model(self, tmp_path):
        assert resolve_execution_model("opus", str(tmp_path)) == "opus"
        assert resolve_execution_model("sonnet", str(tmp_path)) == "sonnet"

    def test_big_memory_switches_opus_to_long_context(self, tmp_path):
        _write(tmp_path, "CLAUDE.md", 222_067)
        assert resolve_execution_model("opus", str(tmp_path)) == LONG_CONTEXT_MODELS["opus"]

    def test_sonnet_gets_its_own_long_context_edition(self, tmp_path):
        """`claude-sonnet-5[1m]` 도 실제로 1콜 태워 확인하고 넣었다."""
        _write(tmp_path, "CLAUDE.md", 222_067)
        assert resolve_execution_model("sonnet", str(tmp_path)) == LONG_CONTEXT_MODELS["sonnet"]

    def test_the_default_setting_value_is_promoted_not_waved_through(self, tmp_path):
        """🔴 `"default"` 는 예외가 아니라 **기본값**이다.

        `settings.claude_model` 의 기본값이 문자열 `"default"` 이고(alpha 의
        `app_settings.json` 실측도 그렇다), `POST /api/tickets/` 로 손수 만든
        티켓은 `recommended_model` 이 비어 있다. 즉 **사람이 손으로 등록한 팩토리
        티켓이 이 값으로 들어온다** — 자가치유를 접은 뒤 이 기능이 지켜야 할 바로
        그 경로다. 초안은 이걸 경고만 남기고 통과시켜 벽으로 보냈다.
        """
        _write(tmp_path, "CLAUDE.md", 222_067)
        assert resolve_execution_model("default", str(tmp_path)) == DEFAULT_LONG_CONTEXT_MODEL

    def test_an_unknown_alias_is_promoted_too(self, tmp_path):
        """대가가 비대칭이다 — 모델이 바뀌는 건 비용 차이, 안 바꾸면 확실히 죽는다.

        승격이 안전한 이유는 승격 대상이 **검증된 실재 모델**이기 때문이다.
        """
        _write(tmp_path, "CLAUDE.md", 222_067)
        assert resolve_execution_model("haiku", str(tmp_path)) == DEFAULT_LONG_CONTEXT_MODEL

    def test_nothing_is_promoted_below_the_threshold(self, tmp_path):
        # 승격은 벽에 부딪히는 경우에만. 일반 프로젝트는 손대지 않는다.
        for m in ("opus", "sonnet", "default", "haiku"):
            assert resolve_execution_model(m, str(tmp_path)) == m

    def test_it_is_idempotent(self, tmp_path):
        """이미 롱컨텍스트 판이면 그대로 둔다.

        없으면 멱등이 아니다 — 롱컨텍스트 id 는 매핑의 *값*이지 *키*가 아니라
        미매핑으로 읽혀 `DEFAULT_LONG_CONTEXT_MODEL` 로 승격된다
        (sonnet-1m → opus-1m). 지금 호출부는 원시 알리아스만 넘겨 도달 불가지만,
        두 번 감싸는 호출부가 하나만 생겨도 모델이 조용히 바뀐다.
        """
        _write(tmp_path, "CLAUDE.md", 222_067)
        for m in list(LONG_CONTEXT_MODELS.values()) + [DEFAULT_LONG_CONTEXT_MODEL]:
            assert resolve_execution_model(m, str(tmp_path)) == m
            # 두 번 감싸도 같다
            assert resolve_execution_model(
                resolve_execution_model(m, str(tmp_path)), str(tmp_path)
            ) == m

    def test_none_model_is_untouched(self, tmp_path):
        _write(tmp_path, "CLAUDE.md", 222_067)
        assert resolve_execution_model(None, str(tmp_path)) is None

    def test_switch_is_announced_in_the_log(self, tmp_path, caplog):
        # 조용히 모델을 바꾸면 나중에 왜 이 티켓만 다른 모델로 돌았는지 규명할 수 없다.
        _write(tmp_path, "CLAUDE.md", 222_067)
        resolve_execution_model("opus", str(tmp_path))
        assert "CONTEXT-BUDGET" in caplog.text
        assert LONG_CONTEXT_MODELS["opus"] in caplog.text

    def test_shrinking_the_memory_file_turns_the_switch_off_by_itself(self, tmp_path):
        """🔴 이 기능의 종료 조건이다.

        CLAUDE.md 분할이 끝나면 임계 아래로 내려가 저절로 꺼져야 한다 —
        손으로 되돌릴 목록이 남으면 그게 다음 `SCHEMA_INJECT_PROJECT_IDS` 가 된다.
        """
        _write(tmp_path, "CLAUDE.md", 222_067)
        assert resolve_execution_model("opus", str(tmp_path)) != "opus"

        _write(tmp_path, "CLAUDE.md", 57_000)  # 분할 후 목표치(약 31k 토큰)
        assert resolve_execution_model("opus", str(tmp_path)) == "opus"


class TestLongContextModelIsReal:
    def test_mapped_target_is_not_the_same_as_the_alias(self):
        # "opus" -> "opus" 로 잘못 적으면 이 기능 전체가 조용히 무동작이 된다.
        for alias, target in LONG_CONTEXT_MODELS.items():
            assert target != alias
            assert target


def _claude_service_module():
    import importlib

    # ⚠️ `from app.services import claude_service` 는 모듈이 아니라 그 안의
    #    `ClaudeService` 로 묶인다(같은 이름이 재바인딩된다).
    return importlib.import_module("app.services.claude_service")


# 클론을 cwd 로 받는 변수명. 저장소가 실제로 쓰는 둘.
_CLONE_CWD_NAMES = {"working_directory", "working_dir"}

# 🔴 **명단이 곧 판단이다** (`code_review_service._KNOWN_OUTCOMES` 와 같은 관용구).
# 새 phase 가 클론을 cwd 로 받으면 여기 없어서 테스트가 빨개지고, 그때 사람이
# 「승격할 것인가」를 정하게 된다. 초안은 탐지를 `cwd == "working_directory" AND
# model 이 변수` 로 좁혀서 **6개 중 2개만** 봤다 — 리터럴 model 인 새 phase 는
# 통째로 안 보였고, 그러면 "새로 생길 네 번째 경로도 잡는다"가 조건부가 된다.
_CLONE_CWD_PHASES = {
    # 승격한다 — 티켓 본문이 들어가는 주 경로.
    "execute_ticket": "promoted",
    # 승격한다 — 커미티 REJECT 후 재구현. 호출부가 `_is_evolution` 게이팅이라
    # 들어오는 프로젝트가 팩토리 자신뿐이다(A-1 이 정확히 이 자리였다).
    "execute_ticket_with_constraints": "promoted",
    # 승격한다 — post-commit 에 무조건 돌고, 실패가 삼켜져 조용히 열화한다.
    "update_documents_from_changes": "promoted",
    # 승격한다 — `project_structure.md` 가 있으면 오늘은 안 돌지만,
    # 그 파일이 사라지는 날 조용히 벽에 부딪히지 않도록.
    "bootstrap_project_structure": "promoted",
    # 승격하지 않는다 — `app/` 전체에 호출부 0건인 죽은 코드다. 되살리는 사람이
    # 이 줄을 보고 함께 판단하도록 명단에는 남긴다.
    "verify_ticket_requirements": "dead-code",
    "validate_and_fix_code_against_guides": "dead-code",
}


def _names_called_in_app():
    """`app/` 전체에서 실제로 **호출되는** 이름들.

    ⚠️ 범위가 `app/` 인 것이 요점이다 — 이 phase 들은 `ClaudeService` 의
    메서드라 호출부는 `ticket_executor.py` 등 **다른 파일**에 생긴다. 죽었다는
    원래 근거도 `app/` 전체 grep 이었으니 스캔도 같은 범위를 돌아야 한다.
    """
    import ast
    from pathlib import Path

    app_dir = Path(__file__).resolve().parent.parent / "app"
    called = set()
    for path in app_dir.rglob("*.py"):
        try:
            tree = ast.parse(path.read_text(encoding="utf-8", errors="replace"))
        except (OSError, SyntaxError):
            continue
        for node in ast.walk(tree):
            if isinstance(node, ast.Call):
                name = getattr(node.func, "attr", None) or getattr(node.func, "id", None)
                if name:
                    called.add(name)
    return called


# The calls that reach the CLI with a clone as cwd. `_run_phase_via_pty` is the direct
# subprocess; `_run_execute_phase` is the ticket phases' dispatcher in front of it
# (cli or the SDK executor — both take the same model= and cwd=).
_PHASE_CALL_NAMES = frozenset({"_run_phase_via_pty", "_run_execute_phase"})


def _phases_with_clone_cwd():
    """클론을 cwd 로 CLI phase 를 띄우는 함수들 → (함수노드, 함수명, model 노드)."""
    import ast
    import inspect

    module = ast.parse(inspect.getsource(_claude_service_module()))
    found = []
    for fn in ast.walk(module):
        if not isinstance(fn, (ast.AsyncFunctionDef, ast.FunctionDef)):
            continue
        if fn.name in _PHASE_CALL_NAMES:
            continue  # the dispatcher forwards cwd=cwd to _run_phase_via_pty — it is not a phase itself
        for node in ast.walk(fn):
            if not (isinstance(node, ast.Call) and getattr(node.func, "attr", None) in _PHASE_CALL_NAMES):
                continue
            kw = {k.arg: k.value for k in node.keywords}
            if getattr(kw.get("cwd"), "id", None) in _CLONE_CWD_NAMES:
                found.append((fn, fn.name, kw.get("model")))
    return found


class TestWiring:
    """🔴 두 방향을 함께 잠근다.

    ① 클론을 cwd 로 받는 phase 는 **전부** resolve 를 지난다
    ② `_get_model_args` 는 지나지 않는다 (모든 phase 가 지나는 단일 초크포인트라
       거기서 갈아끼우면 요약·문서·코드리뷰·사양서까지 바뀐다)
    """

    def test_shared_choke_point_does_not_resolve_long_context(self):
        import inspect
        from app.services.claude_service import ClaudeService

        src = inspect.getsource(ClaudeService._get_model_args)
        assert "resolve_execution_model" not in src
        assert "context_budget" not in src

    def test_the_known_list_matches_reality(self):
        """🔴 명단이 곧 판단이다 — 새 경로가 조용히 태어나지 못한다.

        탐지가 0건이면 아래 테스트가 공허하게 통과하므로, 실제 목록과 명단이
        **양방향으로** 일치하는지 본다.
        """
        found = {name for _, name, _ in _phases_with_clone_cwd()}
        unlisted = found - set(_CLONE_CWD_PHASES)
        assert not unlisted, (
            f"클론을 cwd 로 받는 새 phase 가 명단에 없다: {sorted(unlisted)} — "
            "승격할지 정하고 `_CLONE_CWD_PHASES` 에 사유와 함께 적을 것"
        )
        stale = set(_CLONE_CWD_PHASES) - found
        assert not stale, f"명단에만 있고 실재하지 않는 phase: {sorted(stale)}"

    def test_every_promoted_phase_actually_resolves(self):
        """승격하기로 한 것이 실제로 resolve 를 지나는가.

        `execute_ticket` 하나만 확인하면, 같은 클론에서 도는 다른 phase 가 맨
        모델로 벽에 부딪혀도 초록이다. 실제로 `execute_ticket_with_constraints`
        가 정확히 그 상태였다.
        """
        import ast

        missing = []
        for fn, name, model_node in _phases_with_clone_cwd():
            if _CLONE_CWD_PHASES.get(name) != "promoted":
                continue

            # ① model= 이 resolve 호출 그 자체이거나
            if (
                isinstance(model_node, ast.Call)
                and getattr(model_node.func, "id", None) == "resolve_execution_model"
            ):
                continue

            # ② resolve 결과를 받은 이름이거나
            resolved = {
                t.id
                for node in ast.walk(fn)
                if isinstance(node, ast.Assign)
                and isinstance(node.value, ast.Call)
                and getattr(node.value.func, "id", None) == "resolve_execution_model"
                for t in node.targets
                if isinstance(t, ast.Name)
            }
            if isinstance(model_node, ast.Name) and model_node.id in resolved:
                continue

            missing.append(name)

        assert not missing, (
            "승격 대상인데 resolve 를 안 지나는 phase: " + ", ".join(sorted(missing))
        )

    def test_the_liveness_scan_can_actually_tell_live_from_dead(self):
        """🔴 아래 테스트가 공허하게 초록이 되는 것을 막는다.

        이 검사는 두 번 틀렸고 **틀린 방향이 서로 반대**였다.
        ① 정규식 판: 이 파일 docstring 의
           `validate_and_fix_code_against_guides (+ 프로세스 키)` 줄이 호출부로
           잡혀 **오탐**했다 — 재는 대상이 「호출부가 있는가」가 아니라 「이
           문자열이 파일에 있는가」였다.
        ② AST 판: 대상은 옳아졌는데 **범위**가 `claude_service.py` 한 파일이라,
           이 phase 들은 `ClaudeService` 의 메서드고 호출부는 `ticket_executor.py`
           에 생기므로 **넷 다 "NOT called"** = 어떤 입력에도 초록인 **확정 미탐**이
           됐다.

        대상·범위·판정 셋이 다 맞아야 숫자가 의미를 갖는다. 그래서 살아 있는 것이
        확실한 둘에 **같은 스캔**을 대서, 스캔이 실제로 구별하는지를 먼저 본다.
        """
        called = _names_called_in_app()
        live = [n for n, d in _CLONE_CWD_PHASES.items() if d == "promoted"]
        blind = [n for n in live if n not in called]
        # execute_ticket / execute_ticket_with_constraints 는 서비스 경계 밖
        # (ticket_executor·review_before_push)에서 불리고, bootstrap /
        # update_documents 도 ticket_executor 에서 불린다. 하나라도 안 잡히면
        # 스캔이 죽은 것을 죽었다고 말할 자격이 없다.
        assert not blind, (
            f"살아 있는 phase 를 스캔이 못 본다: {blind} — 이 스캔으로는 "
            "죽었는지 판정할 수 없다(범위가 좁다)"
        )

    def test_dead_code_phases_are_still_dead(self):
        """명단이 「죽었다」고 적은 것이 실제로 죽어 있는가.

        되살아나면 승격 결정을 다시 해야 하는데, 그 사실이 어디에도 안 남으면
        A-1(같은 클론에서 맨 모델로 도는 phase)이 그대로 재현된다.
        """
        called = _names_called_in_app()
        for name, decision in _CLONE_CWD_PHASES.items():
            if decision != "dead-code":
                continue
            assert name not in called, (
                f"{name} 이 되살아났다 — 승격할지 정하고 `_CLONE_CWD_PHASES` 를 갱신할 것"
            )

    def test_the_resolved_value_is_what_reaches_the_cli(self):
        """🔴 부르기만 하고 **반환값을 버리는** 코드를 잡는다.

        위의 문자열 테스트는 `resolve_execution_model(effective_model, cwd)` 를
        결과를 안 쓰고 호출해도 통과한다. 그건 이 기능이 무동작이라는 뜻이고,
        무동작의 증상은 「p76 티켓이 여전히 죽는다」로 똑같이 보인다.

        그래서 AST 로 두 가지를 **잇는다**: ① 어떤 이름이 resolve 의 반환값을
        받는가 ② `_run_phase_via_pty` 의 `model=` 이 그 이름인가.
        """
        import ast
        import importlib
        import inspect

        # ⚠️ `from app.services import claude_service` 는 모듈이 아니라 그 안의
        #    `ClaudeService` 로 묶인다(같은 이름이 재바인딩된다).
        cs_mod = importlib.import_module("app.services.claude_service")

        # ⚠️ `getsource(메서드)` + `dedent` 로는 못 판다 — execute_ticket 안에는
        #    컬럼 0 에서 시작하는 여러 줄 문자열(프롬프트)이 있어 공통 들여쓰기가
        #    ""  가 되고, 그러면 dedent 가 아무것도 안 떼서 IndentationError 다.
        #    모듈 전체를 파싱해 함수 노드를 찾는다.
        module = ast.parse(inspect.getsource(cs_mod))
        tree = next(
            (
                node
                for node in ast.walk(module)
                if isinstance(node, (ast.AsyncFunctionDef, ast.FunctionDef))
                and node.name == "execute_ticket"
            ),
            None,
        )
        assert tree is not None, "execute_ticket 을 찾지 못했다"

        resolved_names = {
            target.id
            for node in ast.walk(tree)
            if isinstance(node, ast.Assign)
            and isinstance(node.value, ast.Call)
            and getattr(node.value.func, "id", None) == "resolve_execution_model"
            for target in node.targets
            if isinstance(target, ast.Name)
        }
        assert resolved_names, "resolve_execution_model 의 반환값을 아무도 받지 않는다"

        phase_models = {
            kw.value.id
            for node in ast.walk(tree)
            if isinstance(node, ast.Call)
            and getattr(node.func, "attr", None) in _PHASE_CALL_NAMES
            for kw in node.keywords
            if kw.arg == "model" and isinstance(kw.value, ast.Name)
        }
        assert phase_models, "_run_execute_phase/_run_phase_via_pty 에 model= 이 이름으로 넘어가지 않는다"
        assert phase_models & resolved_names, (
            f"CLI 로 가는 model={phase_models} 이 resolve 결과 {resolved_names} 가 아니다 — "
            "반환값이 버려졌다"
        )
