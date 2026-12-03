#!/usr/bin/env python3
"""Part A 조립 — 저장된 화면 조사 결과로 3-2 화면맵 / 3-3 대표 플로우 / 3-4 화면별 사양.

    python3 scripts/spec_area_pilot.py <project_id> [영역명]

`spec_screen_pilot.py` 가 남긴 화면별 JSON을 다시 읽어 쓴다(조사를 다시 돌리지 않는다).
불러올 때 **게이트를 다시 통과**시키므로, 게이트가 개선되면 옛 산출물도 새 기준으로 정리된다.
AI를 쓰는 곳은 대표 플로우 1콜뿐이고, 화면맵은 화면 사양의 '진행 선'에서 기계적으로 만든다.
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
    Screen, build_flows, gate_screen, map_edge_stats, render_flows,
    render_screen_map, render_screens_section,
)

# 조사 때 쓴 화면 순서(문서의 화면 배열 순서를 결정한다 — 이용자가 지나가는 순서).
ORDER = ["login", "signup_form", "signup_verify", "signup_done",
         "forgot_form", "forgot_sent", "reset_form", "reset_done",
         "onboarding_1", "onboarding_choose", "onboarding_search",
         "onboarding_manual", "onboarding_region"]
NAMES = {
    "login": ("로그인", "/login", "page"),
    "signup_form": ("회원가입 (form 스텝)", "/signup", "step"),
    "signup_verify": ("이메일 인증 (verify 스텝)", "/signup", "step"),
    "signup_done": ("가입 완료 (done 스텝)", "/signup", "step"),
    "forgot_form": ("비밀번호 분실 (form 스텝)", "/forgot-password", "step"),
    "forgot_sent": ("비밀번호 분실 (sent 스텝)", "/forgot-password", "step"),
    "reset_form": ("비밀번호 재설정 (form 스텝)", "/reset-password", "step"),
    "reset_done": ("비밀번호 재설정 완료 (done 스텝)", "/reset-password", "step"),
    "onboarding_1": ("온보딩 스텝 1 (氏名)", "/onboarding", "step"),
    "onboarding_choose": ("온보딩 스텝 2 — choose 뷰", "/onboarding", "step"),
    "onboarding_search": ("온보딩 스텝 2 — search 뷰", "/onboarding", "step"),
    "onboarding_manual": ("온보딩 스텝 2 — manual 뷰", "/onboarding", "step"),
    "onboarding_region": ("온보딩 스텝 2 — region 뷰", "/onboarding", "step"),
}


async def main() -> int:
    if len(sys.argv) < 2:
        print(__doc__)
        return 2
    project_id = int(sys.argv[1])
    area = sys.argv[2] if len(sys.argv) > 2 else "회원가입 · 로그인 · 온보딩"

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

    src = Path("ai_outputs") / f"spec_screen_pilot_{project_id}"
    pairs = []
    for sid in ORDER:
        f = src / f"{sid}.json"
        if not f.exists():
            print(f"  (없음: {sid})")
            continue
        spec, _ = gate_screen(json.loads(f.read_text(encoding="utf-8"))["gated"], clone)
        name, route, kind = NAMES[sid]
        pairs.append((Screen(id=sid, name=name, route=route, kind=kind, area=area), spec))
    print(f"화면 {len(pairs)}개 로드 (게이트 재적용)")
    res, tot = map_edge_stats(pairs)
    print(f"전이도: 이동 {tot}건 중 {res}건 연결"
          f"{' ⚠ 전이도가 불완전하다' if tot and res / tot < 0.7 else ''}")

    flows, rejected = await build_flows(project.name, clone, area, pairs)
    print(f"대표 플로우: 정상 {len(flows['normal'])} / 예외 {len(flows['exception'])}"
          f" · 게이트 폐기 {len(rejected)}건")
    for r in rejected:
        print(f"    · 폐기: {r}")

    doc = "\n".join([
        f"# 통합 사양서: {area}", "",
        "> **원전**: 별도의 기술 사양서가 없어 이 영역의 소스코드를 직접 읽어 작성했습니다."
        " 화면 문구는 코드에 실재하는 값만 인용했습니다.", "",
        "> **언어**: 본문은 한국어. 화면에 표시되는 문구는 원문 그대로 인용합니다.", "",
        "---", "",
        render_screen_map(pairs), "---", "",
        render_flows(flows), "---", "",
        render_screens_section(pairs),
    ])
    out = src / "area_document.md"
    out.write_text(doc, encoding="utf-8")
    print(f"산출물: {out}  ({len(doc):,}자)")
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
