#!/usr/bin/env python3
"""화면 인벤토리 탐지 검증 — 라우트당 내부 화면(스텝·뷰·모달)을 찾아내는지 잰다.

    python3 scripts/spec_inventory_pilot.py <project_id> [/route ...]

라우트 스캔은 `/onboarding` 을 화면 1개로 보지만 실제로는 5개다. 인벤토리가 틀리면 그
아래 조사가 통째로 틀리므로, 여기가 파이프라인에서 가장 검증이 중요한 구간이다.

인자 없이 돌리면 인증·온보딩 6개 라우트를 돌고 **손으로 적은 정답지**(기준 샘플에서 읽어낸
13화면)와 대조해 라우트별 과부족을 보여준다. 이름은 모델이 다르게 지을 수 있으므로 개수와
목록을 함께 찍어 사람이 판정한다 — 이름 문자열 일치로 자동 채점하면 멀쩡한 결과를 틀렸다고
할 위험이 더 크다.

    python3 scripts/spec_inventory_pilot.py <project_id> --all

`--all` 은 `scan_routes` 가 찾은 **전체 라우트**를 돌고, 라우트당 소요시간·화면 수와
전체 벽시계 시간·opus 콜 수를 실측해 찍는다(UI 진행표시·야간배치 설계의 근거값).
정답지가 없는 라우트는 개수만 보고한다(전체 실행은 채점이 아니라 실측이 목적).
"""

import asyncio
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from sqlalchemy import select                                       # noqa: E402

from app.models import Project, async_session_maker                 # noqa: E402
from app.services.spec_code_verifier import ensure_spec_clone       # noqa: E402
from app.services.spec_screen_service import (                          # noqa: E402
    detect_screens, is_redirect_only_route, scan_routes,
)

# 정답지: 기준 샘플(spec_auth_onboarding)이 다룬 13화면을 라우트별로 센 것.
GROUND_TRUTH = {
    "/login": 1,
    "/signup": 3,            # form / verify / done
    "/forgot-password": 2,   # form / sent
    "/reset-password": 2,    # form / done
    "/onboarding": 6,        # 스텝1 / choose / search / manual / region / 완료(登録が完了しました→/elderly)
    "/withdraw-complete": 1,
}
# ⚠️ /onboarding 은 6이 맞다. 기준 샘플(spec_auth_onboarding)이 완료 화면
# 「登録が完了しました」(→ /elderly)를 빠뜨려 5로 세었고, 인벤토리 탐지가 그 누락을
# 찾아냈다(핸드오프 §4·§5.6). 정답지를 코드 실측에 맞춘다.

CONCURRENCY = 3


async def main() -> int:
    if len(sys.argv) < 2:
        print(__doc__)
        return 2
    project_id = int(sys.argv[1])
    rest = sys.argv[2:]
    run_all = "--all" in rest
    explicit_routes = [a for a in rest if not a.startswith("--")]

    async with async_session_maker() as db:
        project = (await db.execute(
            select(Project).where(Project.id == project_id))).scalar_one_or_none()
    if not project:
        print(f"프로젝트 #{project_id} 없음")
        return 1

    clone = await ensure_spec_clone(project)
    if not clone:
        print("클론 실패")
        return 1
    all_routes = scan_routes(clone)

    if run_all:
        routes = all_routes
    else:
        routes = explicit_routes or list(GROUND_TRUTH)

    print(f"프로젝트 #{project.id} {project.name} — 라우트 {len(all_routes)}개 감지")
    print(f"탐지 대상 {len(routes)}개, 동시 {CONCURRENCY}"
          f"{' (전체 실행 — 실측)' if run_all else ''}\n")

    sem = asyncio.Semaphore(CONCURRENCY)

    async def one(route: str):
        async with sem:
            t0 = time.monotonic()
            screens = await detect_screens(project.name, clone, route)
            return route, screens, time.monotonic() - t0

    wall0 = time.monotonic()
    results = await asyncio.gather(*(one(r) for r in routes))
    wall = time.monotonic() - wall0

    total_found = total_expected = 0
    redirect_routes = []
    for route, screens, dt in sorted(results):
        expected = GROUND_TRUTH.get(route)
        # 리다이렉트 전용은 화면 0개로 돌아온다(detect_screens 가 opus 없이 걸러냄).
        is_redirect = is_redirect_only_route(clone, route)
        if is_redirect:
            redirect_routes.append(route)
            print(f"{route:48s}  —   {dt:5.1f}s  (리다이렉트 전용 — 화면 아님)")
            continue
        total_found += len(screens)
        mark = ""
        if expected is not None:
            total_expected += expected
            mark = ("✓" if len(screens) == expected
                    else f"⚠ 정답 {expected}개")
        print(f"{route:48s} {len(screens):2d}개  {dt:5.1f}s  {mark}")
        for s in screens:
            ev = s.component_files[0] if s.component_files else "-"
            print(f"      · {s.name}  [{s.kind}]  식별자={s.discriminator or '-'}  ← {ev}")
        print()

    # --- 실측 요약 (opus 콜 = 화면 조사한 라우트만; 리다이렉트는 opus 건너뜀) ---
    surveyed = len(routes) - len(redirect_routes)
    print("─" * 60)
    print(f"실측: 라우트 {len(routes)}개 = 화면라우트 {surveyed}개 + 리다이렉트 {len(redirect_routes)}개")
    if redirect_routes:
        print(f"       리다이렉트 전용(화면 아님): {', '.join(redirect_routes)}")
    if surveyed:
        print(f"       화면 {total_found}개 (화면라우트당 평균 {total_found/surveyed:.1f})")
    print(f"opus 콜 {surveyed}회(동시 {CONCURRENCY}) · 벽시계 {wall:.0f}s "
          f"({wall/60:.1f}분) · 화면라우트 평균 {wall/surveyed:.1f}s" if surveyed else "")
    if total_expected:
        graded = [r for r in routes if r in GROUND_TRUTH]
        hit = sum(1 for route, screens, _ in results
                  if route in GROUND_TRUTH and len(screens) == GROUND_TRUTH[route])
        print(f"정답지 대조: {hit}/{len(graded)} 라우트 일치 "
              f"(탐지 {sum(len(s) for r,s,_ in results if r in GROUND_TRUTH)} / 정답 {total_expected})")
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
