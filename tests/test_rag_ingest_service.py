"""RAG 인제스트 서비스 순수 함수 테스트 (DB/네트워크 불필요).

repo_key 정규화·청킹·임베딩 패킹은 정확성이 critical(70/80 KB 분리 방지, 검색 정확도)이라
단위 테스트로 고정한다. 파싱(pdf/docx/bs4)·임베딩·DB는 외부 의존이라 여기서 다루지 않음.
"""

import struct

import pytest

from app.services import rag_ingest_service
from app.services.rag_ingest_service import (
    chunk_text,
    chunk_csv,
    _chunk_for,
    normalize_ocr_text,
    normalize_repo_key,
    pack_embedding,
    unpack_embedding,
    is_rag_enabled,
    _rag_bucket_for_repo_key,
    _normalize,
    CHUNK_TARGET_CHARS,
)


class TestNormalizeRepoKey:
    def test_canonical_forms_all_equal(self):
        target = "github.com/woodangtt/minnanocare-jp"
        for url in [
            "https://github.com/WooDangTT/minnanocare-jp",
            "https://github.com/WooDangTT/minnanocare-jp.git",
            "https://github.com/WooDangTT/minnanocare-jp/",
            "http://github.com/woodangtt/minnanocare-jp",
            "git@github.com:WooDangTT/minnanocare-jp.git",
            "ssh://git@github.com/WooDangTT/minnanocare-jp",
            "github.com/woodangtt/minnanocare-jp",
        ]:
            assert normalize_repo_key(url) == target, url

    def test_project_70_and_80_map_to_same_key(self):
        # 70=main, 80=dev — 같은 repository_url(브랜치는 URL에 없음) → 같은 KB여야 함.
        url_70 = "https://github.com/WooDangTT/minnanocare-jp"
        url_80 = "https://github.com/WooDangTT/minnanocare-jp"
        assert normalize_repo_key(url_70) == normalize_repo_key(url_80)

    def test_empty(self):
        assert normalize_repo_key("") == ""
        assert normalize_repo_key(None) == ""


class TestNormalizeOcrText:
    """스캔본 일본어 PDF의 OCR 공백 아티팩트 정규화 (실측 케이스 기반)."""

    def test_removes_space_between_digit_and_unit(self):
        assert normalize_ocr_text("約 3620 万人") == "約3620万人"

    def test_removes_space_inside_kana_word(self):
        assert normalize_ocr_text("となり ます") == "となります"

    def test_removes_space_in_legal_clause(self):
        assert normalize_ocr_text("附則第25条第 1 項") == "附則第25条第1項"

    def test_removes_space_in_dates_and_fullwidth_parens(self):
        assert normalize_ocr_text("2023 （令和 5） 年9 月 1 日") == "2023（令和5）年9月1日"

    def test_real_sentence(self):
        src = "合計特殊出生率も、2020 （令和 2） 年には 1.33 と現"
        assert normalize_ocr_text(src) == "合計特殊出生率も、2020（令和2）年には1.33と現"

    def test_preserves_english_word_spacing(self):
        # CJK 인접이 아닌 공백(영어 단어 사이)은 보존돼야 함
        assert normalize_ocr_text("the quick brown fox") == "the quick brown fox"

    def test_preserves_newlines_paragraph_boundary(self):
        # 개행은 보존(문단 경계 유지 — chunk_text가 의존)
        assert normalize_ocr_text("line1\n\nline2 です") == "line1\n\nline2です"

    def test_removes_fullwidth_space_adjacent_to_cjk(self):
        assert normalize_ocr_text("介護　保険") == "介護保険"

    def test_empty_and_none_safe(self):
        assert normalize_ocr_text("") == ""
        assert normalize_ocr_text(None) is None


class TestChunkForAppliesNormalization:
    def test_prose_branch_normalizes(self):
        # prose(txt) 경로는 정규화를 타야 함 → CJK 공백 제거된 결과로 청킹
        chunks = _chunk_for("約 3620 万人です。", filename="note.txt")
        assert "約3620万人" in "".join(chunks)
        assert "約 3620" not in "".join(chunks)

    def test_csv_branch_not_normalized(self):
        # CSV 경로는 정규화 제외(콤마구조/셀 보존) → chunk_csv 그대로
        header = "ID,氏名"
        text = header + "\n1001,佐藤 花子\n1002,鈴木\n"
        assert _chunk_for(text, filename="data.csv") == chunk_csv(text)


