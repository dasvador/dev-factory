"""Tests for project_spec_service — map-reduce spec generation from ticket history."""

import time
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from app.services import project_spec_service as svc


def _cat(name):
    return SimpleNamespace(value=name)


def _ticket(tid, title, cat="SPEC", date="2026-01-01", desc=None, sol=None, commit_url=None):
    return SimpleNamespace(
        id=tid,
        title=title,
        category=_cat(cat),
        created_time=datetime.strptime(date, "%Y-%m-%d"),
        description=desc,
        solution=sol,
        commit_url=commit_url,
    )


# --- pure helpers ---------------------------------------------------------

class TestTruncate:
    def test_none_and_short(self):
        assert svc._truncate(None, 10) == ""
        assert svc._truncate("  hi  ", 10) == "hi"

    def test_long_gets_marker(self):
        out = svc._truncate("x" * 100, 10)
        assert out.startswith("x" * 10)
        assert "생략" in out


class TestChangeLog:
    def test_spec_only_newest_first_and_fields(self):
        # Only SPEC tickets appear; BUG/DB_OPERATION are excluded from the list.
        tickets = [
            _ticket(1, "oldest spec", "SPEC", "2026-01-01", commit_url="http://c/1"),
            _ticket(2, "a bug", "BUG", "2026-02-01"),
            _ticket(3, "a data op", "DB_OPERATION", "2026-03-01"),
            _ticket(4, "newest spec", "SPEC", "2026-04-01"),
        ]
        log = svc._build_change_log(tickets)
        assert [e["id"] for e in log] == [4, 1]  # SPEC only, newest first
        assert log[0] == {
            "id": 4, "date": "2026-04-01", "category": "SPEC",
            "title": "newest spec", "commit_url": None,
        }
        assert log[1]["commit_url"] == "http://c/1"

    def test_excludes_bug_and_db_op(self):
        tickets = [_ticket(1, "b", "BUG"), _ticket(2, "d", "DB_OPERATION")]
        assert svc._build_change_log(tickets) == []

    def test_same_date_tiebreak_by_id_desc(self):
        tickets = [_ticket(1, "a", date="2026-01-01"), _ticket(2, "b", date="2026-01-01")]
        log = svc._build_change_log(tickets)
        assert [e["id"] for e in log] == [2, 1]


class TestRenderBatch:
    def test_includes_meta_and_truncates(self):
        t = _ticket(42, "로그인 추가", "SPEC", "2026-05-05",
                    desc="d" * 5000, sol="s" * 5000, commit_url=None)
        block = svc._render_batch([t])
        assert "#42 [SPEC] 로그인 추가 (2026-05-05)" in block
        assert "설명:" in block and "구현요약:" in block
        # long fields truncated to their limits (+ marker), not full length
        assert len(block) < 5000  # far below 10k raw


# --- map / reduce (claude mocked) -----------------------------------------

