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
