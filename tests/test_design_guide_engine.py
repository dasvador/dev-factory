"""가이드 기반 디자인 생성 엔진 테스트.

Claude CLI 호출(`run_claude_print_phase_sync`)을 fake로 대체하고, fake가 실제
작업 디렉토리에 산출물을 쓰도록 해서 파일 수집·검증 로직을 검사한다.
"""

import json
import os
from pathlib import Path
from types import SimpleNamespace

import pytest

from app.design_guide import engine as guide_engine
from app.design_guide import generate_design_from_guide

SPEC = "# 테스트앱\n\n# 핵심기능\n\n## 메인\n## 상세\n"


def _ok(output_text: str = "done"):
    return SimpleNamespace(
        status="success",
        output_text=output_text,
        raw_output_text=output_text,
        failure_reason=None,
    )


def _fail(reason: str = "boom"):
    return SimpleNamespace(
        status="error", output_text="", raw_output_text="", failure_reason=reason
    )


def _default_plan(screens=None):
    return {
        "title": "테스트앱",
        "screens": screens
        or [
            {"name": "메인", "role": "landing", "file": "main.html"},
            {"name": "상세", "role": "functional", "file": "detail.html"},
        ],
    }


def _async_return(value):
    async def _f(*args, **kwargs):
        return value

    return _f


_UNSET = object()


class FakeClaude:
    """Phase 1/2 호출을 흉내내며 작업 디렉토리에 산출물을 쓰는 fake.

    Phase 2는 실제 동작과 동일하게 **엔진이 정규화해 되쓴 `plan.json`**을 읽어
    화면 파일을 만든다 (엔진이 넘긴 파일명을 그대로 신뢰).
    """

    def __init__(self, plan=_UNSET, screens_to_write=None, write_css=True,
                 write_stylebook=True, fail_phase=None, plan_raw=None,
                 nested=False):
        self.plan = _default_plan() if plan is _UNSET else plan
        self.screens_to_write = screens_to_write
        self.write_css = write_css
        self.write_stylebook = write_stylebook
        self.fail_phase = fail_phase
        self.plan_raw = plan_raw
        self.nested = nested
        self.calls = []
        self.plan_seen_by_phase2 = None

    def __call__(self, *, phase_name, prompt, cwd, timeout_seconds, **kwargs):
        self.calls.append(phase_name)
        work = Path(cwd)

        if self.fail_phase == phase_name:
            return _fail(f"{phase_name} failed")

        if phase_name == "design_guide_concept":
            if self.plan_raw is not None:
                (work / "plan.json").write_text(self.plan_raw, encoding="utf-8")
            elif self.plan is not None:
                (work / "plan.json").write_text(
                    json.dumps(self.plan, ensure_ascii=False), encoding="utf-8"
                )
            if self.write_stylebook:
                (work / "STYLEBOOK.md").write_text("# STYLEBOOK v1\n", encoding="utf-8")
            return _ok()

        # design_guide_detail — 정규화된 plan.json을 읽어 그 파일명대로 생성한다.
        out = work / "out"
        out.mkdir(exist_ok=True)
        if self.screens_to_write is not None:
            names = self.screens_to_write
        else:
            plan_file = work / "plan.json"
            self.plan_seen_by_phase2 = json.loads(plan_file.read_text(encoding="utf-8"))
            names = [s["file"] for s in self.plan_seen_by_phase2["screens"]]

        target_dir = out / "screens" if self.nested else out
        target_dir.mkdir(parents=True, exist_ok=True)
        for name in names:
            (target_dir / name).write_text(
                f'<!DOCTYPE html><html><head>'
                f'<link rel="stylesheet" href="shared.css"></head>'
                f'<body>{name}</body></html>',
                encoding="utf-8",
            )
        if self.write_css:
            (out / "shared.css").write_text(":root{--accent-1:#3a5a40}", encoding="utf-8")
        return _ok()


@pytest.fixture(autouse=True)
def no_db_key_lookup(monkeypatch):
    """기본적으로 OpenAI 키 조회를 스텁한다 (테스트가 DB에 붙지 않도록).

    키 주입을 직접 검증하는 테스트는 이 값을 다시 덮어쓴다.
    """
    monkeypatch.setattr(guide_engine, "_resolve_openai_key", _async_return(None))


@pytest.fixture
def patch_claude(monkeypatch):
    def _apply(fake):
        monkeypatch.setattr(guide_engine, "run_claude_print_phase_sync", fake)
        return fake

    return _apply


