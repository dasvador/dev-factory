"""첨부 텍스트를 티켓 생성기 입력에 싣는 경로의 테스트.

순수 함수(판정·조립·절단)와 배선(생성기에만 주입되는가)을 나눠서 본다.
"""

import pytest

from app.services.attachment_text_service import (
    MAX_CHARS_PER_FILE,
    MAX_CHARS_TOTAL,
    MAX_FILES,
    build_attachment_context,
    decode_text,
    enrich_free_text,
    is_text_attachment,
)


class TestIsTextAttachment:
    @pytest.mark.parametrize("name", [
        "spec.md", "SPEC.MD", "notes.txt", "doc.rst", "readme.markdown",
        "AEO_GEO_자가진단_4단계_보안_작업_안정성_및_전체_회귀검증_v2.3.0.md",
    ])
    def test_accepts_prose_documents(self, name):
        assert is_text_attachment(name) is True

    @pytest.mark.parametrize("name", [
        # 데이터 파일은 제외 — 실행기에 별도의 임포트 규율이 있고 요구사항이 아니다.
        "rows.csv", "payload.json", "book.xlsx", "shot.png", "archive.zip",
        "noext", "",
    ])
    def test_rejects_non_prose(self, name):
        assert is_text_attachment(name) is False


class TestDecodeText:
    def test_utf8(self):
        assert decode_text("지시서 §3.1".encode("utf-8")) == "지시서 §3.1"

    def test_strips_bom(self):
        assert decode_text("﻿# 제목".encode("utf-8")) == "# 제목"

    def test_cp949_fallback(self):
        assert decode_text("한글 지시서".encode("cp949")) == "한글 지시서"

    def test_binary_with_nul_is_rejected(self):
        # 확장자가 .md 여도 NUL 이 있으면 바이너리로 본다.
        assert decode_text(b"# title\x00\x01binary") is None

    def test_none_input(self):
        assert decode_text(None) is None


