"""Spec Generation Service - spec_generator.py + mwb_generator.py 통합"""

import asyncio
import json
import logging
import re
import uuid
from datetime import datetime
from pathlib import Path
from typing import Optional

from sqlalchemy import select

from app.models import async_session_maker, SpecGeneration
from app.models.project import get_kst_now
from app.services.claude_pty_runtime import run_claude_print_phase

logger = logging.getLogger(__name__)

# Directories
SPEC_OUTPUTS_DIR = Path("spec_outputs")
SPEC_OUTPUTS_DIR.mkdir(exist_ok=True)


async def translate_to_english(text: str) -> str:
    """Translate Korean text to English using Claude CLI."""
    prompt = f"""Translate this Korean app idea to a short English folder name (2-4 words, lowercase, underscores).
Only output the folder name, nothing else.

Korean: {text}
English folder name:"""

    result = await run_claude_cli(prompt)
    result = result.strip().lower()
    result = re.sub(r'[^\w\s-]', '', result)
    result = re.sub(r'[\s-]+', '_', result)
    result = result.strip('_')

    return result if result else 'project'


def korean_to_english_name(text: str) -> str:
    """Sync wrapper - translate Korean to English folder name."""
    # 이미 영문이면 그대로 반환 (한글, 일본어 등 비-ASCII 문자 감지)
    if not re.search(r'[^\x00-\x7F]', text):
        result = re.sub(r'[^\w\s-]', '', text)
        result = re.sub(r'[\s-]+', '_', result)
        return result.strip('_').lower() or 'project'

    # 비동기 번역 실행
    import concurrent.futures
    try:
        loop = asyncio.get_event_loop()
        if loop.is_running():
            with concurrent.futures.ThreadPoolExecutor() as executor:
                future = executor.submit(asyncio.run, translate_to_english(text))
                return future.result()
        else:
            return loop.run_until_complete(translate_to_english(text))
    except RuntimeError:
        return asyncio.run(translate_to_english(text))


# ========== PROMPTS (원본 그대로) ==========

SPEC_PROMPT = """너는 시니어 PM이다.
앱 아이디어를 받아서 핵심 기능을 화면 단위로 정리한 스펙 문서를 작성한다.

각 기능은 하나의 화면으로 구성된다고 가정하고, ## 헤더로 구분하여 작성한다.

## 서비스 아이디어
{idea}

## MVP 기준 (엄격하게 적용)
- **2주 내 혼자 개발 가능한 수준**
- 없으면 앱이 안 돌아가는 기능만 포함
- 5~7개 화면 이내로 제한

## 제외해야 할 것 (엄격히)
- 통계, 차트, 대시보드, 그래프
- 검색, 필터, 정렬
- 소셜, 공유
- 이미지/파일 업로드
- 푸시 알림
- 설정 (필수 아니면 제외)
- 지도, GPS, 위치 추적

## 출력 형식 (Markdown)

```
# 서비스명

서비스 한줄 설명

# 핵심기능
1. 첫 번째 핵심 기능 설명
2. 두 번째 핵심 기능 설명
3. 세 번째 핵심 기능 설명

## 메인
서비스의 핵심 콘텐츠를 보여주는 메인 화면에 대한 설명

## 등록
새 항목을 등록하는 폼 화면에 대한 설명

## 상세
항목의 상세 정보를 보고 수정/삭제하는 화면에 대한 설명
```

## 작성 규칙
- # 핵심기능: 서비스의 핵심 기능을 번호 목록으로 작성 (5~7개)
- ## 섹션: 각 섹션이 하나의 화면을 나타냄
- 화면 설명은 1~2문장으로 해당 화면에서 할 수 있는 것을 구체적으로 작성
- 유사한 기능은 하나의 화면으로 통합 (예: 수정/삭제는 상세 화면에서 처리)

## 금지
- 이모지 금지
- MVP 초과 금지
- UI 컴포넌트, 레이아웃, 버튼 등 구체적 UI 요소 언급 금지
- 사용자 시나리오, 흐름, 단계 설명 금지
- 제목에 Blueprint, MVP, 기획서 등 용어 금지
- ## 섹션 제목에 "화면" 단어 사용 금지"""

