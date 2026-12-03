"""압축 스크립트의 **글루** 테스트 — 순수 함수만 검증하고 배선이 비는 실패를 막는다.

이 시리즈에서 반복된 실패 형태가 정확히 그것이었다:
- #188 프리플라이트는 순수 함수는 맞았는데 예산이 실측 최댓값보다 커서 **0건을 건너뛰었다**
- #189 가드는 규칙은 맞았는데 하한 예외가 한 줄 늦게 놓여 **재성장을 거부했다**
- #190 배너는 프롬프트에는 실렸는데 **산출물 검사가 없어 조용히 빠질 수 있었다**

여기서는 "진행 중 티켓이 있으면 --apply 를 막는다"는 배선을 DB 없이 고정한다.
"""

import importlib.util
import os
import sys
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest

_PATH = Path(__file__).resolve().parent.parent / "scripts" / "compact_project_structure.py"
_SPEC = importlib.util.spec_from_file_location("compact_script", _PATH)
compact_script = importlib.util.module_from_spec(_SPEC)
sys.modules["compact_script"] = compact_script
_SPEC.loader.exec_module(compact_script)


# ⚠️ `_projects()` 와 **같은 arity** 여야 한다 — `(id, name, repo, branch, project_type)`.
# `project_type` 은 `600b288`(압축 후 dev 재배포)에서 추가됐는데 이 픽스처가 4-튜플로
# 남아, 그 뒤로 이 파일 4건이 `ValueError: not enough values to unpack` 로 계속 실패했다.
# 실패가 "기준선"에 섞여 있어 매 PR 눈으로 넘겨졌다 — 낡은 픽스처는 조용히 죽는다.
PROJECTS = [(80, "minnanocare-jp-dev", "https://github.com/WooDangTT/minnanocare-jp", "dev", "web")]
BUSY = [(3150, "processing", "문구 수정"), (3151, "registered", "다른 작업")]


def _run(argv, busy, apply_ok=0):
    """스크립트를 DB 없이 돌린다. _compact_one 은 스텁 — 호출됐는지만 본다."""
    compact_one = AsyncMock(return_value=apply_ok)
    with patch.object(compact_script, "_projects", new=AsyncMock(return_value=PROJECTS)), \
         patch.object(compact_script, "_in_flight", new=AsyncMock(return_value=busy)), \
         patch.object(compact_script, "_compact_one", new=compact_one), \
         patch.object(sys, "argv", ["compact_project_structure.py", *argv]), \
         patch("builtins.input", return_value="y"):
        import asyncio
        rc = asyncio.run(compact_script._main())
    return rc, compact_one


def test_apply_is_refused_while_tickets_are_in_flight():
    """압축은 수 분 걸린다. 그 사이 티켓이 같은 파일을 커밋하면 #179/#180 의 충돌 경로다."""
    rc, compact_one = _run(["--project", "80", "--apply"], BUSY)
    assert rc == 1
    compact_one.assert_not_awaited()          # 클론도 Claude 호출도 시작하지 않는다


def test_force_overrides_the_in_flight_refusal():
    rc, compact_one = _run(["--project", "80", "--apply", "--force"], BUSY)
    assert rc == 0
    compact_one.assert_awaited_once()
    assert compact_one.await_args.args[5] is True     # apply_it


def test_dry_run_proceeds_despite_in_flight_tickets():
    """dry-run 은 읽기 전용이라 막을 이유가 없다 — 경고만 한다."""
    rc, compact_one = _run(["--project", "80"], BUSY)
    assert rc == 0
    compact_one.assert_awaited_once()
    assert compact_one.await_args.args[5] is False    # apply_it


def test_apply_proceeds_when_nothing_is_in_flight():
    rc, compact_one = _run(["--project", "80", "--apply"], [])
    assert rc == 0
    compact_one.assert_awaited_once()


def test_unknown_project_is_rejected():
    rc, compact_one = _run(["--project", "999"], [])
    assert rc == 1
    compact_one.assert_not_awaited()


def test_repo_url_normalisation_ignores_git_suffix_and_case():
    """푸시 전 대상 확인이 `.git` 접미·대소문자·후행 슬래시 때문에 오탐하면 안 된다."""
    n = compact_script._norm_repo
    assert n("https://github.com/WooDangTT/minnanocare-jp.git") == n(
        "https://GitHub.com/WooDangTT/minnanocare-jp/")
    assert n("https://github.com/a/b") != n("https://github.com/a/c")
