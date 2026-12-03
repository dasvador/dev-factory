"""파이프라인 자식 프로세스가 tmpfs(RAM) 대신 디스크를 임시 공간으로 쓰는가.

🔴 **`/tmp` 는 이 호스트에서 tmpfs 7.8GB = RAM 이다.** 파이프라인 유닛 테스트의 jest 가
거기에 실행마다 새 캐시를 만들고(클론 경로 `ticket_{id}` 가 매번 달라 해시가 바뀐다)
`systemd-tmpfiles-clean.timer` 가 `static`(비활성)이라 아무도 치우지 않는다 ⇒ 재부팅
전까지 하루 약 800MB 씩 단조 증가한다.

실측(2026-08-31, uptime 6일 23시간):

    정리 전   /tmp 7.6G / **99%**   jest_rs 5.6G/557개   swap 여유 **44Mi**
    정리 후   /tmp 2.5G /   32%     jest_rs 378M/53개    swap 여유 **4.0Gi**

tmpfs 5.1G 를 비웠더니 **스왑 4G 가 즉시 풀렸다** — 인과가 직접 측정됐고, 그건
2026-08-24 호스트 먹통(스왑 고갈, 재부팅으로만 복구) 때 끝내 규명되지 않았던
「무엇이 스왑을 채웠나」의 답이다.

⚠️ 독립적으로 확실한 피해가 하나 더 있다 — 잔여가 117MB 까지 떨어졌었고 파이프라인
jest 가 거기 쓰므로, 그대로 두면 **유닛 테스트가 엉뚱하게 실패**한다.
"""

import ast
import inspect
import os
import time
from pathlib import Path

import pytest

from app.core import workspace_paths


@pytest.fixture
def tmp_root(tmp_path, monkeypatch):
    """`SUBPROCESS_TMP_DIR` 을 tmp 로 돌린다 — 실제 워크스페이스를 건드리지 않게."""
    d = tmp_path / "_subprocess_tmp"
    monkeypatch.setattr(workspace_paths, "SUBPROCESS_TMP_DIR", d)
    return d


class TestSubprocessTmpDir:
    def test_it_creates_the_directory(self, tmp_root):
        # 없는 경로를 TMPDIR 로 주면 npm 이 죽는다 — 돌려주기 전에 만든다.
        assert not tmp_root.exists()
        got = workspace_paths.subprocess_tmp_dir()
        assert got == str(tmp_root)
        assert tmp_root.is_dir()

    def test_it_is_outside_tmpfs_by_living_under_the_workspaces_root(self):
        """진짜 목적 — RAM 이 아니라 디스크여야 한다."""
        assert workspace_paths.SUBPROCESS_TMP_DIR.parent == workspace_paths.WORKSPACES_ROOT

    def test_a_failure_returns_none_rather_than_raising(self, tmp_path, monkeypatch):
        """⚠️ 이건 디스크 위생이지 파이프라인의 정확성이 아니다.

        여기서 예외를 올리면 빌드·테스트가 죽는다 — 고치려는 것보다 나쁘다.
        """
        blocker = tmp_path / "not_a_dir"
        blocker.write_text("", encoding="utf-8")
        monkeypatch.setattr(workspace_paths, "SUBPROCESS_TMP_DIR", blocker / "sub")
        assert workspace_paths.subprocess_tmp_dir() is None


class TestChildEnv:
    def test_it_sets_tmpdir(self, tmp_root, monkeypatch):
        from app.services.post_commit_pipeline import _child_env

        monkeypatch.delenv("TMPDIR", raising=False)
        assert _child_env()["TMPDIR"] == str(tmp_root)

    def test_it_keeps_the_callers_extras(self, tmp_root, monkeypatch):
        """유닛 테스트 단계가 넘기는 `CI=1` 이 살아 있어야 한다.

        그 값은 「한 번만 돌고 watch 하지 마라」는 신호라, 잃으면 러너가 멈춰
        선 채 타임아웃까지 간다.
        """
        from app.services.post_commit_pipeline import _child_env

        monkeypatch.delenv("TMPDIR", raising=False)
        env = _child_env({**os.environ, "CI": "1"})
        assert env["CI"] == "1"
        assert env["TMPDIR"] == str(tmp_root)

    def test_an_explicit_tmpdir_wins(self, tmp_root, monkeypatch):
        """⚠️ 고치려는 것은 「아무도 안 정한 기본값이 RAM 이다」이지,
        운영자가 일부러 정한 값이 아니다."""
        from app.services.post_commit_pipeline import _child_env

        monkeypatch.setenv("TMPDIR", "/some/deliberate/path")
        assert _child_env()["TMPDIR"] == "/some/deliberate/path"

    def test_it_degrades_to_the_plain_environment(self, tmp_path, monkeypatch):
        """디렉터리를 못 만들면 TMPDIR 을 넣지 않는다(없는 경로 > 기본값 아님)."""
        from app.services.post_commit_pipeline import _child_env

        monkeypatch.delenv("TMPDIR", raising=False)
        blocker = tmp_path / "f"
        blocker.write_text("", encoding="utf-8")
        monkeypatch.setattr(workspace_paths, "SUBPROCESS_TMP_DIR", blocker / "sub")
        assert "TMPDIR" not in _child_env()


