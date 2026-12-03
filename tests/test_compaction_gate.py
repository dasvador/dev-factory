"""압축 게이트 — 검토한 문서가 푸시되는지, 그리고 무엇을 거부하는지.

배경. `--apply` 는 압축을 **한 번 더 호출**해서, 사람이 본 판이 아니라 그 자리에서 새로 뽑은
다른 판을 푸시하고 있었다. 압축은 비결정적이다 — 같은 입력·같은 목표로 돌린 p82 두 판이
경로 유지 **52% / 90%** 로 갈렸다(28,383자 vs 42,496자). 그러니 dry-run 에서 90% 를 보고
승인해도 52% 가 푸시될 수 있었고, 그 상태에서는 어떤 게이트를 붙여도 무의미하다
(게이트를 통과한 문서와 푸시되는 문서가 별개니까).

이 파일이 고정하는 것:
  1. `--apply` 는 **검토된 후보 파일을** 푸시한다 (그리고 원본이 그 사이 바뀌었으면 거부)
  2. 무엇을 잃었는지로 판정한다 — 핵심 경로는 비율이 아니라 전부-아니면-거부
  3. 판정 순서: 핵심 경로 → 유지율 → (안전장치) 목표 착지
"""
import hashlib
import importlib.util
import json
from pathlib import Path

import pytest

_SPEC = importlib.util.spec_from_file_location(
    "compact_script", Path(__file__).resolve().parents[1] / "scripts" / "compact_project_structure.py")
cs = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(cs)


def _doc(paths, sections=3, filler="설명."):
    out = ["# Project Structure\n"]
    for i in range(sections):
        out.append(f"## 섹션{i}\n")
    for p in paths:
        out.append(f"- `{p}` — {filler}")
    return "\n".join(out) + "\n"


BASE = [
    "src/app/page.tsx",
    "src/app/api/auth/password/reset/route.ts",
    "src/lib/auth/account.ts",
    "src/lib/auth/rate-limit.ts",
    "src/components/Card.tsx",
    "src/components/List.tsx",
    "src/test/setup.ts",
    "scripts/start.sh",
]


# --------------------------------------------------------------------------
# 1. 무엇이 핵심 경로인가
# --------------------------------------------------------------------------

@pytest.mark.parametrize("path", [
    "src/app/api/auth/password/reset/route.ts",   # 라우트
    "src/app/mypage/page.tsx",
    "src/app/login",                              # 디렉토리 표기도 같은 라우트다
    "src/lib/auth/account.ts",                    # 공유 라이브러리
    "src/lib/db.ts",
])
def test_critical_paths_are_recognised(path):
    assert cs._critical({path}), f"{path} 가 핵심으로 안 잡힌다"


def test_criticality_does_not_depend_on_notation():
    """⚠️ 초판은 `page.tsx` 같은 파일형만 잡아서 `src/app/login` 은 핵심에서 빠졌다.

    실측: p80 후보가 `src/app/login` 을 잃었는데 **핵심 23/23 통과**로 나왔다 — 로그인
    라우트가 지도에서 사라졌는데 게이트가 통과시킨 것이다. 같은 라우트가 표기 방식에 따라
    핵심에 들었다 빠졌다 하면 게이트가 아니다.
    """
    assert cs._critical({"src/app/login"}) == cs._critical({"src/app/login/page.tsx"})
    assert cs._critical({"src/app/login/"}) == cs._critical({"src/app/login/page.tsx"})

    # 그리고 표기가 바뀐 것은 **소실이 아니다**
    old = _doc(["src/app/login", "src/components/Card.tsx"])
    new = _doc(["src/app/login/page.tsx", "src/components/Card.tsx"])
    assert cs._score(old, new)["lost_critical"] == []


@pytest.mark.parametrize("path", [
    "src/components/Card.tsx",
    "src/test/setup.ts",
    "scripts/start.sh",
    "src/hooks/useThing.ts",
])
def test_ordinary_paths_are_not_critical(path):
    assert cs._critical({path}) == set()


# --------------------------------------------------------------------------
# 2. 판정 — 무엇을 잃었나가 얼마나 잃었나보다 앞선다
# --------------------------------------------------------------------------

def test_losing_one_shared_library_is_refused_even_at_high_retention():
    """실측: p80 최선 후보가 89개 중 4개만 잃어 유지율 96% 였는데, 그 4개 중 3개가
    `src/lib/auth/*` 한 덩어리였다. 비율로는 훌륭해 보이지만 그 지도를 받은 다음 티켓은
    rate-limit 을 새로 만든다 — 이 문서의 존재 이유가 정확히 그걸 막는 것이다."""
    old = _doc(BASE)
    new = _doc([p for p in BASE if p != "src/lib/auth/rate-limit.ts"])
    s = cs._score(old, new)
    assert s["retention"] >= 0.85, "이 표본은 유지율이 높아야 의미가 있다"
    reason = cs._gate(s, target=12_000)
    assert reason and "핵심 경로" in reason
    assert "src/lib/auth/rate-limit.ts" in reason, "무엇이 빠졌는지 말해야 원인을 찾는다"


