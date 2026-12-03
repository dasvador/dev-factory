"""The apps' database in local mode (`CD_MODE=local`) — a real one, on the factory's MySQL.

Under Coolify every deployed app gets its DB from `CDClient.ENV_CONFIG[env]` (host, user,
password) plus `DB_NAME=p{id}_db`; its `lib/db.ts` creates the schema lazily. In local mode
none of that existed:

- the local deploy injected nothing, so the template's `lib/db.ts` (which reads `DB_*`) found no
  host and every app logged `initDb failed: connect ECONNREFUSED 127.0.0.1:3306` — any feature
  that touches the DB could not be exercised locally, E2E included;
- `ENV_CONFIG["dev"]` still pointed at the BETA RDS, which is gone (2026-09-24), so the factory
  paths that work on a project's dev DB through it — db_operation tickets, Batch E2E's test
  schema, data migration — failed locally too.

So in local mode the "dev" environment IS the factory's own MySQL server, reached as a
dedicated **least-privilege user** (`factory_app`) that can touch only project schemas
(`p…_db`) and Batch E2E test schemas (`p…_t…_test`) — never the factory's own database.

- Host/port: the factory's MySQL (`settings.database_url`), unless `FACTORY_LOCAL_APP_DB_HOST/PORT`.
- User/password: `FACTORY_LOCAL_APP_DB_USER/PASSWORD` when an operator manages the user; otherwise
  `factory_app` with a generated password kept in the factory DB (`platform_secrets`).
- 🔴 **The password lives in the factory DB, not in a file.** The MySQL user is ONE per server,
  but a file is one per checkout: main and every worktree (same MySQL) generated their own and
  `ALTER USER`ed it on start, flipping it under each other's running apps (review). The table is
  shared by every instance, and `INSERT IGNORE` + read makes them agree atomically. And the
  user is (re)created / its password reset **only when logging in with the shared secret fails**.
- ⚠️ GRANT patterns escape `_`: in a GRANT database pattern `_` and `%` are wildcards, and a
  plain `p%` also matches `performance_schema` (measured: `SHOW DATABASES LIKE 'p%'`).
- A container reaches it as `host.docker.internal` (local_deploy_service rewrites `*DB_HOST`).
  Docker Desktop forwards that to the host's loopback (measured); on Linux MySQL must also
  listen on the docker bridge.
"""
from __future__ import annotations

import asyncio
import logging
import os
import re
import secrets
from typing import Dict, Mapping, Optional



logger = logging.getLogger(__name__)

APP_USER = "factory_app"
SECRET_NAME = "local_app_db_password"
# database patterns the app user may use — `\_` is a literal underscore in a GRANT pattern
GRANT_PATTERNS = (r"p%\_db", r"p%\_t%\_test")

# Read-only users for the chat / Q&A code mode, which runs model-written SQL against a project's
# DB "to answer questions about real data". Under Coolify it gets the shared dev user — WITH
# write access, and only a prompt instruction to stay on SELECT ("a dedicated read-only DB
# account would be the safer long-term fix", questions._build_deployed_db_info).
#
# Locally: ONE READER PER PROJECT — `factory_ro_p{id}`, SELECT / SHOW VIEW on that project's
# `p{id}_db` and nothing else. The first version (#30) had one shared `factory_ro` on `p%\_db`, so
# a chat about project A could read project B's data (review: measured). Readers are made
# lazily, on the first code-mode turn of a project whose schema exists; their passwords are in
# `platform_secrets` like the app user's; a project delete drops its reader.
RO_PRIVILEGES = "SELECT, SHOW VIEW"
READER_PREFIX = "factory_ro_p"
# the operator-provided shared reader (FACTORY_LOCAL_RO_DB_USER) is checked against this pattern
RO_PATTERNS = (r"p%\_db",)


def reader_user(project_id: int) -> str:
    return f"{READER_PREFIX}{int(project_id)}"


