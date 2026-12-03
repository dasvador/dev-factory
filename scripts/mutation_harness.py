#!/usr/bin/env python3
"""변이 하네스 — 테스트가 **무엇을 지키고 있는지** 재는 도구.

한 번에 한 곳씩 운영 코드를 망가뜨리고, **관련 테스트가 그걸 잡는지** 본다.
안 잡히면(= 여전히 전부 통과하면) 그 줄은 **검증 밖**이다.

커버리지와 다른 축이다: 커버리지는 "실행조차 안 되는 코드"를, 변이는 "실행은 되는데
틀려도 아무도 모르는 코드"를 찾는다. 이 저장소는 후자로 두 번 데였다 — #194 에서
하한 검사를 통째로 지워도 23건이 전부 통과했고, PR #201 에서 계약 감시 테스트가 이미
빨간 채로 몇 주간 방치돼 코드가 되돌아가도 몰랐을 상태였다.

## 쓰는 법 (리눅스에서. 판정 플랫폼은 리눅스다 — 팩토리가 거기서 돈다)

    REPO/PY 상수를 격리 클론과 테스트 venv 로 맞추고 (factory-regression-baseline 메모의
    /tmp 레시피 참조), TARGETS 에 (파일, 함수) 를 넣은 뒤:

        python -u scripts/mutation_harness.py

    ⚠️ `-u` 로 돌릴 것. 안 그러면 stdout 이 버퍼링돼 진행 상황이 안 보인다.

## 실측 (2026-08-05)

    게이트·판정 13함수     85 변이 / 17 생존   잡힘율 80%
      -> 구멍 4개를 덮은 뒤 (PR #202)          해당 4함수 79% -> 87%
    ticket_executor 14함수 152 변이 / 107 생존 잡힘율 30%
      -> _process_ticket 21%, process_pending_tickets 10%

## ⚠️ 이 도구를 만들며 밟은 함정 3개 (전부 **과탐**을 냈다)

1. **주석·독스트링·로그 문자열을 변이시켰다.** 1차에서 생존 34건 중 32건이 그 잡음
   (`상수변경 3133->3134 | 왜 필요한가(실측 #3133)` 는 주석을 고친 것). `masked_spans`
   가 컬럼 단위로 막는다 — 줄 단위 필터로는 부족하다(Python 3.12 는 f-string 내부를
   FSTRING_MIDDLE 로 쪼개 `tokenize.STRING` 만 걸러도 샌다)
2. **바이트코드 캐시 오염.** `run()` 주석 참조. 양방향으로 틀린다
3. **판정은 "기준선 대비 신규 실패"여야 한다** — 원래 빨간 테스트가 있으면 변이와
   무관하게 빨갛다(#194 가 같은 이유로 이 방식을 썼다)

즉 **도구 자체를 먼저 검증해야 한다.** 생존 목록이 나오면 그대로 믿지 말고 표본을
눈으로 확인할 것.
"""
import ast
import io
import os
import re
import subprocess
import sys
import time

REPO = "/tmp/regr_check"
PY = "/tmp/testvenv/bin/python"

TARGETS = [
    ("app/services/browser_test_service.py", "decide_bug_actions"),
    ("app/services/browser_test_service.py", "should_mark_verified"),
    ("app/services/browser_test_service.py", "_same_bug"),
    ("app/services/browser_test_service.py", "_title_matches"),
    ("app/services/browser_test_service.py", "_normalize_error"),
    ("app/services/spec_code_verifier.py", "gate_corrections"),
    ("app/services/spec_flow_service.py", "gate_flow"),
    ("app/services/code_review_service.py", "gate_issues"),
    ("app/services/project_intake_service.py", "deploy_gates"),
    ("app/services/db_ops_service.py", "check_guardrails"),
    ("app/services/db_ops_service.py", "check_negated_blocks"),
    ("app/services/db_ops_service.py", "validate_csv_preload"),
    ("app/services/failure_gate.py", "blocking_failure"),
]