def test_losing_a_route_is_refused():
    """거부 사유는 **정규화된 키**로 적힌다(`.../reset`), 표기별로 갈리지 않게."""
    old = _doc(BASE)
    new = _doc([p for p in BASE if not p.endswith("route.ts")])
    reason = cs._gate(cs._score(old, new), target=12_000)
    assert reason and "src/app/api/auth/password/reset" in reason


def test_losing_only_ordinary_paths_can_pass():
    """모든 손실을 막으면 압축 자체가 불가능하다 — 산문·보조 파일은 줄어도 된다."""
    old = _doc(BASE)
    new = _doc([p for p in BASE if p != "src/test/setup.ts"])
    assert cs._gate(cs._score(old, new), target=12_000) is None


def test_bulk_loss_is_refused_by_the_retention_floor():
    old = _doc(BASE + [f"src/components/C{i}.tsx" for i in range(40)])
    new = _doc([p for p in BASE if "lib" not in p][:3])
    reason = cs._gate(cs._score(old, new), target=12_000)
    assert reason  # 핵심 경로든 유지율이든 잡혀야 한다


def test_a_prose_report_is_refused():
    old = _doc(BASE)
    s = cs._score(old, "작업을 마쳤습니다.\n")
    assert cs._gate(s, target=12_000)


# --------------------------------------------------------------------------
# 3. 산출 크기는 판정에 쓰지 않는다
# --------------------------------------------------------------------------

def test_landing_far_below_target_is_not_a_reason_to_reject():
    """한때 "목표를 크게 미달한 판은 그만큼 내용을 잃었다"는 하한을 뒀다가 뺐다.

    실측이 두 번 반증한다 — p82 는 목표의 60% 에 착지해 유지율 52% 였지만, p80 은 59% 에
    착지해 유지율 **99%** 였다. 같은 미달률에서 정반대다. 그리고 그 하한을 켠 채 p80 을
    3회 돌렸더니 **유지율 98%·99% 를 거부하고 97% 를 채택했다** — 오거부만 만들었다.
    p82 의 나쁜 판은 유지율 게이트(52% < 75%)만으로 이미 걸린다.
    """
    old = _doc(BASE)
    new = _doc(BASE)                        # 손실 0
    s = cs._score(old, new)
    for ratio in (0.9, 0.6, 0.3):           # 목표의 90% / 60% / 30% 에 착지
        assert cs._gate(s, target=int(s["tokens"] / ratio)) is None, \
            f"목표의 {ratio:.0%} 착지가 거부됐다 — 크기는 판정 근거가 아니다"


# --------------------------------------------------------------------------
# 3-b. 없는 걸 더하지 않았나 — 개수가 아니라 실재로 판정한다
# --------------------------------------------------------------------------

def test_new_paths_that_exist_in_the_repo_are_fine(tmp_path):
    """신규 경로 자체는 정상일 수 있다.

    실측: p80 후보의 신규 5개가 전부 실재했고, `src/test/components/mypage/` 를 개별
    테스트 파일로 **펼친** 것이었다(오히려 상세해졌다). 그러니 "신규 = 0이어야 정상"은
    오거부다.
    """
    (tmp_path / "src" / "lib" / "auth").mkdir(parents=True)
    (tmp_path / "src" / "lib" / "auth" / "otp.ts").write_text("x", encoding="utf-8")
    old = _doc(["src/lib/auth"])
    new = _doc(["src/lib/auth", "src/lib/auth/otp.ts"])
    s = cs._score(old, new, repo_root=str(tmp_path))
    assert s["added_paths"] == ["src/lib/auth/otp.ts"]
    assert s["invented_paths"] == []
    assert cs._gate(s, target=12_000) is None


def test_a_path_that_exists_nowhere_is_reported_but_not_refused(tmp_path):
    """압축은 저장소 접근 없이 돈다 — 원본에도 저장소에도 없는 경로는 지어낸 것이다.

    ⚠️ 그래도 **거부하지는 않는다.** 압축은 연 몇 회, 사람이 dry-run 을 보고 실행하며,
    나쁘면 `git revert` 한 번이다. 실측으로 지어낸 사례가 아직 0건이고(p80 후보의 신규
    5개는 전부 실재), 사람이 목록을 보고 판단하는 편이 오거부보다 싸다. 보고는 한다.
    """
    (tmp_path / "src" / "components").mkdir(parents=True)
    (tmp_path / "src" / "components" / "Card.tsx").write_text("x", encoding="utf-8")
    old = _doc(["src/components/Card.tsx"])
    new = _doc(["src/components/Card.tsx", "src/components/Imaginary.tsx"])
    s = cs._score(old, new, repo_root=str(tmp_path))
    assert s["invented_paths"] == ["src/components/Imaginary.tsx"], "보고는 해야 한다"
    assert cs._gate(s, target=12_000) is None, "거부하지는 않는다"


