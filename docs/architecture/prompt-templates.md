# Prompt Templates

> 이 문서는 `CLAUDE.md` 에서 분리됐다. 본문은 **한 글자도 바뀌지 않았다** —
> 옮긴 이유와 방법은 `scripts/split_claude_md.py` 에 있다.

**Location**: `app/prompt_templates/`

**Purpose**: Modular, reusable prompt components for AI services to reduce token usage and improve maintainability.

Template files (Common - All Projects):
- **base_ticket_execution.md**: Core instructions for all tickets
  - **Working Directory Restriction**: Prohibits navigation to parent directories (../) or modifying files outside working directory
  - Git command restrictions (no commit/push)
  - Result format specification
  - References unit_test_writing_guide.md
- **tech_stack_guide.md**: Technology stack selection guidelines (loaded for web/mobile only)
- **unit_test_writing_guide.md**: Unit test writing comprehensive guide (loaded for all project types)
  - **MANDATORY**: All code changes require unit tests
  - Framework-specific test tools and directory structures (Flutter, Next.js Web, React Native, Python)
  - **CRITICAL for Next.js Web**: Tests must be in `src/test/`, NOT in source directories like `src/services/`
  - Test writing principles, execution commands, and examples
  - Applies to all project types (web/mobile/api)
- **ai_api_guide.md**: AI API integration guide using OpenAI (loaded for all projects)
  - OpenAI API key hardcoded for all AI-powered features
  - Usage examples for Python, JavaScript/TypeScript, and Flutter
  - API key: Injected via environment variable or managed in `ai_api_guide.md` (never expose in documentation)

Template files (Mobile - Flutter/React Native):
- **flutter_dev_guide.md**: Comprehensive Flutter development guide (loaded for mobile only)
  - **Part 1: Platform Setup**: iOS/Android platform creation, Bundle ID consistency
  - **Part 2: UI Test Identifiers**: Semantic identifier guidelines for tests
  - **Part 3: UI Overflow Fixes**: Dynamic overflow resolution strategies
  - Includes all mobile-specific setup and testing requirements

Template files (Web - Next.js):
- **web_dev_guide.md**: Comprehensive web development guide (loaded for web only)
  - **Database Configuration Guide**: MySQL usage with mysql2 via Next.js API Routes (per-project schema: `p{id}_db`, DB credentials injected via process.env at deploy time)
  - **Part 1: UI Test Identifiers**: data-testid guidelines for tests, Mock login with Next.js middleware
  - **Part 2: Responsive Design (MANDATORY)**:
    - All web projects must be responsive (mobile, tablet, desktop)
    - Fixed width containers prohibited (must use width: 100% with maxWidth)
    - CSS Modules recommended for styling
    - Media queries required for multiple breakpoints (mobile: 768px, desktop: 1024px+)
    - Mobile-first approach with progressive enhancement
    - Flexbox/Grid layouts for flexible responsive design
    - Next.js Viewport API for viewport configuration
  - **Part 3: Error Handling (MANDATORY)**:
    - try-catch required for all async operations
    - Next.js `app/error.tsx` and `app/global-error.tsx` error boundaries
    - `'use client'` directive requirements for error components
    - `NEXT_PUBLIC_` environment variable prefix
    - SSR-safe localStorage access (`typeof window === 'undefined'` guard)

Template files (Specific Use Cases):
- **api_dev_guide.md**: API development rules and best practices (loaded for API projects only)
  - Cache usage policy: Do NOT use cache unless explicitly requested by user
  - **Project Scripts (MANDATORY)**:
    - scripts/ directory with start.sh, stop.sh, restart.sh required
    - Port configuration support
    - Dependency check and auto-installation (Python venv/pip or Node.js npm)
    - Examples for Python API (FastAPI/Flask) and Node.js API (Express)

**Dynamic Guide Loading System**:

Guide loading is now configured via `guide_config.json` instead of hardcoded in Python:

