# Dev Factory - Project Structure

## Overview
Automated ticket processing system with multi-project support. Uses AI (Claude CLI) to process tickets in isolated git workspaces.

**Stack:** Python 3 / FastAPI / SQLAlchemy (async) / MySQL / Jinja2 / Bootstrap 5 / APScheduler

---

## Directory Structure

```
dev-factory/
├── app/
│   ├── main.py                          # FastAPI app, lifespan, routes, server start time tracking
│   ├── core/
│   │   ├── config.py                    # Settings (server, DB, scheduler, AI)
│   │   └── logging.py                   # Daily rotating log (KST, 7-day retention)
│   ├── models/
│   │   ├── database.py                  # Async engine, session factory, Base
│   │   ├── project.py                   # Project (web/mobile/api)
│   │   ├── ticket.py                    # Ticket (status, category, retry)
│   │   ├── ticket_attachment.py         # Attachment metadata (SHA256, dimensions)
│   │   ├── notification_email.py        # Failure notification emails
│   │   ├── ci_test_request.py           # CI test request tracking
│   │   ├── deployment.py               # Deployment tracking
│   │   ├── api_catalog.py               # External API catalog (auth_type, docs_url, headers_template)
│   │   └── api_catalog_usage_log.py     # API catalog usage tracking per ticket/project
│   ├── api/
│   │   ├── schemas.py                   # Pydantic request/response models (incl. ServerUptimeResponse)
│   │   ├── tickets.py                   # Ticket CRUD, auto-register, re-register, stop
│   │   ├── projects.py                  # Project CRUD, branch validation, auto-generate
│   │   ├── admin.py                     # Locks, stats, settings, notifications, logs, server uptime
│   │   ├── attachments.py              # File upload/download/delete
│   │   ├── integrations.py            # External tool status (GitHub, Claude)
│   │   └── api_catalog.py               # API catalog CRUD, project keys, usage stats, duplicate
│   ├── services/
│   │   ├── ticket_executor.py           # Ticket execution orchestration (1298 lines)
│   │   ├── claude_service.py            # Claude CLI integration & prompts (2232 lines)
│   │   ├── scheduler.py                 # APScheduler: executor (5s) + health check (hourly)
│   │   ├── isolated_git_service.py      # Isolated workspace management (888 lines)
│   │   ├── git_service.py               # Low-level git operations
│   │   ├── github_service.py            # GitHub API (branch, template, documents)
│   │   ├── file_storage_service.py      # JSON file storage (locks, settings)
│   │   ├── settings_service.py          # DB settings CRUD
│   │   ├── execution_logger.py          # Structured ticket/system logging
│   │   ├── email_notification_service.py # Gmail SMTP failure alerts
│   │   ├── image_processor.py           # Image compression (FHD)
│   │   ├── attachment_storage.py        # File attachment storage
│   │   ├── bundle_utils.py             # Mobile bundle ID extraction
│   │   └── project_type_utils.py       # Project type auto-detection
│   ├── prompt_templates/
│   │   ├── guide_config.json            # Dynamic guide loading config
│   │   ├── base_ticket_execution.md     # Core execution instructions
│   │   ├── unit_test_writing_guide.md   # Test writing guide (always)
│   │   ├── ai_api_guide.md              # OpenAI integration (always)
│   │   ├── tech_stack_guide.md          # Tech selection (web/mobile)
│   │   ├── web_dev_guide.md             # Next.js guide (web only)
│   │   ├── social_login_guide.md        # OAuth 2.0 + NextAuth.js guide (web only)
│   │   ├── openai_vision_guide.md       # OpenAI Vision/OCR form auto-population guide (web only)
│   │   ├── flutter_dev_guide.md         # Flutter guide (mobile only)
│   │   ├── api_dev_guide.md             # API dev rules (api only)
│   │   ├── evolution_guide.md           # Self-evolution safety rules (evolution_only)
│   │   ├── strategy_tdd_warrior.md      # TDD-first strategy guide
│   │   ├── strategy_detective.md        # Root cause analysis strategy guide
│   │   ├── strategy_architect.md        # Design-first strategy guide
│   │   ├── strategy_minimalist.md       # Minimal change strategy guide
│   │   ├── dev_summary_prompt.md        # Development summary prompt template
│   │   └── spec_prompt.md               # Spec generation prompt template
│   ├── templates/
│   │   ├── base.html                    # Base layout, navbar, auto-register modal
│   │   ├── dashboard.html               # Dashboard with stats, server uptime badge
│   │   ├── tickets.html                 # Ticket management (CRUD, pagination, search)
│   │   ├── settings.html                # Project CRUD, AI settings, notifications, API catalog
│   │   └── admin.html                   # Admin controls, executor locks
│   └── static/
│       ├── js/main.js                   # Frontend logic (1040 lines)
│       └── css/style.css                # Custom styles
├── scripts/
│   ├── push_boilerplate_to_template.py       # Push boilerplate to template repo
│   └── register_oauth_catalogs.py            # Register OAuth provider API catalogs
├── tests/
│   ├── test_api_catalog.py              # API catalog endpoint tests
│   └── test_server_uptime.py            # Server uptime endpoint and schema tests
├── data/
│   ├── admin_locks.json                 # Executor lock states
│   └── app_settings.json               # AI provider, timeout, model settings
├── isolated_workspaces/                 # Per-ticket temp workspaces (auto-cleanup)
├── attachments/                         # User-uploaded ticket files
├── logs/                                # dev_factory.log (daily rotation)
├── ai_outputs/                          # Per-ticket AI execution JSON
├── run.py                               # CLI entry (uvicorn, single worker)
├── requirements.txt                     # Python dependencies
├── start.sh / stop.sh / restart.sh / status.sh  # Server management
├── CLAUDE.md                            # Project documentation for AI
└── project_structure.md                 # This file
```