class TestEverySpawnSiteIsWired:
    """🔴 한 곳만 빠져도 그 단계는 계속 RAM 을 쓴다.

    ⚠️ 유닛 테스트만 배선하면 안 된다 — `npm ci`·빌드·E2E 도 같은 `/tmp` 를 쓴다.
    그래서 러너별 플래그(`--cacheDirectory`)가 아니라 `TMPDIR` 로 고쳤다.
    """

    # 자식 프로세스를 낳는 모든 방법. ⚠️ **초안은 `create_subprocess_exec` 하나만
    # 봤고, 그래서 `create_subprocess_shell` 과 동기 API 로 배선 없이 끼워 넣어도
    # 초록이었다**(변이로 실증: 둘 다 13 passed). 이 테스트의 존재 이유가 「새 지점이
    # 배선 없이 태어나는 것을 막는다」인데 태어나는 방법 셋 중 하나만 보고 있었다.
    _SPAWN_ASYNC = {"create_subprocess_exec", "create_subprocess_shell"}
    _SPAWN_SYNC = {"run", "Popen", "call", "check_call", "check_output"}

    # `nohup bash restart_script` 는 빌드 단계가 아니라 서버 재시작이다 — 범위 밖이고,
    # 거기 TMPDIR 을 끼우면 재시작 동작이 바뀐다.
    # ⚠️ 이 판정은 **exec 계열 전용**이다. `create_subprocess_shell` 은 첫 인자가
    #    명령 **문자열**이라 `first.value in {"nohup"}` 이 성립하지 않는다 —
    #    그래서 shell 은 예외 없이 전부 요구한다(지금 0건이라 무해하고, 생기면
    #    사람이 한 번 보게 된다).
    _EXEC_ALLOWED_WITHOUT_ENV = {"nohup"}

    def test_no_pipeline_subprocess_spawns_without_child_env(self):
        """🔴 이 잠금이 **못 보는 것**(다음 사람을 위해 명시한다):

        - **다른 모듈**의 spawn. 여기는 `post_commit_pipeline` 만 본다. jest 를 돌리는
          곳이 이 모듈 하나뿐임을 확인해서 오늘은 충분하지만, 다른 서비스가 러너를
          띄우기 시작하면 이 테스트는 그것을 모른다.
        - **문자열로 조립한 동적 호출**(`getattr(asyncio, name)(...)`). AST 로는
          이름이 안 보인다.
        - **`env` 를 `_child_env()` 로 받아 놓고 그 뒤에 지우거나 덮어쓰는 코드.**
          여기서 보는 것은 호출 지점의 키워드 인자 형태뿐이다.

        셋 다 오늘 0건이고, 막으려면 런타임 계측이 필요해 비용이 성격에 안 맞는다.
        """
        import importlib

        mod = importlib.import_module("app.services.post_commit_pipeline")
        tree = ast.parse(inspect.getsource(mod))

        # `subprocess` 의 별칭을 실제로 추적한다 — `import subprocess as _s` 로
        # 이름을 바꿔도 보이게. (모듈 최상단뿐 아니라 함수 안 import 도 잡힌다.)
        aliases = {
            (a.asname or a.name)
            for n in ast.walk(tree)
            if isinstance(n, ast.Import)
            for a in n.names
            if a.name == "subprocess"
        }

        bad = []
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            attr = getattr(node.func, "attr", None)
            is_async = attr in self._SPAWN_ASYNC
            # 동기 계열은 `subprocess.run(...)` 처럼 **그 모듈을 통해** 불린 것만 본다 —
            # 맨 `run(...)` 은 이 모듈의 다른 함수일 수 있다.
            owner = getattr(node.func, "value", None)
            is_sync = (
                attr in self._SPAWN_SYNC
                and isinstance(owner, ast.Name)
                and owner.id in aliases
            )
            if not (is_async or is_sync):
                continue

            if attr == "create_subprocess_exec":
                first = node.args[0] if node.args else None
                if isinstance(first, ast.Constant) and first.value in self._EXEC_ALLOWED_WITHOUT_ENV:
                    continue

            kw = {k.arg: k.value for k in node.keywords}
            env = kw.get("env")
            ok = (
                isinstance(env, ast.Call)
                and getattr(env.func, "id", None) == "_child_env"
            )
            if not ok:
                shown = ast.dump(env)[:50] if env is not None else "env 인자 없음"
                bad.append(f"{attr}(... {shown})")

        assert not bad, f"_child_env() 를 안 쓰는 spawn 지점: {bad}"