def test_engine_does_not_depend_on_stitch_or_mcp():
    """가이드 엔진은 mcp/Stitch 클라이언트 없이 import되어야 한다.

    `app.design_forge.__init__`은 `mcp_client`를 통해 `mcp`(Python 3.10+)를
    모듈 레벨에서 import한다. 가이드 엔진이 그 패키지에 얹히면 `mcp` 미설치 환경에서
    ModuleNotFoundError로 디자인 생성이 통째로 죽는다 (과거 alpha 장애의 원인).
    이 테스트는 그 결합이 되살아나는 것을 막는다.
    """
    import subprocess
    import sys

    code = (
        "import sys;"
        "import app.design_guide;"
        "assert 'mcp' not in sys.modules, 'mcp가 딸려 들어옴';"
        "assert 'app.design_forge' not in sys.modules, 'design_forge가 딸려 들어옴';"
        "print('ok')"
    )
    env = {
        **os.environ,
        "MYSQL_PASSWORD": "test-password",
        "MYSQL_HOST": "localhost",
        "MYSQL_USER": "root",
        "MYSQL_DATABASE": "dev_factory",
    }
    proc = subprocess.run(
        [sys.executable, "-c", code],
        capture_output=True,
        text=True,
        cwd=str(Path(__file__).resolve().parent.parent),
        env=env,
    )
    assert proc.returncode == 0, f"stdout={proc.stdout}\nstderr={proc.stderr}"


@pytest.mark.asyncio
async def test_generates_flat_layout(tmp_path, patch_claude):
    fake = patch_claude(FakeClaude())

    result = await generate_design_from_guide(
        spec_content=SPEC, project_id="designs", output_dir=tmp_path
    )

    assert result["status"] == "completed"
    assert result["design_count"] == 2

    dest = tmp_path / "designs"
    assert (dest / "main.html").is_file()
    assert (dest / "detail.html").is_file()
    assert (dest / "shared.css").is_file()
    assert (dest / "STYLEBOOK.md").is_file()

    # 평면 배치여야 한다 — 하위 디렉토리가 생기면 상대경로 CSS가 깨진다.
    assert not [p for p in dest.iterdir() if p.is_dir()]

    # HTML이 shared.css를 상대 경로로 참조한다.
    assert 'href="shared.css"' in (dest / "main.html").read_text(encoding="utf-8")

    meta = json.loads((dest / "bundle_metadata.json").read_text(encoding="utf-8"))
    assert meta["engine"] == "guide"
    assert meta["completed_screens"] == 2
    assert meta["project_name"] == "테스트앱"

    assert fake.calls == ["design_guide_concept", "design_guide_detail"]


@pytest.mark.asyncio
async def test_missing_plan_json_fails_without_raising(tmp_path, patch_claude):
    patch_claude(FakeClaude(plan=None))  # plan=None → plan.json을 아예 쓰지 않음

    result = await generate_design_from_guide(
        spec_content=SPEC, project_id="designs", output_dir=tmp_path
    )

    assert result["status"] == "failed"
    assert "plan.json" in result["error"]


@pytest.mark.asyncio
async def test_no_html_produced_fails(tmp_path, patch_claude):
    patch_claude(FakeClaude(screens_to_write=[]))

    result = await generate_design_from_guide(
        spec_content=SPEC, project_id="designs", output_dir=tmp_path
    )

    assert result["status"] == "failed"
    assert "HTML" in result["error"]


@pytest.mark.asyncio
async def test_claude_failure_propagates_as_failed_status(tmp_path, patch_claude):
    patch_claude(FakeClaude(fail_phase="design_guide_concept"))

    result = await generate_design_from_guide(
        spec_content=SPEC, project_id="designs", output_dir=tmp_path
    )

    assert result["status"] == "failed"
    assert "design_guide_concept" in result["error"]


@pytest.mark.asyncio
async def test_detail_phase_failure(tmp_path, patch_claude):
    patch_claude(FakeClaude(fail_phase="design_guide_detail"))

    result = await generate_design_from_guide(
        spec_content=SPEC, project_id="designs", output_dir=tmp_path
    )

    assert result["status"] == "failed"


