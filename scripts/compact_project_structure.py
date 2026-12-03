#!/usr/bin/env python3
"""과대해진 `project_structure.md` 를 압축한다 — 문서를 사람이 읽고 쓸 크기로 되돌리는 유일한 경로.

⚠️ **존재 이유가 바뀌었다.** 원래는 "재생성이 예산(`STRUCTURE_REGEN_TOKEN_BUDGET`, 22,000
추정토큰)을 넘겨 얼어붙은 프로젝트를 되살리는" 복구 경로였다. 그 **매 커밋 재생성 자체가
제거됐으므로**(`claude_service.bootstrap_project_structure`) 되살릴 정지도, 넘을 예산도 없다.

지금 남은 이유는 둘이다:
1. 문서는 **매 티켓 프롬프트에 주입된다** — 크면 그만큼 모든 티켓이 비싸진다
2. 문서는 여전히 자란다. 다만 이제 티켓 AI 몫만 남아 **속도가 절반 이하**다
   (실측 같은 프로젝트·인접한 주: 재생성 있을 때 +1,087 B/티켓, 없을 때 +481 B/티켓)

⚠️ **그래서 이 스크립트는 이제 "필요할 때 사람이 쓰는 도구"이고, 자동 판정을 하지 않는다.**
`--survey` 는 크기만 보고한다. 실측(2026-08-05): 실행 프롬프트 103,964자 = 29,231토큰 =
200k 창의 **15%**, 그중 구조문서 9,674토큰. 관측된 **최대 문서(p81 69,009자)로 바꿔도
창의 19%** 라 절벽이 없다. 없어진 메커니즘의 임계로 "압축필요"를 찍으면 근거 없는 지시가 된다.

⚠️ **주기 잡이 아니다.** 문서를 의도적으로 크게 줄이는 유일한 경로라 사람이 결과를 보고 넣어야
한다. 그래서 기본이 dry-run 이고 `--apply` 를 줘야만 커밋·푸시한다.

⚠️ **"다시 얼어붙는다"는 개념은 이제 없다.** 옛 판은 성장률(p80·p91 +3,700~3,800 토큰/일)
을 재서 "사흘이면 다시 예산을 넘어 얼어붙는다"고 적었는데, 그 '얼어붙음'은 **재생성이 예산을
넘으면 100% 타임아웃**이라는 절벽을 가리켰다. 재생성이 없어졌으므로 얼어붙을 것도 없다.
같은 이유로 "쓰기 가드(#189)가 먼저 배포돼 있어야 한다"는 선행조건도 사라졌다 — 압축이
되살릴 재생성 경로 자체가 없다.

문서는 여전히 자라지만 **속도가 절반 이하**고(재생성 있을 때 +1,087 B/티켓 → 없을 때
+481 B/티켓), 대가도 절벽이 아니라 프롬프트가 조금 커지는 것뿐이다.

사용:
    # 어떤 프로젝트가 대상인지 보기
    python scripts/compact_project_structure.py --survey

    # dry-run — 후보 문서를 파일로 떨구고 통계만 출력 (기본)
    python scripts/compact_project_structure.py --project 80

    # 검토 후 반영
    python scripts/compact_project_structure.py --project 80 --apply
"""
import argparse
import asyncio
import difflib
import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
from typing import Optional

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app.services.claude_service import (  # noqa: E402
    STRUCTURE_COMPACT_TARGET_TOKENS,
    STRUCTURE_REGEN_TOKEN_BUDGET,
    _estimate_tokens,
    claude_service,
)

DOC = "project_structure.md"
_PATH_RE = re.compile(r"`?((?:src|app|public|scripts|tests?)/[\w./\[\]@-]+)`?")
_H2_RE = re.compile(r"^##\s+.*$", re.M)

