"""Pipeline Service - 전체 파이프라인 오케스트레이션

아이디어 → 기획 → 디자인 → 프로젝트생성 → 티켓생성 → AI개발 → CI → 배포
"""

import asyncio
import logging
from typing import Optional

from sqlalchemy import select

from app.models import async_session_maker, Project, SpecGeneration, DesignGeneration
from app.models.project import get_kst_now

logger = logging.getLogger(__name__)


class PipelineStage:
    IDLE = "idle"
    SPEC = "spec"
    DESIGN = "design"
    DEV = "dev"
    TESTING = "testing"
    DEPLOYING = "deploying"
    DEPLOYED = "deployed"


class PipelineService:
    """통합 파이프라인 오케스트레이션"""

    async def update_project_stage(self, project_id: int, stage: str):
        """프로젝트 파이프라인 단계 업데이트"""
        async with async_session_maker() as db:
            result = await db.execute(
                select(Project).where(Project.id == project_id)
            )
            project = result.scalar_one_or_none()
            if project:
                project.pipeline_stage = stage
                project.updated_time = get_kst_now()
                await db.commit()
                logger.info(f"Project {project_id} pipeline stage: {stage}")

    async def run_full_pipeline(
        self,
        idea: str,
        project_type: str = "web",
        auto_design: bool = False,
    ) -> dict:
        """전체 파이프라인 실행 (아이디어 → 프로젝트 생성까지)

        Returns:
            dict with keys: spec_id, project_data, status, stages_completed
        """
        result = {
            "status": "running",
            "stages_completed": [],
            "errors": [],
        }

        try:
            # Stage 1: Spec Generation
            from app.services.spec_gen_service import spec_gen_service
            logger.info(f"Pipeline: Starting spec generation for idea: {idea[:50]}...")

            spec = await spec_gen_service.generate_spec(idea)
            if spec.status == "failed":
                result["status"] = "failed"
                result["errors"].append(f"Spec generation failed: {spec.failure_reason}")
                return result
            result["spec_id"] = spec.id
            result["stages_completed"].append("spec")

            # Stage 2: Dev Summary
            spec = await spec_gen_service.generate_dev_summary(spec.id)
            if spec.status == "failed":
                result["status"] = "failed"
                result["errors"].append(f"Dev summary failed: {spec.failure_reason}")
                return result
            result["stages_completed"].append("dev_summary")

            # Stage 3: Review
            spec = await spec_gen_service.generate_review(spec.id)
            result["stages_completed"].append("review")

            # Stage 4: Design (optional)
            if auto_design and spec.spec_summary:
                try:
                    from app.services.design_service import design_service
                    design = await design_service.generate(
                        spec_content=spec.spec_summary,
                        spec_generation_id=spec.id,
                    )
                    result["design_id"] = design.id
                    result["stages_completed"].append("design")
                except Exception as e:
                    logger.warning(f"Design generation failed (non-fatal): {e}")
                    result["errors"].append(f"Design (non-fatal): {e}")

            # Stage 5: Prepare project creation data
            project_data = await spec_gen_service.create_project_from_spec(
                spec.id, project_type
            )
            result["project_data"] = project_data
            result["stages_completed"].append("project_ready")

            result["status"] = "completed"
            logger.info(f"Pipeline completed: {result['stages_completed']}")

        except Exception as e:
            logger.error(f"Pipeline error: {e}")
            result["status"] = "failed"
            result["errors"].append(str(e))

        return result

    async def get_pipeline_status(self, project_id: int) -> dict:
        """프로젝트 파이프라인 현황 조회"""
        async with async_session_maker() as db:
            # Project
            proj_result = await db.execute(
                select(Project).where(Project.id == project_id)
            )
            project = proj_result.scalar_one_or_none()
            if not project:
                return {"error": "Project not found"}

            # Related specs
            spec_result = await db.execute(
                select(SpecGeneration).where(
                    SpecGeneration.project_id == project_id
                ).order_by(SpecGeneration.created_time.desc()).limit(1)
            )
            latest_spec = spec_result.scalar_one_or_none()

            # Related designs
            design_result = await db.execute(
                select(DesignGeneration).where(
                    DesignGeneration.project_id == project_id
                ).order_by(DesignGeneration.created_time.desc()).limit(1)
            )
            latest_design = design_result.scalar_one_or_none()

            return {
                "project_id": project_id,
                "project_name": project.name,
                "pipeline_stage": project.pipeline_stage,
                "latest_spec": {
                    "id": latest_spec.id,
                    "status": latest_spec.status,
                } if latest_spec else None,
                "latest_design": {
                    "id": latest_design.id,
                    "status": latest_design.status,
                    "design_count": latest_design.design_count,
                } if latest_design else None,
            }


pipeline_service = PipelineService()