DEV_SUMMARY_PROMPT = """당신은 시니어 소프트웨어 아키텍트입니다.
주어진 기획서를 바탕으로 개발 스펙 문서를 작성합니다.

**중요: 기획서에 명시된 기능만 구현하세요. 기획서에 없는 기능은 절대 추가하지 마세요.**

## 기획서
{spec}

## 절대 추가 금지 (기획서에 명시된 경우에만 포함)
- 회원가입/로그인 API (기획서에 "로그인", "회원가입" 명시된 경우에만)
- 통계/대시보드 API
- 이미지/파일 업로드 API
- 검색/필터/정렬 API
- 북마크/즐겨찾기 API
- 태그 API
- 히스토리/로그 API

## 작성 요구사항 (Markdown 형식)

### 1. 시스템 개요
- 시스템 목적 (한 줄)

### 2. 아키텍처 다이어그램
**Mermaid로 시스템 구조를 간단히 시각화**

```mermaid
flowchart LR
    A[Client] --> B[API Server]
    B --> C[(Database)]
```

### 3. 데이터 모델
각 테이블은 아래 형식으로 작성 (테이블명은 영문명(한글명) 형식):
- **테이블명 규칙: 반드시 단수형 사용** (user, post, order 등 - users, posts, orders 복수형 절대 금지)
- PK 컬럼명 규칙: 테이블명_id (예: user → user_id, post → post_id)
- 타입 규칙: ENUM은 INT로, Boolean은 TINYINT로 작성
- FK 규칙: 제약조건에 FK 표시하지 않음 (논리적 관계만 ERD에서 표현, 실제 DB에 FK 미생성)

#### `user(사용자)`

| 컬럼 | 타입 | 제약조건 | 설명 |
|------|------|----------|------|
| user_id | BIGINT | PK, AUTO_INCREMENT | 사용자 ID |
| email | VARCHAR(255) | UNIQUE, NOT NULL | 이메일 주소 |
| password | VARCHAR(255) | NOT NULL | 암호화된 비밀번호 |
| name | VARCHAR(100) | NOT NULL | 사용자 이름 |
| created_at | TIMESTAMP | DEFAULT NOW | 생성일시 |

---

#### `post(게시글)`

| 컬럼 | 타입 | 제약조건 | 설명 |
|------|------|----------|------|
| post_id | BIGINT | PK, AUTO_INCREMENT | 게시글 ID |
| user_id | BIGINT | NOT NULL | 작성자 ID |
| title | VARCHAR(200) | NOT NULL | 제목 |
| content | TEXT | NOT NULL | 내용 |
| created_at | TIMESTAMP | DEFAULT NOW | 생성일시 |

---

### 4. ERD (Entity Relationship Diagram)
데이터 모델의 테이블 간 관계를 Mermaid ERD로 시각화:
- **엔티티명(테이블명)은 반드시 단수형** (user, post 등 - 복수형 금지)
- 엔티티 속성 형식: `컬럼명 타입 [PK]` (컬럼명이 먼저 오도록, FK는 표시 안함)
- 관계 라벨에는 참조하는 컬럼명 표시 (논리적 관계)

```mermaid
erDiagram
    user {{
        user_id BIGINT PK
        email VARCHAR
        name VARCHAR
    }}
    post {{
        post_id BIGINT PK
        user_id BIGINT
        title VARCHAR
    }}
    user ||--o{{ post : "user_id"
```

### 5. API 명세
각 API는 아래 형식으로 작성 (자동화 및 협업용):

#### `POST` /api/users
사용자 생성

**Request Body**
| 필드 | 타입 | 필수 | 설명 |
|------|------|------|------|
| email | string | Y | 이메일 주소 |
| password | string | Y | 비밀번호 |
| name | string | Y | 사용자 이름 |

**Response** `201 Created`
| 필드 | 타입 | 설명 |
|------|------|------|
| id | integer | 사용자 ID |
| email | string | 이메일 주소 |
| name | string | 사용자 이름 |
| created_at | datetime | 생성일시 |

---

#### `GET` /api/users/:id
사용자 조회

**Response** `200 OK`
| 필드 | 타입 | 설명 |
|------|------|------|
| id | integer | 사용자 ID |
| email | string | 이메일 주소 |
| name | string | 사용자 이름 |
| created_at | datetime | 생성일시 |

---

## 출력 규칙
- **핵심만** 포함 (기술 스택, 구현 계획, 검토 포인트, 디렉토리 구조 등 불필요)
- **간결하게** 작성
- Mermaid 다이어그램 필수"""