@pytest.mark.asyncio
class TestMapBatch:
    async def test_empty_output_returns_none(self):
        with patch.object(svc, "_get_cached_notes", new=AsyncMock(return_value=None)), \
             patch.object(svc, "_store_cached_notes", new=AsyncMock()), \
             patch.object(svc.claude_service, "_run_claude", new=AsyncMock(return_value="   ")):
            notes, from_cache = await svc._map_batch("proj", [_ticket(1, "t")], 1, 1)
        assert notes is None and from_cache is False

    async def test_returns_text_and_caches(self):
        store = AsyncMock()
        with patch.object(svc, "_get_cached_notes", new=AsyncMock(return_value=None)), \
             patch.object(svc, "_store_cached_notes", new=store), \
             patch.object(svc.claude_service, "_run_claude", new=AsyncMock(return_value="### 인증\n- 로그인")):
            notes, from_cache = await svc._map_batch("proj", [_ticket(1, "t")], 1, 1)
        assert "인증" in notes and from_cache is False
        store.assert_awaited_once()  # fresh result is written to cache

    async def test_cache_hit_skips_claude(self):
        run = AsyncMock(return_value="should-not-be-called")
        with patch.object(svc, "_get_cached_notes", new=AsyncMock(return_value="### 캐시된 노트")), \
             patch.object(svc.claude_service, "_run_claude", new=run):
            notes, from_cache = await svc._map_batch("proj", [_ticket(1, "t")], 1, 1)
        assert notes == "### 캐시된 노트" and from_cache is True
        run.assert_not_awaited()  # cache hit → no Claude call

    async def test_exception_returns_none(self):
        with patch.object(svc, "_get_cached_notes", new=AsyncMock(return_value=None)), \
             patch.object(svc, "_store_cached_notes", new=AsyncMock()), \
             patch.object(svc.claude_service, "_run_claude", new=AsyncMock(side_effect=RuntimeError("boom"))):
            notes, from_cache = await svc._map_batch("proj", [_ticket(1, "t")], 1, 1)
        assert notes is None and from_cache is False

    async def test_cache_key_ignores_batch_index(self):
        # Same project+content ⇒ same key regardless of idx/total (so older batches
        # stay cache-hittable as the total batch count grows).
        block = svc._render_batch([_ticket(1, "t", sol="x")])
        assert svc._map_cache_key("proj", block) == svc._map_cache_key("proj", block)
        other = svc._render_batch([_ticket(2, "u", sol="y")])
        assert svc._map_cache_key("proj", block) != svc._map_cache_key("proj", other)


class TestSectionHelpers:
    def test_slugify_matches_github_style(self):
        # a removed symbol between spaces leaves a double hyphen (GitHub behavior)
        assert svc._slugify_heading("1. 인증 · 세션") == "1-인증--세션"
        assert svc._slugify_heading("AI 반영 (면담 → 케어)") == "ai-반영-면담--케어"
        assert svc._slugify_heading("  Payment (Stripe)  ") == "payment-stripe"

    def test_is_toc_title(self):
        assert svc._is_toc_title("목차")
        assert svc._is_toc_title("Table of Contents")
        assert not svc._is_toc_title("1. 인증")

    def test_split_spec_sections(self):
        md = "# 제품 사양서\n\n> 요약\n\n## 목차\n\n- [a](#a)\n\n## 1. 인증\n\n- 로그인\n\n## 2. 결제\n\n- 카드"
        preamble, sections = svc._split_spec_sections(md)
        assert "제품 사양서" in preamble and "요약" in preamble
        assert [s["title"] for s in sections] == ["목차", "1. 인증", "2. 결제"]
        assert "로그인" in next(s for s in sections if s["title"] == "1. 인증")["text"]

    def test_append_toc_entries(self):
        toc = ["## 목차", "", "- [인증](#인증)"]
        out = svc._append_toc_entries(toc, ["알림"])
        assert out[-1] == "- [알림](#알림)"

    def test_parse_marked_json(self):
        text = 'noise <<<A>>> {"x": 1} <<<B>>> tail'
        assert svc._parse_marked_json(text, "<<<A>>>", "<<<B>>>") == {"x": 1}
        assert svc._parse_marked_json('{"y": 2}', "<<<A>>>", "<<<B>>>") == {"y": 2}  # fallback
        assert svc._parse_marked_json("not json", "<<<A>>>", "<<<B>>>") is None


