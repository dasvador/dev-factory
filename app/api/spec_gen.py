"""Spec Generation API Router - 원본 routes.py 통합"""

import json
import logging
import mimetypes
import os
import re
import shutil
from pathlib import Path
from datetime import datetime
from typing import Optional, List

from fastapi import APIRouter, BackgroundTasks, HTTPException
from fastapi.responses import FileResponse
from pydantic import BaseModel

from app.design_guide.layout import intended_width_px
from app.services.spec_gen_service import spec_gen_service, SpecGenerator, SPEC_OUTPUTS_DIR

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/api/spec-gen", tags=["spec-gen"])

# Singleton generator (for file-based operations)
_generator: Optional[SpecGenerator] = None

# `mimetypes`의 기본 표는 OS의 mime.types에 의존해서, 환경에 따라 최신 이미지 포맷을
# 모른다(실측: alpha에서 .webp → None → application/octet-stream). 디자인 엔진은
# gpt-image 산출물을 webp로 저장하므로 여기에 해당한다.
# 지금은 서버가 `X-Content-Type-Options: nosniff`를 보내지 않아 브라우저가 스니핑으로
# 렌더하지만, 그 헤더가 추가되는 순간 미리보기 이미지가 전부 깨진다. OS 표에 기대지
# 않도록 명시 등록한다.
_EXTRA_MIME_TYPES = {
    ".webp": "image/webp",
    ".avif": "image/avif",
    ".svg": "image/svg+xml",
    ".ico": "image/x-icon",
}


def _guess_mime(path: Path) -> str:
    """확장자로 MIME을 추론하고, OS 표에 없으면 위 표로 보완합니다."""
    mime_type, _ = mimetypes.guess_type(str(path))
    if mime_type:
        return mime_type
    return _EXTRA_MIME_TYPES.get(path.suffix.lower(), "application/octet-stream")


def get_generator() -> SpecGenerator:
    global _generator
    if _generator is None:
        _generator = SpecGenerator()
    return _generator


# ========== Pydantic Models ==========

class IdeaRequest(BaseModel):
    idea: str


class DesignFileInfo(BaseModel):
    name: str
    url: str


class SpecGenResponse(BaseModel):
    id: int
    idea_text: str
    service_name: Optional[str] = None
    spec_summary: Optional[str] = None
    dev_summary: Optional[str] = None
    review_summary: Optional[str] = None
    output_dir: Optional[str] = None
    status: str
    failure_reason: Optional[str] = None
    project_id: Optional[int] = None
    design_files: List[DesignFileInfo] = []
    design_status: Optional[str] = None  # None, "requesting", "failed", "done"
    # 생성 중일 때만 채워지는 실시간 진행 상황 (.design_progress.json).
    # 프론트가 "디자인 생성 중..." 대신 지금 뭘 하고 있는지 보여주는 데 쓴다.
    design_progress: Optional[dict] = None
    # 산출물이 shared.css에 선언한 레이아웃 폭(px). 미리보기 iframe 폭으로 쓴다.
    # 레거시 Stitch 산출물은 shared.css가 없어 None → 프론트가 기존 휴리스틱으로 폴백.
    design_layout_width: Optional[int] = None

    class Config:
        from_attributes = True

    @classmethod
    def from_spec(cls, spec, spec_id: Optional[int] = None):
        sid = spec_id or spec.id
        data = {
            "id": spec.id,
            "idea_text": spec.idea_text,
            "service_name": spec.service_name,
            "spec_summary": spec.spec_summary,
            "dev_summary": spec.dev_summary,
            "review_summary": spec.review_summary,
            "output_dir": spec.output_dir,
            "status": spec.status,
            "failure_reason": spec.failure_reason,
            "project_id": getattr(spec, 'project_id', None),
            "design_files": [],
            "design_status": None,
            "design_progress": None,
            "design_layout_width": None,
        }
        if spec.output_dir:
            spec_dir = Path(spec.output_dir)
            # Design status
            if (spec_dir / ".design_requesting").exists():
                data["design_status"] = "requesting"
                data["design_progress"] = _read_design_progress(spec_dir)
            elif (spec_dir / ".design_failed").exists():
                data["design_status"] = "failed"

            # Design files (root level only, no duplicates from subdirs)
            designs_dir = spec_dir / "designs"
            if designs_dir.exists():
                files = []
                for f in sorted(designs_dir.glob("*.html")):
                    files.append(DesignFileInfo(
                        name=f.stem,
                        url=f"/api/spec-gen/specs/{sid}/designs/{f.name}"
                    ))
                if files:
                    data["design_files"] = files
                    data["design_status"] = "done"

                # 미리보기 폭: 산출물이 스스로 선언한 값을 읽는다 (추측 금지).
                # 실패해도 목록 API가 죽으면 안 되므로 전부 삼키고 None으로 둔다.
                shared_css = designs_dir / "shared.css"
                if shared_css.is_file():
                    try:
                        data["design_layout_width"] = intended_width_px(
                            shared_css.read_text(encoding="utf-8")
                        )
                    except Exception:
                        logger.warning(
                            "shared.css 폭 계산 실패 (미리보기는 폴백 사용)", exc_info=True
                        )
        return cls(**data)


