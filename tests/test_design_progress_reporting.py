"""_run_design_forge → 엔진 → .design_progress.json 전 구간 통합 검사.

콜백 시그니처(screen_name → phase)가 바뀐 seam이라 여기서 실제로 붙는지 본다.
"""
import json
from pathlib import Path

import pytest

from app.api import spec_gen
from app.design_guide import engine as guide_engine

SPEC = "# 테스트앱\n\n# 핵심기능\n\n## 메인\n## 상세\n"
PLAN = {"title": "테스트앱", "screens": [
    {"name": "메인", "role": "landing", "file": "main.html"},
    {"name": "상세", "role": "functional", "file": "detail.html"},
]}


@pytest.mark.asyncio
async def test_progress_file_is_written_during_generation(tmp_path, monkeypatch):
    monkeypatch.setattr(guide_engine, "_PROGRESS_POLL_SECONDS", 0.01)

    async def _no_key():
        return None
    monkeypatch.setattr(guide_engine, "_resolve_openai_key", _no_key)

    spec_dir = tmp_path
    (spec_dir / "spec_summary.md").write_text(SPEC, encoding="utf-8")
    (spec_dir / ".design_requesting").touch()

    snapshots = []

    def fake_claude(*, phase_name, prompt, cwd, timeout_seconds, **kw):
        import time
        from types import SimpleNamespace
        work = Path(cwd)
        if phase_name == "design_guide_concept":
            time.sleep(0.05)
            (work / "STYLEBOOK.md").write_text("# SB", encoding="utf-8")
            time.sleep(0.05)
            (work / "plan.json").write_text(json.dumps(PLAN), encoding="utf-8")
        else:
            out = work / "out"; out.mkdir(exist_ok=True)
            plan = json.loads((work / "plan.json").read_text(encoding="utf-8"))
            for s in plan["screens"]:
                time.sleep(0.08)
                (out / s["file"]).write_text("<html></html>", encoding="utf-8")
                # 프론트가 폴링으로 읽는 바로 그 파일을 그 순간 그대로 캡처한다
                # 이 순간 프론트가 읽는 파일을 그대로 캡처한다
                p = spec_dir / ".design_progress.json"
                if p.is_file():
                    try:
                        snapshots.append(json.loads(p.read_text(encoding="utf-8")))
                    except Exception:
                        pass
            (out / "shared.css").write_text(":root{}", encoding="utf-8")
        return SimpleNamespace(status="success", output_text="ok",
                               raw_output_text="ok", failure_reason=None)

    monkeypatch.setattr(guide_engine, "run_claude_print_phase_sync", fake_claude)

    await spec_gen._run_design_forge(str(spec_dir), None)

    assert (spec_dir / "designs" / "main.html").is_file()
    assert snapshots, "생성 도중 진행 파일이 한 번도 안 쓰였다"

    percents = [s["percent"] for s in snapshots]
    # 화면이 늘수록 진행률과 화면 목록이 함께 자라야 한다.
    assert percents == sorted(percents)
    assert all("label" in s and "stage" in s for s in snapshots)