@pytest.mark.asyncio
class TestIncrementalPatch:
    BASE = ("# Proj 사양서\n\n> 요약\n\n## 목차\n\n- [인증](#인증)\n- [결제](#결제)\n\n"
            "## 인증\n\n- 로그인\n\n## 결제\n\n- 카드 결제")

    async def test_patches_only_affected_section(self, monkeypatch):
        monkeypatch.setattr(svc, "_classify_delta", AsyncMock(return_value={1: "인증"}))
        monkeypatch.setattr(svc, "_patch_section", AsyncMock(return_value="## 인증\n\n- 로그인\n- 2FA 추가"))
        out = await svc._incremental_patch("Proj", self.BASE, [_ticket(1, "2FA", "SPEC")])
        assert "2FA 추가" in out
        assert "## 결제" in out and "카드 결제" in out   # untouched section preserved verbatim
        assert out.count("## 인증") == 1

    async def test_adds_new_section_and_toc_entry(self, monkeypatch):
        monkeypatch.setattr(svc, "_classify_delta", AsyncMock(return_value={2: ("__NEW__", "알림")}))
        monkeypatch.setattr(svc, "_generate_section", AsyncMock(return_value="## 알림\n\n- 푸시 알림"))
        out = await svc._incremental_patch("Proj", self.BASE, [_ticket(2, "알림", "SPEC")])
        assert "## 알림" in out and "푸시 알림" in out
        assert "](#알림)" in out                         # TOC extended with new section
        assert "## 인증" in out and "## 결제" in out      # existing preserved

    async def test_all_skipped_returns_base_unchanged(self, monkeypatch):
        monkeypatch.setattr(svc, "_classify_delta", AsyncMock(return_value={}))
        out = await svc._incremental_patch("Proj", self.BASE, [_ticket(9, "data", "DB_OPERATION")])
        assert out == self.BASE

    async def test_classify_failure_returns_none(self, monkeypatch):
        monkeypatch.setattr(svc, "_classify_delta", AsyncMock(return_value=None))
        out = await svc._incremental_patch("Proj", self.BASE, [_ticket(1, "x", "SPEC")])
        assert out is None  # → caller falls back to full map-reduce


class TestBadResponseGuard:
    def test_detects_cli_error_strings(self):
        assert svc._is_bad_response("")
        assert svc._is_bad_response("   ")
        assert svc._is_bad_response(None)
        assert svc._is_bad_response("API Error: Connection closed mid-response.")
        assert svc._is_bad_response("Unable to connect to API (ConnectionRefused)")
        assert svc._is_bad_response("Rate limit exceeded")

    def test_accepts_real_content(self):
        assert not svc._is_bad_response("# minnanocare 기능 사양서\n\n> 요약...")
        assert not svc._is_bad_response("### 제품\n- 로그인할 수 있다")
        # a long doc that merely mentions 'API' somewhere is not an error
        assert not svc._is_bad_response("## API 연동\n" + ("본문 " * 200))


@pytest.mark.asyncio
class TestRunClaudeChecked:
    async def test_retries_then_succeeds(self):
        calls = {"n": 0}
        async def flaky(prompt, model=None):
            calls["n"] += 1
            return "API Error: Connection closed mid-response." if calls["n"] < 2 else "# 진짜 사양서\n본문"
        with patch.object(svc.claude_service, "_run_claude", new=flaky), \
             patch.object(svc.asyncio, "sleep", new=AsyncMock()):
            out = await svc._run_claude_checked("p", "opus", "REDUCE")
        assert out.startswith("# 진짜 사양서") and calls["n"] == 2

    async def test_returns_empty_after_persistent_error(self):
        with patch.object(svc.claude_service, "_run_claude", new=AsyncMock(return_value="API Error: Connection closed")), \
             patch.object(svc.asyncio, "sleep", new=AsyncMock()):
            out = await svc._run_claude_checked("p", "opus", "REDUCE")
        assert out == ""  # → caller marks the spec FAILED instead of saving the error


class TestReduceKey:
    def test_stable_for_same_batch_keys(self):
        keys = ["aaa", "bbb", "ccc"]
        assert svc._reduce_key("proj", keys) == svc._reduce_key("proj", list(keys))

    def test_order_sensitive_and_content_sensitive(self):
        assert svc._reduce_key("proj", ["a", "b"]) != svc._reduce_key("proj", ["b", "a"])
        assert svc._reduce_key("proj", ["a", "b"]) != svc._reduce_key("proj", ["a", "c"])
        assert svc._reduce_key("proj", ["a"]) != svc._reduce_key("other", ["a"])