# **핵심 경로**: 개수 비율로 뭉개면 안 되는 것들. 126개 중 3개가 빠져도 97.6% 로 보이지만,
# 그 3개가 무엇이냐가 전부다. 둘로 나뉜다:
#   ① 진입점(route/page/layout/middleware) — 빠지면 그 화면·API 가 지도에서 사라진다.
#      실측: p82 1회차가 `src/app/api/auth/password/{forgot,reset,resend-code}/route.ts` 를 잃었다.
#   ② `src/lib/*` 공유 라이브러리 — 이 문서의 존재 이유가 "이미 있는 걸 다시 만들지 마라"
#      (#2128~2160 병렬 중복 테이블 사고)인데, 지도에서 사라진 라이브러리는 다음 티켓이
#      새로 만든다. 실측: p80 최선 후보가 잃은 4개 중 3개가 `src/lib/auth/*` 한 덩어리였다
#      (account.ts / otp / rate-limit.ts). 무작위 손실이 아니라 한 절을 통째로 빠뜨린 형태다.
# 그래서 유지율과 별개로 **하나라도 빠지면 거부**한다.
#
# ⚠️ **표기와 무관하게 세어야 한다.** 초판은 `page.tsx` 같은 파일형만 잡아서, 같은 라우트가
# `src/app/login` 으로 적히면 핵심에서 빠졌다. 실측: p80 후보가 `src/app/login` 을 잃었는데
# 핵심 23/23 통과로 나왔다 — 로그인 라우트가 지도에서 사라졌는데 게이트가 통과시킨 것이다.
# 그래서 경로를 먼저 정규화(라우트 파일명·끝 슬래시 제거)해 같은 것을 같게 만든 뒤 센다.
_ROUTE_FILES = ("/page.tsx", "/page.ts", "/page.jsx", "/page.js",
                "/route.ts", "/route.tsx", "/route.js",
                "/layout.tsx", "/layout.ts", "/index.ts", "/index.tsx")
_CRITICAL_PREFIXES = ("src/app/", "src/lib/", "src/middleware")


def _norm_path(p: str) -> str:
    """`src/app/login` 과 `src/app/login/page.tsx` 를 같은 키로 만든다."""
    p = p.rstrip("/")
    for suffix in _ROUTE_FILES:
        if p.endswith(suffix):
            return p[: -len(suffix)]
    return p

# 유지율에는 하한을 두지 않는다 — 어느 비율이 "정상"인지 교정할 근거가 없고, 실측으로
# 유일하게 나빴던 판(p82 52%)은 핵심 경로 소실로 이미 걸린다. 보고만 한다.

# ⚠️ **목표 착지는 판정에 쓰지 않는다.** 한때 "목표를 크게 미달한 판은 그만큼 내용을
# 잃었다"는 가설로 하한(0.70)을 뒀는데, 실측이 두 번 반증했다:
#
#     p82  목표의 60% 착지  ->  유지 52%      (나쁨)
#     p80  목표의 59% 착지  ->  유지 99%      (최고)
#     p80  목표의 61% 착지  ->  유지 98%
#     p80  목표의 72% 착지  ->  유지 97%
#
# 같은 미달률에서 정반대가 나온다. 게다가 하한을 넣었더니 **유지율 98%·99% 짜리 두 판을
# 거부하고 97% 짜리를 채택했다** — 오거부만 만든 것이다. p82 의 나쁜 판은 유지율 게이트
# (52% < 75%)만으로 이미 걸린다. 덜 압축한 게 나쁜 게 아니다 — 목표(12,000)는 방향이지
# 지켜야 할 값이 아니다. 크기는 보고만 한다.
#
# ⚠️ 이 문단은 원래 "예산(22,000) 아래이기만 하면"을 근거로 삼았다. 그 예산은 재생성
# 절벽이었고 재생성은 제거됐다(#197). 넘어서 안 되는 선이 없으므로 근거를 뺐다.