def reader_secret(project_id: int) -> str:
    return f"local_app_db_ro_password_p{int(project_id)}"


def reader_pattern(project_id: int) -> str:
    """e.g. `p246` + escaped underscore + `db` — the digits are no wildcards and the escaped
    underscore is literal, so the GRANT pattern matches exactly one database."""
    return rf"p{int(project_id)}\_db"


# set once setup() has pointed ENV_CONFIG["dev"] at the local server — until then app_env()
# injects nothing rather than the dead RDS credentials
_applied: Dict[str, str] = {}
# an operator-provided shared reader, once verified read-only
_applied_ro: Dict[str, str] = {}
# where per-project readers are made (host/port), once setup() decided we may make them
_reader_base: Dict[str, str] = {}


def _factory_db() -> tuple:
    """(host, port) of the factory's MySQL."""
    from sqlalchemy.engine import make_url

    from app.core.config import settings

    url = make_url(settings.database_url)
    return url.host or "127.0.0.1", str(url.port or 3306)


def _generate_password() -> str:
    """Random, and certain to pass `validate_password` (MEDIUM: upper, lower, digit, special,
    length ≥ 8). `token_urlsafe` alone was rejected on the local server (1819) — it does not
    always contain a special character. No quote or backslash: the value travels through env
    vars and shell-adjacent tooling."""
    alphabet = "ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz23456789"
    core = "".join(secrets.choice(alphabet) for _ in range(28))
    return core + secrets.choice("ABCDEFGHJKLMNPQRSTUVWXYZ") + secrets.choice("abcdefghijkmnopqrstuvwxyz") \
        + secrets.choice("23456789") + secrets.choice("!#%+=@^_-")


async def shared_password(session_maker=None, name: str = SECRET_NAME) -> str:
    """The app user's password, agreed by every instance on this factory DB: the first one to
    arrive inserts it, everyone (including that one) reads back the stored value. The primary
    key decides a race — a losing insert is an IntegrityError, then the winner's value is read."""
    from sqlalchemy.exc import IntegrityError

    from app.models.platform_secret import PlatformSecret

    if session_maker is None:
        from app.models import async_session_maker as session_maker
    async with session_maker() as db:
        row = await db.get(PlatformSecret, name)
        if row is not None:
            return row.value
        db.add(PlatformSecret(name=name, value=_generate_password()))
        try:
            await db.commit()
        except IntegrityError:
            await db.rollback()
    async with session_maker() as db:
        return (await db.get(PlatformSecret, name)).value


def operator_managed(environ: Optional[Mapping[str, str]] = None) -> bool:
    e = os.environ if environ is None else environ
    return bool((e.get("FACTORY_LOCAL_APP_DB_USER") or "").strip())


async def local_app_db_config(environ: Optional[Mapping[str, str]] = None) -> Dict[str, str]:
    """`DB_HOST`/`DB_PORT`/`DB_USER`/`DB_PASSWORD` the apps (and the factory's dev-DB paths)
    use in local mode."""
    e = os.environ if environ is None else environ
    host, port = _factory_db()
    if operator_managed(e):
        user, password = e["FACTORY_LOCAL_APP_DB_USER"].strip(), e.get("FACTORY_LOCAL_APP_DB_PASSWORD", "")
    else:
        user, password = APP_USER, await shared_password()
    return {
        "DB_HOST": (e.get("FACTORY_LOCAL_APP_DB_HOST") or host).strip(),
        "DB_PORT": (e.get("FACTORY_LOCAL_APP_DB_PORT") or port).strip(),
        "DB_USER": user,
        "DB_PASSWORD": password,
    }


