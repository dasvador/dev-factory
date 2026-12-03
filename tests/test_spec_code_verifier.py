"""Tests for the spec ↔ code verification gate (app/services/spec_code_verifier.py).

The gate is what makes the feature trustworthy: the model only *proposes* corrections,
and nothing is applied unless the CODE proves it. These tests use the real incident that
motivated the feature (project 80): the spec kept the dead contract-status label 「利用中」
after ticket #2344 renamed it to 「サービス提供中」 — while billing legitimately still uses
「利用中」 for its subscription badge, so a blanket token replacement would corrupt the spec.
"""

import pytest

from app.services.spec_code_verifier import (
    Correction, gate_corrections, _is_evidence_path, _parse_corrections,
    MAX_SPAN_CHARS,
)

# The spec text as it actually was: the stale ladder AND a legitimate billing 利用中.
SPEC = """## 4. 이용자 상세·계약 관리

- 계약 상태는 4단계로 관리된다: 契約前 → 契約済み(サービス待機) → 利用中 → 終了. 종료 상태 이용자도 법정 보존 요건으로 시스템에 유지된다.

## 16. 빌링·구독

- 상태 배지: 利用中(녹색) / お試し期間中(파란색) / 解約予定(회색).
"""

LADDER = "계약 상태는 4단계로 관리된다: 契約前 → 契約済み(サービス待機) → 利用中 → 終了."
LADDER_FIXED = "계약 상태는 4단계로 관리된다: 契約前(インテーク) → 契約済み(サービス待機) → サービス提供中 → 終了."


@pytest.fixture()
def clone(tmp_path):
    """A stand-in repo clone: elderly page has the NEW label, billing has 利用中."""
    elderly = tmp_path / "src" / "app" / "elderly" / "[id]"
    elderly.mkdir(parents=True)
    (elderly / "page.tsx").write_text(
        "const msg = 'サービス提供を開始します。契約状態を「サービス提供中」に変更しますか？';",
        encoding="utf-8",
    )
    billing = tmp_path / "src" / "app" / "billing"
    billing.mkdir(parents=True)
    (billing / "BillingClient.tsx").write_text(
        "return { label: '利用中', className: styles.badgeGreen };", encoding="utf-8",
    )
    tests = tmp_path / "src" / "test" / "app" / "elderly"
    tests.mkdir(parents=True)
    # A test file can assert anything (incl. the new label) — it must never count as evidence.
    (tests / "detail-page.test.tsx").write_text(
        "expect(statusEl).toHaveTextContent('サービス提供中');", encoding="utf-8",
    )
    return tmp_path


def candidate(**over):
    base = {
        "op": "replace",
        "wrong": LADDER,
        "correct": LADDER_FIXED,
        "stale_token": "利用中",
        "code_token": "サービス提供中",
        "evidence_file": "src/app/elderly/[id]/page.tsx",
        "reason": "이용자 계약 상태 3단계 라벨",
    }
    base.update(over)
    return base


def test_applies_a_code_proven_correction(clone):
    r = gate_corrections(SPEC, [candidate()], clone)
    assert len(r.applied) == 1 and not r.rejected
    assert "サービス提供中 → 終了" in r.spec_markdown
    assert "契約前(インテーク)" in r.spec_markdown


def test_billing_label_is_left_alone(clone):
    """The whole point of span-based replacement: 利用中 is still correct in billing."""
    r = gate_corrections(SPEC, [candidate()], clone)
    assert "상태 배지: 利用中(녹색)" in r.spec_markdown
    assert r.spec_markdown.count("利用中") == 1  # only billing's remains


def test_rejects_ambiguous_span(clone):
    """A span that occurs more than once is not a safe anchor — replace nothing."""
    r = gate_corrections(SPEC + SPEC, [candidate()], clone)
    assert not r.applied
    assert any("ambiguous" in why for _, why in r.rejected)
    assert r.spec_markdown == SPEC + SPEC


def test_rejects_when_new_value_absent_from_evidence(clone):
    """Hallucinated evidence: the file doesn't contain the value the model claims."""
    r = gate_corrections(SPEC, [candidate(evidence_file="src/app/billing/BillingClient.tsx")], clone)
    assert not r.applied
    assert any("absent from" in why or "still present" in why for _, why in r.rejected)
    assert r.spec_markdown == SPEC