def _critical(paths) -> set:
    """정규화된 핵심 경로 키 집합. 라우트(`src/app/**`)와 공유 라이브러리(`src/lib/**`)."""
    return {_norm_path(p) for p in paths
            if _norm_path(p).startswith(_CRITICAL_PREFIXES)}


def _repo_has(root: Optional[str], path: str) -> bool:
    """저장소에 그 경로가 실재하는가. 클론이 없으면 판단하지 않고 True(관대)."""
    if not root:
        return True
    full = os.path.join(root, path.rstrip("/"))
    if os.path.exists(full):
        return True
    # 디렉토리 표기로 적힌 라우트 — 그 안의 진입점 파일로 확인
    return any(os.path.exists(os.path.join(full, f.lstrip("/"))) for f in _ROUTE_FILES)


def _score(old: str, new: str, repo_root: Optional[str] = None) -> dict:
    """후보 하나를 채점한다. 비교·게이트·보고가 같은 숫자를 쓰게 한 곳에서 만든다.

    `repo_root` 가 주어지면 **원본에 없던 신규 경로의 실재를 확인**한다. 압축은
    `_prompt_only_cwd()` 에서 돌아 저장소 접근이 없으므로, 산출의 모든 경로는 원본에서
    왔거나 모델이 지어낸 것이다. 실재하지 않는 파일이 지도에 오르면 다음 티켓이 그걸 믿는다.
    ⚠️ 신규 경로 자체는 정상일 수 있다 — 실측으로 p80 후보의 신규 5개는 전부 실재했고,
    `src/test/components/mypage/` 를 개별 파일로 펼친 것이었다(오히려 상세해졌다).
    그러니 **개수가 아니라 실재 여부**로 판정한다.
    """
    o, n = set(_PATH_RE.findall(old)), set(_PATH_RE.findall(new))
    oc, nc = _critical(o), _critical(n)
    added = {p for p in n if _norm_path(p) not in {_norm_path(x) for x in o}}
    return {
        "added_paths": sorted(added),
        "invented_paths": sorted(p for p in added if not _repo_has(repo_root, p)),
        "chars": len(new),
        "tokens": _estimate_tokens(new),
        "paths_old": len(o), "paths_new": len(n), "paths_kept": len(o & n),
        "retention": (len(o & n) / len(o)) if o else 1.0,
        "lost_paths": sorted(o - n),
        "critical_old": len(oc), "lost_critical": sorted(oc - nc),
        "sections_old": len(_H2_RE.findall(old)), "sections_new": len(_H2_RE.findall(new)),
        "ticket_refs": len(re.findall(r"Tickets?\s*#\d+", new)),
    }


def _gate(s: dict, target: int) -> Optional[str]:
    """채택 가능한 후보인가. 거부 사유(문자열) 또는 None.

    ⚠️ 모델이 제안하고 **코드가 판정한다** — 이 저장소가 `gate_corrections`·`gate_flow`·
    `gate_issues` 에서 쓰는 것과 같은 관용구다. 압축은 비결정적이라(실측 p82: 같은 입력·
    같은 목표에서 경로 유지 52% / 90%) 사람이 본 판과 다른 판이 나올 수 있으므로, 판정은
    사람 눈이 아니라 코드가 해야 한다.

    ⚠️ **거부 조건은 딱 하나다 — 핵심 경로 소실.** 한때 유지율 하한·목표 착지 하한·신규
    경로 실재까지 넣었다가 전부 뺐다. 압축은 **연 몇 회, 사람이 dry-run 을 보고 실행하며,
    나쁘면 `git revert` 한 번**이다. 매 티켓 무인으로 돌던 재생성 경로의 쓰기 가드
    (실측 파괴 22건 — 그 경로와 함께 제거됐다)와는 위험 성격이 다르므로 같은 엄격함을
    적용할 이유가 없다. 임계값을
    교정할 근거도 여전히 없다. 나머지 지표는 **보고만 한다** — 사람이 보고 판단한다.

    (목표 착지 하한은 반증까지 됐다: p82 는 목표의 60% 에 착지해 유지 52%, p80 은 59% 에
    착지해 유지 **99%**. 게다가 그걸 켠 채 p80 을 3회 돌리자 유지율 98%·99% 를 거부하고
    97% 를 채택했다 — 오거부만 만들었다.)
    """
    if s["lost_critical"]:
        # 거부 사유에 **무엇이** 빠졌는지 반드시 남긴다. 안 그러면 "N회 전부 거부" 에서
        # 원인을 못 찾는다. 그리고 그때의 처방은 이 목록을 줄이는 게 아니라 목표를
        # 올리는 것(= 압축비를 낮추는 것)이다.
        return (f"핵심 경로 {len(s['lost_critical'])}/{s['critical_old']}개 소실: "
                + ", ".join(s["lost_critical"][:6])
                + (" …" if len(s["lost_critical"]) > 6 else ""))
    if s["sections_new"] == 0:
        return "## 섹션이 하나도 없다 (문서가 아니라 산문일 가능성)"
    return None


