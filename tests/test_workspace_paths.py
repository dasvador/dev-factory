"""워크스페이스 루트가 팩토리 repo **밖**이라는 불변식 테스트.

Claude CLI 는 cwd 에서 상위로 올라가며 만나는 모든 `CLAUDE.md` 를 메모리로 자동
로드한다. 워크스페이스가 repo 안에 있으면 그 탐색이 팩토리 자신의 CLAUDE.md(154KB)에
닿아, **모든 프로젝트의 모든 티켓**이 프롬프트를 조립하기도 전에 ~64k 토큰을 낸다.
alpha 실측(빈 디렉터리 + `say OK` 1콜):

    /home/ec2-user/factory-workspaces/_probe                    ->  48,919 토큰
    /home/ec2-user/dev-factory/isolated_workspaces/_probe   -> 112,838 토큰

여기서 지키는 계약:
- 모든 워크스페이스 루트가 repo 밖이다 (누가 편의로 repo 안으로 되돌리면 실패)
- CLI 를 cwd 로 띄우는 서비스들이 전부 같은 루트를 공유한다
- 레거시(이전 위치) 정리는 startup 전용이고, 사용 중인 루트는 절대 지우지 않는다
"""

import importlib
import os
from pathlib import Path

import pytest

from app.core import workspace_paths


def _is_inside(child: Path, parent: Path) -> bool:
    try:
        child.resolve().relative_to(parent.resolve())
        return True
    except ValueError:
        return False


# ── 불변식: repo 밖 ───────────────────────────────────────────────────────

@pytest.mark.parametrize("name", ["WORKSPACES_ROOT", "ISOLATED_WORKSPACES_DIR",
                                  "CI_WORKSPACE_DIR", "PROMPT_ONLY_CWD"])
def test_workspace_roots_live_outside_the_repo(name):
    root = getattr(workspace_paths, name)
    assert not _is_inside(root, workspace_paths.REPO_ROOT), (
        f"{name}={root} 가 팩토리 repo 안이다 — CLI 가 팩토리 CLAUDE.md 를 "
        f"조상 메모리로 물어 티켓당 ~64k 토큰을 잃는다"
    )


def test_legacy_paths_point_at_the_old_in_repo_location():
    """정리 대상이므로 여기'만'은 repo 안을 가리키는 게 맞다."""
    assert _is_inside(workspace_paths.LEGACY_ISOLATED_WORKSPACES_DIR, workspace_paths.REPO_ROOT)
    assert _is_inside(workspace_paths.LEGACY_CI_WORKSPACE_DIR, workspace_paths.REPO_ROOT)
    assert workspace_paths.LEGACY_ISOLATED_WORKSPACES_DIR != workspace_paths.ISOLATED_WORKSPACES_DIR


def test_env_override_is_honoured(monkeypatch, tmp_path):
    monkeypatch.setenv("FACTORY_WORKSPACES_ROOT", str(tmp_path / "elsewhere"))
    reloaded = importlib.reload(workspace_paths)
    try:
        assert reloaded.WORKSPACES_ROOT == (tmp_path / "elsewhere").resolve()
        assert reloaded.ISOLATED_WORKSPACES_DIR.parent == (tmp_path / "elsewhere").resolve()
    finally:
        monkeypatch.delenv("FACTORY_WORKSPACES_ROOT", raising=False)
        importlib.reload(workspace_paths)


def test_ensure_workspace_dirs_is_idempotent(monkeypatch, tmp_path):
    monkeypatch.setenv("FACTORY_WORKSPACES_ROOT", str(tmp_path / "ws"))
    reloaded = importlib.reload(workspace_paths)
    try:
        reloaded.ensure_workspace_dirs()
        reloaded.ensure_workspace_dirs()
        assert reloaded.ISOLATED_WORKSPACES_DIR.is_dir()
        assert reloaded.CI_WORKSPACE_DIR.is_dir()
        assert reloaded.PROMPT_ONLY_CWD.is_dir()
    finally:
        monkeypatch.delenv("FACTORY_WORKSPACES_ROOT", raising=False)
        importlib.reload(workspace_paths)


# ── 모든 CLI 실행 경로가 같은 루트를 쓴다 ─────────────────────────────────

def test_every_cli_cwd_service_shares_the_root():
    """한 곳만 빠져도 그 기능만 조용히 64k 를 계속 낸다."""
    from app.services.isolated_git_service import isolated_git_service
    from app.services import conversation_service, spec_code_verifier, ci_worker_service

    assert isolated_git_service.ISOLATED_WORKSPACES_DIR == workspace_paths.ISOLATED_WORKSPACES_DIR
    assert conversation_service._WORKSPACES_DIR == workspace_paths.ISOLATED_WORKSPACES_DIR
    assert spec_code_verifier._WORKSPACES_DIR == workspace_paths.ISOLATED_WORKSPACES_DIR
    assert Path(ci_worker_service.CI_WORKSPACE_DIR) == workspace_paths.CI_WORKSPACE_DIR


