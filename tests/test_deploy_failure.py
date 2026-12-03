"""배포 실패 판독의 테스트.

⚠️ **입력은 손으로 지어내지 않는다.** `tests/fixtures/coolify_deploy_logs/` 는 Coolify 가
돌려준 실제 응답이다 — 등록 앱 42개 · 배포 920건 전수에서 나온 **실패 9건 전량** + 성공
대조군 1건. 손으로 쓴 문자열로 테스트하면 "테스트는 초록인데 실전에서 안 도는" 형태가
된다: 예컨대 `npm ERR!` 를 지어 넣으면 통과하지만, 실제 파이프라인은 그 문자열을 한 번도
만들어 내지 않았다(920건에 0건, 실제 접두사는 npm 10+ 의 `npm error`).

⚠️ **부분 스캔은 결론을 뒤집는다.** 같은 날 두 번의 부분 스캔이 각각 4건·5건만 보고
서로 다른 건을 놓쳐, "lockfile 실패는 0건" / "디스크 풀은 없다" 는 **반대되는 오결론**이
나왔다. 앱 목록은 팩토리 DB(`dev_coolify_app_uuid`)가 아니라 Coolify `/applications`
에서 받아야 한다 — DB 에 없는 앱(prod)이 실제로 실패하고 있다. 기대값은 픽스처의
`MANIFEST.json` 이 단일 출처이며, 이 파일은 그것을 읽어 돈다.
"""
import json
from pathlib import Path

import pytest

from app.services.deploy_failure import (
    DETERMINISTIC,
    RETRYABLE,
    classify_failure,
    extract_failure_block,
    extract_failure_reason,
    summarize_reason,
    transient_hint,
)

FIXTURES = Path(__file__).parent / "fixtures" / "coolify_deploy_logs"
MANIFEST = json.loads((FIXTURES / "MANIFEST.json").read_text(encoding="utf-8"))

FAILURES = [e for e in MANIFEST if e["status"] == "failed"]
SUCCESSES = [e for e in MANIFEST if e["status"] != "failed"]


def load(entry: dict) -> str:
    """Coolify 가 주는 모양 그대로 — `logs` 는 항목 배열의 JSON **문자열**이다."""
    return (FIXTURES / entry["file"]).read_text(encoding="utf-8")


def ids(entries):
    return [e["file"].replace(".json", "") for e in entries]


# ---------- 모집단이 줄지 않았는지부터 고정한다 ----------

def test_population_is_the_full_census():
    """픽스처가 조용히 줄면 아래 모든 판단의 근거가 사라진다."""
    assert len(FAILURES) == 9, "실패 9건 전량이어야 한다 (앱 42 · 배포 920 전수)"
    assert len(SUCCESSES) == 1
    for e in MANIFEST:
        assert (FIXTURES / e["file"]).exists(), f"{e['file']} 이 없다"


def test_census_covers_more_than_one_app_and_environment():
    """부분 스캔 재발 방지 — dev 한 앱만 보면 lockfile·prod 실패를 통째로 놓친다."""
    apps = {e["app"] for e in FAILURES}
    assert len(apps) >= 3
    assert any("prod" in e["file"] for e in FAILURES), "prod 실패가 빠졌다"


# ---------- 실측 9건 ----------

@pytest.mark.parametrize("entry", FAILURES, ids=ids(FAILURES))
def test_block_is_extracted_from_real_logs(entry):
    block = extract_failure_block(load(entry))
    assert block, f"{entry['file']}: 실패 블록을 못 찾았다"


@pytest.mark.parametrize("entry", FAILURES, ids=ids(FAILURES))
def test_classification_matches_manifest(entry):
    verdict = classify_failure(extract_failure_block(load(entry)))
    assert verdict == entry["expect_classify"], entry.get("note", "")


def test_the_one_deterministic_failure_is_the_lockfile_one():
    """9건 중 재시도가 무의미한 것은 lockfile 불일치 1건뿐이다.

    ⚠️ 이 비율이 `_DETERMINISTIC_MARKERS` 를 좁게 유지하는 이유다 — 목록이 넓어질수록
    재시도를 못 받는 실패가 늘고, 그 실패는 2026-08-20 처럼 12시간 정체로 돌아온다.
    """
    deterministic = [
        e["file"] for e in FAILURES
        if classify_failure(extract_failure_block(load(e))) == DETERMINISTIC
    ]
    assert deterministic == ["p91_20260730_npm_ci_lockfile.json"]