def _run(args, cwd=None, timeout=300):
    return subprocess.run(args, cwd=cwd, capture_output=True, text=True, timeout=timeout)


def _norm_repo(url: str) -> str:
    u = (url or "").strip().rstrip("/").lower()
    return u[:-4] if u.endswith(".git") else u


async def _in_flight(project_id: int) -> list:
    """이 프로젝트에서 아직 끝나지 않은 티켓. 압축 중 커밋이 들어오면 충돌 경로를 탄다."""
    from sqlalchemy import select
    from app.models.database import async_session_maker
    from app.models.ticket import Ticket, TicketStatus
    async with async_session_maker() as db:
        rows = (await db.execute(
            select(Ticket).where(
                Ticket.project_id == project_id,
                Ticket.status.in_([TicketStatus.REGISTERED, TicketStatus.PROCESSING]),
            )
        )).scalars().all()
        return [(t.id, t.status.value, (t.title or "")[:44]) for t in rows]


async def _projects():
    from sqlalchemy import select
    from app.models.database import async_session_maker
    from app.models.project import Project
    async with async_session_maker() as db:
        rows = (await db.execute(select(Project).where(Project.is_active == True))).scalars().all()  # noqa: E712
        return [(p.id, p.name, p.repository_url, p.repository_branch or "main", p.project_type) for p in rows]


async def _trigger_dev_redeploy(pid: int, name: str, repo: str, branch: str, project_type) -> None:
    """압축 커밋도 dev 배포를 태운다 — 정상 티켓 파이프라인의 `_deploy_remote` 와 같은 호출.

    이 스크립트는 `git push` 를 pipeline 밖에서 직접 하므로, 안 부르면 배포된 커밋이
    repo HEAD 보다 뒤처진 채 남는다. Browser Test 의 `_is_latest_deploy_live` 는 그 상태를
    fail-closed 로 건너뛰므로, 다음 티켓이 생기기 전까지 검수가 무기한 멈춘다
    (실측: p70, 압축 커밋 후 20분 간격 4회 연속 skip, 이후로도 새 티켓이 없어 계속 정체).

    ⚠️ mobile 프로젝트는 건너뛴다 — `post_commit_pipeline._create_deploy_request` 가 이미
    mobile 을 배포 대상에서 제외하는 것과 같은 판단이다(Coolify dev 배포는 web/api 대상).
    실패해도 이미 반영된 압축 커밋을 되돌리지 않는다 — 배포는 부가 조치이지 압축의 성패가 아니다.
    """
    pt = getattr(project_type, "value", project_type)
    if pt == "mobile":
        print("  dev 재배포 건너뜀 (mobile 프로젝트)")
        return
    try:
        from app.services.cd_client_service import cd_client
        result = await cd_client.deploy(
            repo_url=repo, commit_hash="HEAD", project_id=pid,
            branch_name=branch, project_name=name, environment="dev",
        )
        if result.get("error"):
            print(f"  ⚠️ dev 재배포 트리거 실패: {result['error']}")
        else:
            print("  dev 재배포 트리거 완료 (Coolify)")
    except Exception as exc:  # noqa: BLE001
        print(f"  ⚠️ dev 재배포 트리거 실패: {exc}")