@pytest.mark.asyncio
async def test_unsafe_screen_filenames_are_sanitized(tmp_path, patch_claude):
    """슬래시·한글·공백이 섞인 파일명이 경로 탈출이나 크래시를 일으키지 않아야 한다."""
    plan = _default_plan(
        screens=[
            {"name": "로그인 / 회원가입", "role": "functional", "file": "로그인 / 회원가입.html"},
            {"name": "탈출", "role": "meta", "file": "../../etc/passwd.html"},
        ]
    )
    fake = FakeClaude(plan=plan)
    patch_claude(fake)

    result = await generate_design_from_guide(
        spec_content=SPEC, project_id="designs", output_dir=tmp_path
    )

    assert result["status"] == "completed"

    # 엔진이 Phase 2에 넘긴 파일명이 이미 안전해야 한다.
    handed_off = [s["file"] for s in fake.plan_seen_by_phase2["screens"]]
    for name in handed_off:
        assert "/" not in name and ".." not in name
        assert name.endswith(".html")

    dest = tmp_path / "designs"
    produced = sorted(p.name for p in dest.glob("*.html"))
    assert len(produced) == 2
    # 경로 탈출이 일어나지 않았다.
    assert not (tmp_path.parent / "etc").exists()


@pytest.mark.asyncio
async def test_nested_output_is_flattened(tmp_path, patch_claude):
    """Claude가 하위 폴더에 HTML을 써도 designs/ 루트로 평탄화되어야 한다.

    중첩된 채로 두면 shared.css 상대 경로가 깨진다.
    """
    patch_claude(FakeClaude(nested=True))

    result = await generate_design_from_guide(
        spec_content=SPEC, project_id="designs", output_dir=tmp_path
    )

    assert result["status"] == "completed"
    dest = tmp_path / "designs"
    assert (dest / "main.html").is_file()
    assert (dest / "shared.css").is_file()
    assert not [p for p in dest.iterdir() if p.is_dir()]


@pytest.mark.asyncio
async def test_openai_key_is_injected_into_child_env(tmp_path, patch_claude, monkeypatch):
    """이미지 생성을 위해 OPENAI_API_KEY가 Claude 자식 프로세스에 전달되어야 한다.

    env를 넘기면 os.environ이 통째로 치환되므로, PATH 같은 기존 환경도 함께
    유지되는지 확인한다.
    """
    monkeypatch.setattr(
        guide_engine, "_resolve_openai_key", _async_return("sk-test-key")
    )
    captured = {}

    class EnvCapturingFake(FakeClaude):
        def __call__(self, *, phase_name, prompt, cwd, timeout_seconds, **kwargs):
            captured[phase_name] = kwargs.get("env")
            return super().__call__(
                phase_name=phase_name, prompt=prompt, cwd=cwd,
                timeout_seconds=timeout_seconds, **kwargs
            )

    patch_claude(EnvCapturingFake())

    result = await generate_design_from_guide(
        spec_content=SPEC, project_id="designs", output_dir=tmp_path
    )

    assert result["status"] == "completed"
    for phase in ("design_guide_concept", "design_guide_detail"):
        env = captured[phase]
        assert env is not None, f"{phase}에 env가 전달되지 않음"
        assert env["OPENAI_API_KEY"] == "sk-test-key"
        assert "PATH" in env, "os.environ이 치환되어 PATH가 사라짐"


@pytest.mark.asyncio
async def test_missing_openai_key_does_not_break_generation(tmp_path, patch_claude, monkeypatch):
    monkeypatch.setattr(guide_engine, "_resolve_openai_key", _async_return(None))
    captured = {}

    class EnvCapturingFake(FakeClaude):
        def __call__(self, *, phase_name, prompt, cwd, timeout_seconds, **kwargs):
            captured[phase_name] = kwargs.get("env")
            return super().__call__(
                phase_name=phase_name, prompt=prompt, cwd=cwd,
                timeout_seconds=timeout_seconds, **kwargs
            )

    patch_claude(EnvCapturingFake())

    result = await generate_design_from_guide(
        spec_content=SPEC, project_id="designs", output_dir=tmp_path
    )

    assert result["status"] == "completed"
    assert "OPENAI_API_KEY" not in captured["design_guide_detail"]