# 이미 측정한 다른 대상들. 재현하려면 위 TARGETS 를 이걸로 바꾼다 — 파일을 손으로 고치지
# 않고도 무엇을 쟀는지 알 수 있게 남긴다.
#
#   ticket_executor 14함수 (2026-08-05): 152 변이 / 107 생존 / 잡힘율 30%
#     process_pending_tickets 는 그 뒤 tests/test_pending_ticket_selection.py 로 80% 가 됐다.
TICKET_EXECUTOR_TARGETS = [
    ("app/services/ticket_executor.py", f)
    for f in ("_process_ticket", "_process_db_operation_ticket", "process_pending_tickets",
              "_set_ticket_failed_if_not_canceled", "_db_op_csv_plans",
              "_run_auto_test_execution", "_resolve_api_keys_for_template",
              "_set_ticket_registered_for_conflict", "_check_required_inputs",
              "_analyze_recent_tickets", "_db_op_csv_load", "recover_failed_tickets",
              "stop_ticket", "_record_ticket_knowledge")
]

FLIPS = [
    (">=", ">"), ("<=", "<"), (" == ", " != "), (" != ", " == "),
    (" and ", " or "), (" not ", " "), (" in ", " not in "),
]


def tests_for(module_path):
    """그 모듈을 참조하는 테스트 파일. 없으면 빈 목록(= 검증 자체가 없음)."""
    mod = os.path.basename(module_path)[:-3]
    out = []
    tdir = os.path.join(REPO, "tests")
    for fn in sorted(os.listdir(tdir)):
        if not (fn.startswith("test_") and fn.endswith(".py")):
            continue
        try:
            if mod in io.open(os.path.join(tdir, fn), encoding="utf-8").read():
                out.append("tests/" + fn)
        except OSError:
            pass
    return out


def func_range(src, name):
    tree = ast.parse(src)
    for n in ast.walk(tree):
        if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.name == name:
            return n.lineno, n.end_lineno, n
    return None, None, None


def masked_spans(src):
    """줄번호 -> 문자열·주석이 차지한 (시작열, 끝열) 목록.

    ⚠️ **줄 단위 필터로는 부족하다.** Python 3.12 는 f-string 내부를 FSTRING_MIDDLE 등
    별도 토큰으로 쪼개므로, `tokenize.STRING` 만 걸러내면 메시지 문자열 줄이 "코드"로
    잡힌다. 1차 실행에서 생존 34건 중 32건, 2차에서도 30건 중 17건이 그 잡음이었다.
    그래서 **컬럼 범위**로 마스킹하고, 그 밖에서만 변이시킨다.
    """
    import tokenize
    from io import StringIO
    spans = {}
    STRINGY = {tokenize.STRING, tokenize.COMMENT}
    for extra in ("FSTRING_START", "FSTRING_MIDDLE", "FSTRING_END"):
        t = getattr(tokenize, extra, None)
        if t is not None:
            STRINGY.add(t)
    try:
        for tok in tokenize.generate_tokens(StringIO(src).readline):
            if tok.type not in STRINGY:
                continue
            for ln in range(tok.start[0], tok.end[0] + 1):
                a = tok.start[1] if ln == tok.start[0] else 0
                b = tok.end[1] if ln == tok.end[0] else 10_000
                spans.setdefault(ln, []).append((a, b))
    except (tokenize.TokenError, IndentationError):
        pass
    return spans


def _outside(idx, spans_for_line):
    return not any(a <= idx < b for a, b in spans_for_line)


def mutants(src, name):
    """(설명, 새 소스) 목록."""
    lo, hi, node = func_range(src, name)
    if lo is None:
        return []
    lines = src.splitlines(keepends=True)
    masks = masked_spans(src)
    out = []

    # ① 가드 삭제 — `if ...: return/raise` 블록 통째로
    for n in ast.walk(node):
        if isinstance(n, ast.If) and lo <= n.lineno <= hi:
            body_kinds = {type(s) for s in n.body}
            if body_kinds <= {ast.Return, ast.Raise, ast.Continue, ast.Pass}:
                a, b = n.lineno - 1, n.end_lineno
                if n.orelse:
                    continue
                new = lines[:a] + lines[b:]
                desc = f"가드삭제 L{n.lineno}: {lines[a].strip()[:64]}"
                out.append((desc, "".join(new)))

    # ② 비교·논리 뒤집기 / 상수 ±1
    for i in range(lo - 1, hi):
        ln = lines[i]
        sp = masks.get(i + 1, [])
        for a, b in FLIPS:
            j = ln.find(a)
            while j != -1 and not _outside(j, sp):
                j = ln.find(a, j + 1)
            if j != -1:
                new_ln = ln[:j] + b + ln[j + len(a):]
                out.append((f"뒤집기 L{i+1}: '{a.strip()}'->'{b.strip()}' | {ln.strip()[:50]}",
                            "".join(lines[:i] + [new_ln] + lines[i + 1:])))
                break
        for m in re.finditer(r"(?<![\w.])(\d+)(?![\w.])", ln):
            if m.group(1) in ("0", "1") or not _outside(m.start(1), sp):
                continue
            v = int(m.group(1))
            new_ln = ln[:m.start(1)] + str(v + 1) + ln[m.end(1):]
            out.append((f"상수변경 L{i+1}: {v}->{v+1} | {ln.strip()[:50]}",
                        "".join(lines[:i] + [new_ln] + lines[i + 1:])))
            break
    return out


