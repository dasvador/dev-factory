"""
Attachment text extraction for ticket generation.

⚠️ **티켓 생성기는 첨부를 못 본다** — 이 모듈이 존재하는 이유다.
`POST /api/tickets/auto-register` 는 생성기에 `free_text` 만 넘기고
(`tickets.py` 의 `generate_tickets_from_prompt` 호출), 첨부는 티켓이 만들어진 **뒤에**
붙는다. 그래서 지시서 md 를 첨부하고 입력창에 "티켓 내용을 진행해줘" 라고만 쓰면
생성기가 보는 것은 그 8글자뿐이다.

실측 (2026-08-24, project 93 AEO/GEO 자가진단, 티켓 #3566): 4단계 지시서(구현 범위
3.1~3.6, 6항목 = SSRF 방어·자원 제한·작업 큐와 분산락·부분 실패 처리·버전 추적·전체
회귀검증)를 첨부하고 입력창에는 위 8글자만 넣었다. 결과는 세 가지가 한꺼번에 틀어졌다.

1. **모델 오배정** — 생성기가 복잡도를 8글자로 판단해 `sonnet` 을 골랐다. 같은 지시서의
   1~3단계는 `opus` 였고 전 항목이 반영됐다. #3566 만 6항목 중 2개(3.1 일부·3.5)로 끝났고,
   AI 는 `All four tasks are complete` 라고 보고했다. 24분에 끝난 것은 빨라서가 아니라
   4항목을 안 해서다.
2. **설명이 플레이스홀더** — 생성된 본문이 "구체적인 구현 대상을 특정하기 어렵습니다 …
   실제 실행 전 요구사항을 보완해 주세요" 였다. 실행기는 첨부를 읽으므로 헛돌지는 않지만,
   모델은 **등록 시점에 확정**되어 되돌릴 수 없다.
3. 규모를 못 재니 분할 판단의 근거도 없다.

⚠️ **분할(자동 티켓 쪼개기)은 이 모듈의 목적이 아니다.** 그 방향은 폐기됐다 — 기획자가
지시서를 이미 단계별로 나눠 등록하고 있고(1~4단계 md 자체가 그 산물), 팩토리가 또 쪼개면
이미 나뉜 것을 다시 나누는 꼴이다. 게다가 준비 단계(최근티켓 요약 + 가이드 851,901자 요약
+ 문서 요약 = 티켓당 2분 12초)가 N 번 반복되고 같은 저장소 티켓은 `_busy_repo_keys` 로
어차피 직렬화되므로 총 소요는 줄지 않는다. 여기서 고치는 것은 **모델 배정과 설명 품질**뿐이다.

⚠️ **주입 대상은 생성기 한 곳뿐이다.** `classify_evolution_intent`(팩토리 진화 티켓 판정)에는
넣지 않는다 — 지시서 본문에 "작업 큐", "분산락" 같은 인프라 용어가 실리면 프로젝트 티켓이
팩토리 자체 저장소로 라우팅될 위험이 있고, 그 오라우팅은 조용하다. `use_ai_analysis=False`
경로와 생성 실패 폴백(`description = free_text`)도 원문을 쓴다 — 거기에 지시서를 실으면
설명이 통째로 지시서가 된다.

⚠️ **인코딩 폴백의 경계 — cp949 는 한글과 서유럽어를 지키고, 일본어 `.md` 를 깨뜨린다.**

⚠️ **표본의 모양이 결론을 뒤집으므로 무엇을 쟀는지까지 적는다.** 이 표는 두 번 고쳐졌다.
첫 측정은 고바이트만 연속하는 40자 문자열(`áéíóúñüßàèìòù` 에서만 추출)을 써서 latin-1 이
100% 오독으로 나왔는데, 그러면 cp949 로 **항상 짝이 맞아** 실제 파일과 다른 답이 나온다.
실제 문장·마크다운 줄을 이어붙여 300회씩 다시 잰 값이 아래다(`decode_text` 결과를 원문과 대조):

| 입력 (표본 모양) | 결과 |
|---|---|
| cp949 한글 | 정상 복원, 오독 **0** |
| latin-1 **산문** (ASCII + 간헐 악센트) | 오독 **0** / 거부 298 |
| cp932 일본어 **산문** | 오독 **0** / 거부 300 |
| EUC-JP 일본어 **산문** | 오독 **66 (22%)** |
| cp932 일본어 **마크다운** | 오독 **124 (41%)** |
| EUC-JP 일본어 **마크다운** | 오독 **300 (100%)** |
| UTF-16 한글 md | 전부 거부 (NUL 가드) |

**결론 둘.** ① latin-1 은 사실상 안전하다 — 악센트 바이트 뒤에 공백 같은 ASCII 가 오면
cp949 trail byte 범위를 벗어나 거부된다. ② **일본어 `.md` 가 최악**이다. 산문보다 마크다운이
더 깨지는 이유는 짧은 줄과 `## `·`- ` 같은 ASCII 마커가 바이트 흐름을 계속 **재동기화**해서
이중바이트 구간이 매번 cp949 유효 짝으로 떨어지기 때문이다. 하필 이 기능이 먹는 것이 `.md`
지시서라, **입력 형태가 최악의 경우**다. minnanocare 가 일본어 프로젝트라 확률도 0 이 아니다.

깨질 때 나오는 것은 `None` 이 아니라 **한글 쓰레기 문자열**이고, 생성기는 그것을 요구사항
원문으로 읽는다. **인코딩 자동 탐지는 넣지 않는다** — 순서를 바꾸면 반대쪽이 깨지고, 위험 대비
과하다. 대신 cp949 폴백이 발화하면 **파일명과 함께** WARNING 을 남겨 사후에 짚을 수 있게 한다.
"""

