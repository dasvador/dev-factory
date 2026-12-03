#!/usr/bin/env python3
"""한 repo(프로젝트)의 RAG KB 전체를 **재색인**한다.

인제스트 로직 변경(예: OCR 공백 정규화)을 **기존에 적재된 데이터**에 반영하기 위한 운영 스크립트.
일반 재업로드는 origin_hash(원본 바이트) 기준 dedup으로 skip되므로 반영이 안 된다. 이 스크립트는
보관 원본(파일=S3 / URL=재fetch)에서 **다시 추출 → 현재 청킹(정규화 포함) → 임베딩**하고 청크만
교체한다(소스 행/S3 원본은 유지). 새 임베딩이 성공한 뒤에만 기존 청크를 지워 데이터 손실을 막는다.

사용:
    set -a; . ./.env.local; set +a                 # 대상 factory_rag 지정(로컬 격리). 미설정 시 prod RDS!
    python scripts/reindex_rag_repo.py <project_id> [--source-id N ...] [--yes]

  예) 로컬 218 전체 재색인:        python scripts/reindex_rag_repo.py 218
      특정 소스만:                  python scripts/reindex_rag_repo.py 218 --source-id 13 --source-id 4

⚠️ 환경변수 RAG_DB_HOST 미설정 시 **운영 Prod RDS의 factory_rag**를 재색인한다(임베딩 비용/실데이터 변경).
   운영 적용 전 반드시 호스트를 확인할 것(스크립트가 대상 호스트를 출력하고 확인을 묻는다).
"""
import argparse
import asyncio
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app.services import rag_ingest_service as rag  # noqa: E402


async def _run(args) -> int:
    target = os.environ.get("RAG_DB_HOST") or "(RAG_DB_HOST 미설정 → 운영 Prod RDS!)"
    print(f"RAG 재색인 — project={args.project_id}, factory_rag host={target}")

    sources = await rag.list_sources(args.project_id)
    if args.source_id:
        want = set(args.source_id)
        sources = [s for s in sources if s["id"] in want]
    if not sources:
        print("재색인할 소스가 없습니다.")
        return 0
    print(f"대상 소스 {len(sources)}개: {[s['id'] for s in sources]}")

    if not args.yes:
        ans = input("진행할까요? 기존 청크를 재생성합니다(임베딩 비용 발생). [y/N] ").strip().lower()
        if ans != "y":
            print("취소.")
            return 1

    ok = skip = failed = 0
    for s in sources:
        r = await rag.reindex_source(s["id"], args.project_id)
        mark = {"ok": "✓", "skip": "—", "failed": "✗"}.get(r["status"], "?")
        origin = str(s.get("origin") or "")[:40]
        print(f"  {mark} source={s['id']:<6} {origin:40s} {r['status']:7s} "
              f"chunks={r['chunks']:<5} {r['reason']}")
        ok += r["status"] == "ok"
        skip += r["status"] == "skip"
        failed += r["status"] == "failed"

    print(f"\n완료: ok={ok} skip={skip} failed={failed} / 총 {len(sources)}")
    return 1 if failed else 0


def main():
    ap = argparse.ArgumentParser(description="RAG KB 전체 재색인(인제스트 로직 변경 반영)")
    ap.add_argument("project_id", type=int, help="대상 프로젝트 id (repo_key로 매핑되는 어느 형제 프로젝트든 가능)")
    ap.add_argument("--source-id", type=int, action="append",
                    help="특정 소스만 재색인(반복 지정 가능). 미지정 시 repo 전체")
    ap.add_argument("--yes", action="store_true", help="확인 프롬프트 건너뛰기(자동화용)")
    args = ap.parse_args()
    sys.exit(asyncio.run(_run(args)))


if __name__ == "__main__":
    main()