class RefineRequest(BaseModel):
    prompt: str


class UpdateSpecRequest(BaseModel):
    spec_summary: str


class CreateProjectRequest(BaseModel):
    project_type: str = "web"
    project_name: Optional[str] = None
    # what the project is built with (app/core/stacks.py) — as on the settings page's create form:
    # nextjs / ts_spa_api, and web_screens=false for API only. None = Next.js (the old behaviour).
    stack: Optional[str] = None
    web_screens: bool = True


# ========== DB-tracked endpoints ==========

@router.post("/generate", response_model=SpecGenResponse)
async def generate_spec(req: IdeaRequest):
    """아이디어에서 기획서 생성"""
    spec_gen = await spec_gen_service.generate_spec(req.idea)
    return spec_gen


@router.post("/{spec_id}/generate-dev", response_model=SpecGenResponse)
async def generate_dev_summary(spec_id: int):
    """기획서에서 개발문서 생성"""
    try:
        spec_gen = await spec_gen_service.generate_dev_summary(spec_id)
        return spec_gen
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e))


@router.post("/{spec_id}/generate-review", response_model=SpecGenResponse)
async def generate_review(spec_id: int):
    """종합 검토서 생성"""
    try:
        spec_gen = await spec_gen_service.generate_review(spec_id)
        return spec_gen
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e))


@router.post("/{spec_id}/refine-spec", response_model=SpecGenResponse)
async def refine_spec(spec_id: int, req: RefineRequest):
    """사용자 프롬프트로 기획서 수정"""
    try:
        spec_gen = await spec_gen_service.refine_spec(spec_id, req.prompt)
        return spec_gen
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e))


@router.post("/{spec_id}/refine-review", response_model=SpecGenResponse)
async def refine_review(spec_id: int, req: RefineRequest):
    """종합검토 수정"""
    try:
        spec_gen = await spec_gen_service.refine_review(spec_id, req.prompt)
        return spec_gen
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e))


@router.put("/{spec_id}/update-spec", response_model=SpecGenResponse)
async def update_spec(spec_id: int, req: UpdateSpecRequest):
    """기획서 직접 편집"""
    try:
        spec_gen = await spec_gen_service.update_spec(spec_id, req.spec_summary)
        return spec_gen
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e))


# ========== Query endpoints ==========

@router.get("/specs", response_model=list[SpecGenResponse])
async def list_specs(status: Optional[str] = None):
    """기획 목록 조회"""
    specs = await spec_gen_service.list_specs(status)
    return [SpecGenResponse.from_spec(s) for s in specs]