class TestChunkText:
    def test_empty_returns_empty(self):
        assert chunk_text("") == []
        assert chunk_text("   \n\n  ") == []

    def test_short_text_single_chunk(self):
        assert chunk_text("짧은 문서입니다.") == ["짧은 문서입니다."]

    def test_long_text_multiple_chunks_with_overlap(self):
        para = "これは介護サービスのテスト文書です。" * 20  # ~한 문단
        text = "\n\n".join([para] * 10)
        chunks = chunk_text(text, target=500, overlap=100)
        assert len(chunks) > 1
        assert all(c.strip() for c in chunks)

    def test_huge_single_paragraph_hard_split(self):
        # 문단 경계가 없는 거대 텍스트 → target 단위로 하드 분할
        text = "あ" * (CHUNK_TARGET_CHARS * 3)
        chunks = chunk_text(text)
        assert len(chunks) >= 3
        assert all(len(c) <= CHUNK_TARGET_CHARS for c in chunks)


class TestEmbeddingPacking:
    def test_pack_unpack_roundtrip(self):
        vec = [0.1, -0.25, 0.0, 1.5, -3.14159]
        blob = pack_embedding(vec)
        assert isinstance(blob, bytes)
        assert len(blob) == len(vec) * 4  # float32
        back = unpack_embedding(blob)
        assert back == pytest.approx(vec, rel=1e-6, abs=1e-6)

    def test_pack_is_little_endian_float32(self):
        blob = pack_embedding([1.0])
        assert blob == struct.pack("<f", 1.0)

    def test_normalize_unit_length(self):
        out = _normalize([3.0, 4.0])  # norm 5
        assert out == pytest.approx([0.6, 0.8])
        norm = sum(x * x for x in out) ** 0.5
        assert norm == pytest.approx(1.0)

    def test_normalize_zero_vector_unchanged(self):
        assert _normalize([0.0, 0.0, 0.0]) == [0.0, 0.0, 0.0]


class TestRagEnablement:
    def test_enabled_for_allowlisted_repo_key(self, monkeypatch):
        monkeypatch.setattr(
            rag_ingest_service, "RAG_ENABLED_REPO_KEYS",
            {"github.com/woodangtt/minnanocare-jp"},
        )
        assert is_rag_enabled("github.com/woodangtt/minnanocare-jp") is True

    def test_disabled_for_other_repo_key(self, monkeypatch):
        monkeypatch.setattr(
            rag_ingest_service, "RAG_ENABLED_REPO_KEYS",
            {"github.com/woodangtt/minnanocare-jp"},
        )
        # 템플릿 repo(memo-app 등 수십 개가 공유) → 비활성이어야 오염 방지
        assert is_rag_enabled("github.com/woodangtt/jang2su-prototype") is False

    def test_disabled_for_none_or_empty(self):
        assert is_rag_enabled(None) is False
        assert is_rag_enabled("") is False

    def test_default_allowlist_includes_minnanocare(self):
        assert "github.com/woodangtt/minnanocare-jp" in rag_ingest_service._DEFAULT_ENABLED_REPO_KEYS


class TestChunkCsv:
    HEADER = "利用者ID,氏名,要介護度"

    def test_small_csv_single_chunk_with_header(self):
        text = self.HEADER + "\n1001,佐藤,要介護2\n1002,鈴木,要介護3\n"
        chunks = chunk_csv(text)
        assert len(chunks) == 1
        assert chunks[0].startswith(self.HEADER)
        assert "佐藤" in chunks[0] and "鈴木" in chunks[0]

    def test_big_csv_multi_chunk_header_repeated_each(self):
        rows = "\n".join(f"{2000+i},利用者{i},要介護{i%5+1}" for i in range(300))
        chunks = chunk_csv(self.HEADER + "\n" + rows, target=300)
        assert len(chunks) > 1
        # 모든 청크가 헤더로 시작해야 함(컬럼 맥락 유지)
        assert all(c.startswith(self.HEADER) for c in chunks)

    def test_rows_not_split_midway(self):
        # 각 데이터 행이 어느 한 청크 안에 온전히 들어가야 함(행 중간 절단 없음)
        rows = [f"{2000+i},利用者{i}番,要介護{i%5+1}" for i in range(120)]
        chunks = chunk_csv(self.HEADER + "\n" + "\n".join(rows), target=200)
        joined_rows = []
        for c in chunks:
            joined_rows.extend(c.split("\n")[1:])  # 헤더 제외
        for r in rows:
            assert r in joined_rows  # 원본 행이 그대로 한 줄로 보존

    def test_quoted_field_with_comma_and_newline_preserved(self):
        text = self.HEADER + '\n1001,"佐藤, 花子","備考\nです"\n'
        chunks = chunk_csv(text)
        assert len(chunks) == 1
        assert "佐藤, 花子" in chunks[0]  # 따옴표 안 콤마 보존

    def test_header_only_falls_back(self):
        # 데이터 행 없음 → 일반 텍스트 청킹 폴백(빈 리스트 아님)
        assert chunk_csv(self.HEADER + "\n") == chunk_text(self.HEADER)

    def test_empty(self):
        assert chunk_csv("") == []
        assert chunk_csv("﻿") == []