@pytest.mark.asyncio
async def test_generated_images_are_collected(tmp_path, patch_claude):
    """gpt-image로 만든 이미지가 designs/로 함께 옮겨져야 HTML 참조가 산다."""

    class ImageWritingFake(FakeClaude):
        def __call__(self, *, phase_name, prompt, cwd, timeout_seconds, **kwargs):
            res = super().__call__(
                phase_name=phase_name, prompt=prompt, cwd=cwd,
                timeout_seconds=timeout_seconds, **kwargs
            )
            if phase_name == "design_guide_detail":
                (Path(cwd) / "out" / "hero.png").write_bytes(b"\x89PNG\r\n")
                (Path(cwd) / "out" / "icon.svg").write_text("<svg/>", encoding="utf-8")
            return res

    patch_claude(ImageWritingFake())

    result = await generate_design_from_guide(
        spec_content=SPEC, project_id="designs", output_dir=tmp_path
    )

    assert result["status"] == "completed"
    dest = tmp_path / "designs"
    assert (dest / "hero.png").is_file()
    assert (dest / "icon.svg").is_file()


@pytest.mark.asyncio
async def test_plan_json_in_markdown_fence_is_parsed(tmp_path, patch_claude):
    raw = "```json\n" + json.dumps(_default_plan(), ensure_ascii=False) + "\n```"
    patch_claude(FakeClaude(plan_raw=raw))

    result = await generate_design_from_guide(
        spec_content=SPEC, project_id="designs", output_dir=tmp_path
    )

    assert result["status"] == "completed"
    assert result["design_count"] == 2


@pytest.mark.asyncio
async def test_duplicate_filenames_are_deduped(tmp_path, patch_claude):
    plan = _default_plan(
        screens=[
            {"name": "A", "role": "landing", "file": "same.html"},
            {"name": "B", "role": "functional", "file": "same.html"},
        ]
    )
    patch_claude(FakeClaude(plan=plan))

    result = await generate_design_from_guide(
        spec_content=SPEC, project_id="designs", output_dir=tmp_path
    )

    assert result["status"] == "completed"
    assert result["design_count"] == 2


@pytest.mark.asyncio
async def test_design_prompt_is_injected_into_spec(tmp_path, patch_claude, monkeypatch):
    captured = {}

    class CapturingFake(FakeClaude):
        def __call__(self, *, phase_name, prompt, cwd, timeout_seconds, **kwargs):
            if phase_name == "design_guide_concept":
                captured["spec"] = (Path(cwd) / "spec.md").read_text(encoding="utf-8")
                captured["notes_exist"] = (Path(cwd) / "_AUTOMATION_NOTES.md").is_file()
                captured["guides"] = sorted(
                    p.name for p in (Path(cwd) / "guides").glob("*.md")
                )
            return super().__call__(
                phase_name=phase_name, prompt=prompt, cwd=cwd,
                timeout_seconds=timeout_seconds, **kwargs
            )

    patch_claude(CapturingFake())

    await generate_design_from_guide(
        spec_content=SPEC,
        project_id="designs",
        output_dir=tmp_path,
        design_prompt="색상은 짙은 녹색으로",
    )

    assert "색상은 짙은 녹색으로" in captured["spec"]
    assert captured["notes_exist"]
    assert captured["guides"] == [
        "1-CONCEPT.md",
        "2-DETAIL.md",
        "3-PRINCIPLES.md",
        "DESIGN_LESSONS.md",
    ]


@pytest.mark.asyncio
async def test_missing_guide_files_fail_cleanly(tmp_path, patch_claude, monkeypatch):
    monkeypatch.setenv("DESIGN_GUIDE_DIR", str(tmp_path / "nonexistent"))
    patch_claude(FakeClaude())

    result = await generate_design_from_guide(
        spec_content=SPEC, project_id="designs", output_dir=tmp_path
    )

    assert result["status"] == "failed"
    assert "가이드 파일" in result["error"]


@pytest.mark.asyncio
async def test_progress_callback_is_called_per_phase(tmp_path, patch_claude):
    patch_claude(FakeClaude())
    seen = []

    def on_progress(phase, design, completed, total):
        seen.append((phase, completed, total))

    result = await generate_design_from_guide(
        spec_content=SPEC,
        project_id="designs",
        output_dir=tmp_path,
        progress_callback=on_progress,
    )

    assert result["status"] == "completed"
    # 각 단계 시작 시점의 보고 + 각 단계 완료 보고. 단계가 오래 걸리면 그 사이에도
    # 관찰 보고가 더 끼어들지만, 시작/완료 네 건의 순서는 항상 이 형태다.
    assert seen[0] == ("concept", 0, 2)
    assert ("concept", 1, 2) in seen
    assert seen.index(("concept", 1, 2)) < seen.index(("detail", 1, 2))
    assert seen[-1] == ("detail", 2, 2)