class TestBuildAttachmentContext:
    def test_empty_returns_empty_string(self):
        assert build_attachment_context([]) == ""

    def test_whitespace_only_file_is_skipped(self):
        assert build_attachment_context([("a.md", "   \n\n ")]) == ""

    def test_includes_filename_and_body(self):
        out = build_attachment_context([("4단계.md", "### 3.3 작업 큐와 분산락\n- lease 만료")])
        assert "4단계.md" in out
        assert "3.3 작업 큐와 분산락" in out
        assert "lease 만료" in out

    def test_tells_the_generator_the_document_is_the_real_scope(self):
        # 이 문구가 없으면 생성기가 첨부를 참고자료로 읽고 모델을 낮게 잡는다.
        out = build_attachment_context([("a.md", "본문")])
        assert "실제 작업 범위" in out

    def test_per_file_truncation_is_disclosed(self):
        body = "가" * (MAX_CHARS_PER_FILE + 500)
        out = build_attachment_context([("big.md", body)])
        assert "500자가 잘렸습니다" in out
        # ⚠️ 절단을 조용히 하면 생성기가 잘린 뒤를 「요구사항 없음」으로 읽는다.
        assert "요구사항 없음" in out

    def test_total_budget_never_drops_a_file_on_its_own(self):
        """전체 상한 = 파일당 상한 x 개수 상한 ⇒ 예산만으로 파일이 탈락하지 않는다.

        탈락 사유를 하나(개수 초과)로 묶기 위한 불변식이다. 독립된 숫자였을 때는
        상한이 '5개'가 아니라 '큰 지시서 2개'에서 걸려 주석과 어긋났다.
        """
        assert MAX_CHARS_TOTAL == MAX_CHARS_PER_FILE * MAX_FILES

        files = [(f"f{i}.md", "나" * MAX_CHARS_PER_FILE) for i in range(MAX_FILES)]
        out = build_attachment_context(files)
        for i in range(MAX_FILES):
            assert f"f{i}.md" in out
        assert "싣지 못했습니다" not in out

    def test_files_beyond_max_are_named_not_silently_dropped(self):
        files = [(f"f{i}.md", "본문") for i in range(MAX_FILES + 2)]
        out = build_attachment_context(files)
        assert f"f{MAX_FILES}.md" in out
        assert "싣지 못했습니다" in out

    def test_dropped_notice_sits_right_under_the_header_not_at_the_end(self):
        """⚠️ 100k 블록 끝에 붙으면 생성기가 읽는다는 보장이 없다."""
        files = [(f"f{i}.md", "본문" * 2000) for i in range(MAX_FILES + 1)]
        out = build_attachment_context(files)
        notice = out.index("싣지 못했습니다")
        first_body = out.index("### f0.md")
        assert notice < first_body, "누락 안내가 본문 뒤로 밀렸다"

    def test_dropped_notice_tells_the_generator_the_scope_is_larger(self):
        files = [(f"f{i}.md", "본문") for i in range(MAX_FILES + 1)]
        out = build_attachment_context(files)
        assert "작업 범위는 아래에 실린 문서보다 큽니다" in out

    def test_tiny_remaining_budget_drops_the_file_instead_of_a_fragment(self):
        """잔량 3글자에 본문 3글자 + '19,997자가 잘렸습니다' 는 요구사항이 아니라 잡음이다."""
        out = build_attachment_context(
            [("a.md", "가" * 100), ("b.md", "나" * 5_000)],
            max_chars_per_file=20_000,
            max_chars_total=103,
        )
        assert "### a.md" in out
        assert "### b.md" not in out
        assert "`b.md`" in out  # 조용히 사라지지 않는다

    def test_short_file_still_fits_in_a_small_remaining_budget(self):
        """최소치 가드가 '원문이 애초에 짧은 파일'까지 탈락시키면 안 된다."""
        out = build_attachment_context(
            [("a.md", "가" * 100), ("b.md", "짧은 지시")],
            max_chars_per_file=20_000,
            max_chars_total=110,
        )
        assert "### b.md" in out

    def test_order_is_preserved(self):
        out = build_attachment_context([("first.md", "A"), ("second.md", "B")])
        assert out.index("first.md") < out.index("second.md")


class TestEnrichFreeText:
    def test_no_attachment_returns_original_unchanged(self):
        assert enrich_free_text("티켓 내용을 진행해줘", "") == "티켓 내용을 진행해줘"

    def test_attachment_is_appended_after_user_text(self):
        out = enrich_free_text("티켓 내용을 진행해줘", "## 첨부 문서 (요구사항 원문)\n본문")
        assert out.startswith("티켓 내용을 진행해줘")
        assert "## 첨부 문서 (요구사항 원문)" in out

    def test_empty_free_text_yields_attachment_only(self):
        out = enrich_free_text("   ", "## 첨부 문서 (요구사항 원문)\n본문")
        assert out.startswith("## 첨부 문서")

    def test_none_free_text_is_tolerated(self):
        out = enrich_free_text(None, "## 첨부 문서 (요구사항 원문)\n본문")
        assert out.startswith("## 첨부 문서")


class TestRegressionTicket3566:
    """실측 재현: 입력창 8글자 + 6항목 지시서 첨부 → 생성기가 8글자만 봤다."""

    SPEC = (
        "# AEO/GEO 자가진단 도구\n"
        "## 4단계 · 보안·작업 안정성 및 전체 회귀검증\n"
        "## 3. 구현 범위\n"
        "### 3.1 SSRF 방어 — S-10\n"
        "### 3.2 자원 제한\n"
        "### 3.3 작업 큐와 분산락\n"
        "### 3.4 부분 실패 처리\n"
        "### 3.5 버전 추적\n"
        "### 3.6 전체 회귀검증\n"
    )

    def test_all_six_scope_items_reach_the_generator(self):
        context = build_attachment_context([("4단계.md", self.SPEC)])
        prompt = enrich_free_text("티켓 내용을 진행해줘", context)
        for item in ("3.1", "3.2", "3.3", "3.4", "3.5", "3.6"):
            assert f"### {item}" in prompt, f"{item} 항목이 생성기 입력에서 빠졌다"

    def test_generator_input_grows_far_beyond_the_bare_request(self):
        context = build_attachment_context([("4단계.md", self.SPEC)])
        prompt = enrich_free_text("티켓 내용을 진행해줘", context)
        assert len(prompt) > 10 * len("티켓 내용을 진행해줘")