---

## Database Models

| Model | Table | Key Fields | Notes |
|-------|-------|-----------|-------|
| **Project** | projects | id, name, project_type (web/mobile/api), repository_url, repository_branch, connected_project_id, is_active | 1 project = 1 repo, 1:1 connection (mobile-api) |
| **Ticket** | tickets | id, title, description, project_id, category (spec/bug), status, retry_count, recommended_model, solution, required_inputs | Type derived from project.project_type; `required_inputs` (JSON) lists catalog_ids needed before execution |
| **TicketAttachment** | ticket_attachments | id, ticket_id, original_filename, storage_path, file_size, checksum | Images auto-compressed to FHD |
| **NotificationEmail** | notification_emails | id, email (unique), is_active | Failure alert recipients |
| **CITestRequest** | ci_test_requests | id, project_id, commit_hash, status | CI test tracking |
| **Deployment** | deployments | id, project_id, commit_hash, target_key, status, payload | Deploy tracking |
| **ApiCatalog** | api_catalogs | id, service_name, description, base_url, api_key, client_id, client_secret, auth_type, docs_url, headers_template, is_active | External API service catalog; `has_api_key`, `has_oauth_credentials`, `has_credentials` properties; auth_type supports `oauth` for OAuth 2.0 |
| **ProjectApiKey** | project_api_keys | id, project_id, api_catalog_id, api_key, client_id, client_secret | Per-project key override; supports both API key and OAuth credentials; project key > catalog key priority |
| **ApiCatalogUsageLog** | api_catalog_usage_logs | id, catalog_id, ticket_id, project_id, used_at | Tracks API catalog usage per ticket/project |

**DB:** MySQL (async via aiomysql), pool_size=10, max_overflow=20, no FK constraints (app-level)

---

## API Endpoints

### Tickets (`/api/tickets`)
| Method | Path | Description |
|--------|------|-------------|
| GET | `/` | List (pagination, filter, search) |
| GET | `/{id}` | Detail |
| GET | `/{id}/ai-output` | AI execution output |
| POST | `/` | Create |
| POST | `/auto-register` | AI-powered auto-create (background) |
| GET | `/auto-register/status` | Auto-register progress |
| PUT | `/{id}` | Update |
| POST | `/{id}/re-register` | Re-register failed ticket |
| POST | `/{id}/stop` | Cancel execution |
| DELETE | `/{id}` | Delete |