REVIEW_PROMPT = """당신은 시니어 비즈니스 컨설턴트이자 기술 감수자입니다.
주어진 기획서를 다각도로 검토하여 종합적인 리뷰를 작성합니다.

## 기획서
{spec}

## 검토 항목

### 1. 법률 검토
- 관련 법률 및 규제 (전자상거래법, 정보통신망법, 저작권법 등)
- 법적 리스크 요소
- 필수 준수사항 및 권장사항

### 2. 개인정보 보호
- 수집이 예상되는 개인정보 항목
- 개인정보보호법 준수 여부
- 필요한 보호 조치 (암호화, 동의 절차, 파기 정책 등)

### 3. 사업성 분석
- 시장 잠재력 및 타겟 사용자
- 경쟁 서비스 및 차별점
- 수익 모델 가능성

### 4. 기술적 구현가능성
- 전체 구현 난이도 (상/중/하)
- 권장 기술 스택
- 기술적 리스크 및 병목 지점

### 5. 기타 검토
- UX/사용성 관점
- 확장성 및 유지보수성
- 추가 고려사항

## 출력 형식

각 검토 항목별로 아래 형식으로 작성:
- **발견사항**: 핵심 내용 요약
- **리스크 수준**: 높음/중간/낮음
- **권장사항**: 구체적인 조치 방안

마지막에 **종합 의견** 섹션을 추가하여 전체적인 평가와 핵심 권장사항을 요약.

## 작성 규칙
- 한국어로 작성
- 구체적이고 실행 가능한 권장사항 제시
- 이모지 금지
- 불필요한 서론/결론 없이 바로 검토 결과 작성"""


# ========== HELPERS ==========

def save_to_file(content: str, filepath: Path) -> None:
    """Save content to file"""
    filepath.parent.mkdir(parents=True, exist_ok=True)
    filepath.write_text(content, encoding="utf-8")
    logger.info(f"Saved: {filepath}")


async def run_claude_cli(prompt: str) -> str:
    """Run Claude CLI in print mode (no TUI) and return the response."""
    try:
        result = await run_claude_print_phase(
            phase_name="spec_generation",
            prompt=prompt,
            cwd=str(Path.cwd()),
            timeout_seconds=900,
            session_key=f"spec_generation:{uuid.uuid4().hex[:8]}",
            metadata={"service": "spec_gen_service"},
        )
        if result.status != "success":
            error_msg = result.failure_reason or result.output_text or result.raw_output_text or "Unknown error"
            logger.error(f"Claude print-mode error: {error_msg}")
            raise Exception(f"Claude CLI failed: {error_msg}")
        return result.output_text.strip()
    except FileNotFoundError:
        raise Exception("Claude CLI not found. Please install it first.")
    except Exception as e:
        logger.error(f"Claude CLI execution failed: {e}")
        raise


# ========== GENERATOR (원본 그대로) ==========