**Configuration File**: `app/prompt_templates/guide_config.json`
```json
{
  "version": "1.0",
  "guides": {
    "flutter_dev_guide": {
      "description": "Flutter development guide",
      "conditions": {
        "project_types": ["mobile"]
      }
    },
    "web_dev_guide": {
      "description": "Web development guide",
      "conditions": {
        "project_types": ["web"]
      }
    },
    "unit_test_writing_guide": {
      "description": "Unit test writing guide",
      "conditions": {
        "always": true
      }
    }
  }
}
```

**Condition Fields**:
| Field | Type | Description |
|-------|------|-------------|
| `always` | boolean | `true` = always load regardless of project/category |
| `project_types` | string[] | Load only for these project types (`web`, `mobile`, `api`) |
| `categories` | string[] | Load only for these ticket categories (`spec`, `bug`, `refactor`, etc.) |

**Adding New Guides**:
1. Create new `.md` file in `app/prompt_templates/`
2. Add entry to `guide_config.json` with appropriate conditions
3. **No code changes or server restart required** - takes effect immediately

⚠️ **가이드 요약은 티켓을 보지 않는다 — 캐시가 티켓을 안 보기 때문이다.** 티켓에 실리는 것은 가이드 원문이 아니라 **AI 요약**이다(실측 851,901자 → 7,690자, 99% 압축). 그 요약 프롬프트가 예전에는 티켓 제목·설명을 받아 "이 티켓에 필요한 부분만 뽑아라, 무관하면 `NONE`"이었는데, 캐시 키는 `{guide}:{mtime}` 이라 **티켓이 없었다**. 그래서 그 가이드 파일이 마지막으로 바뀐 날 **처음 도착한 티켓 하나가 그 뒤 모든 티켓이 볼 내용을 결정**했다. 실측(2026-08-25, `data/guide_summary_cache.json`) — web/spec 티켓에 실리는 가이드 9개 중 **5개가 문자 그대로 `NONE`(4자)**: `ai_api`(08-17) · `batch_jobs`(08-04) · `openai_vision`(07-27, **29일 동결**) · `payment_integration`(08-14) · `social_login`(08-14). 거기에 `unit_test_writing_guide`(1,282자)는 **어느 일본어 문구 삭제 티켓용** 요약이었다(`grep -rn "バージョン" src/test/`). p70·p71 이 결제 운영 작업을 하는 동안 결제 가이드가 `NONE` 이었다는 뜻이다.