### Projects (`/api/projects`)
| Method | Path | Description |
|--------|------|-------------|
| GET | `/` | List (filter by is_active) |
| GET | `/template-info` | Template repo info |
| GET | `/{id}` | Detail |
| POST | `/` | Create (optional doc upload + auto-generate) |
| PUT | `/{id}` | Update |
| DELETE | `/{id}` | Soft-delete (is_active=false) |
| POST | `/validate-branch` | Validate branch exists |
| POST | `/list-branches` | List available branches |

### API Catalog (`/api/api-catalog`)
| Method | Path | Description |
|--------|------|-------------|
| GET | `/` | List catalogs (filter by is_active, service name search) |
| GET | `/usage-stats` | Usage statistics with per-project breakdown |
| GET | `/{catalog_id}` | Catalog detail |
| GET | `/{catalog_id}/key` | Get API key and OAuth credentials (masked) |
| POST | `/` | Create catalog |
| PUT | `/{catalog_id}` | Update catalog; triggers waiting ticket unblock check |
| DELETE | `/{catalog_id}` | Delete catalog + related keys/logs |
| POST | `/{catalog_id}/duplicate` | Duplicate catalog |
| GET | `/project-keys/{project_id}` | Get project's stored API keys |
| PUT | `/project-keys/{project_id}` | Bulk save project API keys (supports dict format for OAuth); triggers waiting ticket unblock check |

### Admin (`/api/admin`)
| Method | Path | Description |
|--------|------|-------------|
| GET/PUT | `/locks` | Executor lock management |
| GET | `/stats` | Dashboard statistics |
| GET | `/project-dashboard` | Per-project statistics |
| GET | `/uptime` | Server uptime (seconds, formatted, started_at KST) |
| POST | `/reset-data` | Reset all data |
| GET/PUT | `/db-config` | Database configuration |
| POST | `/restart-server` | Server restart |
| CRUD | `/notification-emails` | Notification email management |
| GET | `/guide-update-history` | Guide update history |

### Attachments (`/api/attachments`)
| Method | Path | Description |
|--------|------|-------------|
| POST | `/upload` | Upload file |
| GET | `/ticket/{id}` | List ticket attachments |
| GET | `/{id}` | Get attachment |
| DELETE | `/{id}` | Delete attachment |

### Integrations (`/api/integrations`)
| Method | Path | Description |
|--------|------|-------------|
| GET | `/github/status` | GitHub CLI status |
| GET | `/claude/status` | Claude CLI status |
| GET | `/atlassian/status` | Jira status |
| GET | `/figma/status` | Figma status |

---

## Frontend Pages

| Route | Template | Description |
|-------|----------|-------------|
| `/` | dashboard.html | System overview, stats, recent tickets, server uptime badge |
| `/tickets` | tickets.html | Ticket CRUD, pagination, search, filtering |
| `/settings` | settings.html | Project management, AI settings, notifications, API catalog |
| `/admin` | admin.html | Executor locks, log viewer, statistics |

### Key UI Components (base.html)
- **Navbar:** Project selector dropdown (localStorage), scheduler status badge
- **Auto-Register Modal:** Project selection, textarea, file upload (drag-drop), **preset buttons** (web only: SEO / SEO + Ad Optimization)
- **Toast notifications:** Success/error feedback

### Key JS Functions (main.js)
- `loadProjects()` / `selectProject()` / `getSelectedProjectId()` - Project filtering
- `autoRegisterTicket()` - Submit auto-register with attachments
- `loadProjectsForAutoRegister()` - Modal project dropdown with `data-project-type`
- `updateAutoRegisterSubmitButton()` - Enable/disable submit + preset visibility
- `applyPreset()` - Fill textarea with preset (PRESET_SEO, PRESET_SEO_ADS)
- `updateSchedulerStatus()` - Fetch scheduler state
- `showToast()` - Display notification
- `toggleOAuthFields()` - Show/hide OAuth client_id/client_secret fields based on auth_type selection
- `toggleFieldVisibility(fieldId, iconId)` - Toggle password field visibility
- `toggleCatalogKeyVisibility()` - Toggle catalog API key visibility
- `updateSelectedApiOAuthField(catalogId, fieldName, value)` - Update custom OAuth fields in selected APIs
- `getSelectedApisPayload()` - Build API payload for selected APIs including OAuth credentials

