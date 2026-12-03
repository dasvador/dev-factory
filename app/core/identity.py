"""What the factory calls itself, and which project is the factory itself.

- `DISPLAY_NAME`: the name the UI, the API docs and the model prompts use. It was "Jang2su" in
  the navbar and some page titles and "Dev Factory" in others (renamed 2026-10-03). Identifiers
  that name real resources (DB `dev_factory`, Coolify app names `jang2su-p{id}`, …) are NOT this.
- `factory_project_id()`: the project that receives "modify the factory itself" tickets from
  auto-register. It used to be "the first active project whose NAME contains 'jang2su'", and
  when none did — every local install — those tickets landed on whatever project the user had
  selected. Now it is `FACTORY_PROJECT_ID`; unset → no system ticket is created.
- `is_factory_project()`: the ONE answer to "is this the factory's own repository?". The
  executor, the pipeline and RCA used to read a separate admin setting
  (`evolution_project_id`) that could name a different project, or none, while
  auto-register filed `[Factory]` tickets by this variable (2026-10-05 unified). A factory
  ticket is pushed to its own branch and opened as a PR — never onto the running branch
  (`factory_pr.py`).
"""
import logging
import os
from typing import Mapping, Optional

logger = logging.getLogger(__name__)
_legacy_warned = False

DISPLAY_NAME = "Renaissance Factory"
# what auto-register puts in front of a system ticket's title (old open tickets still say [Jang2su])
SYSTEM_TICKET_TAG = "[Factory]"
LEGACY_SYSTEM_TICKET_TAGS = ("[Jang2su]",)


def factory_project_id(environ: Optional[Mapping[str, str]] = None) -> Optional[int]:
    e = os.environ if environ is None else environ
    raw = (e.get("FACTORY_PROJECT_ID") or "").strip()
    if raw.isdigit():
        return int(raw)
    if raw:
        logger.warning("[Identity] FACTORY_PROJECT_ID=%r is not a project id — ignored", raw)
    if environ is None:
        # 🔴 Fail closed: an install that still names its factory only through the old admin
        # setting must not have that project silently become an ordinary one — its tickets
        # would be pushed straight onto the running branch, without even the pre-push review
        # (review). Read it, and say once that it should move to the variable.
        return _legacy_factory_project_id()
    return None


def _read_legacy_setting() -> str:
    try:
        from app.services.file_storage_service import file_storage_service
        return str(file_storage_service.get_setting("evolution_project_id") or "").strip()
    except Exception:  # noqa: BLE001
        return ""


def _legacy_factory_project_id() -> Optional[int]:
    global _legacy_warned
    raw = _read_legacy_setting()
    if not raw.isdigit():
        return None
    if not _legacy_warned:
        _legacy_warned = True
        logger.warning("[Identity] factory project #%s comes from the legacy admin setting "
                       "`evolution_project_id` — set FACTORY_PROJECT_ID instead", raw)
    return int(raw)


def is_factory_project(project_id, environ: Optional[Mapping[str, str]] = None) -> bool:
    factory = factory_project_id(environ)
    try:
        return factory is not None and project_id is not None and int(project_id) == factory
    except (TypeError, ValueError):
        return False
