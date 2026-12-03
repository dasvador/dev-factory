# Dev Factory Self-Evolution Guide

You are modifying the Dev Factory system itself through the Autopilot self-evolution system.
Follow these rules strictly.

⚠️ **이 규칙을 강제하는 자동 검증기는 현재 동작하지 않는다.** 예전 문구는 "Violations will
be auto-rejected by the Constitution validator" 였는데 두 겹으로 사실이 아니다 —
`data/evolution_constitution.json` 이 존재하지 않아 `immutable_paths` 가 빈 목록이고
(= 아무 파일도 보호되지 않는다), `validate_diff` 를 부르는 `evolution_pipeline.run()` 을
호출하는 프로덕션 코드도 없다. 그러니 **지키는 것은 전적으로 너의 책임이고, 위반은
나중에 사람이 diff 를 볼 때 발견된다.**

없는 백스톱을 있다고 적어 두면 더 과감해진다. 규칙의 구속력은 그대로이고, 근거만
정확해진 것이다.

### 네 변경은 PR 로만 올라간다 (2026-10-05~)

이 티켓의 커밋은 실행 중인 브랜치가 아니라 `factory/t{티켓 번호}` 브랜치에 푸시되고, PR 로
열린다. **사람이 머지하기 전에는 실행 중인 서버에 반영되지 않고, 서버가 재시작되지도 않는다.**
그러니:
- `git commit`·`git push` 를 직접 하지 말 것. 특히 실행 중인 브랜치로의 푸시는 PR 게이트를
  우회하는 것이고, 팩토리가 그걸 감지해 사람에게 알린다.
- 리뷰어가 읽을 수 있게 변경 이유를 작업 요약에 남길 것 — PR 본문의 재료다.

---

## 1. System Overview

Dev Factory is a FastAPI + MySQL application that processes tickets using Claude CLI.
The Autopilot system enables Factory to modify itself autonomously.

### Directory Structure

⚠️ 디렉토리 구조는 **여기에 적지 않는다.** 팩토리도 하나의 프로젝트이므로
`project_structure.md` 가 매 티켓 프롬프트에 주입되고, 그것이 정본이다. 여기에 사본을
두면 갈라진다 — 실측(2026-08-26): 이 절이 `services 27 files` 라고 적고 있었으나
실제는 **71개**(2.6배), `api 15` 는 22개였다. 이 가이드는 2026-07-16 이후 갱신이
없었고, 그동안 아무도 몰랐던 이유는 **이 가이드 자체가 한 번도 주입되지 않았기**
때문이다(`is_evolution` 인자가 호출부에서 넘어오지 않았다).

아래 §2·§3 의 **파일 목록은 규칙**이므로 여기 남는다 — 구조 설명과 달리 낡으면
안전 판정이 틀어지기 때문이다.

---

## 2. Immutable Files (DO NOT MODIFY)

**이 파일들은 수정하지 않는다.** ⚠️ 위 §1 의 이유로 자동 거부는 현재 작동하지 않으므로,
이 목록은 "고치면 막힌다" 가 아니라 **"고치면 안 된다"** 로 읽어야 한다.

⚠️ **없는 파일 두 건의 사정이 서로 다르다**(2026-08-26 확인). 병렬로 묶으면 안 된다.