⚠️ **뿌리는 오래됐지만 반경을 키운 것은 `b8207cc`(2026-06-10)다.** 그 전에는 캐시 검증이 **가이드 전체 mtime 사전 비교**(`cached_mtimes == current_mtimes`)라, 야간 크론이 `web_dev_guide.md` 를 매일 건드리는 것만으로 통짜 요약이 **매일 새로 만들어졌다** — 오염의 수명이 하루였다. 가이드별 캐시로 옮기며 그 세척 장치가 사라지고(가이드별 mtime) 키에서 `type`·`category` 까지 빠지면서, 수명이 "그 파일이 다시 바뀔 때까지"로, 반경이 `web:spec` → **전역**으로 늘었다. 그 커밋 자체는 정당했다(#2195/#2196 "Prompt is too long" 을 파트 단위 선택으로 구조적으로 막았다) — 잃은 것이 부수 효과였을 뿐이다.

**지금 계약**: 요약은 `_summarize_one_guide(guide_name, guide_content)` — **티켓 인자가 아예 없다**. 프롬프트는 "여러 티켓이 읽는다, 무관해 보인다고 규칙을 버리지 마라, `NONE` 금지". 캐시 키는 `_guide_cache_key()` = `sha256(프롬프트버전 + 이름 + 내용)` — **내용 주소**라 mtime 동결이 없고, 프롬프트를 고치면 전량 무효화된다(옛 오염 엔트리는 키 모양이 달라 **읽힐 수 없다** — 마이그레이션 불필요). `NONE`/`없음` 은 `_looks_like_summary_failure` 가 **실패로 취급**해 캐시하지 않고 원문 폴백으로 보낸다. 티켓별 좁히기는 `_maybe_select_parts`(bm25, 결정적, AI 0콜)의 몫으로 남는다 — 그게 원래 그것의 일이다.

⚠️ **남은 구멍**: `web_dev_guide.md` 는 파트 선택 대상이라 선택 슬라이스가 티켓마다 달라 **여전히 티켓마다 재요약**된다(실측 38~53초/티켓, 08-24 버전 하나에 서명 68종). 파트가 예산에 다 들어가던 때(31/31, ~08-09)는 서명이 1종이라 캐시가 늘 적중했는데, 파트가 늘어(47개) 40/47 만 뽑히면서 무너졌다. 정확성 문제는 아니고(슬라이스가 다르면 요약이 달라야 맞다) **비용** 문제다. 근본 해법은 **파트별 요약을 내용 주소로 캐시**하는 것(선택된 파트들의 요약을 이어 붙인다) — 미착수.

⚠️ **티켓 무관 요약은 분량이 는다 — 이 시스템엔 그 여유가 없다.** 티켓 좁히기가 빠졌으니 당연한 결과인데, 예산 없이 재보면 가이드 섹션이 **13,151자 → 약 88,000자(+22,000 토큰)** 로 6.7배가 된다(`openai_vision` 13,038→10,316 · `payment_integration` 40,522→12,698 · `social_login` 109,374→27,178). 실측(2026-08-25, `~/.claude/projects/*/*.jsonl` 첫 `usage`, 입력 8만 토큰 초과 2,606건): 최상위가 **199,305 토큰 = 창의 100%** 이고 197~199K 가 줄지어 있다 — **상위 구간 여유는 0이다.** `prompt_too_long` 도 08-24 6건·08-25 1건 나고 있다. 그래서 **총량 예산**(`GUIDE_SECTION_BUDGET` 26,000 = 현행의 2배, 85% 티켓 → 87%)을 두고 가이드당 소프트 목표(`GUIDE_SUMMARY_TARGET` 2,600)를 프롬프트에 싣는다. ⚠️ **가이드당으로 잡으면 안 된다** — 8~9개가 모이면 합이 예측 불가고, 구속 조건은 프롬프트 총량이다.

🔴 **예산은 「달성 목표」가 아니라 「넘으면 다른 처방이 필요하다」는 임계다.** v3 실측(2026-08-25): 소프트 목표 2,600을 프롬프트에 실어도 **원문이 13K든 109K든 결과가 4.2K~6.6K로 수렴한다** — `openai_vision` 13,038→**4,186** · `payment_integration` 40,522→**6,226** · `social_login` 109,374→**6,310** · `ai_api` 6,304 · `batch_jobs` 6,562 · `unit_test` 6,358 · `tech_stack` 703(raw). **7개 소계 36,649자**로 `web_dev_guide`를 빼고도 이미 초과이므로, **어떤 per-guide 예산으로도 26,000에 도달할 수 없다.** ⚠️ 그러니 상시 경고를 보고 **"규칙을 깎아 맞추자"로 가면 안 된다** — v3에서 이미 `social_login`의 `DUMMY_HASH`(타이밍 공격 방어)와 `trustHost`가 v2 대비 사라졌다. 모델은 "MUST/NEVER를 깎지 마라"를 **안 지킨다**. 값을 올리는 것도 답이 아니다(45,000 = +8K 토큰 → 85% 티켓이 89%, 상위는 이미 100%). **초과가 상시라면 그건 어떤 가이드를 실을지 좁히라는 신호다 — 그래서 그 설계는 선택이 아니라 필수가 됐다.** ⚠️ 예전에 적어둔 출발 숫자(`social_login` 27K + `payment` 12.7K = 45%)는 **폐기** — 그건 v2 값이고, v3에서는 7개가 6.3K 근처로 고르게 나뉘어 **"큰 놈 둘만 빼면 된다"가 성립하지 않는다.** 경고는 `_GUIDE_BUDGET_WARNED`로 (가이드 조합, 5K 버킷)당 한 번만 — 상시 조건을 티켓마다 찍으면 배경 소음이 되고, 그건 `_CORE_CEILING_WARNED`가 core 450K에 대해 내린 것과 같은 판단이다.

⚠️ **프롬프트에 「N자 이내」를 적는 것만으로는 부족하다 — 모델이 지키는 소프트 제약이라 넘쳐도 아무 일이 안 일어난다.** `_log_guide_section_size()` 가 조립된 길이를 **코드가 재고** INFO 로 **매번** 찍으며(분포가 쌓여야 값을 고칠 수 있다), 예산 초과 시 **어느 가이드가 넘겼는지 이름을 남긴다.** 코드리뷰의 `_MAX_DIFF_CHARS` 60,000 이 **세 번 잘릴 때까지** 아무도 몰랐고 그걸 끝낸 게 매 리뷰마다 찍는 `DIFF_SIZE` 였다. ⚠️ **자르지는 않는다** — MUST/NEVER 만으로 예산을 넘기는 가이드가 나오면 그건 규칙을 깎으라는 게 아니라 **"이 가이드가 모든 web 티켓에 실릴 이유가 없다"** 는 신호다(어떤 가이드를 실을지 좁히는 것은 별도 설계 — 위 v3 실측이 그걸 **필수**로 만들었다).

⚠️ **작은 가이드는 원문으로 넣되, 기준은 압축비가 아니라 절대 크기다**(`GUIDE_RAW_INJECT_MAX` = 목표치). 압축비로 잡으면 역효과다 — `openai_vision` 은 압축비 79%라 "요약 이득 없음"으로 보이지만 원문 13,038 vs 요약 10,316 이라 원문 주입이 **+2,722자**다. **하한은 시간을 아끼지 크기를 아끼지 못한다.** 목표치 이하만 원문으로 보내면 원문이 목표를 넘을 수 없어 예산이 커지지 않고, CLI 호출 한 번을 던다(`tech_stack_guide` 703바이트).

Tests: `tests/test_guide_summary_ticket_independence.py`(프롬프트에 티켓 미포함 · 티켓이 달라도 같은 키 · `NONE` 미캐시 · 내용 주소 키 · **분량 목표 · 총량 예산 · 원문 하한이 섹션을 못 키움 · 초과 시 범인 이름**), `tests/test_summary_cache.py`.

**Usage Pattern**:
```python
# In AI service class (ClaudeService)
template_content = self._load_template("template_name")

# With variable substitution
template_content = self._load_template("ui_overflow_guide",
                                       overflow_px=5.0,
                                       recommended_fix=12.5)
```

**Key Benefits**:
- **Dynamic loading**: Add guides via config file without code changes
- **No restart required**: Config loaded fresh from disk on every ticket execution
- Conditional loading based on ticket type and context (50% token reduction)
- Easy maintenance: Edit markdown files without code changes
- Version controlled alongside code

## 보조 단계 비용 — 무엇이 진짜였나 (2026-10-03)

`claude_service.TEXT_ONLY_PHASES` / `text_phase_cli_args` · `workspace_paths.ancestor_memory_files` ·
`tests/test_lean_text_phases.py`

LLM 원장(#21)이 "보조 단계(가이드 요약·최근 티켓 요약)가 티켓 비용의 67%, 실행보다 두 배"를 보여줬다.
**그 숫자의 대부분은 측정 환경이 만든 것이었다.**

1. **워크트리 배치의 조상 `CLAUDE.md` 세금.** 워크트리(`<repo>/.claude/worktrees/X`)에서 띄운 팩토리는
   워크스페이스 루트가 `<repo>/.claude/worktrees/factory-workspaces` — **메인 저장소 `CLAUDE.md` 아래**다.
   모든 CLI 단계가 그걸 조상 메모리로 읽었다. 한 줄 `Reply with exactly: OK`(sonnet, 콜드):
   여기서 **$0.156 / cache_write 38,544**, 조상 없는 곳에서 **$0.049 / 11,705**. 호출당 약 $0.10.
2. **콜드 가이드 캐시.** 실측마다 새 워크트리라 `data/guide_summary_cache.json` 이 비어 첫 티켓이 가이드
   3개를 요약했다($0.93). 같은 워크트리의 다음 티켓은 1회, 그다음부터 **0회**.

정상 배치(조상 없음)에서 실제 보조 비용은 실행(~$0.35)의 15~20% 다. 그 안에서 남은 고정비를 줄인 것이 이 절이다.

### 텍스트 전용 단계는 CLI 기본 구성을 싣지 않는다

가이드 요약·문서 요약·최근 티켓 요약은 **내용을 프롬프트에 넣고 텍스트를 받는다** — 도구·MCP·동적 시스템
프롬프트가 필요 없다. 그런데 Claude Code 의 기본 구성(도구 정의, 사용자 MCP 서버, cwd·git 상태 섹션)을
통째로 실어 보냈다. 한 줄 프롬프트 고정비(조상 없음, 콜드):

| 옵션 | 비용 | cache_write |
|---|---|---|
| 기본 | $0.0490 | 11,717 |
| `--tools ""` | $0.0128 | 3,023 |
| + `--strict-mcp-config` | $0.0083 | 2,039 |
| + `--exclude-dynamic-system-prompt-sections` (**채택**) | $0.0076 | 1,863 |
| + `--setting-sources ""` (채택 안 함) | $0.0049 | 1,144 |

팩토리 코드 경로 그대로(`summarize_recent_tickets_context`, `_summarize_one_guide`) A/B:
최근 티켓 요약 **$0.085 → $0.063**(같은 관련 티켓을 짚음), 결제 가이드 요약 **$0.126 → $0.100**
(MUST/NEVER 유지, 4,084 → 4,450자), 둘 다 완료 마커 정상. 남은 비용은 이제 프롬프트 **내용**이다.

- ⚠️ **허용 목록이지 전역 기본이 아니다.** 조건은 "프롬프트가 도구를 요구하지 않는다". 로그 분석은 Read 로
  파일을 열고, 질문 답변은 이미지를 Read 하고, 브라우저 테스트는 MCP 를 쓴다 — 거기 붙이면 조용히 깨진다.
  헬스 핑은 CLI 를 **설정 그대로** 시험해야 하므로 제외. 목록의 단계가 `_prompt_only_cwd()` 를 떠나면
  테스트가 깨진다.
- ⚠️ `--setting-sources ""` 는 빼뒀다 — 사용자 설정의 env·훅을 끄는데, 운영 서버의 사용자 설정(프록시·
  base URL 등)은 여기서 확인할 수 없다. 얻는 것은 호출당 $0.0027. (덤: 개발 기기에서는 사용자 훅 13종이
  팩토리의 모든 CLI 단계에서도 발동하고 있었다.)
- `FACTORY_LEAN_TEXT_PHASES=off` 로 되돌린다.
- ⚠️ **구버전 CLI 가드**: 프로세스당 한 번 `claude --help` 로 세 옵션을 확인한다(`_cli_supports_lean_flags`). 모르는 CLI 면 "unknown option" 으로 죽는데, 요약기는 그걸 빈 결과로만 남겨 **모든 티켓이 문서·최근 티켓 맥락을 조용히 잃고** 헬스 체크는 초록으로 남는다(리뷰에서 가짜 CLI 로 재현). 지원하지 않으면 옵션 없이 돌고 WARNING 한 번.
- 조상 메모리 검사는 루트 자신과 `CLAUDE.local.md` 도 보고, `~/.claude/CLAUDE.md`(사용자 메모리 — cwd 와 무관하게 늘 로드돼 루트를 옮겨도 못 고친다)는 보고하지 않는다.

### 조상 메모리 경고

기동 시 `workspace_paths.ancestor_memory_files()` 가 워크스페이스 루트의 조상에서 `CLAUDE.md` /
`.claude/CLAUDE.md` 를 찾으면 WARNING 을 남긴다. **이 경고가 뜬 상태에서 잰 비용·토큰 수치는 무효다** —
워크트리에서 실측할 때는 `FACTORY_WORKSPACES_ROOT` 를 저장소 밖으로 둘 것.

⚠️ 위 "남은 구멍"(`web_dev_guide.md` 티켓마다 재요약)은 **CLI 모드에만** 해당한다. SDK 모드 + 기억 도구
(`FACTORY_SDK_MEMORY_TOOLS=on`)에서는 그 가이드가 제목 목차로 실리고 요약기를 타지 않는다.