class SlowClaude(FakeClaude):
    """화면을 하나씩 천천히 쓰는 fake — 단계 도중의 진행 보고를 검사하기 위한 것."""

    def __init__(self, *args, step_seconds=0.05, **kwargs):
        super().__init__(*args, **kwargs)
        self.step_seconds = step_seconds

    def __call__(self, *, phase_name, prompt, cwd, timeout_seconds, **kwargs):
        import time

        if phase_name == "design_guide_detail":
            work = Path(cwd)
            out = work / "out"
            out.mkdir(exist_ok=True)
            plan = json.loads((work / "plan.json").read_text(encoding="utf-8"))
            for screen in plan["screens"]:
                time.sleep(self.step_seconds)
                (out / screen["file"]).write_text(
                    f'<!DOCTYPE html><html><body>{screen["file"]}</body></html>',
                    encoding="utf-8",
                )
            (out / "shared.css").write_text(":root{--accent-1:#3a5a40}", encoding="utf-8")
            return _ok()
        return super().__call__(
            phase_name=phase_name, prompt=prompt, cwd=cwd,
            timeout_seconds=timeout_seconds, **kwargs
        )


@pytest.mark.asyncio
async def test_progress_is_reported_while_a_phase_is_still_running(
    tmp_path, patch_claude, monkeypatch
):
    """단계가 끝나기 전에도 진행 상황이 보고되어야 한다.

    Claude CLI는 --print 모드라 끝날 때까지 아무것도 출력하지 않는다. 그래서 화면에
    "생성 중..."만 15~30분 떠 있었다. 엔진이 작업 디렉토리를 관찰해 그 침묵을
    메우는지 — 즉 화면이 하나씩 생길 때마다 보고가 올라오는지 — 를 검사한다.
    """
    monkeypatch.setattr(guide_engine, "_PROGRESS_POLL_SECONDS", 0.01)
    patch_claude(SlowClaude(step_seconds=0.08))

    seen = []

    def on_progress(phase, detail, completed, total):
        seen.append((phase, detail, completed, total))

    result = await generate_design_from_guide(
        spec_content=SPEC,
        project_id="designs",
        output_dir=tmp_path,
        progress_callback=on_progress,
    )
    assert result["status"] == "completed"

    # 2단계가 도는 도중의 보고(completed==1)에서 화면 목록이 실제로 늘어나야 한다.
    mid = [d for phase, d, completed, _ in seen if phase == "detail" and completed == 1]
    counts = [len(d["screens_done"]) for d in mid if isinstance(d, dict)]
    assert counts, "2단계 진행 중 보고가 한 건도 없다"
    assert max(counts) > min(counts), f"화면이 생겨도 보고가 그대로다: {counts}"
    assert any(d.get("screens_total") == 2 for d in mid)
    assert all(d.get("label") for d in mid), "표시할 단계 문구가 없다"


@pytest.mark.asyncio
async def test_progress_detail_tracks_concept_artifacts(tmp_path, patch_claude, monkeypatch):
    """1단계 보고는 STYLEBOOK/plan.json 생성 여부를 단계로 구분해야 한다."""
    monkeypatch.setattr(guide_engine, "_PROGRESS_POLL_SECONDS", 0.01)
    patch_claude(FakeClaude())

    seen = []

    def on_progress(phase, detail, completed, total):
        seen.append((phase, detail, completed))

    await generate_design_from_guide(
        spec_content=SPEC,
        project_id="designs",
        output_dir=tmp_path,
        progress_callback=on_progress,
    )

    first = next(d for phase, d, c in seen if phase == "concept" and c == 0)
    assert first["step"] == 0
    assert first["stage"]
    assert first["label"].startswith("1/2")


@pytest.mark.asyncio
async def test_watcher_failure_does_not_break_generation(tmp_path, patch_claude, monkeypatch):
    """관찰 로직이 터져도 디자인 생성은 끝까지 가야 한다."""
    monkeypatch.setattr(guide_engine, "_PROGRESS_POLL_SECONDS", 0.01)

    def _boom(*args, **kwargs):
        raise RuntimeError("snapshot exploded")

    monkeypatch.setattr(guide_engine, "_detail_detail", _boom)
    patch_claude(SlowClaude(step_seconds=0.05))

    result = await generate_design_from_guide(
        spec_content=SPEC,
        project_id="designs",
        output_dir=tmp_path,
        progress_callback=lambda *a: None,
    )
    assert result["status"] == "completed"
    assert result["design_count"] == 2