@pytest.mark.asyncio
class TestReduceNotes:
    async def test_single_final_call_when_small(self):
        mock = AsyncMock(return_value="# 최종 사양")
        with patch.object(svc.claude_service, "_run_claude", new=mock):
            out = await svc._reduce_notes("proj", ["노트A", "노트B"])
        assert out == "# 최종 사양"
        assert mock.await_count == 1  # no fold needed

    async def test_hierarchical_fold_when_large(self, monkeypatch):
        # Force folding: tiny threshold + group size 2 over 5 notes.
        monkeypatch.setattr(svc, "REDUCE_MAX_CHARS", 5)
        monkeypatch.setattr(svc, "REDUCE_GROUP", 2)
        mock = AsyncMock(return_value="merged")
        notes = ["aaa", "bbb", "ccc", "ddd", "eee"]
        with patch.object(svc.claude_service, "_run_claude", new=mock):
            out = await svc._reduce_notes("proj", notes)
        # 5 notes -> fold groups of 2 produce intermediates, then a final call.
        assert out == "merged"
        assert mock.await_count >= 2  # at least one intermediate + final

    async def test_empty_notes_short_circuits(self):
        mock = AsyncMock(return_value="x")
        with patch.object(svc.claude_service, "_run_claude", new=mock):
            out = await svc._reduce_notes("proj", ["", "   ", None])
        assert out == ""
        assert mock.await_count == 0