@router.get("/specs/{spec_id}", response_model=SpecGenResponse)
async def get_spec(spec_id: int):
    """기획 상세 조회"""
    spec = await spec_gen_service.get_spec(spec_id)
    if not spec:
        raise HTTPException(status_code=404, detail="Spec not found")
    return SpecGenResponse.from_spec(spec)


@router.delete("/specs/{spec_id}")
async def delete_spec(spec_id: int):
    """기획 삭제"""
    deleted = await spec_gen_service.delete_spec(spec_id)
    if not deleted:
        raise HTTPException(status_code=404, detail="Spec not found")
    return {"success": True, "message": "기획서가 삭제되었습니다."}


# ========== File download endpoints ==========

@router.get("/specs/{spec_id}/download/spec-summary")
async def download_spec_summary(spec_id: int):
    """기획서 다운로드"""
    spec = await spec_gen_service.get_spec(spec_id)
    if not spec or not spec.output_dir:
        raise HTTPException(status_code=404, detail="Spec not found")

    file_path = Path(spec.output_dir) / "spec_summary.md"
    if not file_path.exists():
        raise HTTPException(status_code=404, detail="기획서 파일을 찾을 수 없습니다.")

    return FileResponse(
        path=str(file_path),
        filename="spec_summary.md",
        media_type="text/markdown"
    )


@router.get("/specs/{spec_id}/download/dev-summary")
async def download_dev_summary(spec_id: int):
    """개발문서 다운로드"""
    spec = await spec_gen_service.get_spec(spec_id)
    if not spec or not spec.output_dir:
        raise HTTPException(status_code=404, detail="Spec not found")

    file_path = Path(spec.output_dir) / "dev_summary.md"
    if not file_path.exists():
        raise HTTPException(status_code=404, detail="개발문서 파일을 찾을 수 없습니다.")

    return FileResponse(
        path=str(file_path),
        filename="dev_summary.md",
        media_type="text/markdown"
    )


@router.get("/specs/{spec_id}/download/api-spec")
async def download_api_spec(spec_id: int):
    """API 명세 OpenAPI YAML 다운로드"""
    import yaml

    spec = await spec_gen_service.get_spec(spec_id)
    if not spec or not spec.output_dir:
        raise HTTPException(status_code=404, detail="Spec not found")

    spec_dir = Path(spec.output_dir)
    dev_summary_path = spec_dir / "dev_summary.md"

    if not dev_summary_path.exists():
        raise HTTPException(status_code=404, detail="개발 스펙을 찾을 수 없습니다.")

    content = dev_summary_path.read_text(encoding="utf-8")

    api_match = re.search(r'## \d+\. API 명세\s*\n(.*)', content, re.DOTALL)
    if not api_match:
        raise HTTPException(status_code=404, detail="API 명세 섹션을 찾을 수 없습니다.")

    api_section = api_match.group(1)

    title_match = re.search(r'^# (.+)$', content, re.MULTILINE)
    title = title_match.group(1) if title_match else "API"

    openapi_spec = {
        "openapi": "3.1.0",
        "info": {"title": title, "version": "1.0.0"},
        "servers": [{"url": "http://localhost:8080", "description": "Development server"}],
        "paths": {},
        "components": {"schemas": {}}
    }

    blocks = re.split(r'\n(?=#### `)', api_section)
    for block in blocks:
        if not block.strip():
            continue
        header_match = re.match(r'#{0,4}\s*`(GET|POST|PUT|DELETE|PATCH)`\s+(\S+)\s*\n(.*)$', block, re.DOTALL)
        if not header_match:
            continue
        method = header_match.group(1).lower()
        path = header_match.group(2).strip()
        openapi_path = re.sub(r':(\w+)', r'{\1}', path)
        if openapi_path not in openapi_spec["paths"]:
            openapi_spec["paths"][openapi_path] = {}

        lines = header_match.group(3).strip().split('\n')
        summary = ""
        for line in lines:
            line = line.strip()
            if line and not line.startswith('*') and not line.startswith('|') and not line.startswith('-'):
                summary = line
                break

        openapi_spec["paths"][openapi_path][method] = {
            "summary": summary,
            "responses": {"200": {"description": "Success"}}
        }

    yaml_content = yaml.dump(openapi_spec, allow_unicode=True, sort_keys=False, default_flow_style=False)
    output_path = spec_dir / "api_spec.yaml"
    output_path.write_text(yaml_content, encoding="utf-8")

    return FileResponse(
        path=str(output_path),
        filename="api_spec.yaml",
        media_type="application/x-yaml"
    )