@pytest.mark.asyncio
async def test_progress_callback_failure_does_not_break_generation(tmp_path, patch_claude):
    patch_claude(FakeClaude())

    def bad_callback(*args):
        raise RuntimeError("callback exploded")

    result = await generate_design_from_guide(
        spec_content=SPEC,
        project_id="designs",
        output_dir=tmp_path,
        progress_callback=bad_callback,
    )

    assert result["status"] == "completed"


# --------------------------------------------------------------------------
# 정량 상한의 단일 소스 (DESIGN_CODE_RULES.md)
#
# 규칙 본문은 예전엔 `_PHASE2_PROMPT` 문자열 안에 박혀 있었다. 같은 규칙을 티켓 실행
# 경로(`app/services/design_rules_service.py`)도 써야 해서 md로 옮겼고, 아래 테스트가
# "옮겼을 뿐 프롬프트 내용은 그대로"를 고정한다.
# --------------------------------------------------------------------------


def _rules_path() -> Path:
    return guide_engine._GUIDES_DIR / guide_engine._CODE_RULES_FILE


def test_phase2_prompt_embeds_the_shared_rules_file_verbatim():
    body = guide_engine.load_design_code_rules(_rules_path())
    prompt = guide_engine._phase2_prompt()

    assert guide_engine._CODE_RULES_PLACEHOLDER not in prompt, "자리표시자가 치환되지 않았다"
    assert body in prompt, "md 본문이 프롬프트에 원문 그대로 들어가야 한다"
    assert len(body) > 3000, "본문이 비정상적으로 짧다 — 잘못 잘렸을 가능성"


def test_phase2_prompt_keeps_all_eleven_caps_and_the_grep_selfcheck():
    """이동 과정에서 항목이 유실되지 않았는지 + 엔진 전용 자가검증은 남았는지."""
    prompt = guide_engine._phase2_prompt()

    # 11개 항목의 고유 키워드 (#149·#150·#153이 쌓은 것)
    for marker in (
        "letter-spacing",       # 1 자간
        "HSL 채도 ≤ 12%",       # 2 배경 채도
        "HSL 채도 ≤ 60%",       # 3 accent 채도
        "그라데이션",            # 4
        "text-transform: uppercase",  # 5
        "border-radius",        # 6
        "-webkit-text-stroke",  # 7 합성 볼드
        "padding-inline",       # 8 패딩·간격
        "text-wrap",            # 9 줄바꿈
        "word-break: keep-all",  # 10 한글·라틴 폰트 위생
        "minmax(0, 1fr)",       # 11 자주 새는 구현
    ):
        assert marker in prompt, f"정량 상한 항목이 사라졌다: {marker}"

    for n in range(1, 12):
        assert f"\n{n}. **" in prompt, f"{n}번 항목 번호가 사라졌다"

    # grep 자가검증은 `out/*.css` 대상이라 **엔진 전용**. md로 옮기지 않고 남겨야 한다.
    assert "## 마무리 전 자가검증" in prompt
    assert 'grep -oE "letter-spacing:[^;]+" *.css' in prompt


def test_editor_comment_block_is_stripped_from_the_prompt():
    """md 선두의 편집자용 HTML 주석은 모델에게 보내지 않는다(토큰 낭비)."""
    raw = _rules_path().read_text(encoding="utf-8")
    assert raw.lstrip().startswith("<!--"), "테스트 전제: md는 주석 헤더로 시작한다"

    body = guide_engine.load_design_code_rules(_rules_path())
    assert "single source" not in body
    assert not body.lstrip().startswith("<!--")
    assert body.lstrip().startswith("1. **자간")


@pytest.mark.asyncio
async def test_missing_rules_file_fails_loudly(tmp_path, patch_claude, monkeypatch):
    """규칙 파일이 없으면 조용히 규칙 없는 프롬프트로 돌지 않고 실패한다."""
    guides = tmp_path / "guides_only"
    guides.mkdir()
    for name in guide_engine._GUIDE_FILES:
        (guides / name).write_text("x", encoding="utf-8")
    # DESIGN_CODE_RULES.md 는 일부러 만들지 않는다
    monkeypatch.setenv("DESIGN_GUIDE_DIR", str(guides))
    patch_claude(FakeClaude())

    result = await generate_design_from_guide(
        spec_content=SPEC, project_id="designs", output_dir=tmp_path
    )

    assert result["status"] == "failed"
    assert "디자인 규칙 파일" in result["error"]