def test_prompt_only_cwd_is_usable_and_outside_the_repo():
    """프롬프트-only 단계(가이드 요약·사양서 REDUCE·코드리뷰·브라우저테스트)가 쓰는 중립 cwd."""
    got = Path(workspace_paths.prompt_only_cwd())
    assert got.is_dir()                                   # 없으면 subprocess 가 죽는다
    assert not _is_inside(got, workspace_paths.REPO_ROOT)
    assert not (got / "CLAUDE.md").exists()               # 조상이 아니라 자기 자신도 비어야 한다


# NOTE: "claude_service 가 이 함수를 쓰는가"를 모듈을 import 해서 확인하려 하지 말 것 —
# tests/test_remaining_pty_migrations.py 가 `sys.modules["app.services.claude_service"]` 를
# 스텁으로 **영구 교체**하고 되돌리지 않아, 그 뒤에 도는 테스트는 스텁을 잡는다(단독 실행은
# 통과, 전체 실행은 실패). 그 계약은 아래 소스 스캔(test_no_cli_phase_runs_at_the_repo_root)이
# 파일을 직접 읽어서 지킨다.


def test_no_service_hardcodes_an_in_repo_workspace_path():
    """`Path("isolated_workspaces")` 같은 CWD 상대 경로의 재유입을 막는다."""
    offenders = []
    for py in (workspace_paths.REPO_ROOT / "app").rglob("*.py"):
        if py.name == "workspace_paths.py":
            continue
        text = py.read_text(encoding="utf-8", errors="ignore")
        for lineno, line in enumerate(text.splitlines(), 1):
            stripped = line.strip()
            if stripped.startswith("#"):
                continue
            if 'Path("isolated_workspaces")' in line or "abspath(\"ci_workspace\")" in line:
                offenders.append(f"{py.relative_to(workspace_paths.REPO_ROOT)}:{lineno}")
    assert not offenders, f"repo 내부 워크스페이스 경로가 다시 들어왔다: {offenders}"


def test_no_cli_phase_runs_at_the_repo_root():
    """`cwd=os.getcwd()` 는 start.sh 가 repo 루트에 고정하므로 = 팩토리 CLAUDE.md 로드다.

    클론을 밖으로 옮겨도 이 형태가 남아 있으면 프롬프트-only 단계(가이드/문서 요약,
    사양서 REDUCE, 코드리뷰 — 시스템에서 가장 큰 프롬프트들)는 계속 ~64k 를 낸다.
    파일을 실제로 읽어야 하는 단계는 바로 위 3줄 안에 `_ALLOW_REPO_CWD` 로 사유를 남긴다.
    """
    offenders = []
    for py in (workspace_paths.REPO_ROOT / "app").rglob("*.py"):
        lines = py.read_text(encoding="utf-8", errors="ignore").splitlines()
        for lineno, line in enumerate(lines, 1):
            if line.strip().startswith("#") or "os.getcwd()" not in line:
                continue
            if "cwd=" not in line:
                continue
            window = "\n".join(lines[max(0, lineno - 4):lineno])
            if "_ALLOW_REPO_CWD" in window:
                continue
            offenders.append(f"{py.relative_to(workspace_paths.REPO_ROOT)}:{lineno}")
    assert not offenders, (
        f"CLI 단계가 repo 루트에서 돈다 (팩토리 CLAUDE.md ~64k 로드): {offenders}"
    )


# ── 레거시 정리 ───────────────────────────────────────────────────────────

def test_legacy_cleanup_removes_only_clone_dirs(tmp_path, monkeypatch):
    from app.services.isolated_git_service import isolated_git_service

    legacy = tmp_path / "repo" / "isolated_workspaces"
    legacy.mkdir(parents=True)
    for name in ("ticket_1", "chat_2", "spec_verify_3"):
        (legacy / name).mkdir()
    (legacy / ".structure_cache").mkdir()          # not a clone — must survive
    (legacy / "notes.txt").write_text("keep me")

    monkeypatch.setattr(workspace_paths, "LEGACY_ISOLATED_WORKSPACES_DIR", legacy)
    monkeypatch.setattr(workspace_paths, "LEGACY_CI_WORKSPACE_DIR", tmp_path / "repo" / "ci_workspace")

    count = isolated_git_service.cleanup_legacy_workspaces()

    assert count == 3
    assert not (legacy / "ticket_1").exists()
    assert (legacy / ".structure_cache").exists()
    assert (legacy / "notes.txt").exists()