def test_rejects_test_file_evidence(clone):
    """Tests can assert stale values — never accept them as proof."""
    r = gate_corrections(SPEC, [candidate(evidence_file="src/test/app/elderly/detail-page.test.tsx")], clone)
    assert not r.applied
    assert any("production source" in why for _, why in r.rejected)


def test_rejects_missing_evidence_file(clone):
    r = gate_corrections(SPEC, [candidate(evidence_file="src/app/nope/page.tsx")], clone)
    assert not r.applied
    assert any("not found" in why for _, why in r.rejected)


def test_rejects_span_not_present_in_spec(clone):
    r = gate_corrections(SPEC, [candidate(wrong="이 문장은 사양서에 없다 — 지어낸 스팬")], clone)
    assert not r.applied
    assert any("not found in spec" in why for _, why in r.rejected)


def test_rejects_path_escape(clone):
    r = gate_corrections(SPEC, [candidate(evidence_file="../../../etc/passwd")], clone)
    assert not r.applied
    assert r.spec_markdown == SPEC


def test_rejects_token_not_actually_swapped(clone):
    """stale_token must leave, code_token must enter — otherwise the pair is incoherent."""
    r = gate_corrections(SPEC, [candidate(correct=LADDER)], clone)  # correct == wrong
    assert not r.applied
    r2 = gate_corrections(SPEC, [candidate(stale_token="終了")], clone)  # stale stays in `correct`
    assert not r2.applied


def test_rejects_oversized_span(clone):
    r = gate_corrections(SPEC, [candidate(wrong="x" * (MAX_SPAN_CHARS + 1))], clone)
    assert not r.applied


def test_empty_candidates_is_a_no_op(clone):
    r = gate_corrections(SPEC, [], clone)
    assert r.spec_markdown == SPEC and not r.applied and not r.changed


def test_evidence_path_classifier():
    assert _is_evidence_path("src/app/elderly/[id]/page.tsx")
    assert not _is_evidence_path("src/test/x.tsx")
    assert not _is_evidence_path("src/app/foo.test.tsx")
    assert not _is_evidence_path("documents/spec.md")
    assert not _is_evidence_path("README.md")


def test_parse_corrections_marked_and_malformed():
    ok = _parse_corrections(
        'blah <<<CORRECTIONS_JSON>>>{"corrections":[{"wrong":"a"}]}<<<END_CORRECTIONS_JSON>>> tail'
    )
    assert ok == [{"wrong": "a"}]
    assert _parse_corrections("no json here") is None
    assert _parse_corrections('{"corrections":[]}') == []


def test_correction_dataclass_roundtrip(clone):
    r = gate_corrections(SPEC, [candidate()], clone)
    c = r.applied[0]
    assert isinstance(c, Correction)
    assert c.code_token == "サービス提供中" and c.evidence_file.endswith("page.tsx")


# --- op="add": a rule that exists in the code but is MISSING from the spec ----------
#
# QA (project 80) reported: "계약 전 상태에서는 보험정보·면담기록 탭만 노출된다"는 내용이
# 사양서에 없다. 바꿀 문장이 없으니 replace로는 표현할 수 없다 — 그래서 add가 필요하다.
# add는 문서에 없던 말을 넣는 유일한 연산이라 게이트가 더 빡빡하다.

SPEC_TABS = """## 4. 이용자 상세

- 탭 구성: 保険情報 / 面談記録 / サービス担当者会議 / アセスメント / ケアプラン / 書類箱.

## 5. 보험정보

- 피보험자번호는 10자리다.
"""


@pytest.fixture()
def tabs_clone(tmp_path):
    comp = tmp_path / "src" / "components" / "elderly"
    comp.mkdir(parents=True)
    (comp / "ElderlyTabs.tsx").write_text(
        "const TAB_LABELS = ['保険情報','面談記録','サービス担当者会議',"
        "'アセスメント','ケアプラン','書類箱'] as const;\n"
        "const visibleTabCount = serviceTabsHidden ? 2 : TAB_LABELS.length;\n",
        encoding="utf-8",
    )
    return tmp_path