import logging
from pathlib import Path
from typing import List, Optional, Sequence, Tuple

logger = logging.getLogger(__name__)


# 산문·사양 문서만 받는다. `.csv`/`.json`/`.xlsx` 같은 데이터 파일은 제외 — 실행기에
# 별도의 데이터 임포트 규율(`data_imports/raw/`)이 있고, 생성기에 표 데이터를 부어봐야
# 요구사항이 되지 않는다.
TEXT_EXTENSIONS = frozenset({".md", ".markdown", ".txt", ".rst"})

# 파일 하나가 예산을 독식하지 못하게 한다(code_review_service 의 파일당 상한과 같은 취지).
# 실측 지시서는 4.5~5.5KB 이므로 통상은 닿지도 않는다.
MAX_CHARS_PER_FILE = 20_000

# ⚠️ **티켓 첨부에는 원래 개수 상한이 없다** — `attachments.py` 는 `MAX_FILE_SIZE`(500MB)만
# 보고 개수를 세지 않으며, `main.js` 는 for-of 로 전부 올린다. 5개는 questions/chat 의 규약이지
# 티켓 첨부의 것이 아니다. 즉 **여기서 새로 생기는 상한**이다. 그래도 두는 이유는 생성기
# 프롬프트를 유한하게 묶어야 하기 때문이고, 실측상 지시서는 한 번에 1개씩 올라온다.
# 초과분은 버리지 않고 본문에 이름을 남긴다.
MAX_FILES = 5

# ⚠️ 전체 상한은 **파생값**이다. 독립된 숫자로 두면 탈락 사유가 둘(개수 초과 / 예산 소진)이 되고,
# 실제로 예전 값(40,000)에서는 상한이 5개가 아니라 **큰 지시서 2개**에서 걸려 주석과 어긋났다.
# per-file × max-files 로 묶으면 예산만으로 파일이 통째로 탈락하는 일이 없어져 **탈락 사유가
# 개수 초과 하나로** 줄고, 그 하나는 본문에 항상 표시된다.
# 최악의 경우(20k 문서 5개 = 100k자)만 이 크기이고, 통상은 5KB 남짓이다. 이 경로의
# `project_info` 에는 project_structure 가 들어가지 않으므로(구조 주입은 대화하기 경로뿐)
# 생성기 프롬프트에서 이 섹션 말고 큰 블록은 없다.
MAX_CHARS_TOTAL = MAX_CHARS_PER_FILE * MAX_FILES

# 잔량이 이보다 적으면 조각을 싣지 않고 파일을 통째로 탈락시킨다 — 본문 3글자 + "19,997자가
# 잘렸습니다" 는 요구사항이 아니라 잡음이다. (파생 상한 아래에서는 기본값으로 발화하지 않지만,
# 호출부가 상한을 좁혀 넘기는 경우를 위해 남긴다.)
MIN_SLICE_CHARS = 500