def grant_statements(user: str = APP_USER, privileges: str = "ALL PRIVILEGES",
                     patterns: tuple = GRANT_PATTERNS) -> list:
    """The SQL that creates / resets the app user. ⚠️ Two kinds: the password statements are
    executed WITH a bind argument, so the driver %-formats them and the any-host `'%'` must be
    written `'%%'`; the GRANTs are executed WITHOUT arguments, so their `%` stays literal."""
    return [
        f"CREATE USER IF NOT EXISTS '{user}'@'%%' IDENTIFIED BY %(pw)s",
        f"ALTER USER '{user}'@'%%' IDENTIFIED BY %(pw)s",
        *[f"GRANT {privileges} ON `{p}`.* TO '{user}'@'%'" for p in patterns],
    ]


async def _can_log_in(cfg: Dict[str, str]) -> bool:
    import aiomysql

    try:
        conn = await aiomysql.connect(host=cfg["DB_HOST"], port=int(cfg["DB_PORT"]), user=cfg["DB_USER"],
                                      password=cfg["DB_PASSWORD"], connect_timeout=5)
        conn.close()
        return True
    except Exception:  # noqa: BLE001 — 1045 (no user / other password) or unreachable
        return False


async def ensure_app_user(cfg: Dict[str, str], *, privileges: str = "ALL PRIVILEGES",
                          patterns: tuple = GRANT_PATTERNS, managed: Optional[bool] = None) -> bool:
    """Make sure the user exists with the shared password. Touches the server ONLY when a
    login with the shared password fails — a running instance's connections never see their
    password change. Skipped when an operator manages the user. Never raises."""
    if operator_managed() if managed is None else managed:
        return True
    if await _can_log_in(cfg):
        return True
    from app.models.database import engine

    try:
        async with engine.connect() as conn:
            raw = await conn.get_raw_connection()
            async with raw.driver_connection.cursor() as cur:
                for sql in grant_statements(cfg["DB_USER"], privileges, patterns):
                    if "%(pw)s" in sql:
                        await cur.execute(sql, {"pw": cfg["DB_PASSWORD"]})
                    else:
                        await cur.execute(sql)          # no args: the `%` in the pattern stays literal
            await raw.driver_connection.commit()
        logger.info("[LocalAppDB] app DB user %s created / reset to the shared password", cfg["DB_USER"])
        return True
    except Exception as e:  # noqa: BLE001 — the factory still runs; the apps just have no DB
        logger.warning("[LocalAppDB] could not create/sync the app DB user %s (%s) — local apps "
                       "and dev-DB paths will fail to connect. Set FACTORY_LOCAL_APP_DB_USER/PASSWORD "
                       "to a user you manage.", cfg.get("DB_USER"), e)
        return False


def apply_to_env_config(cfg: Dict[str, str]) -> None:
    """Point `CDClient.ENV_CONFIG["dev"]` at the local server. The dev-DB paths (db_operation,
    Batch E2E, migrations, the app env) read that dict, so this is the one switch. JWT/NextAuth
    secrets are kept. rc/prod are left alone (no prod locally)."""
    from app.services.cd_client_service import CDClient

    CDClient.ENV_CONFIG["dev"].update(cfg)
    _applied.clear()
    _applied.update(cfg)


async def setup() -> Optional[Dict[str, str]]:
    """Startup, every role, local mode only. Never raises."""
    from app.services.deploy_mode import coolify_enabled

    if coolify_enabled():
        return None
    try:
        cfg = await local_app_db_config()
    except Exception as e:  # noqa: BLE001
        logger.warning("[LocalAppDB] no app DB config (%s) — local apps get no DB", e)
        return None
    ok = await ensure_app_user(cfg)
    apply_to_env_config(cfg)
    logger.info("[LocalAppDB] dev DB = %s@%s:%s (%s)", cfg["DB_USER"], cfg["DB_HOST"], cfg["DB_PORT"],
                "ready" if ok else "user setup FAILED")
    await _setup_read_only(cfg)
    return cfg