class TestCleanup:
    def test_it_removes_only_stale_entries(self, tmp_root):
        tmp_root.mkdir(parents=True)
        fresh = tmp_root / "fresh"
        stale = tmp_root / "stale"
        for d in (fresh, stale):
            d.mkdir()
            (d / "f").write_text("x", encoding="utf-8")
        old = time.time() - 48 * 3600
        os.utime(stale, (old, old))

        removed = workspace_paths.cleanup_stale_subprocess_tmp(older_than_hours=24)
        assert removed == 1
        assert fresh.is_dir(), "최근에 쓴 것은 사용 중일 수 있다"
        assert not stale.exists()

    def test_a_missing_dir_is_not_an_error(self, tmp_root):
        assert workspace_paths.cleanup_stale_subprocess_tmp() == 0

    def test_it_never_touches_anything_outside_its_own_dir(self, tmp_path, monkeypatch):
        """⚠️ `/tmp` 를 통째로 쓸면 안 된다 — 살아 있는 캐시와 남의 산출물이 섞여 있다.

        메모리 `factory-ec2-disk-artifacts` 가 「`/tmp` 통째 삭제 금지」로 못 박은
        자리다(리뷰어가 「과거 조사 잔재」로 본 것이 실제와 달랐다).

        ⚠️ **행동으로 잰다.** 처음엔 `"/tmp" not in inspect.getsource(...)` 로 썼는데
        그 금지를 **설명하는 독스트링**에 걸려 빨개졌다. 이 세션에서만 같은 실수를
        세 번 했다(정규식이 docstring 을 호출부로 오탐 / 슬러그가 기호를 남겨 정상
        링크를 오탐 / 여기). **문자열이 있느냐가 아니라 무엇을 지우느냐**를 봐야 한다.
        """
        own = tmp_path / "_subprocess_tmp"
        own.mkdir()
        sibling = tmp_path / "someone_elses_cache"
        sibling.mkdir()
        (sibling / "precious").write_text("x", encoding="utf-8")
        mine = own / "stale"
        mine.mkdir()

        old = time.time() - 48 * 3600
        for d in (sibling, sibling / "precious", mine):
            os.utime(d, (old, old))

        monkeypatch.setattr(workspace_paths, "SUBPROCESS_TMP_DIR", own)
        workspace_paths.cleanup_stale_subprocess_tmp(older_than_hours=24)

        assert not mine.exists(), "자기 디렉터리 안의 낡은 것은 지워야 한다"
        assert (sibling / "precious").is_file(), "밖은 아무리 낡아도 건드리면 안 된다"


class TestScheduled:
    def test_the_sweep_is_scheduled(self):
        """옮기기만 하면 tmpfs 대신 디스크를 같은 속도로 채운다 — 병이 느려질 뿐이다."""
        import importlib

        scheduler = importlib.import_module("app.services.scheduler")
        src = inspect.getsource(scheduler)
        assert "_subprocess_tmp_cleanup" in src
        assert "subprocess_tmp_cleanup" in src

    def test_it_also_runs_at_startup(self):
        """크론 하나뿐이면 그 시각 근처에서 재시작이 반복될 때 **영영 안 돈다.**

        형제 정리(`cleanup_all_workspaces`)가 startup·shutdown 양쪽에 붙어 있는 것과
        같은 이유다.
        """
        # ⚠️ `import app.main` 은 FastAPI 앱을 통째로 세워서 무겁고(그 의존성이 없는
        #    환경에서는 아예 실패한다), 여기서 알고 싶은 것은 호출이 있느냐뿐이다.
        #    파일을 AST 로 읽는다 — 문자열 검색이면 주석·독스트링에도 걸린다.
        main_py = Path(__file__).resolve().parent.parent / "app" / "main.py"
        tree = ast.parse(main_py.read_text(encoding="utf-8"))
        called = {
            getattr(n.func, "attr", None) or getattr(n.func, "id", None)
            for n in ast.walk(tree)
            if isinstance(n, ast.Call)
        }
        assert "cleanup_stale_subprocess_tmp" in called, (
            "startup 에서 스윕을 부르지 않는다 — 크론 시각 근처 재시작이 반복되면 영영 안 돈다"
        )

    def test_the_job_never_raises(self, monkeypatch):
        """스케줄러 잡의 계약 — 정리 실패가 다른 잡을 죽이면 안 된다."""
        import asyncio
        import importlib

        scheduler = importlib.import_module("app.services.scheduler")

        def boom(*a, **k):
            raise OSError("disk gone")

        monkeypatch.setattr(workspace_paths, "cleanup_stale_subprocess_tmp", boom)
        asyncio.run(scheduler._subprocess_tmp_cleanup())  # 예외가 새면 실패