_SECTION_HEADER = "## 첨부 문서 (요구사항 원문)"


def is_text_attachment(filename: str) -> bool:
    """확장자만으로 판정한다.

    content_type 을 함께 보지 않는 것은 의도다 — 업로드 경로마다 `text/markdown`,
    `text/plain`, `application/octet-stream` 이 뒤섞여 들어와서 신뢰할 수 없다.
    """
    if not filename:
        return False
    return Path(filename).suffix.lower() in TEXT_EXTENSIONS


def decode_text(data: bytes, source: str = "") -> Optional[str]:
    """바이트를 텍스트로. 못 읽으면 None (호출부가 조용히 건너뛴다).

    NUL 바이트가 있으면 확장자가 `.md` 여도 바이너리로 보고 거부한다 — 잘못 붙은 파일
    하나가 프롬프트를 깨뜨리는 것을 막는다.
    """
    if data is None:
        return None
    if b"\x00" in data:
        return None
    try:
        return data.decode("utf-8-sig")
    except (UnicodeDecodeError, LookupError):
        pass
    try:
        text = data.decode("cp949")
    except (UnicodeDecodeError, LookupError):
        return None
    # ⚠️ cp949 폴백이 발화했다 = utf-8 이 아닌 8비트 파일이다. 한글이면 정상이지만
    #    일본어 `.md` 는 **거부가 아니라 한글 쓰레기 문자열**로 통과한다(실측 EUC-JP
    #    마크다운 100% / cp932 마크다운 41% — 모듈 docstring 의 표).
    #    ⚠️ 파일명이 반드시 실려야 한다 — 디코딩 실패(None)는 호출부가 파일명과 함께
    #    남기는데, 정작 **조용히 mojibake 로 통과하는 쪽**이 파일명 없이 남으면 로그만으로
    #    어느 첨부였는지 짚을 수 없다.
    logger.warning(
        "[AttachmentText] Decoded via cp949 fallback (not UTF-8): %s (%d bytes) — "
        "Korean is safe, but Japanese markdown is silently mojibake'd "
        "(measured: EUC-JP .md 100%%, cp932 .md 41%%).",
        source or "(unnamed attachment)",
        len(data),
    )
    return text


def _truncate(text: str, limit: int) -> Tuple[str, int]:
    """(잘린 텍스트, 버려진 문자 수). 상한 이하면 원문 그대로."""
    if len(text) <= limit:
        return text, 0
    return text[:limit], len(text) - limit


def build_attachment_context(
    files: Sequence[Tuple[str, str]],
    max_chars_per_file: int = MAX_CHARS_PER_FILE,
    max_chars_total: int = MAX_CHARS_TOTAL,
    max_files: int = MAX_FILES,
) -> str:
    """`(파일명, 본문)` 목록 → 생성기에 붙일 마크다운 섹션. 순수 함수.

    ⚠️ **절단은 반드시 드러낸다.** 조용히 자르면 생성기가 잘린 뒤를 "요구사항 없음" 으로
    읽고, 그게 바로 이 모듈이 막으려는 실패(범위를 작게 잡는 것)를 다시 만든다.
    같은 이유로 파일 개수 초과도 본문에 적는다.
    """
    if not files:
        return ""

    parts: List[str] = []
    remaining = max_chars_total
    dropped_files: List[str] = []

    for filename, content in files[:max_files]:
        if not content or not content.strip():
            continue

        budget = min(max_chars_per_file, remaining)
        if budget < min(MIN_SLICE_CHARS, len(content)):
            # 남은 예산으로는 의미 있는 분량을 못 싣는다 — 조각 대신 통째로 탈락시킨다.
            dropped_files.append(filename)
            continue

        body, cut = _truncate(content, budget)
        remaining -= len(body)

        parts.append(f"### {filename}\n{body.strip()}")
        if cut:
            parts.append(f"(위 `{filename}` 은 {cut:,}자가 잘렸습니다 — 잘린 범위를 "
                         f"「요구사항 없음」으로 읽지 마세요.)")

    if len(files) > max_files:
        dropped_files.extend(name for name, _ in files[max_files:])

    if not parts:
        return ""

    header = (
        f"{_SECTION_HEADER}\n"
        "아래는 이 요청에 첨부된 문서의 원문입니다. 요청 문구가 짧더라도 **실제 작업 범위는 "
        "이 문서**이니, 티켓의 제목·설명·모델 추천을 이 문서의 분량과 난이도에 맞춰 판단하세요."
    )

    # ⚠️ 누락 안내는 **헤더 바로 아래**에 둔다. 본문 맨 뒤에 붙이면 100k 블록 끝이라 생성기가
    #    읽는다는 보장이 없고, 그 실패는 이 모듈이 막으려는 실패(범위를 작게 잡는 것)와 같은
    #    종류다. 파일당 절단 안내는 어느 파일이 잘렸는지가 요점이므로 그 파일 뒤에 그대로 둔다.
    if dropped_files:
        header += ("\n\n⚠️ 다음 첨부는 분량·개수 상한으로 **싣지 못했습니다**: "
                   + ", ".join(f"`{n}`" for n in dropped_files)
                   + ". 이 요청의 작업 범위는 아래에 실린 문서보다 큽니다 — "
                     "티켓 범위와 모델 추천에 반영하세요.")

    return header + "\n\n" + "\n\n".join(parts)


