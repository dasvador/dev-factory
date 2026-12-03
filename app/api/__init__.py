from .projects import router as projects_router
from .tickets import router as tickets_router
from .admin import router as admin_router
from .integrations import router as integrations_router
from .attachments import router as attachments_router
from .questions import router as questions_router
from .project_spec import router as project_spec_router
from .spec_gen import router as spec_gen_router
from .design import router as design_router
from .ci import router as ci_router
from .deploy import router as deploy_router
from .builds import router as builds_router
from .api_catalog import router as api_catalog_router
from .health import router as health_router
from .project_settings import router as project_settings_router
from .auth import router as auth_router
from .conversations import router as conversations_router
from .rag import router as rag_router
from .db_migration import router as db_migration_router
from .docs import router as docs_router
from .eval_acceptance import router as eval_acceptance_router

__all__ = [
    "projects_router",
    "tickets_router",
    "admin_router",
    "integrations_router",
    "attachments_router",
    "questions_router",
    "project_spec_router",
    "spec_gen_router",
    "design_router",
    "ci_router",
    "deploy_router",
    "builds_router",
    "api_catalog_router",
    "health_router",
    "project_settings_router",
    "auth_router",
    "conversations_router",
    "rag_router",
    "db_migration_router",
    "docs_router",
    "eval_acceptance_router",
]