def run(tests):
    if not tests:
        return None
    # ⚠️ **바이트코드 캐시를 반드시 끈다.** `.pyc` 무효화는 (source mtime, size) 기준인데,
    # `==` -> `!=` 나 상수 N -> N+1 같은 **같은 길이** 변이가 같은 초에 쓰이면 무효화되지
    # 않아 **직전 변이(또는 원본)의 바이트코드가 그대로 실행된다.** 그러면 살아남은 변이가
    # 죽은 것으로도, 죽은 변이가 살아남은 것으로도 보고돼 **양방향으로 틀린다**.
    # PR #202 리뷰어가 자기 하네스에서 이 함정을 밟았다(변이가 없는데 기준선이 빨갛게 나옴).
    env = dict(os.environ, PYTHONDONTWRITEBYTECODE="1")
    subprocess.run(["find", REPO, "-name", "__pycache__", "-type", "d",
                    "-exec", "rm", "-rf", "{}", "+"], capture_output=True)
    r = subprocess.run([PY, "-B", "-m", "pytest", "-q", "-p", "no:cacheprovider",
                        "-x", "--no-header"] + tests,
                       cwd=REPO, capture_output=True, text=True, timeout=900, env=env)
    return r.returncode == 0          # True = 전부 통과


def main():
    print(f"{'대상':52s} {'변이':>5s} {'잡힘':>5s} {'생존':>5s}  테스트파일")
    total_m = total_s = 0
    survivors = []

    for path, fname in TARGETS:
        full = os.path.join(REPO, path)
        src = io.open(full, encoding="utf-8").read()
        tests = tests_for(path)
        base_ok = run(tests)
        if base_ok is None:
            print(f"{path.split('/')[-1]}::{fname:32s} {'-':>5s} {'-':>5s} {'-':>5s}  ⚠️ 테스트 없음")
            continue
        if not base_ok:
            print(f"{path.split('/')[-1]}::{fname:32s} {'-':>5s} {'-':>5s} {'-':>5s}  ⚠️ 기준선이 이미 빨감 — 건너뜀")
            continue

        muts = mutants(src, fname)
        caught = surv = 0
        try:
            for desc, newsrc in muts:
                io.open(full, "w", encoding="utf-8").write(newsrc)
                ok = run(tests)
                if ok:                      # 변이했는데 전부 통과 = 못 잡음
                    surv += 1
                    survivors.append((path, fname, desc))
                else:
                    caught += 1
        finally:
            io.open(full, "w", encoding="utf-8").write(src)

        total_m += len(muts)
        total_s += surv
        print(f"{path.split('/')[-1]}::{fname:32s} {len(muts):5d} {caught:5d} {surv:5d}  {len(tests)}개")

    print(f"\n총 변이 {total_m} / 생존(검증 밖) {total_s}"
          f"  = 잡힘율 {(total_m-total_s)/total_m:.0%}" if total_m else "")
    print("\n=== 생존한 변이 (테스트가 못 잡는 곳) ===")
    for path, fname, desc in survivors:
        print(f"  {os.path.basename(path)}::{fname}")
        print(f"      {desc}")


if __name__ == "__main__":
    t0 = time.time()
    main()
    print(f"\n소요 {time.time()-t0:.0f}초")
