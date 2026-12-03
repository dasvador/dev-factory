#!/usr/bin/env python3
"""장이수(팩토리) 안정화 일일 리포트.

**관점**: "무엇이 고장났나"가 아니라 **"파이프라인이 예측 가능하게 도는가"** 다.
티켓이 등록되면 사람 개입 없이 실행 → 커밋 → 파이프라인 → 배포 → E2E 검수 → 코드리뷰까지
끝나야 하고, 각 단계의 **양·시간·성공률·낭비**가 기준선 안에 있어야 안정이다.

    등록 ─▶ 실행 ─▶ 커밋 ─▶ [테스트·빌드·위생] ─▶ 배포 ─▶ E2E 검수 ─▶ 코드리뷰 ─▶ 완료
                                     └────────────── 재작업(Auto-Bug / 재발 / CODE REVIEW) ──┘

사용:
    python3 scripts/factory_health_report.py              # 직전 24시간(10시 루틴 기본)
    python3 scripts/factory_health_report.py --hours 48
    python3 scripts/factory_health_report.py --days 7     # 일자별 추이표까지

⚠️ **서버에서 돌린다** — 로그(`logs/dev_factory.log*`)와 DB 양쪽을 읽는다.
⚠️ 값이 없으면 0/`-` 으로 두고 **절대 추정하지 않는다.** 로그에 없는 사실은 말하지 않는 것이
   이 저장소의 규칙이다([[log-analysis-facts-only]]).
"""
from __future__ import annotations

import argparse
import glob
import json
import os
import re
import statistics
import sys
from collections import Counter, defaultdict
from datetime import datetime, timedelta

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TS = "%Y-%m-%d %H:%M:%S"


# ─────────────────────────────────────────────────────────────────────────────
# 로그 읽기
# ─────────────────────────────────────────────────────────────────────────────
def read_logs(since: datetime):
    """`since` 이후 로그 줄을 시간순으로 흘려보낸다.

    회전본까지 읽는다 — 창이 회전 경계를 걸치면 라이브 파일만 봐서는 앞부분이 통째로 빠진다.
    ⚠️ 회전본 접미사는 **끝난 그 하루**(`when='midnight'`)라 파일명으로 범위를 거르지 않고
    줄의 타임스탬프로 거른다. 파일명으로 거르면 전환기의 나흘치 파일 하나를 놓친다.
    """
    paths = sorted(glob.glob(os.path.join(ROOT, "logs", "dev_factory.log*")))
    # 라이브 파일이 가장 최신이므로 뒤로 보낸다
    paths.sort(key=lambda p: (not p.endswith(".log"), p))
    live = [p for p in paths if p.endswith(".log")]
    rotated = [p for p in paths if not p.endswith(".log")]
    for path in rotated + live:
        try:
            with open(path, errors="ignore") as fh:
                for line in fh:
                    if len(line) < 19 or line[4] != "-" or line[13] != ":":
                        continue
                    try:
                        ts = datetime.strptime(line[:19], TS)
                    except ValueError:
                        continue
                    if ts >= since:
                        yield ts, line
        except OSError:
            continue


# ─────────────────────────────────────────────────────────────────────────────
# DB
# ─────────────────────────────────────────────────────────────────────────────
def db_rows(sql: str):
    """`db_config.json` 으로 붙어 dict 목록을 돌려준다. 실패하면 `None`(리포트는 계속)."""
    try:
        import base64
        import subprocess

        cfg = json.load(open(os.path.join(ROOT, "db_config.json")))
        pw = base64.b64decode(cfg.get("password", "")).decode() if cfg.get("password") else ""
        cmd = ["mysql", "-h", cfg["host"], "-P", str(cfg.get("port", 3306)),
               "-u", cfg["username"]]
        if pw:
            cmd.append("-p" + pw)
        # ⚠️ `--raw` 를 붙이지 말 것. `--batch` 는 값 안의 개행을 `\n` 으로 이스케이프하는데
        # `--raw` 가 그 이스케이프를 끈다. 그러면 제목에 개행이 든 티켓 하나가 여러 행으로
        # 쪼개져 `dict(zip(head, ...))` 가 키 일부만 가진 행을 만들고, 호출부의 `t["status"]`
        # 가 KeyError 로 죽는다 — 리포트가 통째로 안 돈다.
        # 실측: 제목에 개행이 든 티켓 6건(마지막 #2825, 2026-07-28). 3행을 요청하면
        # `--raw` 는 4행을 돌려주고 그중 1행의 키가 `['id']` 뿐이다. 지금까지 안 터진 것은
        # 그 6건이 24시간 창 밖이었기 때문이고, 달에 한 번꼴로 아침 루틴을 통째로 죽인다.
        cmd += [cfg["database"], "--batch", "-e", sql]
        out = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
        lines = [l for l in out.stdout.splitlines() if l and not l.startswith("mysql:")]
        if not lines:
            return []
        head = lines[0].split("\t")
        return [dict(zip(head, l.split("\t"))) for l in lines[1:]]
    except Exception:
        return None