async def _setup_read_only(app_cfg: Dict[str, str], environ: Optional[Mapping[str, str]] = None) -> None:
    """Decide how the chat reads project DBs. Three cases:
    - operator-provided shared reader (`FACTORY_LOCAL_RO_DB_USER/PASSWORD`): checked, never repaired;
      its scope across projects is the operator's choice;
    - the operator manages the app user and gave no reader: the chat gets no DB — we would need
      CREATE USER on a server we do not run;
    - otherwise: per-project readers, made lazily by `ensure_project_reader`. Nothing is created here.
    """
    e = os.environ if environ is None else environ
    _applied_ro.clear()
    _reader_base.clear()
    ro_user = (e.get("FACTORY_LOCAL_RO_DB_USER") or "").strip()
    if ro_user:
        cfg = {**app_cfg, "DB_USER": ro_user, "DB_PASSWORD": e.get("FACTORY_LOCAL_RO_DB_PASSWORD", "")}
        # an operator's account is checked, never repaired: anything beyond read-only → no DB
        ok = read_only_grants_ok(await _own_grants(cfg))
        if ok:
            _applied_ro.update(cfg)
        logger.info("[LocalAppDB] chat reader = operator's %s (%s)", ro_user,
                    "ready" if ok else "NOT read-only — chat code mode gets no DB")
        return
    if operator_managed(e):
        logger.info("[LocalAppDB] no read-only account (app user is operator-managed, "
                    "FACTORY_LOCAL_RO_DB_USER unset) — chat code mode gets no DB")
        return
    _reader_base.update({"DB_HOST": app_cfg["DB_HOST"], "DB_PORT": app_cfg["DB_PORT"]})
    logger.info("[LocalAppDB] chat readers = one per project (%s<id>, made on first use)", READER_PREFIX)


# ensure_app_user() only proves the password: an account that logs in keeps whatever it was
# granted before (a hand-run GRANT, an older version) — and "read-only" is the whole point here.
# So the account's OWN view of its grants is checked, every startup, fail-closed.
_RO_ALLOWED_PRIVILEGES = {p.strip() for p in RO_PRIVILEGES.split(",")}
_GRANT_LINE = re.compile(r"^GRANT (?P<privs>.+?) ON (?P<target>\S+) TO \S+$")


def read_only_grants_ok(lines: Optional[list], patterns: tuple = RO_PATTERNS) -> bool:
    """True iff every grant line is the global USAGE or SELECT/SHOW VIEW on one of `patterns`.
    Anything else — another schema, a write privilege, WITH GRANT OPTION, a role, a PROXY —
    fails. None (could not read them) fails."""
    if not lines:
        return False
    for line in lines:
        m = _GRANT_LINE.match(line.strip())
        if not m:
            return False                                    # roles, PROXY, WITH GRANT OPTION, …
        privs = {p.strip() for p in m.group("privs").split(",")}
        target = m.group("target")
        if privs == {"USAGE"} and target == "*.*":
            continue
        if privs <= _RO_ALLOWED_PRIVILEGES and target in {f"`{p}`.*" for p in patterns}:
            continue
        return False
    return True


async def _own_grants(cfg: Dict[str, str]) -> Optional[list]:
    import aiomysql

    try:
        conn = await aiomysql.connect(host=cfg["DB_HOST"], port=int(cfg["DB_PORT"]), user=cfg["DB_USER"],
                                      password=cfg["DB_PASSWORD"], connect_timeout=5)
        try:
            async with conn.cursor() as cur:
                await cur.execute("SHOW GRANTS")
                return [row[0] for row in await cur.fetchall()]
        finally:
            conn.close()
    except Exception as e:  # noqa: BLE001
        logger.warning("[LocalAppDB] could not read the grants of %s (%s)", cfg.get("DB_USER"), e)
        return None