@router.get("/specs/{spec_id}/download/data-model")
async def download_data_model(spec_id: int):
    """데이터 모델 MySQL Workbench ERD (.mwb) 다운로드"""
    from app.services.mwb_generator import generate_mwb_file, korean_to_english_project_name

    spec = await spec_gen_service.get_spec(spec_id)
    if not spec or not spec.output_dir:
        raise HTTPException(status_code=404, detail="Spec not found")

    spec_dir = Path(spec.output_dir)
    dev_summary_path = spec_dir / "dev_summary.md"

    if not dev_summary_path.exists():
        raise HTTPException(status_code=404, detail="개발 스펙을 찾을 수 없습니다.")

    content = dev_summary_path.read_text(encoding="utf-8")
    project_name = korean_to_english_project_name(spec_dir.name)

    output_path = spec_dir / f"{project_name}_erd.mwb"
    success = generate_mwb_file(content, output_path, project_name)

    if not success:
        raise HTTPException(status_code=404, detail="데이터 모델 섹션을 찾을 수 없습니다.")

    return FileResponse(
        path=str(output_path),
        filename=f"{project_name}_erd.mwb",
        media_type="application/octet-stream"
    )


# ========== Design endpoints ==========

@router.get("/specs/{spec_id}/designs/{file_path:path}")
async def get_design_file(spec_id: int, file_path: str):
    """디자인 HTML 파일 반환"""
    spec = await spec_gen_service.get_spec(spec_id)
    if not spec or not spec.output_dir:
        raise HTTPException(status_code=404, detail="Spec not found")

    designs_dir = Path(spec.output_dir) / "designs"
    target_file = designs_dir / file_path

    if not target_file.exists() or not target_file.is_file():
        raise HTTPException(status_code=404, detail="파일을 찾을 수 없습니다.")

    try:
        target_file.resolve().relative_to(designs_dir.resolve())
    except ValueError:
        raise HTTPException(status_code=403, detail="접근이 거부되었습니다.")

    # 확장자별 MIME 추론이 필요하다: shared.css를 text/html로 내보내면 브라우저가
    # 스타일시트 적용을 거부해 미리보기에서 CSS가 통째로 무시된다.
    #
    # no-cache: 디자인 파일은 고정 URL(`/designs/shared.css`·`main.html`)로 서빙되는데,
    # 디자인을 재생성하면 같은 URL에 다른 내용이 덮인다. 각 생성이 클래스 이름을 새로
    # 짓기 때문에(예: `theme-dark`→`ground-dark`), 브라우저가 구 버전 shared.css를
    # 캐시로 물고 신 버전 HTML과 섞으면 테마 변수가 정의되지 않아 배경이 라이트로
    # 폴백되고 그리드 클래스가 안 맞아 레이아웃이 통째로 깨진다. no-cache로 매번
    # 재검증하게 해 구/신 버전이 섞이지 않도록 한다.
    return FileResponse(
        target_file,
        media_type=_guess_mime(target_file),
        headers={"Cache-Control": "no-cache"},
    )