def add_candidate(**over):
    base = {
        "op": "add",
        "section": "4. 이용자 상세",
        "text": "계약 전(契約前) 상태의 이용자는 保険情報 · 面談記録 두 탭만 노출된다.",
        "code_tokens": ["保険情報", "面談記録"],
        "evidence_file": "src/components/elderly/ElderlyTabs.tsx",
        "reason": "serviceTabsHidden일 때 앞의 2개 탭만 렌더",
    }
    base.update(over)
    return base


def test_add_appends_a_missing_rule_to_the_named_section(tabs_clone):
    r = gate_corrections(SPEC_TABS, [add_candidate()], tabs_clone)
    assert len(r.applied) == 1 and not r.rejected
    body = r.spec_markdown.split("## 5.")[0]
    assert "계약 전(契約前) 상태의 이용자는 保険情報 · 面談記録 두 탭만 노출된다." in body
    assert r.spec_markdown.index("두 탭만") < r.spec_markdown.index("## 5. 보험정보")  # 섹션 안에 들어감
    assert "- 피보험자번호는 10자리다." in r.spec_markdown  # 다른 섹션 무손상


def test_add_rejects_unknown_section(tabs_clone):
    r = gate_corrections(SPEC_TABS, [add_candidate(section="9. 없는 섹션")], tabs_clone)
    assert not r.applied and any("section not found" in why for _, why in r.rejected)
    assert r.spec_markdown == SPEC_TABS


def test_add_rejects_when_a_claimed_value_is_not_in_the_code(tabs_clone):
    """지어낸 규칙 차단: 코드에 없는 값을 담은 문장은 통과 못 한다."""
    r = gate_corrections(SPEC_TABS, [add_candidate(
        text="계약 전 상태에서는 請求情報 탭만 노출된다.", code_tokens=["請求情報"])], tabs_clone)
    assert not r.applied and any("code_tokens absent" in why for _, why in r.rejected)


def test_add_rejects_value_free_prose(tabs_clone):
    """코드에서 확인한 구체적 값이 문장에 없으면 검증 불가 → 버린다."""
    r = gate_corrections(SPEC_TABS, [add_candidate(
        text="일부 상태에서는 일부 탭이 숨겨질 수 있다.")], tabs_clone)
    assert not r.applied and any("not present in the added text" in why for _, why in r.rejected)


def test_add_rejects_duplicate_rule(tabs_clone):
    """섹션이 이미 그 내용을 말하고 있으면 중복으로 넣지 않는다."""
    already = SPEC_TABS.replace(
        "- 탭 구성: 保険情報",
        "- 계약 전에는 保険情報 · 面談記録 만 보인다.\n- 탭 구성: 保険情報")
    r = gate_corrections(already, [add_candidate()], tabs_clone)
    assert not r.applied and any("already states" in why for _, why in r.rejected)


def test_add_rejects_test_file_evidence(tabs_clone):
    r = gate_corrections(SPEC_TABS, [add_candidate(
        evidence_file="src/test/tabs.test.tsx")], tabs_clone)
    assert not r.applied and any("production source" in why for _, why in r.rejected)


def test_replace_and_add_apply_together(tabs_clone):
    """한 번의 검증에서 교체와 추가가 같이 적용된다 (교체 먼저 — 스팬 유일성 보존)."""
    replace = {
        "op": "replace",
        "wrong": "탭 구성: 保険情報 / 面談記録 / サービス担当者会議 / アセスメント / ケアプラン / 書類箱.",
        "correct": "탭 구성(6개): 保険情報 / 面談記録 / サービス担当者会議 / アセスメント / ケアプラン / 書類箱.",
        "stale_token": "탭 구성:",
        "code_token": "탭 구성(6개):",
        "evidence_file": "src/components/elderly/ElderlyTabs.tsx",
    }
    # code_token must exist in the evidence file → this one is bogus on purpose and must be dropped,
    # while the add still applies.
    r = gate_corrections(SPEC_TABS, [replace, add_candidate()], tabs_clone)
    assert len(r.applied) == 1 and r.applied[0].op == "add"
    assert len(r.rejected) == 1