def grant_plan(lines: Optional[list], patterns: tuple) -> Optional[Dict[str, object]]:
    """What separates an account's grants from EXACTLY "USAGE + SELECT/SHOW VIEW on each of
    `patterns`". None when the grants could not be read. Otherwise:
    - `missing`: patterns lacking SELECT or SHOW VIEW (an account with only USAGE logs in fine
      and then fails every query with 1142 — "a subset of the allowed" is not "ready")
    - `revoke`: (privileges, target) pairs to take away — anything on another schema, anything
      beyond SELECT/SHOW VIEW on ours
    - `reset`: a line we cannot take apart precisely — a role / WITH GRANT OPTION (no
      `GRANT … ON … TO` shape), ALL PRIVILEGES, or a COLUMN privilege. Only then everything is
      revoked and granted again. PROXY has the `GRANT … ON … TO` shape and is revoked on its own —
      also on the reset path, because REVOKE ALL does not take PROXY (PR #36 re-review: column
      privilege + PROXY needed two repairs, and the first turn ran without a DB).

    ⚠️ Column privileges go to `reset`: "SELECT (`a`, `b`), UPDATE (`a`)" split on commas
    yields fragments like "SELECT (`a`" and the REVOKE built from them is a 1064 — fail-closed
    forever, never self-healing (PR #36 review). REVOKE ALL takes column privileges too.
    ⚠️ A ROLE survives REVOKE ALL (MySQL revokes roles only with `REVOKE role FROM user`), so
    an account holding one never verifies: permanently fail-closed until an operator removes it."""
    if not lines:
        return None
    want = {f"`{p}`.*": p for p in patterns}
    have: Dict[str, set] = {}
    revoke, reset = [], False
    for line in lines:
        m = _GRANT_LINE.match(line.strip())
        if not m:
            reset = True
            continue
        if "(" in m.group("privs"):                  # column privileges: not splittable on ","
            reset = True
            continue
        privs = {p.strip() for p in m.group("privs").split(",")}
        target = m.group("target")
        if privs == {"USAGE"} and target == "*.*":
            continue
        if "ALL PRIVILEGES" in privs:
            reset = True
            continue
        if target in want:
            extra = privs - _RO_ALLOWED_PRIVILEGES
            if extra:
                revoke.append((", ".join(sorted(extra)), target))
            have[target] = have.get(target, set()) | (privs & _RO_ALLOWED_PRIVILEGES)
        else:
            revoke.append((", ".join(sorted(privs)), target))
    missing = [p for t, p in want.items() if have.get(t, set()) != _RO_ALLOWED_PRIVILEGES]
    return {"missing": missing, "revoke": revoke, "reset": reset}


def reader_grants_exact(lines: Optional[list], patterns: tuple) -> bool:
    plan = grant_plan(lines, patterns)
    return plan is not None and not (plan["missing"] or plan["revoke"] or plan["reset"])


# "There is no such grant" — another instance / turn repaired the same account a moment
# earlier (PR #36 review: 6 parallel repairs → 1 turn without a DB). The re-read after the
# repair is what decides; an already-revoked privilege is not a failure.
_ALREADY_REVOKED = {1141, 1147, 1403}


async def _revoke(cur, sql: str) -> None:
    try:
        await cur.execute(sql)
    except Exception as e:  # noqa: BLE001
        if not (e.args and e.args[0] in _ALREADY_REVOKED):
            raise