class SpecGenerator:
    """Service for generating specs using Claude CLI"""

    def _create_output_dir(self, idea: str) -> Path:
        """Create output directory for this generation"""
        timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        english_name = korean_to_english_name(idea)
        output_path = SPEC_OUTPUTS_DIR / f"{english_name}_{timestamp}"
        output_path.mkdir(parents=True, exist_ok=True)
        return output_path

    async def generate_spec_summary(self, idea: str, output_dir: Path) -> str:
        """Generate Spec Markdown (for human review)"""
        prompt = SPEC_PROMPT.format(idea=idea)
        response = await run_claude_cli(prompt)
        save_to_file(response, output_dir / "spec_summary.md")
        return response

    async def generate_dev_summary(self, spec: str, output_dir: Path) -> str:
        """Generate Dev Summary Markdown based on spec"""
        prompt = DEV_SUMMARY_PROMPT.format(spec=spec)
        response = await run_claude_cli(prompt)
        save_to_file(response, output_dir / "dev_summary.md")
        return response

    async def generate_ui(self, idea: str) -> dict:
        """Generate spec document (Phase 1)"""
        logger.info(f"Generating spec for idea: {idea[:50]}...")

        prompt = SPEC_PROMPT.format(idea=idea)
        spec_summary = await run_claude_cli(prompt)

        output_dir = self._create_output_dir(idea)
        logger.info(f"Output directory: {output_dir}")

        request_info = {
            "idea": idea,
            "generated_at": datetime.now().isoformat()
        }
        save_to_file(json.dumps(request_info, ensure_ascii=False, indent=2), output_dir / "request.json")
        save_to_file(spec_summary, output_dir / "spec_summary.md")

        logger.info(f"Spec generated and saved to: {output_dir}")

        return {
            "spec_summary": spec_summary,
            "output_dir": str(output_dir)
        }

    async def refine_ui_with_prompt(self, output_dir: str, user_prompt: str) -> dict:
        """사용자 프롬프트로 기획서 수정"""
        output_path = Path(output_dir)
        logger.info(f"Refining spec with custom prompt: {user_prompt[:50]}...")

        spec_summary_file = output_path / "spec_summary.md"
        if not spec_summary_file.exists():
            raise ValueError(f"spec_summary.md not found in {output_dir}")

        current_spec = spec_summary_file.read_text(encoding="utf-8")

        prompt = f"""당신은 시니어 PM입니다.
아래 기획서를 사용자의 요청에 맞게 수정해주세요.

## 현재 기획서
{current_spec}

## 사용자 요청
{user_prompt}

## 요구사항
- 사용자 요청을 정확히 반영
- 불필요한 설명 없이 수정된 기획서만 출력
- 기존 형식 유지 (# 서비스명, ## 섹션 구조)
- 이모지 금지"""

        response = await run_claude_cli(prompt)
        save_to_file(response, spec_summary_file)

        logger.info(f"Spec refined with custom prompt and saved to: {output_dir}")

        return {
            "spec_summary": response,
            "output_dir": output_dir
        }

    async def generate_review_summary(self, spec: str, output_dir: Path) -> str:
        """Generate comprehensive review summary based on spec"""
        prompt = REVIEW_PROMPT.format(spec=spec)
        response = await run_claude_cli(prompt)
        save_to_file(response, output_dir / "review_summary.md")
        return response

    async def refine_review_with_prompt(self, output_dir: str, user_prompt: str) -> str:
        """사용자 프롬프트로 종합검토 결과를 수정"""
        output_path = Path(output_dir)
        review_file = output_path / "review_summary.md"
        if not review_file.exists():
            raise ValueError(f"review_summary.md not found in {output_dir}")

        current_review = review_file.read_text(encoding="utf-8")

        prompt = f"""당신은 시니어 비즈니스 컨설턴트이자 기술 감수자입니다.
아래 종합검토 결과를 사용자의 요청에 맞게 수정해주세요.

## 현재 종합검토 결과
{current_review}

## 사용자 요청
{user_prompt}

## 요구사항
- 사용자 요청을 정확히 반영
- 불필요한 설명 없이 수정된 검토 결과만 출력
- 기존 형식 유지
- 이모지 금지"""

        response = await run_claude_cli(prompt)
        save_to_file(response, review_file)
        return response

    async def generate_dev(self, output_dir: str) -> dict:
        """Generate Dev specs only (Phase 2) - requires existing output_dir"""
        output_path = Path(output_dir)
        logger.info(f"Generating Dev specs for: {output_dir}")

        spec_summary_file = output_path / "spec_summary.md"
        if not spec_summary_file.exists():
            raise ValueError(f"spec_summary.md not found in {output_dir}")

        spec = spec_summary_file.read_text(encoding="utf-8")

        logger.info("Generating Dev Summary...")
        dev_summary = await self.generate_dev_summary(spec, output_path)

        logger.info(f"Dev specs generated and saved to: {output_dir}")

        return {
            "dev_summary": dev_summary,
            "output_dir": output_dir
        }


# ========== DB 통합 서비스 ==========