def _fetch_doc(repo_url: str, branch: str) -> tuple[str, str]:
    """(문서 내용, 클론 경로). 클론은 호출자가 정리한다."""
    tmp = tempfile.mkdtemp(prefix="compact_structure_")   # /tmp — 조상 CLAUDE.md 없음
    r = _run(["git", "clone", "--depth", "1", "--branch", branch, repo_url, tmp], timeout=300)
    if r.returncode != 0:
        raise RuntimeError(f"clone 실패: {r.stderr.strip()[:200]}")
    path = os.path.join(tmp, DOC)
    if not os.path.exists(path):
        raise RuntimeError(f"{DOC} 가 없습니다 ({branch})")
    with open(path, encoding="utf-8") as fh:
        return fh.read(), tmp


def _report(old: str, s: dict) -> None:
    print()
    print("  %-22s %12s -> %-12s" % ("크기(자)", f"{len(old):,}", f"{s['chars']:,}"))
    print("  %-22s %12s -> %-12s  (참고 눈금 %s)" % (
        "추정 토큰", f"{_estimate_tokens(old):,}", f"{s['tokens']:,}",
        f"{STRUCTURE_REGEN_TOKEN_BUDGET:,}"))
    print("  %-22s %12d -> %-12d" % ("## 섹션", s["sections_old"], s["sections_new"]))
    print("  %-22s %12d -> %-12d  (유지 %d, %.0f%%)" % (
        "언급된 소스 경로", s["paths_old"], s["paths_new"], s["paths_kept"],
        100 * s["retention"]))
    print("  %-22s %12d -> %-12d  %s" % (
        "  그중 핵심 경로", s["critical_old"], s["critical_old"] - len(s["lost_critical"]),
        "✓" if not s["lost_critical"] else f"⚠️ {len(s['lost_critical'])}개 소실"))
    if s["lost_critical"]:
        print("     소실된 핵심 경로: %s" % ", ".join(s["lost_critical"][:8]))
    print("  %-22s %12d -> %-12d" % (
        "티켓 번호 참조", len(re.findall(r"Tickets?\s*#\d+", old)), s["ticket_refs"]))
    if s["lost_paths"]:
        print("  사라진 경로 %d개 중 앞 10개: %s"
              % (len(s["lost_paths"]), ", ".join(s["lost_paths"][:10])))


def _candidate_path(pid, branch) -> str:
    return os.path.join(tempfile.gettempdir(),
                        f"compacted_p{pid}_{branch.replace('/', '_')}.md")


def _save_candidate(path: str, new: str, source: str) -> None:
    """후보와 **그것이 만들어진 원본의 해시**를 함께 남긴다.

    해시가 필요한 이유: `--apply` 는 이 후보를 그대로 푸시하는데, 그 사이 저장소의 문서가
    바뀌었다면(티켓이 재생성했다면) 이 후보는 낡은 원본에서 나온 것이라 되돌리기가 된다.
    """
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(new)
    with open(path + ".meta.json", "w", encoding="utf-8") as fh:
        json.dump({"source_sha256": hashlib.sha256(source.encode("utf-8")).hexdigest(),
                   "source_chars": len(source)}, fh)