async def _enforce_read_only(cfg: Dict[str, str], patterns: tuple = RO_PATTERNS) -> bool:
    """Our generated account: make its grants EXACTLY read-only on `patterns` — add what is
    missing, take away what is extra. Touches the server only on a mismatch.

    ⚠️ GRANT first, then revoke ONLY the extras, one by one. The old REVOKE ALL → GRANT left a
    window in which a running query of the same account got 1142, and a connection lost between
    the two left an account with USAGE only — which then passed the (subset) check forever."""
    plan = grant_plan(await _own_grants(cfg), patterns)
    if plan is None:
        return False
    if not (plan["missing"] or plan["revoke"] or plan["reset"]):
        return True
    from app.models.database import engine

    user = cfg["DB_USER"]
    try:
        async with engine.connect() as conn:
            raw = await conn.get_raw_connection()
            async with raw.driver_connection.cursor() as cur:
                if plan["reset"]:
                    await _revoke(cur, f"REVOKE ALL PRIVILEGES, GRANT OPTION FROM '{user}'@'%'")
                    todo = list(patterns)
                else:
                    todo = list(plan["missing"])
                for p in todo:                                   # no args: `%` and `\_` stay literal
                    await cur.execute(f"GRANT {RO_PRIVILEGES} ON `{p}`.* TO '{user}'@'%'")
                for privs, target in plan["revoke"]:
                    # reset path: REVOKE ALL took everything but PROXY — revoke only that
                    if plan["reset"] and privs != "PROXY":
                        continue
                    await _revoke(cur, f"REVOKE {privs} ON {target} FROM '{user}'@'%'")
            await raw.driver_connection.commit()
        logger.warning("[LocalAppDB] %s grants repaired (missing=%s, revoked=%s, reset=%s)", user,
                       plan["missing"], [t for _, t in plan["revoke"]], plan["reset"])
    except Exception as e:  # noqa: BLE001
        logger.warning("[LocalAppDB] could not repair the grants of %s (%s)", user, e)
        return False
    return reader_grants_exact(await _own_grants(cfg), patterns)


def reader_patterns(project_id: int, source_id: Optional[int] = None) -> tuple:
    """The schemas a project's reader may read: its own, and — for an admin project
    (`db_source_project_id`) — the source project's, where the admin app's data actually lives
    (`SOURCE_DB_NAME`). Under Coolify and #30 the shared user could read it; a reader scoped to
    `p{id}_db` alone made "answer from real data" fail for every admin project."""
    pats = [reader_pattern(project_id)]
    if source_id is not None and int(source_id) != int(project_id):
        pats.append(reader_pattern(source_id))
    return tuple(pats)


async def ensure_project_reader(project_id: int, source_id: Optional[int] = None) -> Optional[Dict[str, str]]:
    """The project's own reader, ready to use: exists, has the shared password, and holds
    exactly SELECT/SHOW VIEW on `reader_patterns(...)` — checked on EVERY use from the account's
    own `SHOW GRANTS` (one login, ~ms; a code-mode turn is minutes of model time), repaired only
    on a mismatch (missing AND extra). None (fail-closed) when any step fails."""
    if not _reader_base:
        return None
    try:
        cfg = {**_reader_base, "DB_USER": reader_user(project_id),
               "DB_PASSWORD": await shared_password(name=reader_secret(project_id))}
    except Exception as e:  # noqa: BLE001
        logger.warning("[LocalAppDB] no reader password for project #%s (%s)", project_id, e)
        return None
    patterns = reader_patterns(project_id, source_id)
    ok = (await ensure_app_user(cfg, privileges=RO_PRIVILEGES, patterns=patterns, managed=False)
          and await _enforce_read_only(cfg, patterns))
    if not ok:
        logger.warning("[LocalAppDB] reader for project #%s is not ready — chat code mode gets no DB", project_id)
        return None
    return cfg


def project_db_name(project_id: int) -> str:
    return f"p{int(project_id)}_db"


# waits between attempts of drop_project_db (3 attempts in all)
DROP_RETRY_DELAYS = (2, 5)