def test_lockfile_is_caught_although_npm_run_build_passed_first():
    """`npm ci` 는 lockfile 불일치에서만 터지고 팩토리의 `npm run build` 는 못 잡는다.

    "코드 오류는 배포 전에 파이프라인이 이미 거르니 Coolify 실패는 전부 환경 문제"라는
    문장이 틀렸음을 고정한다 — 그 문장을 근거로 이 마커를 지우면 재시도 3회를 헛되이
    태우게 된다(메모리 `factory-bug-package-lock-not-synced`).
    """
    block = extract_failure_block(load(
        next(e for e in FAILURES if "lockfile" in e["file"])
    ))
    assert "npm error" in block and "npm ERR!" not in block
    assert classify_failure(block) == DETERMINISTIC


def test_no_marker_cases_fall_to_retryable():
    """마커가 하나도 없는 실패가 다수다 — 미분류→재시도 비대칭의 근거."""
    unmarked = [
        e["file"] for e in FAILURES
        if not transient_hint(extract_failure_block(load(e)))
        and classify_failure(extract_failure_block(load(e))) == RETRYABLE
    ]
    assert len(unmarked) >= 2, "마커 없는 실패가 사라졌다면 비대칭의 근거를 다시 재야 한다"


@pytest.mark.parametrize("entry", SUCCESSES, ids=ids(SUCCESSES))
def test_successful_deploy_has_no_failure_block(entry):
    """성공 대조군 — 성공 로그에서 실패 블록을 만들어 내면 안 된다."""
    assert extract_failure_block(load(entry)) == ""
    assert extract_failure_reason(load(entry)) == ""


# ---------- 분류는 발췌 길이에 좌우되면 안 된다 ----------

def test_classification_reads_the_whole_block_not_the_tail():
    """진단 문구가 꼬리 밖(앞쪽)에 있어도 분류가 잡아야 한다.

    실측 여유가 없다는 것이 이 분리의 근거다 — lockfile 건은 `npm error` 가 끝에서
    25줄, `from lock file` 은 57줄이라, 꼬리 길이를 분류에 쓰면 어떤 패턴을 고르느냐에
    정확도가 걸린다. 블록 전체를 보면 그 결합이 사라진다(비용 0).
    """
    padding = "\n".join(f"npm install noise line {i}" for i in range(200))
    logs = json.dumps([{
        "output": (
            "Deployment failed: Command execution failed (exit code 1)\n"
            "npm error `npm ci` can only install packages when your package.json "
            "and package-lock.json are in sync.\n" + padding
        )
    }])
    block, reason = extract_failure_block(logs), extract_failure_reason(logs)
    assert "npm ci" not in reason, "전제 확인: 진단 문구는 발췌 밖에 있다"
    assert classify_failure(block) == DETERMINISTIC
    # 발췌로 분류하면 오분류된다 — 이 줄이 회귀 방지의 핵심이다.
    assert classify_failure(reason) == RETRYABLE


def test_lockfile_marker_matches_both_npm_prefixes():
    """접두사는 npm 10 에서 `npm ERR!` → `npm error` 로 바뀌었다. 빌드 이미지의 npm
    버전이 어느 쪽을 낼지 정하므로 둘 다 잡아야 한다(실측은 `npm error` 뿐이다)."""
    for prefix in ("npm ERR!", "npm error"):
        logs = json.dumps([{
            "output": (
                "Deployment failed: Command execution failed (exit code 1)\n"
                f"{prefix} `npm ci` can only install packages when your package.json "
                "and package-lock.json are in sync.\n"
            )
        }])
        assert classify_failure(extract_failure_block(logs)) == DETERMINISTIC


# ---------- 모르면 모른다고 한다 ----------

def test_missing_or_unparseable_logs_yield_empty_and_retryable():
    for logs in (None, "", "not json", "[]", json.dumps([{"output": "그냥 진행 로그"}])):
        assert extract_failure_block(logs) == ""
        assert extract_failure_reason(logs) == ""
        assert classify_failure(extract_failure_block(logs)) == RETRYABLE


def test_summarize_names_the_unknown_case_explicitly():
    assert "원인 미기록" in summarize_reason("")


def test_summarize_folds_newlines_and_caps_length():
    assert summarize_reason("a\n\nb\nc") == "a / b / c"
    assert len(summarize_reason("x" * 5000)) <= 301
