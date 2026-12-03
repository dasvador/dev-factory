#!/usr/bin/env python3
"""화면 단위 사양서(spec v2) 파일럿 — 실제 저장소에 조사→게이트→렌더링을 돌려본다.

    python3 scripts/spec_screen_pilot.py <project_id> [화면이름=/경로 ...]

인자를 주지 않으면 인증·온보딩 영역(기준 샘플 spec_auth_onboarding과 같은 범위)을 돈다.
목적은 기준 샘플과 **같은 영역**을 나란히 놓고 미확인 건수·오기재를 비교하는 것이다.
결과는 `ai_outputs/spec_screen_pilot_{project_id}/` 에 마크다운과 원본 JSON으로 남는다.
"""

import asyncio
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from sqlalchemy import select                                       # noqa: E402

from app.models import Project, async_session_maker                 # noqa: E402
from app.services.spec_code_verifier import ensure_spec_clone       # noqa: E402
from app.services.spec_screen_service import (                      # noqa: E402
    Screen, count_unconfirmed, coverage, gate_screen, remediate_screen,
    render_screens_section, scan_routes, survey_screen,
)

# 기준 샘플과 같은 범위(인증·온보딩). 온보딩은 한 라우트 안에서 스텝·뷰가 갈리므로
# 라우트 스캔만으로는 안 나온다 — 이 목록이 곧 "인벤토리가 뭘 더 찾아내야 하는가"의 정답지다.
AUTH_SCREENS = [
    Screen("login", "로그인", "/login", "page", area="인증·온보딩"),
    Screen("signup_form", "회원가입 (form 스텝)", "/signup", "step", area="인증·온보딩"),
    Screen("signup_verify", "이메일 인증 (verify 스텝)", "/signup?step=verify", "step", area="인증·온보딩"),
    Screen("signup_done", "가입 완료 (done 스텝)", "/signup?step=done", "step", area="인증·온보딩"),
    Screen("forgot_form", "비밀번호 분실 (form 스텝)", "/forgot-password", "step", area="인증·온보딩"),
    Screen("forgot_sent", "비밀번호 분실 (sent 스텝)", "/forgot-password", "step", area="인증·온보딩"),
    Screen("reset_form", "비밀번호 재설정 (form 스텝)", "/reset-password", "step", area="인증·온보딩"),
    Screen("reset_done", "비밀번호 재설정 완료 (done 스텝)", "/reset-password", "step", area="인증·온보딩"),
    Screen("onboarding_1", "온보딩 스텝 1 (氏名)", "/onboarding", "step", area="인증·온보딩"),
    Screen("onboarding_choose", "온보딩 스텝 2 — choose 뷰 (所属事業所)", "/onboarding", "step", area="인증·온보딩"),
    Screen("onboarding_search", "온보딩 스텝 2 — search 뷰 (事業所検索)", "/onboarding", "step", area="인증·온보딩"),
    Screen("onboarding_manual", "온보딩 스텝 2 — manual 뷰 (直接入力)", "/onboarding", "step", area="인증·온보딩"),
    Screen("onboarding_region", "온보딩 스텝 2 — region 뷰 (地域選択)", "/onboarding", "step", area="인증·온보딩"),
]

CONCURRENCY = 3      # Claude CLI 레이트리밋은 티켓 실행과 공유된다 — 욕심내지 않는다


async def main() -> int:
    if len(sys.argv) < 2:
        print(__doc__)
        return 2
    project_id = int(sys.argv[1])
    screens = AUTH_SCREENS
    if len(sys.argv) > 2:
        screens = []
        for i, arg in enumerate(sys.argv[2:]):
            name, _, route = arg.partition("=")
            screens.append(Screen(f"s{i}", name, route, "page", area="지정"))

    async with async_session_maker() as db:
        project = (await db.execute(
            select(Project).where(Project.id == project_id))).scalar_one_or_none()
    if not project:
        print(f"프로젝트 #{project_id} 없음")
        return 1

    print(f"프로젝트 #{project.id} {project.name} — {project.repository_url} @ {project.repository_branch}")
    clone = await ensure_spec_clone(project)
    if not clone:
        print("클론 실패")
        return 1
    print(f"클론: {clone}")
    print(f"라우트 {len(scan_routes(clone))}개 감지 (참고): {', '.join(scan_routes(clone)[:12])} …")
    print(f"조사 대상 화면 {len(screens)}개, 동시 {CONCURRENCY}\n")

    out_dir = Path("ai_outputs") / f"spec_screen_pilot_{project_id}"
    out_dir.mkdir(parents=True, exist_ok=True)
    sem = asyncio.Semaphore(CONCURRENCY)

    async def one(sc: Screen):
        async with sem:
            print(f"  조사 시작: {sc.name}", flush=True)
            raw = await survey_screen(project.name, clone, sc, screens)
            if not raw:
                print(f"  ✗ 실패: {sc.name}", flush=True)
                return sc, None, []
            gated, demoted = gate_screen(raw, clone)
            gated, rep = await remediate_screen(project.name, clone, sc, gated)
            (out_dir / f"{sc.id}.json").write_text(
                json.dumps({"raw": raw, "gated": gated, "demoted": demoted,
                            "coverage": rep}, ensure_ascii=False, indent=2), encoding="utf-8")
            print(f"  ✓ {sc.name} — 커버리지 {rep['before']*100:.0f}%→{rep['after']*100:.0f}% "
                  f"(보정 +{rep['added']}), 요소 {len(gated.get('elements') or [])}개, "
                  f"게이트 탈락 {len(demoted)}건, 미확인 {len(gated.get('unconfirmed') or [])}건",
                  flush=True)
            for d in demoted:
                print(f"      · 폐기: {d}", flush=True)
            return sc, gated, demoted

    results = await asyncio.gather(*(one(sc) for sc in screens))
    pairs = [(sc, g) for sc, g, _ in results if g]

    md = render_screens_section(pairs)
    (out_dir / "3-4_screens.md").write_text(md, encoding="utf-8")

    print(f"\n조사 성공 {len(pairs)}/{len(screens)} 화면")
    print(f"미확인 합계: {count_unconfirmed(pairs)}건  (기준 샘플: 46건)")

    # 커버리지는 **근거 파일 단위**로 합산한다. 화면 단위로 재면 한 파일에 여러 화면이 든
    # 경우(OnboardingFlow.tsx 6화면) 다른 화면의 문구가 '누락'으로 잡혀 실제보다 나쁘게 나온다.
    from app.services.spec_screen_service import (code_literals, reported_literals,
                                                  verified_evidence_files)
    by_file: dict = {}
    for _, g in pairs:
        rep_lits = reported_literals(g)
        for ev in verified_evidence_files(g):
            by_file.setdefault(ev, set()).update(rep_lits)
    avail = hit = 0
    for ev, reported in by_file.items():
        lits = code_literals(clone, ev)
        avail += len(lits)
        hit += len(lits & reported)
    if avail:
        print(f"문구 커버리지: {hit}/{avail} = {hit / avail * 100:.0f}% (근거 파일 단위)")
    print(f"산출물: {out_dir}/3-4_screens.md")
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