async def drop_project_db(project_id: int) -> bool:
    """Local mode: a deleted project's dev schema — and any leftover e2e test schemas
    `p{id}_t*_test` — go with it, as the Coolify-mode delete does on the dev RDS. Runs on the
    server the APPS use (`_applied`, which `FACTORY_LOCAL_APP_DB_HOST` may point away from the
    factory's own MySQL — review: dropping there reported success while the real schema stayed),
    as the app user, whose grants are exactly those schemas. Best effort, never raises; True only
    when the drop ran on that server."""
    from app.services.deploy_mode import coolify_enabled

    if coolify_enabled():
        return False
    cfg = dict(_applied)
    if not cfg:
        logger.warning("[LocalAppDB] %s not dropped: the app DB was never set up in this process",
                       project_db_name(project_id))
        return False
    name = project_db_name(project_id)      # int() above: no injection through the name
    # retried: the project row is already gone when this runs, so nothing comes back for a
    # schema left behind by a transient failure — a dropped connection, a server restart
    # (review). It does not help a DROP stuck behind a metadata lock: that waits inside one
    # attempt. DROP … IF EXISTS is idempotent, so a retry after a half-done attempt is safe.
    for attempt, delay in enumerate((*DROP_RETRY_DELAYS, None), start=1):
        try:
            import aiomysql
            conn = await aiomysql.connect(host=cfg["DB_HOST"], port=int(cfg["DB_PORT"]), user=cfg["DB_USER"],
                                          password=cfg["DB_PASSWORD"], connect_timeout=10)
            try:
                async with conn.cursor() as cur:
                    await cur.execute(r"SHOW DATABASES LIKE %s", (rf"p{int(project_id)}\_t%\_test",))
                    tests = [r[0] for r in await cur.fetchall()]
                    for db_name in [name, *tests]:
                        await cur.execute(f"DROP DATABASE IF EXISTS `{db_name}`")
                await conn.commit()
            finally:
                conn.close()
            logger.info("[LocalAppDB] dropped %s%s on %s (project deleted)", name,
                        f" + {len(tests)} test schema(s)" if tests else "", cfg["DB_HOST"])
            return True
        except Exception as e:  # noqa: BLE001
            if delay is None:
                logger.error("[LocalAppDB] could not drop %s on %s after %d attempts: %s — drop it by hand",
                             name, cfg.get("DB_HOST"), attempt, e)
                return False
            logger.warning("[LocalAppDB] drop of %s failed (attempt %d): %s — retrying in %ss",
                           name, attempt, e, delay)
            await asyncio.sleep(delay)
    return False


async def drop_project_reader(project_id: int, forget_password: bool = True) -> None:
    """A deleted project's reader goes with it (and its password). Best effort, never raises.
    `forget_password=False` drops only the account — used when an admin project's source
    changes, so the old source's SELECT does not linger until the next chat turn (PR #36
    review); the next use recreates the account with the same password and the new grants.

    ⚠️ Not gated on THIS process having readers enabled: a reader made earlier survives a switch
    to operator mode or a setup that failed early, and the delete would leave it behind. `DROP
    USER IF EXISTS` on a server we run is harmless when there is none. Only Coolify mode skips."""
    from app.services.deploy_mode import coolify_enabled

    if coolify_enabled():
        return
    from sqlalchemy import delete

    from app.models.database import engine
    from app.models.platform_secret import PlatformSecret

    user = reader_user(project_id)
    try:
        async with engine.connect() as conn:
            raw = await conn.get_raw_connection()
            async with raw.driver_connection.cursor() as cur:
                await cur.execute(f"DROP USER IF EXISTS '{user}'@'%'")
            await raw.driver_connection.commit()
        if forget_password:
            from app.models import async_session_maker

            async with async_session_maker() as db:
                await db.execute(delete(PlatformSecret).where(PlatformSecret.name == reader_secret(project_id)))
                await db.commit()
        logger.info("[LocalAppDB] dropped reader %s", user)
    except Exception as e:  # noqa: BLE001
        logger.warning("[LocalAppDB] could not drop reader %s (%s)", user, e)