def enrich_free_text(free_text: str, attachment_context: str) -> str:
    """생성기에 넘길 입력. 첨부가 없거나 못 읽으면 원문 그대로 돌려준다."""
    if not attachment_context:
        return free_text
    base = (free_text or "").strip()
    if base:
        return f"{base}\n\n{attachment_context}"
    return attachment_context


async def load_attachment_texts(attachment_ids: Sequence[int], db) -> List[Tuple[str, str]]:
    """첨부 id 목록 → `(파일명, 본문)`. 실패는 전부 삼키고 읽힌 것만 돌려준다.

    이 기능은 티켓 등록의 **부가 기능**이다 — 여기서 예외가 새면 등록 자체가 죽는다.
    """
    if not attachment_ids:
        return []

    try:
        from sqlalchemy import select
        from app.models import TicketAttachment
        from app.services.attachment_storage import attachment_storage

        result = await db.execute(
            select(TicketAttachment).where(TicketAttachment.id.in_(list(attachment_ids)))
        )
        rows = list(result.scalars().all())
    except Exception as e:
        logger.warning(f"[AttachmentText] Failed to load attachment rows: {e}")
        return []

    # 사용자가 올린 순서를 유지한다(첨부 목록의 앞쪽이 보통 본 지시서다).
    order = {aid: i for i, aid in enumerate(attachment_ids)}
    rows.sort(key=lambda r: order.get(r.id, len(order)))

    texts: List[Tuple[str, str]] = []
    for row in rows:
        filename = row.original_filename or ""
        if not is_text_attachment(filename):
            continue
        try:
            data = await attachment_storage.get(row.storage_path)
        except Exception as e:
            logger.warning(f"[AttachmentText] Failed to read attachment {row.id}: {e}")
            continue
        text = decode_text(data, source=filename)
        if text is None:
            logger.warning(f"[AttachmentText] Undecodable attachment skipped: {filename} (id={row.id})")
            continue
        texts.append((filename, text))

    if rows and not texts:
        # ⚠️ 첨부는 있는데 하나도 못 실었다 = 결과가 이 기능 도입 **이전과 동일**하다
        #    (생성기가 입력창 문구만 본다). 지시서를 `.pdf`/`.docx`/`.hwp` 로 올렸거나
        #    디코딩에 실패한 경우가 여기로 떨어지는데, 조용히 지나가면 나중에 모델이 낮게
        #    잡힌 티켓을 보고 원인을 규명할 수 없다. `code_review_service` 의
        #    `NOTHING_TO_REVIEW` / `NO_FILE_LIST` 와 같은 관용구.
        exts = sorted({
            (Path(r.original_filename or "").suffix.lower() or "(no ext)")
            for r in rows
        })
        logger.warning(
            "[AttachmentText] ATTACHMENT_TEXT_EMPTY: %d attachment(s) but 0 usable text file(s) — "
            "the generator will see only the request text. extensions=%s (supported: %s)",
            len(rows), exts, sorted(TEXT_EXTENSIONS),
        )

    return texts