class TestChunkRouting:
    HEADER = "ID,氏名,要介護度"
    BODY = "\n".join(f"{i},名前{i},要介護{i%5+1}" for i in range(120))

    def _csv(self):
        return self.HEADER + "\n" + self.BODY

    def test_csv_extension_uses_csv_chunker(self):
        chunks = _chunk_for(self._csv(), filename="data.csv")
        assert len(chunks) >= 1 and all(c.startswith(self.HEADER) for c in chunks)

    def test_xlsx_extension_uses_csv_chunker(self):
        # _xlsx_to_text가 CSV형 텍스트를 주므로, 라우팅은 chunk_csv여야 함(헤더 반복)
        chunks = _chunk_for(self._csv(), filename="data.xlsx")
        assert all(c.startswith(self.HEADER) for c in chunks)

    def test_spreadsheet_content_type_uses_csv_chunker(self):
        ct = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
        chunks = _chunk_for(self._csv(), filename="noext", content_type=ct)
        assert all(c.startswith(self.HEADER) for c in chunks)

    def test_xls_extension_uses_csv_chunker(self):
        chunks = _chunk_for(self._csv(), filename="data.xls",
                            content_type="application/vnd.ms-excel")
        assert all(c.startswith(self.HEADER) for c in chunks)

    def test_plain_text_uses_text_chunker(self):
        # 일반 텍스트는 헤더 반복 없이 문단 청킹
        text = "\n\n".join(["これは普通の文章です。" * 30] * 4)
        assert _chunk_for(text, filename="note.txt") == chunk_text(text)


class TestXlsxExtraction:
    def test_xlsx_to_text_returns_cell_values_as_csv(self):
        openpyxl = pytest.importorskip("openpyxl")
        from app.services.rag_ingest_service import _xlsx_to_text
        import tempfile, os
        wb = openpyxl.Workbook(); ws = wb.active
        ws.append(["ID", "氏名"]); ws.append([1, "佐藤"]); ws.append([2, "鈴木"])
        fd, path = tempfile.mkstemp(suffix=".xlsx"); os.close(fd)
        try:
            wb.save(path)
            text = _xlsx_to_text(path)
        finally:
            os.remove(path)
        assert "ID,氏名" in text          # 헤더
        assert "佐藤" in text and "鈴木" in text   # 실제 셀 값(쓰레기 아님)


class TestXlsExtraction:
    def test_xls_to_text_returns_cell_values_with_int_normalized(self):
        pytest.importorskip("xlrd")
        xlwt = pytest.importorskip("xlwt")  # .xls 작성용(테스트 전용)
        from app.services.rag_ingest_service import _xls_to_text
        import tempfile, os
        wb = xlwt.Workbook(); ws = wb.add_sheet("s")
        for c, h in enumerate(["ID", "氏名"]):
            ws.write(0, c, h)
        ws.write(1, 0, 1001); ws.write(1, 1, "佐藤")
        fd, path = tempfile.mkstemp(suffix=".xls"); os.close(fd)
        try:
            wb.save(path)
            text = _xls_to_text(path)
        finally:
            os.remove(path)
        assert "ID,氏名" in text
        assert "1001,佐藤" in text   # 정수 셀이 1001.0이 아니라 1001로 정규화
        assert "1001.0" not in text


class TestRagBucketName:
    def test_bucket_from_repo_key(self):
        assert _rag_bucket_for_repo_key("github.com/woodangtt/minnanocare-jp") == "factory-rag-minnanocare-jp"

    def test_bucket_sanitizes_and_lowercases(self):
        # 대문자/언더스코어 등은 S3 규칙(소문자·하이픈)으로 정리
        assert _rag_bucket_for_repo_key("github.com/Org/My_Repo.X") == "factory-rag-my-repo-x"