def test_legacy_cleanup_never_deletes_the_active_root(tmp_path, monkeypatch):
    """FACTORY_WORKSPACES_ROOT 가 옛 경로를 가리키면 정리는 손을 떼야 한다."""
    from app.services.isolated_git_service import isolated_git_service

    active = tmp_path / "isolated_workspaces"
    active.mkdir()
    (active / "ticket_9").mkdir()

    monkeypatch.setattr(workspace_paths, "LEGACY_ISOLATED_WORKSPACES_DIR", active)
    monkeypatch.setattr(workspace_paths, "LEGACY_CI_WORKSPACE_DIR", tmp_path / "ci_workspace")
    monkeypatch.setattr(isolated_git_service, "ISOLATED_WORKSPACES_DIR", active)

    assert isolated_git_service.cleanup_legacy_workspaces() == 0
    assert (active / "ticket_9").exists()


def test_cleanup_all_workspaces_does_not_touch_legacy(tmp_path, monkeypatch):
    """테스트가 개발자의 실제 repo 워크스페이스를 지우지 않도록 두 경로는 분리돼 있다."""
    from app.services.isolated_git_service import isolated_git_service

    active = tmp_path / "active"
    active.mkdir()
    (active / "ticket_1").mkdir()
    legacy = tmp_path / "legacy"
    legacy.mkdir()
    (legacy / "ticket_2").mkdir()

    monkeypatch.setattr(isolated_git_service, "ISOLATED_WORKSPACES_DIR", active)
    monkeypatch.setattr(workspace_paths, "LEGACY_ISOLATED_WORKSPACES_DIR", legacy)

    isolated_git_service.cleanup_all_workspaces()

    assert not (active / "ticket_1").exists()
    assert (legacy / "ticket_2").exists()


def test_browser_test_artifacts_are_cleaned_where_the_cli_actually_ran(tmp_path, monkeypatch):
    """Playwright 산출물은 CLI 의 cwd 에 떨어진다 — 그 cwd 가 옮겨졌으므로 정리도 따라가야 한다.

    MCP 서버는 CLI 프로세스의 cwd 를 상속하므로 산출물은 프롬프트-only 디렉터리에 쌓인다.
    정리가 계속 `Path.cwd()`(= 팩토리 프로세스 CWD)만 보면 아무것도 못 지우고, 브라우저
    테스트는 10분 주기라 '비어 있어야 할' 공용 디렉터리가 무한히 커진다.

    ⚠️ **이름으로 판별하지 않는다**(실측 2026-08-12, CLI 트랜스크립트 1,965세션): 파일명은
    에이전트가 짓는다 — 고유 이름 225개 중 옛 접두사 규칙(`screenshot*`/`snapshot*`)에
    걸리는 건 **3개**뿐이었고, 파일명을 안 넘긴 경우 MCP 가 만드는 `.playwright-mcp/`
    디렉터리는 하나도 못 잡았다.
    """
    from app.services.browser_test_service import browser_test_service

    prompt_only = tmp_path / "_prompt_only"
    prompt_only.mkdir()
    monkeypatch.setattr(workspace_paths, "prompt_only_cwd", lambda: str(prompt_only))

    # 에이전트가 이름 지은 것 + 옛 규칙이 잡던 것 + MCP 자동생성 디렉터리
    (prompt_only / "interview-section.png").write_bytes(b"x")   # 옛 규칙이 놓치던 모양
    (prompt_only / "screenshot-desktop.png").write_bytes(b"x")
    nested = prompt_only / ".playwright-mcp"
    nested.mkdir()
    (nested / "page-2026-08-12T02-32-43-036Z.png").write_bytes(b"x")
    (nested / "page-2026-08-12T02-32-41-138Z.yml").write_text("x")
    (prompt_only / "keep.md").write_text("not an artifact")

    browser_test_service._cleanup_artifacts()

    assert not (prompt_only / "interview-section.png").exists()
    assert not (prompt_only / "screenshot-desktop.png").exists()
    assert not nested.exists(), ".playwright-mcp/ 를 통째로 걷지 못했다"
    assert (prompt_only / "keep.md").exists()


def test_per_run_cleanup_does_not_delete_inside_the_repo(tmp_path, monkeypatch):
    """10분 주기 정리는 자기 cwd 만 건드려야 한다.

    이관 전 위치(= 팩토리 프로세스 CWD = repo 루트)까지 매번 훑으면 **저장소 안의 파일을
    영구히 지우는 타이머**가 된다. 일회성 회수는 일회성 자리(startup)에 둔다 —
    `cleanup_legacy_workspaces()` 와 같은 규칙.
    """
    from app.services.browser_test_service import browser_test_service

    prompt_only = tmp_path / "_prompt_only"
    prompt_only.mkdir()
    monkeypatch.setattr(workspace_paths, "prompt_only_cwd", lambda: str(prompt_only))
    monkeypatch.chdir(tmp_path)                      # tmp_path 를 '레거시 repo 루트' 로 취급
    (tmp_path / ".playwright-mcp").mkdir()
    (tmp_path / ".playwright-mcp" / "page-1.png").write_bytes(b"x")

    browser_test_service._cleanup_artifacts()
    assert (tmp_path / ".playwright-mcp").exists(), "주기 정리가 repo 안을 지웠다"

    assert browser_test_service.cleanup_legacy_artifacts() == 1
    assert not (tmp_path / ".playwright-mcp").exists()