# ─────────────────────────────────────────────────────────────────────────────
# 통계 헬퍼
# ─────────────────────────────────────────────────────────────────────────────
def pct(n, d):
    return "-" if not d else "{:.0f}%".format(100.0 * n / d)


def mmss(sec):
    if sec is None:
        return "-"
    sec = int(sec)
    return "{}:{:02d}".format(sec // 60, sec % 60)


def dist(values, fmt=mmss):
    """중앙·p90·max. ⚠️ **평균을 쓰지 않는다** — 이중 모집단을 덮는다([[factory-perf-measurement-source]])."""
    if not values:
        return "n=0"
    v = sorted(values)
    p90 = v[max(0, int(len(v) * 0.9) - 1)]
    return "n={} 중앙 {} · p90 {} · max {}".format(len(v), fmt(statistics.median(v)), fmt(p90), fmt(max(v)))


# 팩토리가 스스로 만든 티켓(= 재작업)의 제목 접두사.
# ⚠️ 24시간 섹션과 일자별 추이가 **같은 목록**을 써야 한다. 예전에는 추이표만
# `title LIKE '[%'` 라 사람이 쓴 `[결제]` 같은 제목까지 세어, 같은 이름의 지표가
# 두 정의를 가졌다. 실측(30일): 느슨 444건 vs 엄격 347건이고, 20% 판정선을 뒤집는
# 날이 4일/30일 — 2026-08-20 은 63.6% vs 12.7% 로 5배였다(그날 등록 55건 중 사람이
# 쓴 `[결제]`/`[결제 게이팅]`/`[OnboardingFlow]` 등이 28건). 그래서 SQL 도 이 상수에서
# 만든다 — 목록을 고치면 두 곳이 함께 움직인다.
#
# ⚠️ `[RCA` 는 닫는 대괄호가 없다 — 일부러다. 실제 제목이 `[RCA:factory_issue]` /
# `[RCA-Fix]` 처럼 갈라져서 접두사로만 잡아야 둘 다 걸린다.
#
# ⚠️ **판별 불가 접두사 — 넣지 말 것**: `[Admin]` 은 `post_commit_pipeline` 이
# 자동 생성하기도 하지만 `conversation_service` 가 **사람이 채팅으로 만든** 티켓에도
# 같은 접두사를 붙인다. 제목만으로는 구분이 안 된다. 실측(2026-08-21): DB 의
# `[Admin]` 8건이 **전부 사람 작업지시**라, 넣으면 8건 과다 · 안 넣으면 파이프라인
# 산출을 놓친다. 과다 쪽이 더 나쁘므로(이 지표의 용도가 "자기증식 감지"다) 뺀다.
DERIVED_PREFIXES = (
    "[Browser Test]", "[CODE REVIEW]", "[Auto-Bug]", "[Admin Sync]", "[Immune]",
    "[Source Schema]", "[Build Check]", "[Build Fix]", "[Migration]", "[RCA",
)


def derived_sql_expr(col="title"):
    """DERIVED_PREFIXES 를 `SUM(...)` 안에 넣을 OR 조건으로 만든다."""
    return " OR ".join(
        "{} LIKE '{}%'".format(col, p.replace("'", "''")) for p in DERIVED_PREFIXES
    )


def head(title, rule="─"):
    print("\n" + title)
    print(rule * max(58, len(title) + 2))


# ─────────────────────────────────────────────────────────────────────────────
# 패턴
# ─────────────────────────────────────────────────────────────────────────────
P_PROC = re.compile(r"Ticket (\d+) status changed to PROCESSING")
P_CLEAN = re.compile(r"\[Ticket#(\d+)\] Isolated workspace cleanup completed")
P_DEPLOY = re.compile(r"\[Deploy EnvVars\] Ticket (\d+): api_catalogs")
P_BT_TRIG = re.compile(r"\[BrowserTest\] Deploy-triggered run for #(\d+) \(skipping")
P_BT_NOTHING = re.compile(r"\[BrowserTest\] Deploy-triggered run for #(\d+) started nothing: (.+?) \(")
P_BT_START = re.compile(r"\[BrowserTest\] Starting test: .*?\(#(\d+)\)")
P_BT_BUGS = re.compile(r"\[BrowserTest\] Project #(\d+): (\d+) bug\(s\) found")
P_BT_VERIFIED = re.compile(r"\[BrowserTest\] Project #(\d+) VERIFIED")
P_BT_SKIP = re.compile(r"\[BrowserTest\] Skip #(\d+): (.+)")
P_CR_DIFF = re.compile(
    r"\[CodeReview\] DIFF_SIZE project=#(\d+) (\S+) (\d+) chars \((\d+) production file\(s\), (\S+) commit\(s\).*?pass (\d+)")
P_CR_DONE = re.compile(r"\[CodeReview\] REVIEW_DONE project=#(\d+) (\S+) (\d+)s")
P_CR_TICKETS = re.compile(r"\[CodeReview\] Project #(\d+): (\d+) critical issue ticket\(s\) created \((\d+) rejected")
P_CR_SUMMARY = re.compile(r"\[CodeReview\] Scheduled review: (\d+) project\(s\) (\w+)")
P_PIPE = re.compile(r"\[Ticket#(\d+)\] Post-commit pipeline completed")
P_STEP = re.compile(r"- (Unit Test|Build|Code Review|Deploy|Code Hygiene): ([^\\\n]+)")

# PR #228 의 배포 자동 재시도 · 정체 알림. 08-20 사고(배포 실패 1건이 12시간 30분 방치)가
# 난 자리라, 태그를 파싱하지 않으면 **이 장치가 실제로 발화했는지 리포트에서 볼 수 없다**.
# 실측 로그 모양(2026-08-23 18:05, #3535): `DEPLOY_FAILED: <사유 요약> | Details: {... "verdict":
# "retryable", "attempt": 0}` 바로 뒤에 `DEPLOY_RETRY: 60초 뒤 재배포합니다 (1/3)` — 둘 다 INFO 다.
# ⚠️ `DEPLOY_FAILED` 는 재시도가 성공해도 남는다 = **실패 흔적이지 미해결이 아니다.**
#
# 배포 실패의 종결 경로는 `deploy_warmup_service` 에 **5개** 있고, 그중 사람이 필요한 것은 4개다.
# 초판은 알람을 2개만 알아서 **결정적 실패**와 **재배포 요청 실패**를 완전 복구와 같은 출력으로
# 찍었다(PR #229 리뷰가 emit 문자열을 이 규칙에 통과시켜 잡았다):
#
#   재시도 성공          DEPLOY_FAILED · DEPLOY_RETRY                    → 미해결 아님
#   결정적 실패          DEPLOY_FAILED · DEPLOY_NO_RETRY                 → 🔴 (lockfile 류)
#   재배포 요청 실패     DEPLOY_FAILED · DEPLOY_RETRY · …RETRY_FAILED    → 🔴 (재배포를 못 쐈다)
#   재시도 소진          DEPLOY_FAILED ×N · …RETRY_EXHAUSTED             → 🔴
#   종결 미도달          DEPLOY_UNRESOLVED                                → 🔴
#
# ⚠️ 태그 이름이 서로의 접두사다(`DEPLOY_RETRY` ⊂ `DEPLOY_RETRY_EXHAUSTED`/`…_FAILED`,
# `DEPLOY_FAILED` vs `DEPLOY_RETRY_FAILED`). `TAG:` 로 가르는 것이 그 셋을 동시에 분리한다.
DEPLOY_TAGS = ["DEPLOY_FAILED", "DEPLOY_RETRY", "DEPLOY_RETRY_FAILED",
               "DEPLOY_RETRY_EXHAUSTED", "DEPLOY_NO_RETRY", "DEPLOY_UNRESOLVED"]
DEPLOY_ALARM = ["DEPLOY_RETRY_FAILED", "DEPLOY_RETRY_EXHAUSTED",
                "DEPLOY_NO_RETRY", "DEPLOY_UNRESOLVED"]
P_STALL = re.compile(r"\[E2EStall\] (정체 알림|해소 알림) project=(\d+) reason=(\S+)")

CR_OUTCOMES = ["SCOPE_OVERSIZED", "REVIEW_PROMPT_TOO_LONG", "REVIEW_NO_ANSWER", "DIFF_TRUNCATED",
               "PER_FILE_CAPPED", "OVERFLOW_PASS", "OVERFLOW_UNREVIEWED", "OVERFLOW_UNKNOWN",
               "GENERATED_DATA_EXCLUDED", "NOTHING_TO_REVIEW", "NO_FILE_LIST", "NO_FREE_SLOT"]
SILENCE = ["observed but suppressed", "parked human-review", "NOT verifying",
           "unresolved backlog at cap", "rejected by gate"]


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--hours", type=float, default=24.0, help="직전 N시간 (기본 24)")
    ap.add_argument("--days", type=int, default=0, help="일자별 추이표에 쓸 일수 (0=생략)")
    args = ap.parse_args()

    now = datetime.now()
    since = now - timedelta(hours=args.hours)

    print("=" * 62)
    print("장이수 안정화 리포트   {} ~ {}".format(since.strftime("%m-%d %H:%M"), now.strftime("%m-%d %H:%M")))
    print("=" * 62)

    # ── 로그 1회 스캔 ────────────────────────────────────────────────────────
    proc, clean, dep = {}, {}, {}
    bt_trig, bt_start, bt_verified, bt_bugs, bt_nothing, bt_skip = [], [], [], [], [], []
    cr_diff, cr_done, cr_tickets, cr_summary = [], [], [], []
    tags = Counter()
    deploy_tags = Counter()
    deploy_lines, stall_lines = [], []
    silence = Counter()
    pipe_steps = Counter()
    errors = Counter()
    other_errors = []

    for ts, line in read_logs(since):
        m = P_PROC.search(line)
        if m:
            proc.setdefault(int(m.group(1)), ts)
        m = P_CLEAN.search(line)
        if m:
            clean[int(m.group(1))] = ts
        m = P_DEPLOY.search(line)
        if m:
            dep[int(m.group(1))] = ts
        if P_BT_TRIG.search(line):
            bt_trig.append(ts)
        m = P_BT_NOTHING.search(line)
        if m:
            bt_nothing.append(m.group(2).strip())
        if P_BT_START.search(line):
            bt_start.append(ts)
        m = P_BT_BUGS.search(line)
        if m:
            bt_bugs.append(int(m.group(2)))
        if P_BT_VERIFIED.search(line):
            bt_verified.append(ts)
        m = P_BT_SKIP.search(line)
        if m:
            bt_skip.append(m.group(2).strip()[:60])
        m = P_CR_DIFF.search(line)
        if m:
            cr_diff.append(dict(ts=ts, project=m.group(1), rng=m.group(2), chars=int(m.group(3)),
                                files=int(m.group(4)), commits=m.group(5), npass=int(m.group(6))))
        m = P_CR_DONE.search(line)
        if m:
            cr_done.append(int(m.group(3)))
        m = P_CR_TICKETS.search(line)
        if m:
            cr_tickets.append((int(m.group(2)), int(m.group(3))))
        m = P_CR_SUMMARY.search(line)
        if m:
            cr_summary.append((ts, int(m.group(1)), m.group(2)))
        for t in CR_OUTCOMES:
            if t in line:
                tags[t] += 1
        for t in DEPLOY_TAGS:
            # `DEPLOY_RETRY` 는 `DEPLOY_RETRY_EXHAUSTED` 의 접두사라 `in` 이면 둘 다 센다.
            # 태그는 항상 `TAG:` 꼴로 찍히므로 콜론까지 붙여 가른다.
            if t + ":" in line:
                deploy_tags[t] += 1
                if t in DEPLOY_ALARM and len(deploy_lines) < 5:
                    deploy_lines.append(line.strip()[:150])
        m = P_STALL.search(line)
        if m:
            stall_lines.append((ts, m.group(1), m.group(2), m.group(3)))
        for s in SILENCE:
            if s in line and "(0 rejected" not in line:
                silence[s] += 1
        # ⚠️ **파이프라인 요약 줄에서만** 센다. 같은 요약이 로그에 두 번 나온다(JSON details
        # + 평문 echo). 아무 줄에서나 세면 모든 단계가 정확히 2배로 부풀고, 그걸 모르면
        # "빌드가 티켓 수보다 많다"는 헛다리를 짚게 된다.
        if P_PIPE.search(line):
            for m2 in P_STEP.finditer(line):
                # 상태어(첫 토큰)만 센다 — 뒤에 수치가 붙어 있어서 통째로 키로 쓰면
                # 같은 결과가 수치별로 쪼개져 표가 무의미해진다(초판에서 실제로 그랬다).
                raw = m2.group(2).strip()
                tok = raw.split()[0].rstrip(",;") if raw else "?"
                state = tok if (tok.isalpha() and len(tok) <= 10) else "기타"
                pipe_steps[(m2.group(1), state)] += 1
        if "| ERROR" in line:
            if "Coolify API error 409" in line:
                errors["Coolify 409"] += 1
            else:
                errors["기타 ERROR"] += 1
                if len(other_errors) < 5:
                    other_errors.append(line.strip()[:150])

    exec_secs = [(clean[t] - proc[t]).total_seconds() for t in clean if t in proc]

    # ── DB ───────────────────────────────────────────────────────────────────
    win = "created_time > NOW() - INTERVAL {} HOUR".format(int(args.hours))
    tickets = db_rows(
        "SELECT id, project_id, category, status, IFNULL(failure_kind,'-') fk, retry_count,"
        " IFNULL(recommended_model,'-') model, title, created_time, updated_time"
        " FROM tickets WHERE {} ORDER BY id;".format(win))
    inflight = db_rows(
        "SELECT p.id, p.name, t.id tid, t.status, IFNULL(t.failure_kind,'-') fk, LEFT(t.title,50) title"
        " FROM tickets t JOIN projects p ON p.id=t.project_id"
        " WHERE p.is_active=1 AND t.status IN ('FAILED','PROCESSING','REGISTERED') ORDER BY p.id;")

    # ═════════════════════════════════════════════════════════════════════════
    head("0. 한 눈 — 안정화 지표", "═")
    if tickets is None:
        print("  ⚠️ DB 조회 실패 — 티켓 지표를 건너뛴다(로그 지표는 아래에 그대로 있다)")
        tickets = []
    done = [t for t in tickets if t["status"] in ("COMPLETED", "FAILED", "CANCELED")]
    ok = [t for t in done if t["status"] == "COMPLETED"]
    waste = [t for t in done if t["status"] == "CANCELED"
             or t["fk"] in ("no_code_change", "bug_loop_dismissed")]
    derived = [t for t in tickets if t["title"].startswith(DERIVED_PREFIXES)]
    print("  등록 {:>3}건   종결 {:>3}건   완료 {:>3}건 ({})".format(
        len(tickets), len(done), len(ok), pct(len(ok), len(done))))
    print("  낭비 {:>3}건 ({})   재작업(파생) {:>3}건 ({} of 등록)".format(
        len(waste), pct(len(waste), len(done)), len(derived), pct(len(derived), len(tickets))))
    print("  티켓 실행시간   {}".format(dist(exec_secs)))
    print("  막힌 프로젝트   {}".format(
        "0" if inflight is not None and not [r for r in inflight if r["status"] == "FAILED"]
        else "⚠️ {}건".format(len([r for r in (inflight or []) if r["status"] == "FAILED"]))))

    # ═════════════════════════════════════════════════════════════════════════
    head("1. 티켓 실행")
    if tickets:
        by_status = Counter(t["status"] for t in tickets)
        print("  상태  " + " · ".join("{} {}".format(k, v) for k, v in by_status.most_common()))
        fks = Counter(t["fk"] for t in done if t["fk"] != "-")
        print("  실패종류  " + (" · ".join("{} {}".format(k, v) for k, v in fks.most_common()) or "없음"))
        print("  모델  " + " · ".join("{} {}".format(k, v) for k, v in
                                     Counter(t["model"] for t in tickets).most_common()))
        retried = [t for t in tickets if t["retry_count"] not in ("0", "", None)]
        print("  재시도 있은 티켓  {}건".format(len(retried)))
    print("  실행시간 분포  {}".format(dist(exec_secs)))
    if exec_secs:
        slow = sorted(((clean[t] - proc[t]).total_seconds(), t) for t in clean if t in proc)[-3:]
        print("  가장 오래 걸린 3건  " + " · ".join("#{} {}".format(t, mmss(s)) for s, t in reversed(slow)))

    # ═════════════════════════════════════════════════════════════════════════
    head("2. 커밋 후 파이프라인")
    if pipe_steps:
        for step in ("Unit Test", "Build", "Code Hygiene", "Code Review", "Deploy"):  # noqa
            row = {k[1]: v for k, v in pipe_steps.items() if k[0] == step}
            if row:
                print("  {:<13} ".format(step) + " · ".join("{} {}".format(k, v) for k, v in sorted(row.items())))
    else:
        print("  (파이프라인 요약 줄 없음)")
    ab = [t for t in tickets if t["title"].startswith("[Auto-Bug]")]
    print("  Auto-Bug 생성  {}건{}".format(
        len(ab), "  → " + " · ".join("#{}({})".format(t["id"], t["status"]) for t in ab) if ab else ""))

    # ═════════════════════════════════════════════════════════════════════════
    head("3. 배포")
    print("  배포 트리거(env 주입)  {}건".format(len(dep)))
    prop = []
    for tid, dts in dep.items():
        later = [t for t in bt_trig if t >= dts]
        if later:
            prop.append((min(later) - dts).total_seconds())
    print("  배포+전파 시간  {}".format(dist(prop)))
    print("  Coolify 409  {}건 {}".format(errors.get("Coolify 409", 0),
                                          "✅" if not errors.get("Coolify 409") else "⚠️ #222 회귀?"))
    # PR #228 — 배포 실패 자동 재시도 + 정체 알림. 실패 흔적(`DEPLOY_FAILED`/`DEPLOY_RETRY`)과
    # 미해결(`DEPLOY_RETRY_EXHAUSTED`/`DEPLOY_UNRESOLVED`)을 **한 줄에 섞지 않는다** — 섞으면
    # 자동 복구된 실패가 조치 알람처럼 읽힌다(08-20 사고 이후 이 장치를 넣은 이유가 그 반대다).
    if deploy_tags:
        print("  배포 실패·재시도  " + " · ".join(
            "{} {}".format(t, deploy_tags[t]) for t in DEPLOY_TAGS if deploy_tags[t]))
    else:
        print("  배포 실패·재시도  없음")
    alarm = sum(deploy_tags[t] for t in DEPLOY_ALARM)
    print("  미해결 배포  {}건 {}".format(alarm, "✅" if not alarm else "🔴 조치"))
    for e in deploy_lines:
        print("      " + e)
    # ⚠️ 라벨 행은 **항상** 찍는다. 예전에는 알림이 있을 때만 상세 줄을 찍어서, 정작 알림이
    # 뜬 날 「E2E 정체 알림」이라는 이름 자체가 화면에서 사라졌다 — 0건일 때만 보이는 라벨은
    # 훑는 사람에게 "그 항목이 없다"로 읽힌다. 그리고 5줄 상한에 잘린 앞쪽을 조용히 버리지
    # 않도록 전체 건수를 라벨에 싣는다.
    #
    # ⚠️ 헤드라인은 **미해소**를 센다. `P_STALL` 은 정체·해소를 둘 다 잡는데 그 합을 찍으면
    # **완전히 해소된 사건 1건이 "2건"으로, ✅ 도 없이** 나온다. 정체 줄만 세는 것도 부족하다
    # — 밤새 났다가 풀린 정체가 아침에 🔴 로 남는데, 그건 복구된 `DEPLOY_FAILED` 를 미해결로
    # 읽던 것과 **같은 오독**이다. 그래서 프로젝트별로 정체↔해소를 짝지어 창 끝에 아직 막혀
    # 있는 것만 조치 대상으로 센다. 해소 건수는 옆에 남긴다(안 남기면 "알림이 왔었다"는
    # 사실 자체가 사라진다).
    #
    # ⚠️ 이 값이 0 이라고 "막힌 게 없다"는 뜻은 아니다. 창 **이전에** 알림이 나가 이미
    # `alerted` 인 정체는 로그 줄을 새로 남기지 않으므로 여기 안 잡힌다 — 그건 §0 「막힌
    # 프로젝트」와 §4 스킵 사유가 잡는 몫이다.
    blocked = {}
    for _ts, kind, pid, _reason in stall_lines:
        blocked[pid] = (kind == "정체 알림")
    unresolved = sum(1 for v in blocked.values() if v)
    resolved = sum(1 for s in stall_lines if s[1] != "정체 알림")
    print("  E2E 정체 알림  {}건 {}{}".format(
        unresolved, "✅" if not unresolved else "🔴 조치",
        " (해소 {}건)".format(resolved) if resolved else ""))
    if len(stall_lines) > 5:
        print("      (최근 5건만 표시 — 앞 {}건 생략)".format(len(stall_lines) - 5))
    for ts, kind, pid, reason in stall_lines[-5:]:
        print("      [{}] project=#{} reason={} ({})".format(
            kind, pid, reason, ts.strftime("%m-%d %H:%M")))
    print("  기타 ERROR  {}건".format(errors.get("기타 ERROR", 0)))
    for e in other_errors:
        print("      " + e)

    # ═════════════════════════════════════════════════════════════════════════
    head("4. E2E 검수 (브라우저 테스트)")
    print("  실행 {}회 · 검수완료 {}회 · 버그발견 {}회 (검출률 {})".format(
        len(bt_start), len(bt_verified), sum(1 for b in bt_bugs if b), pct(sum(1 for b in bt_bugs if b), len(bt_bugs))))
    print("  총 신고 버그  {}건".format(sum(bt_bugs)))
    if bt_nothing:
        print("  트리거 무실행 사유  " + " · ".join(
            "{}×{}".format(k, v) for k, v in Counter(bt_nothing).most_common(4)))
    if bt_skip:
        print("  스킵 사유  " + " · ".join("{}×{}".format(k, v) for k, v in Counter(bt_skip).most_common(4)))
    # 미검수 → 검수완료 리드타임 (배포+전파 / 유휴 / E2E)
    lead, idle, run = [], [], []
    for v in bt_verified:
        st = [s for s in bt_start if s < v]
        if not st:
            continue
        s = max(st)
        run.append((v - s).total_seconds())
        tg = [t for t in bt_trig if t <= s]
        if tg:
            idle.append((s - max(tg)).total_seconds())
        dd = [d for d in dep.values() if d <= s]
        if dd:
            lead.append((v - max(dd)).total_seconds())
    full = []
    for v in bt_verified:
        cc = [c for c in clean.values() if c <= v]
        if cc:
            full.append((v - max(cc)).total_seconds())
    print("  ├ 티켓완료→검수완료 (사용자 체감)  {}".format(dist(full)))
    print("  ├ 배포→검수완료  {}".format(dist(lead)))
    print("  ├ 유휴(트리거→시작)  {}".format(dist(idle)))
    print("  └ E2E 실행  {}".format(dist(run)))
    bt_t = [t for t in tickets if t["title"].startswith("[Browser Test]")]
    if bt_t:
        print("  발행 티켓 {}건  ".format(len(bt_t)) +
              " · ".join("{} {}".format(k, v) for k, v in Counter(t["status"] for t in bt_t).most_common()))

    # ═════════════════════════════════════════════════════════════════════════
    head("5. 코드리뷰")
    attempted = len(cr_diff) + tags.get("SCOPE_OVERSIZED", 0)
    finished = len(cr_done)
    print("  판수  시도 {} · 완주 {} ({})".format(attempted, finished, pct(finished, attempted)))
    if cr_diff:
        print("  범위  " + " · ".join(
            "{} {}커밋/{}파일/{:,}자".format(d["rng"][:17], d["commits"], d["files"], d["chars"])
            for d in cr_diff if d["npass"] == 1))
    print("  소요  {}".format(dist(cr_done, fmt=lambda s: "{}s".format(int(s)))))
    if cr_tickets:
        print("  지적  생성 {}건 · 게이트 기각 {}건".format(
            sum(a for a, _ in cr_tickets), sum(b for _, b in cr_tickets)))
    live_tags = {k: v for k, v in tags.items() if v}
    print("  태그  " + (" · ".join("{}×{}".format(k, v) for k, v in sorted(live_tags.items())) or "없음"))
    bad = [k for k in ("SCOPE_OVERSIZED", "REVIEW_PROMPT_TOO_LONG", "OVERFLOW_UNREVIEWED",
                       "OVERFLOW_UNKNOWN", "REVIEW_NO_ANSWER") if tags.get(k)]
    print("  판정  " + ("✅ 범위 유실 없음" if not bad else "🔴 유실/중단: " + ", ".join(bad)))
    if cr_summary:
        # ⚠️ 사실만 적는다. `reviewed` 가 섞였다고 곧바로 "미반영"이 아니다 — 창이 배포
        # 시각을 걸치면 배포 **전** 판이 함께 잡힌다. 판정은 "배포 이후 판이 processed 인가"
        # 이고, 그 배포 시각은 이 스크립트가 모른다(스킬이 안다).
        print("  요약 문자열  " + " · ".join(
            "{}×{}".format(k, v) for k, v in Counter(w for _, _, w in cr_summary).most_common())
            + "   (마지막 {} = {})".format(cr_summary[-1][0].strftime("%m-%d %H:%M"), cr_summary[-1][2]))

    # ═════════════════════════════════════════════════════════════════════════
    head("6. 자기치유 · 사람 개입")
    print("  침묵 방지 장치  " + (" · ".join("{}×{}".format(k, v) for k, v in silence.items()) or "발동 없음"))
    if tickets:
        kinds = Counter()
        for t in derived:
            kinds[t["title"].split("]")[0] + "]"] += 1
        print("  파생 티켓  " + (" · ".join("{} {}".format(k, v) for k, v in kinds.most_common()) or "없음"))
    if inflight:
        print("  현재 미종결  " + " · ".join(
            "#{} {} {}".format(r["tid"], r["status"], r["title"][:28]) for r in inflight))
    else:
        print("  현재 미종결  없음")

    # ═════════════════════════════════════════════════════════════════════════
    head("7. 자원 · 인프라")
    logs = sorted(glob.glob(os.path.join(ROOT, "logs", "dev_factory.log*")))
    live = os.path.join(ROOT, "logs", "dev_factory.log")
    print("  로그 파일  회전본 {}개 · 라이브 {:.1f}MB".format(
        len(logs) - 1, os.path.getsize(live) / 1e6 if os.path.exists(live) else 0))
    yday = (now - timedelta(days=1)).strftime("%Y-%m-%d")
    print("  어제 회전본  {}".format(
        "✅ 있음" if os.path.exists(live + "." + yday) else "⚠️ 없음 — 회전이 밀렸는지 확인"))
    try:
        st = os.statvfs(ROOT)
        print("  디스크 여유  {:.1f}GB".format(st.f_bavail * st.f_frsize / 1e9))
    except (AttributeError, OSError):
        pass
    ws = os.path.join(os.path.dirname(ROOT), "factory-workspaces", "isolated_workspaces")
    if os.path.isdir(ws):
        print("  워크스페이스 잔재  {}개".format(len([d for d in os.listdir(ws) if not d.startswith(".")])))

    # ═════════════════════════════════════════════════════════════════════════
    if args.days:
        head("8. 일자별 추이 ({}일)".format(args.days))
        rows = db_rows(
            "SELECT DATE(created_time) d, COUNT(*) n,"
            " SUM(status='COMPLETED') ok, SUM(status='FAILED') fail, SUM(status='CANCELED') cancel,"
            " SUM({}) derived"
            " FROM tickets WHERE created_time > NOW()-INTERVAL {} DAY"
            " GROUP BY d ORDER BY d DESC;".format(derived_sql_expr(), args.days))
        if rows:
            print("  {:<12}{:>6}{:>6}{:>6}{:>8}{:>8}".format("날짜", "등록", "완료", "실패", "취소", "파생"))
            for r in rows:
                print("  {:<12}{:>6}{:>6}{:>6}{:>8}{:>8}".format(
                    r["d"], r["n"], r["ok"], r["fail"], r["cancel"], r["derived"]))

    print("\n" + "=" * 62)
    print("판정선·기준선은 스킬 `factory-daily-monitor` 참조. 이 스크립트는 수치만 낸다.")
    print("=" * 62)


if __name__ == "__main__":
    sys.exit(main())