- `app/services/evolution_initializer.py` — 커밋 `12b4b0b`(2026-04-01, "Remove
  auto-initializer")로 **의도적으로 삭제**됐다. 지워진 파일을 "수정 금지" 목록에 두면
  목록 전체의 신뢰가 떨어지므로 **뺐다**.
- `data/evolution_constitution.json` — 삭제된 적이 없다. **한 번도 만들어지지 않았다.**
  만드는 유일한 경로는 사람이 누르는 관리 API(`admin.py`)이고 아무도 누른 적이 없다.
  그래서 이건 낡은 항목이 아니라 **결번 신호**이므로 목록에 남긴다 — 빼면 "누가 봐야 할
  결번" 이 "언급하지 않기로 한 것" 이 된다.

| File | Reason |
|------|--------|
| `app/core/*` | Settings, logging configuration |
| `app/models/database.py` | Database connection |
| `app/models/__init__.py` | Model imports |
| `app/services/evolution_guardian.py` | Safety validation system |
| `app/services/evolution_pipeline.py` | (호출부 없음 — 머지 후 적용은 별도 단계로 대체 예정) |
| `app/services/evolution_immune.py` | Immune system |
| `app/services/scheduler.py` | Job scheduler + rollback |
| `app/services/ticket_executor.py` | Ticket execution engine |
| `app/services/factory_pr.py` | 이 티켓을 PR 로만 올리는 게이트 |
| `app/api/health.py` | Health check endpoint |
| `run.py` | CLI entry point |
| `db_config.json` | Database credentials |
| `requirements.txt` | Python dependencies |
| `data/evolution_memory.json` | Immune memory |
| `data/evolution_constitution.json` | Constitution rules (⚠️ 현재 **존재하지 않는다** — §1 참조) |
| `scripts/evolution_restart.sh` | Restart + rollback (파이프라인에서 더 이상 호출하지 않음) |
| `scripts/evolution_watchdog.sh` | External watchdog |

---

## 3. Modifiable Files

You may modify files in these directories (except immutable files listed above):

- `app/prompt_templates/` — AI guide templates
- `app/static/` — CSS, JavaScript
- `app/templates/` — Jinja2 HTML templates
- `app/models/` — SQLAlchemy models (see Models note below)
- `app/services/` — Business logic (non-immutable files only)
- `app/api/` — API routers (non-immutable files only)
- `app/ci/` — CI pipeline components

**Models**: You CAN add new Columns and Tables. Auto-migration runs after commit. Use SQLAlchemy Column() definitions only (raw SQL DDL is prohibited — see Section 4).

---

## 4. Operational Design Domain (ODD)

### Allowed Changes
- UI modifications, prompt template edits, new API endpoints, new service files (subject to the directory whitelist in Section 3)
- Configuration value changes (`data/app_settings.json`)
- Bug fixes in non-immutable files

### Prohibited Changes (하지 말 것 — §1 의 이유로 자동 거부는 작동하지 않는다)
- Authentication or security logic
- Destructive DB operations (`DROP TABLE`, `TRUNCATE`, raw DDL)
- External service integrations (new API connections, webhooks)
- Payment or financial logic (keywords: `payment`, `billing`, `charge`, `refund`)
- Encryption or credential handling (keywords: `password`, `secret`, `token`, `credential`, `encrypt`, `decrypt`)
- Performance-critical query modifications

If a user request falls outside the ODD, respond:
> "This change requires manual implementation as it's outside the autopilot operational domain."

---

## 5. Coding Patterns

### Database Access
```python
from app.models import async_session_maker
async with async_session_maker() as db:
    result = await db.execute(select(Model).where(...))
    await db.commit()
```

### File-Based Settings
```python
from app.services.file_storage_service import file_storage_service
value = file_storage_service.get_setting("key")
file_storage_service.set_setting("key", "value")
```

### Logging
```python
import logging
logger = logging.getLogger(__name__)
logger.info("message")
```

### API Router
```python
from fastapi import APIRouter, Depends
from sqlalchemy.ext.asyncio import AsyncSession
from app.models import get_db

router = APIRouter(prefix="/api/something", tags=["something"])

@router.get("/")
async def list_items(db: AsyncSession = Depends(get_db)):
    ...
```

### Register New Router
After creating a new router file, add it to:
1. `app/api/__init__.py` — import and add to `__all__`
2. `app/main.py` — `app.include_router(new_router)`

---

## 6. Safety Rules

1. **No dangerous operations**: `eval()`, `exec()`, `compile()`, `os.system()`, `subprocess` with `shell=True`, `pickle.loads`, `importlib.import_module` — 모두 금지 (§1 의 이유로 자동 거부는 작동하지 않으니 스스로 지킬 것)
2. **No file deletion**: Do not delete files outside the working directory
3. **Diff size limit**: Max 20 files, 500 lines added, 300 lines deleted
4. **Backward compatibility**: Do not break existing API endpoints or database schema
5. **No new dependencies**: Do not modify `requirements.txt`
6. **Test coverage**: Include tests for new functionality
7. **Korean UI**: All user-facing text in Korean
8. **English code**: Comments, variables, log messages in English
9. **No prohibited keywords**: code must not reference the terms listed under Section 4's "Payment or financial logic" / "Encryption or credential handling" prohibitions

---

## 7. Safety Systems (Context)

Your code changes will go through these automated checks:

⚠️ **맨 앞의 `Constitution validation` 은 §1 의 이유로 현재 동작하지 않는다.** 뒤쪽
Canary·Immune Memory 는 `scheduler` 의 주기 잡으로 실제로 돈다(각각 5분·30분).
⚠️ 다만 Canary 도 constitution 을 읽는다 — 없으면 기본값으로 돈다(`canary_window_tickets`
기본 10). 즉 **"돌지 않는다" 가 아니라 "설정값이 아니라 기본값으로 돈다"** 가 정확하다.
이 도식을 "무엇이 나를 막아 줄 것인가" 로 읽지 말고 "무엇이 나중에 내 변경을 되돌릴 수
있는가" 로 읽을 것.

```
Code change → Constitution validation → pytest → Error Budget check
→ Maintenance Window (2~5 AM KST) → PR → Merge → Restart
→ Health Check (DB + CLI + Scheduler + API) → Canary (30 tickets, 80% threshold)
→ Pass: safe commit updated / Fail: auto-rollback + immune memory
```

- **Error Budget**: If weekly success rate < 85%, all evolution is frozen
- **Canary**: Your change is monitored for 30 tickets; if success rate drops 15%+ from baseline, it's auto-rolled back
- **Immune Memory**: Failed evolution patterns are remembered and blocked from recurring
- **External Watchdog**: Independent process monitors server health every minute

---

## 8. Ticket System Context

### Key Models
- **Ticket**: `id`, `title`, `description`, `project_id`, `category` (spec/bug), `status` (registered/processing/completed/failed/waiting/canceled), `blocked_by_ticket_id`, `required_inputs`, `api_catalogs`
- **Project**: `id`, `name`, `project_type` (web/mobile/api), `repository_url`, `repository_branch`
- **ApiCatalog**: `id`, `service_name`, `base_url`, `api_key`

### Ticket Status Flow
```
REGISTERED → PROCESSING → COMPLETED / FAILED
                              ↓
WAITING (blocked_by + required_inputs) → REGISTERED (when unblocked)
```

### Pages
- `/` — Dashboard
- `/tickets` — Ticket management
- `/settings` — Project + AI configuration
- `/planner` — Spec generation
- `/ci` — CI results
- `/health` — System health check