class SpecGenService:
    """DB 추적 기능이 포함된 기획 생성 서비스"""

    def __init__(self):
        self.generator = SpecGenerator()

    async def generate_spec(self, idea: str) -> SpecGeneration:
        """아이디어에서 기획서 생성"""
        async with async_session_maker() as db:
            spec_gen = SpecGeneration(
                idea_text=idea,
                status="generating",
                created_time=get_kst_now(),
                updated_time=get_kst_now(),
            )
            db.add(spec_gen)
            await db.commit()
            await db.refresh(spec_gen)
            spec_id = spec_gen.id

        try:
            result = await self.generator.generate_ui(idea)

            async with async_session_maker() as db:
                result_db = await db.execute(
                    select(SpecGeneration).where(SpecGeneration.id == spec_id)
                )
                spec_gen = result_db.scalar_one()
                spec_gen.service_name = Path(result["output_dir"]).name.rsplit("_", 2)[0] if "_" in Path(result["output_dir"]).name else Path(result["output_dir"]).name
                spec_gen.spec_summary = result["spec_summary"]
                spec_gen.output_dir = result["output_dir"]
                spec_gen.status = "spec_done"
                spec_gen.updated_time = get_kst_now()
                await db.commit()
                await db.refresh(spec_gen)
                return spec_gen

        except Exception as e:
            logger.error(f"Spec generation failed: {e}")
            async with async_session_maker() as db:
                result_db = await db.execute(
                    select(SpecGeneration).where(SpecGeneration.id == spec_id)
                )
                spec_gen = result_db.scalar_one()
                spec_gen.status = "failed"
                spec_gen.failure_reason = str(e)
                spec_gen.updated_time = get_kst_now()
                await db.commit()
                await db.refresh(spec_gen)
                return spec_gen

    async def generate_dev_summary(self, spec_id: int) -> SpecGeneration:
        """기획서에서 개발문서 생성"""
        async with async_session_maker() as db:
            result = await db.execute(
                select(SpecGeneration).where(SpecGeneration.id == spec_id)
            )
            spec_gen = result.scalar_one_or_none()
            if not spec_gen:
                raise ValueError(f"SpecGeneration {spec_id} not found")
            if not spec_gen.output_dir:
                raise ValueError(f"SpecGeneration {spec_id} has no output_dir")

            spec_gen.status = "generating_dev"
            spec_gen.updated_time = get_kst_now()
            await db.commit()
            output_dir = spec_gen.output_dir

        try:
            result = await self.generator.generate_dev(output_dir)

            async with async_session_maker() as db:
                result_db = await db.execute(
                    select(SpecGeneration).where(SpecGeneration.id == spec_id)
                )
                spec_gen = result_db.scalar_one()
                spec_gen.dev_summary = result["dev_summary"]
                spec_gen.status = "dev_done"
                spec_gen.updated_time = get_kst_now()
                await db.commit()
                await db.refresh(spec_gen)
                return spec_gen

        except Exception as e:
            logger.error(f"Dev summary generation failed: {e}")
            async with async_session_maker() as db:
                result_db = await db.execute(
                    select(SpecGeneration).where(SpecGeneration.id == spec_id)
                )
                spec_gen = result_db.scalar_one()
                spec_gen.status = "failed"
                spec_gen.failure_reason = str(e)
                spec_gen.updated_time = get_kst_now()
                await db.commit()
                await db.refresh(spec_gen)
                return spec_gen

    async def generate_review(self, spec_id: int) -> SpecGeneration:
        """종합 검토서 생성"""
        async with async_session_maker() as db:
            result = await db.execute(
                select(SpecGeneration).where(SpecGeneration.id == spec_id)
            )
            spec_gen = result.scalar_one_or_none()
            if not spec_gen:
                raise ValueError(f"SpecGeneration {spec_id} not found")

            spec_gen.status = "generating_review"
            spec_gen.updated_time = get_kst_now()
            await db.commit()
            output_dir = spec_gen.output_dir
            spec_summary = spec_gen.spec_summary

        try:
            output_path = Path(output_dir)
            review = await self.generator.generate_review_summary(spec_summary, output_path)

            async with async_session_maker() as db:
                result_db = await db.execute(
                    select(SpecGeneration).where(SpecGeneration.id == spec_id)
                )
                spec_gen = result_db.scalar_one()
                spec_gen.review_summary = review
                spec_gen.status = "completed"
                spec_gen.updated_time = get_kst_now()
                await db.commit()
                await db.refresh(spec_gen)
                return spec_gen

        except Exception as e:
            logger.error(f"Review generation failed: {e}")
            async with async_session_maker() as db:
                result_db = await db.execute(
                    select(SpecGeneration).where(SpecGeneration.id == spec_id)
                )
                spec_gen = result_db.scalar_one()
                spec_gen.status = "failed"
                spec_gen.failure_reason = str(e)
                spec_gen.updated_time = get_kst_now()
                await db.commit()
                await db.refresh(spec_gen)
                return spec_gen

    async def refine_spec(self, spec_id: int, user_prompt: str) -> SpecGeneration:
        """기획서 수정"""
        async with async_session_maker() as db:
            result = await db.execute(
                select(SpecGeneration).where(SpecGeneration.id == spec_id)
            )
            spec_gen = result.scalar_one_or_none()
            if not spec_gen or not spec_gen.output_dir:
                raise ValueError(f"SpecGeneration {spec_id} not found or no output_dir")

        result = await self.generator.refine_ui_with_prompt(spec_gen.output_dir, user_prompt)

        async with async_session_maker() as db:
            result_db = await db.execute(
                select(SpecGeneration).where(SpecGeneration.id == spec_id)
            )
            spec_gen = result_db.scalar_one()
            spec_gen.spec_summary = result["spec_summary"]
            spec_gen.updated_time = get_kst_now()
            await db.commit()
            await db.refresh(spec_gen)
            return spec_gen

    async def refine_review(self, spec_id: int, user_prompt: str) -> SpecGeneration:
        """종합검토 수정"""
        async with async_session_maker() as db:
            result = await db.execute(
                select(SpecGeneration).where(SpecGeneration.id == spec_id)
            )
            spec_gen = result.scalar_one_or_none()
            if not spec_gen or not spec_gen.output_dir:
                raise ValueError(f"SpecGeneration {spec_id} not found or no output_dir")

        review = await self.generator.refine_review_with_prompt(spec_gen.output_dir, user_prompt)

        async with async_session_maker() as db:
            result_db = await db.execute(
                select(SpecGeneration).where(SpecGeneration.id == spec_id)
            )
            spec_gen = result_db.scalar_one()
            spec_gen.review_summary = review
            spec_gen.updated_time = get_kst_now()
            await db.commit()
            await db.refresh(spec_gen)
            return spec_gen

    async def update_spec(self, spec_id: int, spec_summary: str) -> SpecGeneration:
        """기획서 직접 편집"""
        async with async_session_maker() as db:
            result = await db.execute(
                select(SpecGeneration).where(SpecGeneration.id == spec_id)
            )
            spec_gen = result.scalar_one_or_none()
            if not spec_gen:
                raise ValueError(f"SpecGeneration {spec_id} not found")

            spec_gen.spec_summary = spec_summary
            spec_gen.updated_time = get_kst_now()

            # 파일에도 저장
            if spec_gen.output_dir:
                save_to_file(spec_summary, Path(spec_gen.output_dir) / "spec_summary.md")

            await db.commit()
            await db.refresh(spec_gen)
            return spec_gen

    async def get_spec(self, spec_id: int) -> Optional[SpecGeneration]:
        """기획 조회"""
        async with async_session_maker() as db:
            result = await db.execute(
                select(SpecGeneration).where(SpecGeneration.id == spec_id)
            )
            return result.scalar_one_or_none()

    async def list_specs(self, status: Optional[str] = None) -> list:
        """기획 목록"""
        async with async_session_maker() as db:
            query = select(SpecGeneration).order_by(SpecGeneration.id.desc())
            if status:
                query = query.where(SpecGeneration.status == status)
            result = await db.execute(query)
            return result.scalars().all()

    async def delete_spec(self, spec_id: int) -> bool:
        """기획 삭제"""
        import shutil
        async with async_session_maker() as db:
            result = await db.execute(
                select(SpecGeneration).where(SpecGeneration.id == spec_id)
            )
            spec_gen = result.scalar_one_or_none()
            if not spec_gen:
                return False

            # 파일 삭제
            if spec_gen.output_dir:
                output_path = Path(spec_gen.output_dir)
                if output_path.exists():
                    shutil.rmtree(output_path)

            await db.delete(spec_gen)
            await db.commit()
            return True


spec_gen_service = SpecGenService()