class TestEncodingFallbackBoundary:
    """cp949 폴백은 한글을 지키고 일본어/서유럽어를 조용히 깨뜨린다 (모듈 docstring 실측표).

    탐지를 넣지 않기로 했으므로, 최소한 **발화 사실이 로그에 남는지**를 고정한다.
    """

    def test_utf8_does_not_warn(self, caplog):
        import logging
        with caplog.at_level(logging.WARNING, logger="app.services.attachment_text_service"):
            assert decode_text("한글 지시서".encode("utf-8")) == "한글 지시서"
        assert "cp949 fallback" not in caplog.text

    def test_cp949_fallback_warns(self, caplog):
        import logging
        with caplog.at_level(logging.WARNING, logger="app.services.attachment_text_service"):
            assert decode_text("한글 지시서".encode("cp949")) == "한글 지시서"
        assert "cp949 fallback" in caplog.text

    # ⚠️ 표본을 **마크다운 줄 모양**으로 둔다. 단편("日本語")으로는 실측 최악 구간이
    #    잠기지 않는다 — 짧은 줄과 `## `·`- ` 같은 ASCII 마커가 바이트 흐름을 재동기화해
    #    이중바이트 구간이 매번 cp949 유효 짝으로 떨어지는 것이 100% 오독의 원인이고,
    #    하필 이 기능이 먹는 것이 `.md` 지시서다.
    JP_MARKDOWN = "## 3. 実装範囲\n- 契約状態の判定を見直す\n"
    JP_SENTENCE = "契約状態は「利用中」から「サービス提供中」に変更されました。"

    @pytest.mark.parametrize("encoding,text,note", [
        ("euc_jp", JP_MARKDOWN, "실측 마크다운 100%"),
        ("euc_jp", JP_SENTENCE, "실측 산문 22%"),
        ("cp932", "## 3. 実装範囲", "실측 마크다운 41%"),
    ])
    def test_japanese_can_be_silently_mojibaked_and_is_warned(self, caplog, encoding, text, note):
        """⚠️ 알려진 한계를 **테스트로 고정**한다 — 거부가 아니라 한글 쓰레기가 나온다.

        minnanocare 가 일본어 프로젝트라 확률이 0 이 아니다. 탐지는 넣지 않기로 했으므로
        (순서를 바꾸면 반대쪽이 깨진다) 남는 방어는 WARNING 한 줄뿐이고, 이 테스트는
        그 한 줄이 사라지지 않게 지킨다.
        """
        import logging
        data = text.encode(encoding)
        with caplog.at_level(logging.WARNING, logger="app.services.attachment_text_service"):
            out = decode_text(data, source="지시서.md")
        assert out is not None, note   # 거부되지 않는다 (알려진 한계)
        assert out != text, note       # 그리고 원문도 아니다 — 조용한 mojibake
        assert "cp949 fallback" in caplog.text
        # 파일명이 없으면 로그만으로 어느 첨부였는지 짚을 수 없다.
        assert "지시서.md" in caplog.text

    def test_latin1_prose_is_rejected_not_mojibaked(self):
        """재측정 결과 latin-1 산문은 **거부**된다 — 악센트 뒤 ASCII 가 trail byte 범위를 벗어난다.

        커밋된 첫 표의 "latin-1 100% 오독" 은 고바이트만 연속하는 인위적 표본의 산물이었다.
        """
        assert decode_text("café naïve résumé".encode("latin-1")) is None

    def test_utf16_is_rejected_by_the_nul_guard(self):
        assert decode_text("# 제목".encode("utf-16")) is None