def _load_candidate(path: str, source: str) -> str:
    """검토된 후보를 읽고, 그것이 **지금의 원본**에서 나온 것인지 확인한다."""
    with open(path, encoding="utf-8") as fh:
        new = fh.read()
    with open(path + ".meta.json", encoding="utf-8") as fh:
        meta = json.load(fh)
    actual = hashlib.sha256(source.encode("utf-8")).hexdigest()
    if meta.get("source_sha256") != actual:
        raise RuntimeError(
            f"후보가 다른 원본에서 만들어졌습니다 — 그 사이 문서가 바뀌었습니다"
            f"(후보 기준 {meta.get('source_chars')}자 / 현재 {len(source)}자). dry-run 부터 다시.")
    return new


async def _compact_one(pid, name, repo, branch, target, apply_it, attempts=3, project_type=None) -> int:
    print(f"\n=== [{pid}] {name} — {repo} @ {branch}")
    clone = None
    try:
        old, clone = _fetch_doc(repo, branch)
    except Exception as exc:
        print(f"  건너뜀: {exc}")
        return 1
    try:
        tok = _estimate_tokens(old)
        print(f"  현재 {len(old):,}자 / 추정 {tok:,} 토큰 (참고 눈금 {STRUCTURE_REGEN_TOKEN_BUDGET:,})")
        if tok <= target:
            print(f"  이미 목표({target:,}) 이하 — 할 일 없음")
            return 0

        out = _candidate_path(pid, branch)

        if apply_it:
            # ⚠️ **검토한 문서를 푸시한다.** 종전에는 `--apply` 가 압축을 한 번 더 호출해
            #    사람이 본 판이 아니라 그 자리에서 새로 뽑은 다른 판을 푸시했다. 압축은
            #    비결정적이라(실측 p82: 같은 입력·같은 목표에서 유지 52% / 90%) dry-run 에서
            #    90% 를 보고 승인해도 52% 가 푸시될 수 있었다. 검토 절차가 **검토한 것과
            #    반영되는 것이 다른** 상태였고, 어떤 게이트를 붙여도 그 상태에선 무의미하다.
            try:
                new = _load_candidate(out, old)
            except FileNotFoundError:
                print(f"  중단: 검토된 후보가 없습니다 ({out}). 먼저 dry-run 을 실행하세요.")
                return 1
            except Exception as exc:
                print(f"  중단: {exc}")
                return 1
            s = _score(old, new, repo_root=clone)
            print(f"  검토된 후보를 반영합니다: {out}")
            _report(old, s)
            bad = _gate(s, target)
            if bad:
                print(f"  중단: 후보가 게이트를 통과하지 못합니다 — {bad}")
                return 1
        else:
            print(f"  압축 실행 (목표 {target:,} 토큰, {attempts}회)... 수 분 걸립니다")
            cands = []
            for i in range(1, attempts + 1):
                c = await claude_service.compact_project_structure(
                    old, target_tokens=target, project_id=pid)
                if not c:
                    print(f"    {i}/{attempts}  빈 응답")
                    continue
                sc = _score(old, c, repo_root=clone)
                bad = _gate(sc, target)
                print("    %d/%d  %7s자  유지 %3.0f%%  핵심 %s  %s"
                      % (i, attempts, f"{sc['chars']:,}", 100 * sc["retention"],
                         "OK" if not sc["lost_critical"] else f"-{len(sc['lost_critical'])}",
                         "통과" if not bad else f"거부({bad[:50]})"))
                cands.append((sc, c, bad))
            if not cands:
                print("  실패: 모델이 쓸 수 있는 문서를 내지 못했습니다 (로그 확인)")
                return 1

            ok = [(sc, c) for sc, c, bad in cands if not bad]
            if not ok:
                print(f"\n  중단: {len(cands)}회 모두 게이트를 통과하지 못했습니다. 거부 사유:")
                for sc, _, bad in cands:
                    print(f"    - {bad}")
                print("  ⚠️ 처방은 핵심 경로 목록을 줄이는 게 아니라 **목표를 올리는 것**입니다"
                      " (--target-tokens 으로 압축비를 낮추세요).")
                _report(old, max(cands, key=lambda x: x[0]["retention"])[0])
                return 1
            # 통과분 중 유지율 최고를 고른다(핵심 경로는 이미 게이트에서 전부 통과했다).
            s, new = max(ok, key=lambda x: x[0]["retention"])
            print(f"\n  채택: {len(ok)}/{len(cands)}개 통과 중 유지율 최고본")
            _report(old, s)
            _save_candidate(out, new, old)
            print(f"  후보 문서: {out}")
            print("  ⚠️ --apply 는 **이 파일을 그대로** 푸시합니다. 손으로 고쳐 넣어도 되고,"
                  " 고친 뒤에도 게이트를 다시 통과해야 합니다.")

        if not apply_it:
            print("  (dry-run — 반영하려면 --apply)")
            print("  차이 미리보기:")
            for line in list(difflib.unified_diff(
                    old.splitlines(), new.splitlines(), "before", "after", n=0, lineterm=""))[:25]:
                print("    " + line[:150])
            return 0

        # 푸시 전 대상 확인 — ticket_executor 의 커밋 경로에 있는 것과 같은 가드.
        # 이 스크립트는 임시 클론에서 직접 커밋하므로, 클론이 의도한 저장소·브랜치가
        # 맞는지 확인하지 않으면 엉뚱한 곳에 문서를 덮어쓸 수 있다.
        actual_url = _run(["git", "remote", "get-url", "origin"], cwd=clone).stdout.strip()
        actual_branch = _run(["git", "rev-parse", "--abbrev-ref", "HEAD"], cwd=clone).stdout.strip()
        if _norm_repo(actual_url) != _norm_repo(repo) or actual_branch != branch:
            print(f"  중단: 클론 대상이 다릅니다 — {actual_url} @ {actual_branch} "
                  f"(기대: {repo} @ {branch})")
            return 1

        with open(os.path.join(clone, DOC), "w", encoding="utf-8") as fh:
            fh.write(new)
        msg = (f"chore(structure): project_structure.md 압축 "
               f"({len(old):,} -> {len(new):,}자, {tok:,} -> {_estimate_tokens(new):,} 토큰)\n\n"
               f"이 문서는 매 티켓 프롬프트에 주입되므로 크기가 그대로 모든 티켓의 비용이 된다. "
               f"눈금({STRUCTURE_REGEN_TOKEN_BUDGET:,} 토큰)을 넘긴 문서를 그 아래로 내렸다. "
               f"티켓별 변경 이력을 제거하고 디렉토리·모듈 지도만 남겼다.\n")
        for cmd in (["git", "add", DOC], ["git", "commit", "-m", msg], ["git", "push"]):
            r = _run(cmd, cwd=clone, timeout=300)
            if r.returncode != 0:
                print(f"  git 실패: {' '.join(cmd[:2])} — {(r.stderr or r.stdout).strip()[:200]}")
                return 1
        print("  반영 완료 (push)")
        await _trigger_dev_redeploy(pid, name, repo, branch, project_type)
        return 0
    finally:
        if clone:
            subprocess.run(["rm", "-rf", clone], capture_output=True)


