#!/usr/bin/env python3
"""야간 리뷰 회고를 손으로 한 번 돌린다 (app/services/review_retro_service.py).

    python scripts/run_review_retro.py --dry-run            # PR 없이: 제안 규칙·파일·PR 본문만 출력
    python scripts/run_review_retro.py --dry-run --days 30
    python scripts/run_review_retro.py                      # 실제로 PR 을 연다 (FACTORY_REVIEW_RETRO_REPO 필요)

모델 호출은 반박된 [CODE REVIEW] 티켓이 2건 이상이고 그중 새 것이 있을 때만 한다.
FACTORY_REVIEW_RETRO_REPO 가 설정돼 있으면 --dry-run 도 실제 실행과 같은 입력(원격 학습 파일, 머지 없이 닫힌
회고 PR 의 거절 목록)을 읽기 전용 gh api 로 본다. 설정이 없으면 로컬 파일만 보고, 결과의 note 에 그렇다고 적힌다.
"""
import argparse
import asyncio
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))


async def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--days", type=int, default=None)
    args = ap.parse_args()

    from app.models import init_db
    from app.models.database import engine
    from app.services.review_retro_service import RetroConfig, run_review_retro

    await init_db()
    cfg = RetroConfig.from_env()
    if args.days:
        cfg.days = args.days
    report = await run_review_retro(dry_run=args.dry_run, cfg=cfg)
    new_file, body = report.pop("new_file", None), report.pop("pr_body", None)
    print(json.dumps(report, ensure_ascii=False, indent=2, default=str))
    if new_file:
        print("\n===== code_review_learned.md (제안) =====\n" + new_file)
    if body:
        print("\n===== PR 본문 (제안) =====\n" + body)
    await engine.dispose()
    return 1 if report.get("decision") == "failed" else 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