@router.post("/{spec_id}/request-ui-design")
async def request_ui_design(spec_id: int, background_tasks: BackgroundTasks):
    """UI 디자인 생성 요청"""
    spec = await spec_gen_service.get_spec(spec_id)
    if not spec or not spec.output_dir:
        raise HTTPException(status_code=404, detail="Spec not found")

    spec_dir = Path(spec.output_dir)
    spec_summary_file = spec_dir / "spec_summary.md"
    if not spec_summary_file.exists():
        raise HTTPException(status_code=400, detail="spec_summary.md 파일이 없습니다.")

    requesting_marker = spec_dir / ".design_requesting"
    if requesting_marker.exists():
        raise HTTPException(status_code=400, detail="이미 UI 디자인 생성 요청 중입니다.")

    requesting_marker.touch()
    (spec_dir / ".design_failed").unlink(missing_ok=True)

    design_prompt = None
    design_prompt_file = spec_dir / ".design_prompt"
    if design_prompt_file.exists():
        design_prompt = design_prompt_file.read_text(encoding="utf-8").strip() or None

    background_tasks.add_task(_run_design_forge, spec.output_dir, design_prompt)

    return {"status": "requesting", "message": "UI 디자인 생성 요청이 접수되었습니다."}


def _design_percent(phase, detail, completed: int, total: int) -> int:
    """진행률(%)을 계산합니다.

    단계 수(2)만으로는 눈금이 0/50/100뿐이라 30분짜리 작업이 멈춘 것처럼 보인다.
    2단계는 화면 하나가 생길 때마다 올라가도록 화면 개수로 세분한다.
    """
    if total and completed >= total:
        return 100

    d = detail if isinstance(detail, dict) else {}
    if phase == "concept":
        if completed >= 1:
            return 35
        return {0: 10, 1: 25, 2: 32}.get(d.get("step", 0), 10)

    screens_total = d.get("screens_total") or 0
    if screens_total:
        done = len(d.get("screens_done") or [])
        return min(95, 35 + round(60 * done / screens_total))
    return 40


def _read_design_progress(spec_dir: Path) -> Optional[dict]:
    """`.design_progress.json`을 읽습니다 (없거나 깨졌으면 None)."""
    progress_file = spec_dir / ".design_progress.json"
    if not progress_file.is_file():
        return None
    try:
        data = json.loads(progress_file.read_text(encoding="utf-8"))
    except Exception:
        return None
    return data if isinstance(data, dict) else None


def recover_stuck_designs() -> int:
    """서버 재시작 시 고아가 된 디자인 생성 마커를 정리합니다.

    디자인 생성(`_run_design_forge`)은 서버 프로세스 안의 백그라운드 태스크라,
    재시작하면 진행 중이던 생성이 프로세스와 함께 죽는다. 그런데 진행 상태는
    DB가 아니라 `.design_requesting` **파일 마커**로 남으므로, 죽은 뒤에도 마커가
    남아 UI가 영구히 "생성 중"으로 표시된다(티켓과 달리 상태 복구가 없었다).

    startup 시점에 남아 있는 `.design_requesting`은 정의상 전부 고아다(생성을
    돌리던 프로세스가 방금 재시작됐으므로). 실패 마커로 전환해 UI가 "실패 —
    재생성" 상태로 풀리게 한다(정상 실패 처리와 동일한 마커 규약).
    """
    recovered = 0
    try:
        if not SPEC_OUTPUTS_DIR.exists():
            return 0
        for marker in SPEC_OUTPUTS_DIR.glob("*/.design_requesting"):
            spec_dir = marker.parent
            try:
                marker.unlink(missing_ok=True)
                (spec_dir / ".design_progress.json").unlink(missing_ok=True)
                (spec_dir / ".design_failed").touch()
                (spec_dir / ".design_error.txt").write_text(
                    "서버 재시작으로 디자인 생성이 중단되었습니다. 다시 생성해주세요.",
                    encoding="utf-8",
                )
                recovered += 1
                logger.info("고아 디자인 생성 마커 복구(→실패): %s", spec_dir.name)
            except Exception:
                logger.warning("디자인 마커 복구 실패: %s", spec_dir, exc_info=True)
    except Exception:
        logger.warning("recover_stuck_designs 실패", exc_info=True)
    return recovered


