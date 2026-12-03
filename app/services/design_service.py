"""Design Generation Service - 기획서 → 디자인 생성 오케스트레이션"""

import asyncio
import json
import logging
from pathlib import Path
from typing import Optional

from sqlalchemy import select

from app.models import async_session_maker, DesignGeneration
from app.models.project import get_kst_now

logger = logging.getLogger(__name__)

DESIGN_OUTPUTS_DIR = Path("design_outputs")
DESIGN_OUTPUTS_DIR.mkdir(exist_ok=True)


class DesignService:
    """디자인 생성 서비스"""

    async def generate(
        self,
        spec_content: str,
        design_prompt: Optional[str] = None,
        spec_generation_id: Optional[int] = None,
        project_id: Optional[int] = None,
    ) -> DesignGeneration:
        """기획서에서 디자인 생성"""
        # Create record
        async with async_session_maker() as db:
            design_gen = DesignGeneration(
                spec_generation_id=spec_generation_id,
                project_id=project_id,
                spec_content=spec_content,
                design_prompt=design_prompt,
                status="generating",
                created_time=get_kst_now(),
                updated_time=get_kst_now(),
            )
            db.add(design_gen)
            await db.commit()
            await db.refresh(design_gen)
            gen_id = design_gen.id

        try:
            from app.design_forge import generate_design

            # Output directory
            output_dir = DESIGN_OUTPUTS_DIR / f"design_{gen_id}"
            output_dir.mkdir(parents=True, exist_ok=True)

            # Progress tracking
            async def on_progress(screen_name, design, completed, total):
                logger.info(f"Design progress: {completed}/{total} - {screen_name}")

            bundle = await generate_design(
                spec_text=spec_content,
                design_prompt=design_prompt,
                output_dir=str(output_dir),
                project_id=str(gen_id),
                progress_callback=on_progress,
            )

            # Update DB
            async with async_session_maker() as db:
                result = await db.execute(
                    select(DesignGeneration).where(DesignGeneration.id == gen_id)
                )
                design_gen = result.scalar_one()
                design_gen.status = "completed"
                design_gen.design_count = len(bundle.designs) if bundle else 0
                design_gen.output_dir = str(output_dir)
                design_gen.updated_time = get_kst_now()
                await db.commit()
                await db.refresh(design_gen)
                return design_gen

        except Exception as e:
            logger.error(f"Design generation failed: {e}")
            async with async_session_maker() as db:
                result = await db.execute(
                    select(DesignGeneration).where(DesignGeneration.id == gen_id)
                )
                design_gen = result.scalar_one()
                design_gen.status = "failed"
                design_gen.failure_reason = str(e)
                design_gen.updated_time = get_kst_now()
                await db.commit()
                await db.refresh(design_gen)
                return design_gen

    async def get_design(self, design_id: int) -> Optional[DesignGeneration]:
        """디자인 생성 조회"""
        async with async_session_maker() as db:
            result = await db.execute(
                select(DesignGeneration).where(DesignGeneration.id == design_id)
            )
            return result.scalar_one_or_none()

    async def list_designs(self, project_id: Optional[int] = None) -> list:
        """디자인 생성 목록"""
        async with async_session_maker() as db:
            query = select(DesignGeneration).order_by(DesignGeneration.created_time.desc())
            if project_id:
                query = query.where(DesignGeneration.project_id == project_id)
            result = await db.execute(query)
            return result.scalars().all()


design_service = DesignService()