@pytest.mark.asyncio
class TestCodeVerificationWiring:
    """Every spec write must pass through code verification — and never break when it fails.

    The spec is synthesized from ticket text alone, so a value renamed by a later ticket can be
    lost in MAP's compression and then stay wrong forever. Grounding each write in the repo is
    the only thing that catches it, so the hook must be on ALL write paths (full REDUCE, manual
    incremental patch, auto-update patch) — not just the one that happened to be exercised.
    """

    async def test_verified_helper_returns_corrected_text(self, monkeypatch):
        project = SimpleNamespace(id=80, name="p")
        result = SimpleNamespace(spec_markdown="고쳐진 사양")
        monkeypatch.setattr(
            "app.services.spec_code_verifier.verify_spec_against_code",
            AsyncMock(return_value=result),
        )
        assert await svc._verified_against_code(project, "낡은 사양") == "고쳐진 사양"

    async def test_verification_failure_leaves_spec_untouched(self, monkeypatch):
        project = SimpleNamespace(id=80, name="p")
        monkeypatch.setattr(
            "app.services.spec_code_verifier.verify_spec_against_code",
            AsyncMock(side_effect=RuntimeError("clone exploded")),
        )
        assert await svc._verified_against_code(project, "원본 사양") == "원본 사양"

    async def test_empty_verifier_output_falls_back_to_input(self, monkeypatch):
        project = SimpleNamespace(id=80, name="p")
        monkeypatch.setattr(
            "app.services.spec_code_verifier.verify_spec_against_code",
            AsyncMock(return_value=SimpleNamespace(spec_markdown="")),
        )
        assert await svc._verified_against_code(project, "원본 사양") == "원본 사양"

    async def test_all_write_paths_verify_against_code(self):
        """Guard against a future write path skipping code verification."""
        import inspect
        src = inspect.getsource(svc)
        for fn in ("_try_incremental_patch", "generate_spec", "autoupdate_spec_for_project"):
            body = src.split(f"async def {fn}(", 1)[1].split("\nasync def ", 1)[0]
            assert ("_verified_against_code" in body or "_verify_and_save" in body), \
                f"{fn} writes a spec without code verification"

    async def test_autoupdate_saves_before_verifying(self):
        """티켓 반영(30초)이 검증(수 분)에 인질로 잡히면 안 된다 — 저장이 먼저다.

        실측: 티켓 하나가 섹션 하나를 바꿨는데 문서 전체 25섹션을 검증하느라 23분이 걸렸고,
        그동안 사양서는 옛 상태 그대로였다(저장이 검증 뒤에 묶여 있었다).
        """
        import inspect
        body = inspect.getsource(svc.autoupdate_spec_for_project)
        assert body.index("await db.commit()") < body.index("_verify_and_save"), \
            "auto-update must persist the patch before running verification"

    async def test_autoupdate_verifies_only_the_patched_sections(self):
        import inspect
        body = inspect.getsource(svc.autoupdate_spec_for_project)
        assert "_changed_section_titles" in body, "verification scope must follow the change scope"

    async def test_changed_section_titles_reports_only_real_changes(self):
        before = "# 사양\n\n## 1. 인증\n- 로그인\n\n## 2. 알림\n- 푸시\n"
        after = "# 사양\n\n## 1. 인증\n- 로그인\n- 2FA\n\n## 2. 알림\n- 푸시\n"
        assert svc._changed_section_titles(before, after) == ["1. 인증"]
        assert svc._changed_section_titles(before, before) == []

    async def test_autoupdate_verification_is_throttled(self, monkeypatch):
        """Auto-update fires per ticket; a multi-minute opus pass must not run every time."""
        project = SimpleNamespace(id=80, name="p")
        verifier = AsyncMock(return_value=SimpleNamespace(spec_markdown="검증됨"))
        monkeypatch.setattr("app.services.spec_code_verifier.verify_spec_against_code", verifier)
        monkeypatch.setattr(svc, "_verified_at", {})

        first = await svc._verified_against_code(project, "원본", force=False)
        second = await svc._verified_against_code(project, "원본", force=False)
        assert first == "검증됨"          # first auto-update verifies
        assert second == "원본"           # within the window → skipped, text passes through
        assert verifier.await_count == 1

    async def test_user_triggered_generation_always_verifies(self, monkeypatch):
        """The button must never be throttled — that's the path a human uses to fix a bad spec."""
        project = SimpleNamespace(id=80, name="p")
        verifier = AsyncMock(return_value=SimpleNamespace(spec_markdown="검증됨"))
        monkeypatch.setattr("app.services.spec_code_verifier.verify_spec_against_code", verifier)
        monkeypatch.setattr(svc, "_verified_at", {80: time.time()})  # just verified

        out = await svc._verified_against_code(project, "원본")  # force=True by default
        assert out == "검증됨" and verifier.await_count == 1

    async def test_throttle_window_expires(self, monkeypatch):
        project = SimpleNamespace(id=80, name="p")
        verifier = AsyncMock(return_value=SimpleNamespace(spec_markdown="검증됨"))
        monkeypatch.setattr("app.services.spec_code_verifier.verify_spec_against_code", verifier)
        monkeypatch.setattr(svc, "_verified_at", {80: time.time() - svc.VERIFY_MIN_INTERVAL - 1})

        assert await svc._verified_against_code(project, "원본", force=False) == "검증됨"
        assert verifier.await_count == 1