async def _run_design_forge(output_dir: str, design_prompt: str = None):
    """design-forge 라이브러리로 UI 디자인 생성 (백그라운드)"""
    spec_dir = Path(output_dir)
    requesting_marker = spec_dir / ".design_requesting"
    failed_marker = spec_dir / ".design_failed"
    progress_file = spec_dir / ".design_progress.json"

    try:
        # 디자인 엔진 선택: guide(기본) = 디자이너 가이드 md 기반, stitch = 기존 Google Stitch MCP.
        # 두 함수는 시그니처·반환 계약이 동일하므로 호출부는 아래 한 곳만 분기하면 된다.
        # guide 경로는 app.design_forge를 import하지 않는다 — 그 패키지는 mcp(3.10+)와
        # gcloud 세팅에 묶여 있고, 그 의존성을 끊는 것이 이 엔진의 목적이다.
        engine = os.getenv("DESIGN_ENGINE", "guide").strip().lower()
        if engine == "stitch":
            from app.design_forge import generate_design as _generate
        else:
            from app.design_guide import generate_design_from_guide as _generate
        logger.info(f"Design engine: {engine}")

        spec_text = (spec_dir / "spec_summary.md").read_text(encoding="utf-8")
        design_output_dir = spec_dir / "designs"
        if design_output_dir.exists():
            shutil.rmtree(design_output_dir)

        def on_progress(phase, detail, completed, total):
            """진행 상황을 파일로 남긴다 — 프론트가 5초 폴링으로 읽어 표시한다.

            guide 엔진은 ``detail``에 지금 무엇을 하고 있는지(단계 문구, 생성된 화면
            목록, 경과 시간)를 담아 보낸다. Stitch 엔진은 이 자리에 design 객체를
            넘기므로 dict가 아니면 그냥 무시한다.
            """
            payload = {
                "phase": phase,
                "completed": completed,
                "total": total,
                "percent": _design_percent(phase, detail, completed, total),
                "updated_at": datetime.now().isoformat(),
            }
            if isinstance(detail, dict):
                for key in ("label", "stage", "title", "screens_done", "screens_total", "elapsed_seconds"):
                    if detail.get(key) is not None:
                        payload[key] = detail[key]
            try:
                progress_file.write_text(
                    json.dumps(payload, ensure_ascii=False), encoding="utf-8"
                )
            except Exception:
                logger.warning("진행 상황 기록 실패 (생성은 계속)", exc_info=True)

        logger.info(f"Starting design generation for {output_dir}")
        project_id = "designs"
        result = await _generate(
            spec_content=spec_text,
            project_id=project_id,
            output_dir=spec_dir,
            design_prompt=design_prompt,
            progress_callback=on_progress,
        )
        logger.info(f"Design generation result: {result}")

        # Check if generation failed
        if result.get("status") != "completed":
            error_msg = result.get("error", "Unknown error")
            logger.error(f"Design generation failed: {error_msg}")
            requesting_marker.unlink(missing_ok=True)
            failed_marker.touch()
            # Write error detail for frontend
            (spec_dir / ".design_error.txt").write_text(error_msg, encoding="utf-8")
            progress_file.unlink(missing_ok=True)
            return

        # generate_design exports to output_dir/project_id = spec_dir/designs
        # Also collect HTML files from subdirectories into designs/ root for frontend
        designs_dir = spec_dir / "designs"
        if designs_dir.exists():
            # Move any .html files from nested dirs to designs/ root
            for html_file in designs_dir.rglob("*.html"):
                if html_file.parent != designs_dir:
                    target = designs_dir / html_file.name
                    if not target.exists():
                        shutil.copy2(html_file, target)
            # Also copy .png files for preview
            for png_file in designs_dir.rglob("*.png"):
                if png_file.parent != designs_dir:
                    target = designs_dir / png_file.name
                    if not target.exists():
                        shutil.copy2(png_file, target)
            logger.info(f"Design files organized in {designs_dir}")
        else:
            logger.error(f"designs/ directory not found after generation at {designs_dir}")
            requesting_marker.unlink(missing_ok=True)
            failed_marker.touch()
            progress_file.unlink(missing_ok=True)
            return

        requesting_marker.unlink(missing_ok=True)
        failed_marker.unlink(missing_ok=True)
        progress_file.unlink(missing_ok=True)
        logger.info(f"Design generation completed for {output_dir}")

    except Exception as e:
        logger.exception(f"Design-forge error: {e}")
        requesting_marker.unlink(missing_ok=True)
        failed_marker.touch()
        progress_file.unlink(missing_ok=True)


