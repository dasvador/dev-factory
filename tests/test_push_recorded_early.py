"""push 가 끝난 티켓은 문서 캐시 갱신 **전에** commit_hash 를 DB 에 남긴다.

원격엔 커밋이 있는데 commit_hash 가 메모리에만 있는 채로 문서 캐시 갱신(모델 호출, 수 분)을
지나다 프로세스가 죽으면, 재시작 복구(`recover_stuck_tickets`)와 임대 회수(`ticket_claim`)가
commit_hash NULL 을 보고 처음부터 다시 실행한다 → 같은 내용의 커밋이 중복된다.

`_process_ticket_in_scope` 는 수백 줄짜리 한 함수라 실행 하네스가 없다. 그래서 다른 회귀 테스트와 같이
소스 구조를 본다: publish 와 캐시 갱신 사이에, 실패 경로(return 으로 끝나는 블록)가 아니라
`success and commit_hash` 조건 아래에서 `await db.commit()` 이 돌아야 한다.
"""

import ast
from pathlib import Path

_SRC = Path(__file__).resolve().parents[1] / "app" / "services" / "ticket_executor.py"


def _process_ticket_fn() -> ast.AsyncFunctionDef:
    tree = ast.parse(_SRC.read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if isinstance(node, ast.AsyncFunctionDef) and node.name == "_process_ticket_in_scope":
            return node
    raise AssertionError("_process_ticket_in_scope 가 없다")


def _call_line(fn, attr: str) -> int:
    lines = [n.lineno for n in ast.walk(fn)
             if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute) and n.func.attr == attr]
    assert lines, f"{attr} 호출을 찾지 못했다"
    return min(lines)


def _is_db_commit(node) -> bool:
    return (isinstance(node, ast.Await) and isinstance(node.value, ast.Call)
            and isinstance(node.value.func, ast.Attribute) and node.value.func.attr == "commit"
            and isinstance(node.value.func.value, ast.Name) and node.value.func.value.id == "db")


def _early_commits(fn):
    """publish 와 첫 캐시 갱신 사이에서, success·commit_hash 둘 다 보는 if 아래의 db.commit()."""
    publish = _call_line(fn, "_publish_commit")
    cache = min(_call_line(fn, "bootstrap_project_structure"),
                _call_line(fn, "update_documents_from_changes"))
    hits = []
    for node in ast.walk(fn):
        if not isinstance(node, ast.If) or not (publish < node.lineno < cache):
            continue
        if ast.unparse(node.test) != "success and commit_hash":
            continue  # 이름만 보면 `not success and …`·`success or …` 가 통과한다(리뷰 변이)
        if any(isinstance(s, ast.Return) for s in ast.walk(node)):
            continue  # 실패 경로(커밋하고 return)는 이 보장이 아니다
        hits += [s for s in node.body if isinstance(s, ast.Expr) and _is_db_commit(s.value)]
    return hits, publish, cache


def test_commit_hash_is_committed_between_push_and_cache_update():
    hits, publish, cache = _early_commits(_process_ticket_fn())
    assert hits, (
        f"push({publish}줄) 뒤, 문서 캐시 갱신({cache}줄) 전에 `if success and commit_hash: "
        "await db.commit()` 이 없다 — 그 사이에 죽으면 이미 push 된 티켓이 다시 실행된다")


def test_early_commit_comes_after_hash_and_solution_are_set():
    fn = _process_ticket_fn()
    hits, _, _ = _early_commits(fn)
    assert hits
    commit_line = hits[0].lineno
    assigned = {}
    for node in ast.walk(fn):
        if isinstance(node, ast.Assign):
            for t in node.targets:
                if (isinstance(t, ast.Attribute) and isinstance(t.value, ast.Name)
                        and t.value.id == "ticket" and t.attr in ("commit_hash", "solution")
                        and isinstance(node.value, ast.Name)):  # 성공 경로의 `= commit_hash` / `= execution_result`
                    assigned.setdefault(t.attr, []).append(node.lineno)
    for attr in ("commit_hash", "solution"):
        assert any(line < commit_line for line in assigned.get(attr, [])), (
            f"ticket.{attr} 를 이른 커밋({commit_line}줄) 전에 채워야 복구된 티켓에 남는다")
