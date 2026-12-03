# Dev Factory

Automated ticket processing system with App Runner for managing FE/BE applications.

## Setup
```bash
python -m venv venv
source venv/bin/activate
pip install -r requirements.txt
```

## Run

### Using Scripts (Recommended)

```bash
./start.sh      # Start server (background, logs to file)
./stop.sh       # Stop server
./restart.sh    # Restart server
./status.sh     # Check status and recent logs
```

### Manual

```bash
source venv/bin/activate
python run.py
```

Access: http://localhost:8888

- **대화하기 (Conversational AI)**: `/auth-test` — Google login required. Multi-turn streaming chat that answers project questions and can register tickets; optional "🔍 코드 분석" mode clones the repo to inspect real source + live dev DB. See `CLAUDE.md` → Conversational AI.

## Design Forge (기획서 → 디자인 생성)

The Planner's "디자인 생성" feature (`app/design_forge`, `POST /api/spec-gen/{id}/request-ui-design`) turns a spec into UI mockups via Google **Stitch** over MCP. It has extra runtime/auth requirements beyond the base app.

### Runtime
- **Python >= 3.10 required** — the `mcp` package (Stitch MCP client) needs it. On the alpha server the app runs in a dedicated **`venv312` (Python 3.12)**; `start.sh` / `init.sh` target `venv312`. Design generation does NOT work under Python 3.9 — `mcp` cannot be installed there.
- **Node.js + npx** — the client spawns `npx --yes stitch-mcp` as a subprocess. `start.sh` loads nvm so `npx` is on PATH.

### Google Cloud auth (Stitch)
Stitch is called with a Google Cloud access token from `gcloud auth print-access-token`, so the server needs:
1. **Google Cloud SDK installed** and on the server-process PATH. On alpha it lives at `~/google-cloud-sdk`; a symlink `~/.local/bin/gcloud -> ~/google-cloud-sdk/bin/gcloud` puts it on `start.sh`'s PATH (which includes `~/.local/bin`).
2. **An authenticated account.** alpha uses a **service account** (`jang2su-design@jang2su-46518...`) already activated via `gcloud auth activate-service-account --key-file=<sa-key.json>`; credentials persist in `~/.config/gcloud`, so no interactive `gcloud auth login` is needed once activated.

### Environment variables (set in `.env.local`, gitignored)
| Var | Value (alpha) | Purpose |
|-----|---------------|---------|
| `GOOGLE_CLOUD_PROJECT` | `jang2su-46518` | GCP project for Stitch |
| `GOOGLE_APPLICATION_CREDENTIALS` | `/home/ec2-user/jangisu-spec-gen/sa-key.json` | Service-account key |
| `HTML_UNIFIER_TIMEOUT` | `1800` (default `900`) | Max seconds for the final HTML-unification Claude call |
| `ENABLE_HTML_UNIFIER` | `true` (default) | Set `false` to skip the slow unification step (faster; screens keep Stitch's raw HTML) |

### Notes
- The final **HTML unification** step runs one more Claude CLI call per generation and can take several minutes; it is bounded by `HTML_UNIFIER_TIMEOUT` and falls back to the raw screens on any failure/timeout.
- Failures surface only in `logs/dev_factory.log` (the UI shows a generic "디자인 생성에 실패했습니다"); grep for `Design-forge` / `html_unifier`.

## Logs

| Log | Location | Description |
|-----|----------|-------------|
| Dev Factory | `logs/dev_factory.log` | Server logs |
| FE App | `app_logs/fe_app.log` | Frontend app logs |
| BE App | `app_logs/be_app.log` | Backend app logs |

View logs in real-time:
```bash
tail -f logs/dev_factory.log
```

## Features
- Dashboard for ticket management
- Multi-project management (web / mobile / api), isolated-workspace AI ticket execution
- **대화하기 (Conversational AI)**: streaming multi-turn chat + code-analysis mode + ticket creation
- Project Q&A with Claude (multimodal, file export)
- Deployment (dev / rc / prod via Coolify)
- Settings configuration
- Log monitoring