---

## Ticket Execution Flow

```
REGISTERED → executor picks up → create isolated workspace
  → clone repo (shallow, depth=1)
  → load project_structure.md (if exists)
  → analyze documents/ (if exists)
  → build prompt (base + guides from guide_config.json)
  → execute Claude CLI subprocess (model: ticket.recommended_model or sonnet)
  → on success: validate against guides (separate Opus process)
  → safety check: verify repo URL & branch match
  → git add -A → commit → push
  → save combined summary to ticket.solution
  → update project_structure.md in git
  → update documents/ if API/model changes detected
  → status → COMPLETED
  → cleanup workspace

On timeout/empty response/merge conflict:
  → retry_count++ → if < max (3): REGISTERED (retry), else: FAILED
  → email notification on FAILED
```

### Ticket Status Flow
```
REGISTERED → PROCESSING → COMPLETED
    ↑              ↓              ↓
WAITING       CANCELED      FAILED → REGISTERED (hourly health check or manual)
(missing API credentials → auto-unblocked when credentials saved)
```

---

## Guide System

**Config:** `app/prompt_templates/guide_config.json`

| Guide | Condition | Purpose |
|-------|-----------|---------|
| unit_test_writing_guide | always | Mandatory unit tests |
| ai_api_guide | always | OpenAI API integration |
| tech_stack_guide | web, mobile | Technology selection |
| web_dev_guide | web | Responsive, error handling |
| social_login_guide | web | OAuth 2.0, NextAuth.js, Google/Kakao/Naver |
| openai_vision_guide | web | OpenAI Vision (gpt-4o) OCR → structured fields → form auto-fill |
| flutter_dev_guide | mobile | Flutter platform setup |
| api_dev_guide | api | API dev rules, scripts |
| evolution_guide | evolution_only | Self-evolution safety rules for Factory modification |
| strategy_tdd_warrior | strategy: tdd_warrior | TDD-first approach: write tests before implementation |
| strategy_detective | strategy: detective | Root cause analysis: investigate before fixing |
| strategy_architect | strategy: architect | Design-first approach for new features |
| strategy_minimalist | strategy: minimalist | Minimal change approach for hotfixes |

**Condition Fields:**

| Field | Type | Description |
|-------|------|-------------|
| `always` | boolean | `true` = always load regardless of project/category |
| `project_types` | string[] | Load only for these project types (`web`, `mobile`, `api`) |
| `categories` | string[] | Load only for these ticket categories (`spec`, `bug`, `refactor`, etc.) |
| `evolution_only` | boolean | Load only for Factory self-evolution tickets |
| `strategy` | string | Load only when ticket strategy matches (`tdd_warrior`, `detective`, `architect`, `minimalist`) |

**Adding guides:** Create `.md` in `prompt_templates/` + add entry to `guide_config.json`. No code changes needed.

---

## Model Selection

| Context | Model | Reason |
|---------|-------|--------|
| Ticket execution | Per-ticket (recommended_model or settings) | Complexity-based |
| Guide validation | Opus | Deep code analysis |
| Helper operations | Sonnet | Summarize, analyze, structure |

---

## Configuration

| Setting | Location | Default |
|---------|----------|---------|
| Server host:port | config.py | 0.0.0.0:8888 |
| Executor interval | config.py | 5s |
| Max concurrent executors | config.py | 3 |
| AI timeout | config.py / UI | 1800s (30 min) |
| Max retry count | config.py | 3 |
| MySQL connection | db_config.json | localhost:3306/dev_factory |
| AI provider | data/app_settings.json / UI | claude |
| Executor locks | data/admin_locks.json / UI | unlocked |

---

## Dependencies (requirements.txt)

```
fastapi==0.115.6, uvicorn[standard]==0.32.1, sqlalchemy==2.0.25
aiomysql>=0.3.2, pymysql>=1.1.2, aiosqlite>=0.19.0
apscheduler==3.10.4, jinja2==3.1.3, Pillow>=10.0.0
python-multipart>=0.0.6, psutil>=7.0.0
aiosmtplib>=3.0.0, aiohttp>=3.9.0, cryptography>=46.0.0
```