# --- 이름 있는 KB 컬렉션: 슬러그/제안키/참조키 정규화 + 게이트(참조 ≥1개) ----------------
# 실DB end-to-end(인제스트→다중참조 리트리벌→삭제안전성)는 별도 스크립트로 검증
# (verify_rag_collections). 여기서는 DB를 가짜 세션으로 대체해 순수 분기 로직을 CI에서 고정한다.

import types as _types


def _fake_project(pid, name="p", rag_collection_keys=None):
    return _types.SimpleNamespace(
        id=pid, name=name, repository_url="https://github.com/x/y",
        rag_collection_keys=rag_collection_keys)


class _FakeResult:
    def __init__(self, obj):
        self._obj = obj

    def scalars(self):
        return self

    def first(self):
        return self._obj


class _FakeDB:
    """async_session_maker() 대체: select() 호출 순서대로 미리 큐잉한 객체를 돌려준다."""
    def __init__(self, results):
        self._results = list(results)
        self._i = 0

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False

    async def execute(self, _stmt):
        obj = self._results[self._i] if self._i < len(self._results) else None
        self._i += 1
        return _FakeResult(obj)


def _patch_session(monkeypatch, results):
    monkeypatch.setattr(rag_ingest_service, "async_session_maker", lambda: _FakeDB(results))


class TestSlugifyKb:
    def test_basic(self):
        assert rag_ingest_service.slugify_kb("minnanocare Doc") == "minnanocare-doc"

    def test_strips_special_and_lowercases(self):
        assert rag_ingest_service.slugify_kb("Care/Plan_2!! ") == "care-plan-2"

    def test_empty_fallback(self):
        assert rag_ingest_service.slugify_kb("") == "kb"
        assert rag_ingest_service.slugify_kb(None) == "kb"


class TestCoerceKeys:
    def test_list_passthrough_drops_empty(self):
        assert rag_ingest_service._coerce_keys(["a", "", "b", None]) == ["a", "b"]

    def test_json_string(self):
        assert rag_ingest_service._coerce_keys('["x","y"]') == ["x", "y"]

    def test_none_and_garbage(self):
        assert rag_ingest_service._coerce_keys(None) == []
        assert rag_ingest_service._coerce_keys("not-json") == []


class TestSuggestCollectionKey:
    @pytest.mark.asyncio
    async def test_with_child(self, monkeypatch):
        _patch_session(monkeypatch, [_fake_project(218, name="care-dev2")])
        assert await rag_ingest_service.suggest_collection_key(218, "doc") == "care-dev2-doc"

    @pytest.mark.asyncio
    async def test_default_child(self, monkeypatch):
        _patch_session(monkeypatch, [_fake_project(80, name="MinnanoCare")])
        assert await rag_ingest_service.suggest_collection_key(80) == "minnanocare-default"


class TestEnablementGate:
    @pytest.mark.asyncio
    async def test_enabled_when_collections_present(self, monkeypatch):
        _patch_session(monkeypatch, [_fake_project(218, rag_collection_keys=["minnanocare-doc"])])
        assert await rag_ingest_service.is_rag_enabled_for_project(218) is True

    @pytest.mark.asyncio
    async def test_disabled_when_no_collections(self, monkeypatch):
        _patch_session(monkeypatch, [_fake_project(218, rag_collection_keys=[])])
        assert await rag_ingest_service.is_rag_enabled_for_project(218) is False

    @pytest.mark.asyncio
    async def test_disabled_when_none(self, monkeypatch):
        _patch_session(monkeypatch, [_fake_project(218, rag_collection_keys=None)])
        assert await rag_ingest_service.is_rag_enabled_for_project(218) is False

    @pytest.mark.asyncio
    async def test_missing_project_disabled(self, monkeypatch):
        _patch_session(monkeypatch, [None])
        assert await rag_ingest_service.is_rag_enabled_for_project(999) is False


class TestProjectCollectionKeys:
    @pytest.mark.asyncio
    async def test_returns_list(self, monkeypatch):
        _patch_session(monkeypatch, [_fake_project(218, rag_collection_keys=["a", "b"])])
        assert await rag_ingest_service._project_collection_keys(218) == ["a", "b"]

    @pytest.mark.asyncio
    async def test_json_string_coerced(self, monkeypatch):
        _patch_session(monkeypatch, [_fake_project(218, rag_collection_keys='["x"]')])
        assert await rag_ingest_service._project_collection_keys(218) == ["x"]