def test_without_a_clone_the_existence_check_is_skipped():
    """클론이 없으면 판단하지 않는다 — 모르는 것을 거부 근거로 쓰지 않는다."""
    old = _doc(["src/components/Card.tsx"])
    new = _doc(["src/components/Card.tsx", "src/components/Imaginary.tsx"])
    s = cs._score(old, new, repo_root=None)
    assert s["invented_paths"] == []
    assert cs._gate(s, target=12_000) is None


def test_a_directory_route_counts_as_existing_via_its_entry_file(tmp_path):
    """`src/app/login` 은 디렉토리라 그 자체로 존재하지만, 문서가 라우트를 디렉토리로
    적는 관행이 있으므로 진입점 파일로도 확인한다."""
    (tmp_path / "src" / "app" / "login").mkdir(parents=True)
    (tmp_path / "src" / "app" / "login" / "page.tsx").write_text("x", encoding="utf-8")
    assert cs._repo_has(str(tmp_path), "src/app/login")
    assert cs._repo_has(str(tmp_path), "src/app/login/")
    assert not cs._repo_has(str(tmp_path), "src/app/nowhere")


def test_the_one_real_bad_run_is_still_caught_by_critical_paths_alone():
    """하한을 전부 뺀 뒤에도 실측으로 유일하게 나빴던 판(p82 유지 52%)은 잡혀야 한다.

    잡는 것은 유지율이 아니라 **핵심 경로**다 — 그 판이 잃은 것에
    `src/app/api/auth/password/{forgot,reset,resend-code}/route.ts` 가 있었다.
    그래서 유지율 하한 없이도 거부된다. 하한이 없어도 되는 근거가 이것이다.
    """
    old = _doc(BASE + [f"src/components/C{i}.tsx" for i in range(20)])
    new = _doc([p for p in BASE if not p.startswith("src/app/")]
               + [f"src/components/C{i}.tsx" for i in range(20)])
    s = cs._score(old, new)
    assert s["retention"] > 0.8, "유지율만 보면 통과했을 판이어야 의미가 있다"
    reason = cs._gate(s, target=12_000)
    assert reason and "핵심 경로" in reason


# --------------------------------------------------------------------------
# 4. --apply 는 검토된 후보를 푸시한다
# --------------------------------------------------------------------------

def test_candidate_roundtrip_preserves_the_reviewed_bytes(tmp_path):
    old, new = _doc(BASE), _doc(BASE[:6])
    p = str(tmp_path / "cand.md")
    cs._save_candidate(p, new, old)
    assert cs._load_candidate(p, old) == new


def test_candidate_from_a_different_source_is_refused(tmp_path):
    """후보를 만든 뒤 저장소의 문서가 바뀌었다면(티켓이 재생성했다면) 그 후보를 푸시하는 것은
    되돌리기다. 해시로 막는다."""
    old, new = _doc(BASE), _doc(BASE[:6])
    p = str(tmp_path / "cand.md")
    cs._save_candidate(p, new, old)
    moved_on = old + "\n- `src/lib/new-thing.ts` — 새로 생김.\n"
    with pytest.raises(RuntimeError) as e:
        cs._load_candidate(p, moved_on)
    assert "다른 원본" in str(e.value)


def test_candidate_meta_records_the_source_hash(tmp_path):
    old, new = _doc(BASE), _doc(BASE[:6])
    p = str(tmp_path / "cand.md")
    cs._save_candidate(p, new, old)
    meta = json.loads(Path(p + ".meta.json").read_text(encoding="utf-8"))
    assert meta["source_sha256"] == hashlib.sha256(old.encode("utf-8")).hexdigest()


def test_a_hand_edited_candidate_is_still_gated(tmp_path):
    """사람이 빠진 줄을 되살려 넣는 것이 계통적 손실의 처방이다. 그 편집본도 게이트를
    다시 통과해야 한다 — 사람이 고쳤다는 이유로 통과시키면 게이트가 없는 것과 같다."""
    old = _doc(BASE)
    broken = _doc([p for p in BASE if p != "src/lib/auth/account.ts"])
    assert cs._gate(cs._score(old, broken), target=12_000)      # 편집 전: 거부
    fixed = broken.rstrip("\n") + "\n- `src/lib/auth/account.ts` — 계정 헬퍼.\n"
    assert cs._gate(cs._score(old, fixed), target=12_000) is None   # 편집 후: 통과