async def chat_db_access(project) -> Optional[Dict[str, str]]:
    """Read-only connection info for a project's local DB — for the chat / Q&A code mode.
    None unless: a web project, a reader is available, and the project's schema exists (a
    project never deployed has none — then the answer stays source-only, as under Coolify
    without a dev app; and no reader is made for it)."""
    if not project or getattr(project, "project_type", None) != "web":
        return None
    pid = int(project.id)
    database = f"p{pid}_db"
    raw_src = getattr(project, "db_source_project_id", None)
    source_id = int(raw_src) if isinstance(raw_src, int) and not isinstance(raw_src, bool) and raw_src != pid else None
    source_db = f"p{source_id}_db" if source_id is not None else None
    if _applied_ro:
        cfg = {**_applied_ro}
        if not await _schema_exists(cfg, database):
            return None
        if source_db and not await _schema_exists(cfg, source_db):
            source_db = None                                   # the operator's reader cannot see it
    elif _reader_base:
        if not await _schema_exists_admin(database):
            return None
        # a deleted or deactivated project gets no reader made (again) — a turn still running
        # while the project is deleted must not resurrect the account the delete just dropped
        if not await _project_is_live(pid):
            return None
        cfg = await ensure_project_reader(pid, source_id)
        if cfg is None:
            return None
        if source_db and not await _schema_exists_admin(source_db):
            source_db = None
    else:
        return None
    info = {"host": cfg["DB_HOST"], "port": cfg["DB_PORT"], "user": cfg["DB_USER"],
            "password": cfg["DB_PASSWORD"], "database": database}
    if source_db:
        info["source_database"] = source_db
    return info


async def _project_is_live(project_id: int) -> bool:
    from sqlalchemy import text

    from app.models.database import engine

    try:
        async with engine.connect() as conn:
            row = (await conn.execute(text("SELECT is_active FROM projects WHERE id = :i"), {"i": project_id})).first()
        return bool(row and row[0])
    except Exception:  # noqa: BLE001 — cannot tell → no reader (fail-closed)
        return False


async def _schema_exists_admin(database: str) -> bool:
    """Through the factory's own connection — asked BEFORE a reader exists, so a project that
    was never deployed does not get one."""
    from sqlalchemy import text

    from app.models.database import engine

    try:
        async with engine.connect() as conn:
            row = (await conn.execute(text("SELECT 1 FROM information_schema.SCHEMATA WHERE SCHEMA_NAME = :d"),
                                      {"d": database})).first()
        return row is not None
    except Exception:  # noqa: BLE001
        return False


async def _schema_exists(cfg: Dict[str, str], database: str) -> bool:
    import aiomysql

    try:
        conn = await aiomysql.connect(host=cfg["DB_HOST"], port=int(cfg["DB_PORT"]), user=cfg["DB_USER"],
                                      password=cfg["DB_PASSWORD"], db=database, connect_timeout=5)
        conn.close()
        return True
    except Exception:  # noqa: BLE001 — 1049 unknown database, 1044 no access, unreachable
        return False


async def app_env(project_id: int, port: int, db_source_project_id: Optional[int] = None) -> Dict[str, str]:
    """What a locally deployed app gets from the platform — the set Coolify's `set_db_env`
    injects for dev: DB_* (+ DB_NAME), JWT/NextAuth secrets, SOURCE_DB_* for an admin project,
    TZ, and NEXTAUTH_URL for the local origin. Empty until setup() applied the local server —
    never the dead RDS credentials."""
    from app.services.cd_client_service import CDClient

    if not _applied:
        logger.warning("[LocalAppDB] local app DB not set up — project %s gets no DB variables", project_id)
        return {}
    dev = CDClient.ENV_CONFIG["dev"]
    env = {k: str(v) for k, v in dev.items()}
    env["DB_NAME"] = f"p{project_id}_db"
    env["TZ"] = "Asia/Seoul"
    origin = f"http://localhost:{port}"
    env["NEXTAUTH_URL"] = origin
    env["NEXT_PUBLIC_NEXTAUTH_URL"] = origin
    if db_source_project_id:
        env.update({
            "SOURCE_DB_HOST": str(dev["DB_HOST"]), "SOURCE_DB_PORT": str(dev.get("DB_PORT", "3306")),
            "SOURCE_DB_USER": str(dev["DB_USER"]), "SOURCE_DB_PASSWORD": str(dev["DB_PASSWORD"]),
            "SOURCE_DB_NAME": f"p{db_source_project_id}_db",
        })
    return env