@router.put("/{spec_id}/design-prompt")
async def save_design_prompt(spec_id: int, request: dict):
    """디자인 프롬프트 저장"""
    spec = await spec_gen_service.get_spec(spec_id)
    if not spec or not spec.output_dir:
        raise HTTPException(status_code=404, detail="Spec not found")

    design_prompt = request.get("design_prompt", "")
    (Path(spec.output_dir) / ".design_prompt").write_text(design_prompt, encoding="utf-8")

    return {"success": True, "message": "디자인 프롬프트가 저장되었습니다."}


# ========== Confirm & project creation ==========

@router.post("/{spec_id}/confirm-dev")
async def confirm_dev_spec(spec_id: int, req: CreateProjectRequest):
    """최종 컨펌: 프로젝트 생성 + 문서 업로드"""
    import httpx
    from app.services.mwb_generator import generate_mwb_file, generate_erd_md_file, korean_to_english_project_name

    spec = await spec_gen_service.get_spec(spec_id)
    if not spec or not spec.output_dir:
        raise HTTPException(status_code=404, detail="Spec not found")

    spec_dir = Path(spec.output_dir)
    spec_summary_file = spec_dir / "spec_summary.md"
    dev_summary_file = spec_dir / "dev_summary.md"

    if not spec_summary_file.exists():
        raise HTTPException(status_code=400, detail="기획서가 없습니다.")
    if not dev_summary_file.exists():
        raise HTTPException(status_code=400, detail="개발 스펙이 없습니다.")

    project_name = req.project_name
    if not project_name:
        spec_content = spec_summary_file.read_text(encoding="utf-8")
        title_match = re.search(r'^#\s+(.+)$', spec_content, re.MULTILINE)
        if title_match:
            project_name = title_match.group(1).strip().replace(' 기획서', '').replace('기획서', '')
        else:
            project_name = spec_dir.name.rsplit("_", 2)[0] if "_" in spec_dir.name else spec_dir.name

    # one project per spec: a second click (or a retry after a slow first one) would otherwise make a
    # second project, branch and opus ticket — the name retry below turns its 409 into "_2" (review)
    if getattr(spec, "project_id", None) or (spec_dir / ".project_created.json").exists():
        raise HTTPException(status_code=409, detail="이 기획서로 이미 프로젝트를 만들었습니다.")

    # refuse a combination that cannot be created BEFORE generating any file or touching GitHub
    from app.core import stacks
    from app.core.repo_defaults import template_for_stack
    try:
        project_type, stack = stacks.resolve_creation(req.project_type, req.stack, req.web_screens)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))

    try:
        content = dev_summary_file.read_text(encoding="utf-8")

        # Generate api_spec.yaml
        import yaml
        api_spec_path = spec_dir / "api_spec.yaml"
        if not api_spec_path.exists():
            api_match = re.search(r'## \d+\. API 명세\s*\n(.*)', content, re.DOTALL)
            if api_match:
                openapi_spec = {
                    "openapi": "3.1.0",
                    "info": {"title": project_name, "version": "1.0.0"},
                    "paths": {},
                }
                blocks = re.split(r'\n(?=#### `)', api_match.group(1))
                for block in blocks:
                    header = re.match(r'#{0,4}\s*`(GET|POST|PUT|DELETE|PATCH)`\s+(\S+)', block)
                    if header:
                        method = header.group(1).lower()
                        path = re.sub(r':(\w+)', r'{\1}', header.group(2).strip())
                        openapi_spec["paths"].setdefault(path, {})[method] = {"responses": {"200": {"description": "OK"}}}
                api_spec_path.write_text(yaml.dump(openapi_spec, allow_unicode=True, sort_keys=False), encoding="utf-8")

        # Generate MWB + ERD MD
        mwb_project_name = korean_to_english_project_name(spec_dir.name)
        mwb_path = spec_dir / f"{mwb_project_name}_erd.mwb"
        if not mwb_path.exists():
            generate_mwb_file(content, mwb_path, mwb_project_name)
        erd_md_path = spec_dir / f"{mwb_project_name}_erd.md"
        if not erd_md_path.exists():
            generate_erd_md_file(content, erd_md_path)

        # Upload to dev-factory project API
        external_api_url = "http://localhost:8888/api/projects/"
        file_data = []
        file_data.append(("documents", spec_summary_file.name, spec_summary_file.read_bytes(), "text/markdown"))
        if api_spec_path.exists():
            file_data.append(("documents", api_spec_path.name, api_spec_path.read_bytes(), "application/x-yaml"))
        if mwb_path.exists():
            file_data.append(("documents", mwb_path.name, mwb_path.read_bytes(), "application/octet-stream"))
        if erd_md_path.exists():
            file_data.append(("documents", erd_md_path.name, erd_md_path.read_bytes(), "text/markdown"))

        designs_dir = spec_dir / "designs"
        if designs_dir.exists():
            for fp in designs_dir.rglob("*"):
                if fp.is_file():
                    file_data.append(("documents", fp.name, fp.read_bytes(), _guess_mime(fp)))

        base_project_name = project_name
        async with httpx.AsyncClient(timeout=30.0) as client:
            for attempt in range(10):
                if attempt > 0:
                    project_name = f"{base_project_name}_{attempt + 1}"
                files = [(field, (name, content_bytes, mime)) for field, name, content_bytes, mime in file_data]
                data = {
                    "name": project_name,
                    "project_type": project_type,
                    "repository_url": template_for_stack(stack),
                    "auto_generate": "true",
                }
                if stack:
                    # the projects API re-derives type + stack from these (resolve_creation):
                    # API only travels as SPA + API without its web screens
                    data["stack"] = stacks.TS_SPA_API if stack == stacks.TS_API else stack
                    data["web_screens"] = "false" if stack == stacks.TS_API else "true"
                response = await client.post(external_api_url, data=data, files=files)
                if response.status_code in [200, 201]:
                    result = response.json()
                    project_id = result.get("id")
                    # Save project info
                    project_info = {"project_id": project_id, "project_name": project_name, "created_at": datetime.now().isoformat()}
                    (spec_dir / ".project_created.json").write_text(json.dumps(project_info, ensure_ascii=False, indent=2), encoding="utf-8")
                    # Update DB
                    from app.models import async_session_maker
                    from sqlalchemy import select
                    from app.models import SpecGeneration
                    async with async_session_maker() as db:
                        r = await db.execute(select(SpecGeneration).where(SpecGeneration.id == spec_id))
                        sg = r.scalar_one()
                        sg.project_id = project_id
                        await db.commit()

                    return {"success": True, "project_name": project_name, "project_id": project_id, "external_response": result}
                if response.status_code == 409:
                    continue
                raise HTTPException(status_code=response.status_code, detail=f"프로젝트 생성 API 오류: {response.text}")

            raise HTTPException(status_code=409, detail=f"프로젝트 이름 '{base_project_name}' 모두 중복")

    except httpx.RequestError as e:
        raise HTTPException(status_code=503, detail=f"외부 서비스 연결 실패: {str(e)}")
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Confirm dev spec failed: {e}")
        raise HTTPException(status_code=500, detail=f"최종 컨펌 실패: {str(e)}")