def test_legacy_sweep_never_deletes_loose_files_in_the_repo_root(tmp_path, monkeypatch):
    """⚠️ 레거시 회수는 **툴이 소유한 `.playwright-mcp/` 디렉터리만** 지운다.

    `_sweep_artifacts` 는 확장자로 지우므로 '비어 있어야 하는' 디렉터리에서만 안전한데,
    repo 루트는 정확히 그 반대다. 지금은 루트에 추적되는 `.png`/`.yml` 이 없지만, 나중에
    `docker-compose.yml` 하나가 생기면 매 기동마다 지워진다 — 옛 구현의 독스트링이 경고하던
    바로 그 사고다. 이관 전 흩어진 스크린샷(실측 871개/46MB, 07-28 이후 정지)은 코드가
    아니라 일회성 수동 정리의 몫이다.
    """
    from app.services.browser_test_service import browser_test_service

    prompt_only = tmp_path / "_prompt_only"
    prompt_only.mkdir()
    monkeypatch.setattr(workspace_paths, "prompt_only_cwd", lambda: str(prompt_only))
    monkeypatch.chdir(tmp_path)
    (tmp_path / "docker-compose.yml").write_text("services: {}")
    (tmp_path / "ward-board.png").write_bytes(b"x")   # 이관 전 잔재지만 코드는 손대지 않는다

    assert browser_test_service.cleanup_legacy_artifacts() == 0
    assert (tmp_path / "docker-compose.yml").exists(), "저장소 파일을 지웠다"
    assert (tmp_path / "ward-board.png").exists()


def test_legacy_artifact_sweep_skips_when_it_would_hit_the_active_dir(tmp_path, monkeypatch):
    """FACTORY_WORKSPACES_ROOT 가 CWD 를 가리키면 레거시 스윕은 손을 뗀다(주기 정리의 몫)."""
    from app.services.browser_test_service import browser_test_service

    monkeypatch.setattr(workspace_paths, "prompt_only_cwd", lambda: str(tmp_path))
    monkeypatch.chdir(tmp_path)
    (tmp_path / ".playwright-mcp").mkdir()

    assert browser_test_service.cleanup_legacy_artifacts() == 0
    assert (tmp_path / ".playwright-mcp").exists()


def test_prompt_only_dir_is_swept_at_startup(monkeypatch, tmp_path):
    """공용 cwd 는 비어 있을 때만 의미가 있다 — 특히 CLAUDE.md 가 남으면 자해다."""
    monkeypatch.setenv("FACTORY_WORKSPACES_ROOT", str(tmp_path / "ws"))
    reloaded = importlib.reload(workspace_paths)
    try:
        reloaded.ensure_workspace_dirs()
        d = reloaded.PROMPT_ONLY_CWD
        (d / "CLAUDE.md").write_text("이게 남으면 모든 프롬프트-only 단계가 이걸 메모리로 문다")
        (d / "screenshot-1.png").write_bytes(b"x")
        (d / "subdir").mkdir()
        (d / "subdir" / "nested.txt").write_text("x")

        removed = reloaded.reset_prompt_only_dir()

        assert removed == 3
        assert d.is_dir()                      # 디렉터리 자체는 남는다
        assert list(d.iterdir()) == []
    finally:
        monkeypatch.delenv("FACTORY_WORKSPACES_ROOT", raising=False)
        importlib.reload(workspace_paths)


def test_ensure_workspace_dirs_never_deletes(monkeypatch, tmp_path):
    """디렉터리를 '요청'하는 것만으로 뭔가 지워지면 안 된다 — 삭제는 startup 전용 호출이다."""
    monkeypatch.setenv("FACTORY_WORKSPACES_ROOT", str(tmp_path / "ws2"))
    reloaded = importlib.reload(workspace_paths)
    try:
        reloaded.ensure_workspace_dirs()
        keeper = reloaded.PROMPT_ONLY_CWD / "in-flight.txt"
        keeper.write_text("x")
        reloaded.ensure_workspace_dirs()
        assert keeper.exists()
    finally:
        monkeypatch.delenv("FACTORY_WORKSPACES_ROOT", raising=False)
        importlib.reload(workspace_paths)