class TestAppendixRemoval:
    """사양서 독자는 QA·기획자다 — 개발·운영 부록은 만들지도, 내보내지도 않는다.

    생성기는 부록을 더 이상 쓰지 않지만, 그 전에 만들어진 사양서에는 부록이 남아 있다.
    strip_appendix는 그런 문서가 표면에 나올 때(표시·내보내기·증분 패치의 베이스) 걷어낸다.
    """

    LEGACY = (
        "# 기능 사양서\n\n> 요약\n\n"
        "## 목차\n- [1. 인증](#1-인증)\n\n"
        "## 1. 인증\n- 로그인 화면에 「ログイン」 버튼이 있다.\n\n"
        "## 개발·운영 부록 (개발자용)\n\n"
        "### API·엔드포인트\n- `POST /api/auth/login`\n\n"
        "### 데이터 모델\n- `users(id, email)`\n"
    )

    def test_strips_appendix_and_everything_after_it(self):
        out = svc.strip_appendix(self.LEGACY)
        assert "## 1. 인증" in out and "「ログイン」" in out
        assert "부록" not in out
        assert "/api/auth/login" not in out and "users(id, email)" not in out

    def test_document_without_appendix_is_untouched(self):
        product = "# 기능 사양서\n\n## 1. 인증\n- 로그인\n"
        assert svc.strip_appendix(product) == product

    def test_handles_empty_input(self):
        assert svc.strip_appendix("") == ""
        assert svc.strip_appendix(None) == ""

    def test_toc_survives(self):
        """목차는 부록을 원래 안 실었으므로 손댈 필요가 없다."""
        assert "## 목차" in svc.strip_appendix(self.LEGACY)


@pytest.mark.asyncio
class TestLegacySpecShedsAppendixOnPatch:
    async def test_incremental_patch_drops_the_appendix(self, monkeypatch):
        base = TestAppendixRemoval.LEGACY
        monkeypatch.setattr(svc, "_classify_delta", AsyncMock(return_value={1: "1. 인증"}))
        monkeypatch.setattr(svc, "_patch_section",
                            AsyncMock(return_value="## 1. 인증\n- 로그인 화면에 「ログイン」 버튼이 있다.\n- 2FA 추가"))
        out = await svc._incremental_patch("proj", base, [_ticket(1, "2FA")])
        assert "2FA" in out
        assert "부록" not in out and "/api/auth/login" not in out