async def _main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--project", type=int, help="대상 프로젝트 id")
    ap.add_argument("--survey", action="store_true", help="활성 프로젝트의 문서 크기만 조사")
    ap.add_argument("--target-tokens", type=int, default=STRUCTURE_COMPACT_TARGET_TOKENS)
    ap.add_argument("--attempts", type=int, default=3,
                    help="dry-run 시 압축 시도 횟수 — 비결정적이라 최선을 고른다")
    ap.add_argument("--apply", action="store_true", help="커밋·푸시까지 수행 (기본은 dry-run)")
    ap.add_argument("--force", action="store_true",
                    help="진행 중 티켓이 있어도 --apply 를 강행 (충돌 위험을 감수)")
    args = ap.parse_args()

    projects = await _projects()
    if args.survey:
        print("%-34s %-30s %10s %10s %s" % ("project", "branch", "chars", "est_tok", "상태"))
        for pid, name, repo, branch, _pt in projects:
            try:
                doc, clone = _fetch_doc(repo, branch)
            except Exception:
                print("%-34s %-30s %10s %10s %s" % (f"{pid} {name}"[:34], branch[:30], "-", "-", "없음"))
                continue
            try:
                t = _estimate_tokens(doc)
                # ⚠️ **판정을 내리지 않는다 — 크기만 보고한다.**
                # 예전에는 `t > STRUCTURE_REGEN_TOKEN_BUDGET` 을 "압축필요"로 찍었다. 그
                # 임계는 **재생성이 600초 워치독을 넘기 시작하는 절벽**이었는데, 재생성
                # 단계 자체가 제거됐다(`claude_service.bootstrap_project_structure`).
                # 남은 비용은 프롬프트 주입뿐이고 그건 절벽이 아니라 선형이다. 실측:
                #
                #     실행 프롬프트  103,964자 = 29,231토큰 = 200k 창의 **15%**
                #     그중 구조문서   35,601자 =  9,674토큰 = 프롬프트의 33%
                #     최대 문서(p81) 69,009자 = 18,752토큰 → 프롬프트는 창의 **19%**
                #
                # 즉 지금 관측되는 최대 문서에서도 여유가 크다. 없어진 메커니즘의 임계로
                # "압축필요"를 찍으면 근거 없는 지시가 된다. 사람이 숫자를 보고 판단한다.
                print("%-34s %-30s %10d %10d" % (f"{pid} {name}"[:34], branch[:30], len(doc), t))
            finally:
                subprocess.run(["rm", "-rf", clone], capture_output=True)
        return 0

    if not args.project:
        ap.error("--project 또는 --survey 가 필요합니다")
    match = [p for p in projects if p[0] == args.project]
    if not match:
        print(f"활성 프로젝트 {args.project} 를 찾을 수 없습니다")
        return 1
    pid, name, repo, branch, project_type = match[0]

    # 압축은 수 분짜리 작업이고 그 사이 티켓이 같은 파일을 커밋하면 #179/#180 이 다룬
    # 충돌 경로를 그대로 탄다(완주한 작업이 폐기된다). 진행 중 티켓이 있으면 알린다.
    busy = await _in_flight(pid)
    if busy:
        print(f"⚠️ [{pid}] {name} 에 진행 중 티켓 {len(busy)}건:")
        for tid, st, title in busy[:8]:
            print(f"     #{tid} {st} {title}")
        print("   압축은 수 분 걸리고, 그 사이 티켓이 같은 파일을 커밋하면 충돌합니다.")
        if args.apply and not args.force:
            print("   진행하려면 티켓이 끝난 뒤 다시 돌리거나 --force 를 주세요.")
            return 1

    if args.apply:
        ans = input(f"[{pid}] {name} ({branch}) 의 {DOC} 을 압축해 push 합니다. 진행할까요? [y/N] ")
        if ans.strip().lower() != "y":
            print("취소.")
            return 0
    return await _compact_one(pid, name, repo, branch, args.target_tokens, args.apply,
                              attempts=max(1, args.attempts), project_type=project_type)


async def _main_and_close() -> int:
    try:
        return await _main()
    finally:
        # 엔진을 닫지 않으면 종료 시 aiomysql 커넥션 __del__ 이 이미 닫힌 이벤트 루프를
        # 건드려 "RuntimeError: Event loop is closed" 트레이스백이 출력에 섞인다.
        # 운영 스크립트의 출력은 사람이 읽고 판단하는 자료라 깨끗해야 한다.
        try:
            from app.models.database import engine
            await engine.dispose()
        except Exception:  # noqa: BLE001
            pass


if __name__ == "__main__":
    sys.exit(asyncio.run(_main_and_close()))