@pytest.mark.asyncio
class TestNoChangeIsNotAFailure:
    """티켓 완료 = 사양 변경이 아니다. 리팩토링·내부 정리는 화면을 안 바꾼다.

    실제 사고(프로젝트 80, 티켓 #2570·#2575 = 상수·타입을 labels.ts로 옮긴 순수 리팩토링):
    모델은 4번 중 3번 "화면 변화 없음"이라고 정직하게 답했는데, 옛 계약은 '갱신된 섹션'만
    받아들여서 그 답을 실패로 처리했다 → 패치 전체 무산 → 사양서가 며칠간 조용히 정지.
    재시도로 억지 섹션을 받아내는 것은 없는 변경을 지어내라는 압박일 뿐이다.
    """

    async def test_no_change_response_keeps_the_section(self):
        with patch.object(svc, "_run_claude_retrying", new=AsyncMock(return_value="NO_CHANGE")):
            out = await svc._patch_section("proj", "## 1. 인증\n- 로그인", [_ticket(1, "리팩토링")])
        assert out == svc.NO_CHANGE

    async def test_prose_explanation_is_treated_as_no_change(self):
        """실제로 관측된 응답 형태 — 섹션이 아니라 '바뀐 게 없다'는 설명."""
        prose = "두 티켓 모두 내부 코드 리팩터링이며, 선택지 값·레이블·순서·화면 동작은 변하지 않습니다."
        with patch.object(svc, "_run_claude_retrying", new=AsyncMock(return_value=prose)):
            out = await svc._patch_section("proj", "## 8. 어세스먼트\n- 항목", [_ticket(2570, "상수 이동")])
        assert out == svc.NO_CHANGE  # 원문 유지 — 지어내지 않는다

    async def test_fenced_markdown_is_accepted(self):
        """```markdown 펜스로 감싼 정상 응답을 실패로 버리지 않는다."""
        fenced = "```markdown\n## 1. 인증\n- 로그인\n- 2FA\n```"
        with patch.object(svc, "_run_claude_retrying", new=AsyncMock(return_value=fenced)):
            out = await svc._patch_section("proj", "## 1. 인증\n- 로그인", [_ticket(1, "2FA")])
        assert out.startswith("## 1. 인증") and "2FA" in out

    async def test_empty_response_is_a_real_failure(self):
        with patch.object(svc, "_run_claude_retrying", new=AsyncMock(return_value=None)):
            out = await svc._patch_section("proj", "## 1. 인증\n- 로그인", [_ticket(1, "t")])
        assert out is svc.PATCH_FAILED

    async def test_all_no_change_returns_the_base_document(self, monkeypatch, caplog):
        """모든 섹션이 '변경 없음' → 성공(원문 유지). 티켓은 반영 완료로 기록된다."""
        monkeypatch.setattr(svc, "_classify_delta", AsyncMock(return_value={2570: "8. 어세스먼트"}))
        monkeypatch.setattr(svc, "_patch_section", AsyncMock(return_value=svc.NO_CHANGE))
        base = "# 사양\n\n## 8. 어세스먼트\n- 항목 A\n"
        with caplog.at_level("INFO"):
            out = await svc._incremental_patch("proj", base, [_ticket(2570, "리팩토링")])
        assert out == base                      # None 이 아니다 = 실패가 아니다
        assert any("변경 없음" in r.getMessage() for r in caplog.records)

    async def test_one_failed_section_does_not_discard_the_others(self, monkeypatch, caplog):
        """섹션 하나가 실패해도 나머지 갱신은 살린다 (all-or-nothing 폐지)."""
        monkeypatch.setattr(svc, "_classify_delta",
                            AsyncMock(return_value={1: "1. 인증", 2: "2. 알림"}))

        async def _patch(project_name, section_text, tickets):
            if section_text.startswith("## 1."):
                return "## 1. 인증\n- 로그인\n- 2FA 추가"
            return svc.PATCH_FAILED   # 2. 알림 섹션은 응답 실패

        monkeypatch.setattr(svc, "_patch_section", _patch)
        base = "# 사양\n\n## 1. 인증\n- 로그인\n\n## 2. 알림\n- 푸시\n"
        with caplog.at_level("WARNING"):
            out = await svc._incremental_patch("proj", base, [_ticket(1, "2FA"), _ticket(2, "알림")])
        assert "2FA 추가" in out          # 성공한 섹션은 반영
        assert "- 푸시" in out            # 실패한 섹션은 원문 유지
        assert any("갱신 실패" in r.getMessage() and "2. 알림" in r.getMessage() for r in caplog.records)

    async def test_total_failure_returns_none_for_retry(self, monkeypatch):
        monkeypatch.setattr(svc, "_classify_delta", AsyncMock(return_value={1: "1. 인증"}))
        monkeypatch.setattr(svc, "_patch_section", AsyncMock(return_value=svc.PATCH_FAILED))
        out = await svc._incremental_patch("proj", "# 사양\n\n## 1. 인증\n- 로그인\n", [_ticket(1, "t")])
        assert out is None  # 다음 티켓 완료 때 다시 시도된다


class TestAppendixHeadingLevels:
    """부록 헤딩 레벨은 모델이 정한다 — h1으로 나온 실제 문서(프로젝트 218 v4)가 있었다."""

    def test_strips_h1_appendix(self):
        md = ("# 기능 사양서\n\n## 1. 인증\n- 로그인\n\n"
              "# 개발·운영 부록 (개발자용)\n\n## API·엔드포인트\n- `POST /api/x`\n")
        out = svc.strip_appendix(md)
        assert "## 1. 인증" in out
        assert "부록" not in out and "/api/x" not in out

    def test_strips_h2_appendix(self):
        md = "# 사양\n\n## 1. 인증\n- 로그인\n\n## 개발·운영 부록 (개발자용)\n\n### API\n- x\n"
        assert "부록" not in svc.strip_appendix(md)

    def test_product_only_doc_untouched(self):
        md = "# 사양\n\n## 1. 인증\n- 로그인\n"
        assert svc.strip_appendix(md) == md
