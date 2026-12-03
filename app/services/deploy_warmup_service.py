"""
Post-deploy DB warm-up (Fix A — coverage).

After a deploy goes live, ping the app so the first DB-touching request runs lazy
`initDb()` → `ensureSchema()` + boot seeds, instead of waiting for the first real
user/login. Without this, a zero-traffic container (e.g. a manual deploy with no
visitors) leaves DB migrations/seeds unapplied until someone logs in.

Used by BOTH the ticket post-commit pipeline AND the manual `/api/deploy/trigger`
(dev/rc) so migrations apply without traffic regardless of the deploy path.
Entirely best-effort and non-fatal — every error is swallowed.

(Note: a dedicated public `/api/health` route that calls initDb — Fix B — will
make the trigger app-agnostic. Until then we also probe a few common protected
routes whose auth path runs `query()` → `initDb()`.)
"""
import asyncio
import logging
from typing import Any, Dict, Optional, Tuple, Union

from app.services.deploy_failure import (
    DETERMINISTIC,
    classify_failure,
    extract_failure_block,
    extract_failure_reason,
    summarize_reason,
    transient_hint,
)

logger = logging.getLogger(__name__)

# 배포 종결 상태 판정 결과.
_FINISHED = "finished"
_FAILED = "failed"
_TIMEOUT = "timeout"

_POLL_INTERVAL_SECONDS = 20

# 종결 상태를 기다리는 상한. **성공 분포로 잡지 않는다** — `warmup_after_deploy` Step 1
# 의 주석에 근거가 있다. 관측 최댓값(성공 439s / 실패 432s)의 2.7배이자 Coolify 자체
# 상한(`dynamic_timeout: 3600`)의 1/3.
DEPLOY_BUDGET_SECONDS = 1200

# 자동 재배포 간격. **횟수보다 간격이 중요하다** — 실패 원인 후보(빌드 컨테이너 사망,
# GitHub 429)가 둘 다 "잠시 뒤에는 풀리는" 종류라, 즉시 3연타는 같은 조건에 그대로
# 부딪힌다. 최악 3회를 다 써도 빌드 약 8.5분(성공 중앙 158s 기준)이라 상한이 예측된다.
#
# ⚠️ 429 에는 이 간격이 짧을 수 있다(rate limit 창이 더 길다). 다만 실측 근거가 1건뿐이라
# 지금 값을 나누지 않는다 — `DEPLOY_FAILED` 로그가 사유 분포를 쌓은 뒤에 정한다.
RETRY_DELAYS = (60, 300, 900)

# Strong refs so the event loop doesn't GC fire-and-forget tasks mid-run.
_WARMUP_TASKS: set = set()

# Probed in order. `/api/health` is the (Fix B) app-agnostic target; the rest are
# common protected routes whose auth does a DB session lookup (`query()` →
# `initDb()`). 404 on any path is harmless — we only need one to hit the DB.
_WARM_PATHS = [
    "/api/health",
    "/api/auth/session",
    "/api/care-managers/me",
    "/api/user/me",
    "/api/elderly",
]


async def _await_terminal(
    app_uuid: str, ignore_uuid: Optional[str] = None
) -> Tuple[str, Optional[Dict[str, Any]]]:
    """배포가 종결 상태에 닿을 때까지 폴링한다.

    Returns: (`_FINISHED` | `_FAILED` | `_TIMEOUT`, 마지막으로 본 deployment).

    `ignore_uuid` 는 **직전에 실패한 배포**다. 재배포 직후에는 Coolify 의 "최신 배포"가
    아직 그 실패 건일 수 있고, 그대로 읽으면 방금 건 재배포가 시작하기도 전에 `failed`
    로 판정돼 재시도가 즉시 소진된다.
    """
    from app.services.coolify_service import coolify_service

    last: Optional[Dict[str, Any]] = None
    for _ in range(max(1, DEPLOY_BUDGET_SECONDS // _POLL_INTERVAL_SECONDS)):
        await asyncio.sleep(_POLL_INTERVAL_SECONDS)
        try:
            deployment = await coolify_service.get_latest_deployment(app_uuid)
        except Exception:  # noqa: BLE001 — 일시적 API 오류는 다음 주기에 다시 본다
            continue
        if not deployment:
            continue
        if ignore_uuid and deployment.get("deployment_uuid") == ignore_uuid:
            continue
        last = deployment
        status = (deployment.get("status") or "").lower()
        if status == _FINISHED:
            return _FINISHED, deployment
        if status == _FAILED:
            return _FAILED, deployment
    # ⚠️ timeout 에서도 **마지막으로 본 배포를 버리지 않는다**. A 의 목적이 사유 분포를
    # 쌓는 것인데, 이 경로만 커밋·uuid 없이 비면 "결말을 모르는 배포"를 나중에 추적할
    # 수 없다.
    return _TIMEOUT, last


async def _report_stall_now(
    project_id: int,
    project_name: str,
    deployment: Dict[str, Any],
    reason: str,
    # ⚠️ 문자열도 받는다. 재배포 **요청 자체가 실패한** 갈래는 `attempt` 를 이미 올린 뒤라
    # 정수로 넘기면 "1회 모두 실패"로 나가는데, 그 갈래는 **한 번도 쏘지 못했다**. 횟수가
    # 아니라 사실을 적어야 사람이 Coolify 를 볼지 팩토리를 볼지 판단할 수 있다.
    attempts: Union[int, str],
) -> None:
    """사람이 필요한 것이 **확정된** 순간 — 임계 시간을 마저 기다리지 않고 바로 부른다.

    자동 재배포를 다 썼다(또는 재시도해도 소용없는 실패다)는 것은 팩토리가 추정이 아니라
    사실로 아는 값이다. 백오프가 60+300+900초라 소진 시점이 이미 약 25분인데, 여기서
    1시간 임계를 마저 기다리면 확정 뒤 30분을 더 버린다.
    """
    try:
        from app.services.e2e_stall_monitor import REASON_DEPLOY_FAILED, e2e_stall_monitor
        detail = {
            "배포": " · ".join(
                x for x in (deployment.get("finished_at") or "", f"커밋 {deployment.get('commit') or '?'}") if x
            ),
            "사유": summarize_reason(reason),
            "재시도": (
                attempts if isinstance(attempts, str)
                else f"{attempts}회 모두 실패" if attempts
                else "재시도 대상 아님"
            ),
            "영향": "dev 앱은 직전 성공 버전이 계속 서비스 중 · prod 배포 게이트는 닫힌 상태",
        }
        await e2e_stall_monitor.report(
            project_id, project_name, blocked=True,
            reason=REASON_DEPLOY_FAILED, detail_lines=detail, immediate=True,
        )
    except Exception as e:  # noqa: BLE001 — 알림이 배포 경로를 깨면 안 된다
        logger.warning("[DeployWarmup] project=%s 정체 알림 실패: %s", project_id, e)


async def warmup_after_deploy(
    project_id: int,
    project_name: str,
    app_uuid: Optional[str],
    base_url: str,
    ticket_id: Optional[int] = None,
    trigger_browser_test: bool = False,
    auto_redeploy: bool = False,
) -> None:
    """Wait for the deploy to finish, then ping `base_url` to trigger lazy DB init.

    `trigger_browser_test` additionally hands the project to Browser Test once the
    app actually answers — this is the only place that knows it is not merely
    "finished" in Coolify but serving. **Opt-in, and only the ticket pipeline opts
    in**; see the tail of this function for why the other callers must not.
    """
    from app.services.coolify_service import coolify_service

    async def _log(msg: str, extra: Optional[dict] = None) -> None:
        if ticket_id is not None:
            try:
                from app.services.execution_logger import execution_logger
                await execution_logger.log_ticket_info(ticket_id, msg, extra or {})
                return
            except Exception:  # noqa: BLE001
                pass
        logger.info("[DeployWarmup] project=%s %s %s", project_id, msg, extra or "")

    # Visibility: a missing app_uuid/base_url used to be a SILENT no-op, which made
    # a non-firing warm-up impossible to diagnose. Log it instead.
    if not app_uuid or not base_url:
        await _log(
            "Deploy warm-up skipped: missing app_uuid/base_url",
            {"project": project_name, "app_uuid": app_uuid, "base_url": base_url},
        )
        return

    # Step 1: 배포가 **종결 상태**(finished / failed)에 닿을 때까지 기다린다.
    #
    # ⚠️ 예전에는 `finished` 만 기다리고 `range(18)` = 정확히 360초에 포기했다. 그 예산은
    # **성공 분포로 잡은 값이라 두 방향으로 틀렸다.** Coolify `/applications` 전수 실측
    # (앱 42 · 배포 920 · 2026-07-06~08-21):
    #
    #   성공 911건  dev 중앙 152s / p99 284s / max 439s,  prod 중앙 305s / max 432s
    #               → **360s 를 넘는 성공이 4건** 있고, prod 는 중앙값부터 근접한다.
    #   실패   9건  396 / 432 / 119 / 119 / 116 / 52 / 52 / 27s
    #               → 가장 느린 실패(432·396s)가 **대다수의 성공보다 느리다.**
    #
    # 죽는 빌드는 죽기 전에 느려지기 때문이다(2026-08-20 사고 건은 정상 152s 의 2.6배).
    # 그래서 360s 예산은 ① 느린 **성공**을 timeout 으로 오인하고 ② 재시도가 가장 필요한
    # 느린 **실패**부터 놓쳤다 — 그날 warm-up 은 21:37:45 에 포기했고 Coolify 는 34초 뒤인
    # 21:38:19 에 `failed` 를 찍었다. `failed` 에 매달린 재배포는 그 상태로는 한 번도
    # 발화하지 않는다(사고를 고쳤다고 믿는데 안 고쳐진 형태).
    #
    # 이제는 종결 상태에 닿을 때까지 기다리고, 상한만 넉넉히 둔다(관측 최댓값 439s 의
    # 2.7배, Coolify 자체 상한 `dynamic_timeout: 3600` 의 1/3). 비용은 sleep 뿐이다.
    attempt = 0
    ignore_uuid: Optional[str] = None
    while True:
        outcome, deployment = await _await_terminal(app_uuid, ignore_uuid)

        if outcome == _FINISHED:
            break

        if outcome == _TIMEOUT:
            # ⚠️ 결말을 모르는 배포다. `finished` 가 아니므로 브라우저 테스트도 계속
            # 건너뛴다 — 즉 이것도 정체다. 여기서 조용히 끝내면 그 정체가 다시 무신호가
            # 된다. 이름을 남기고, 1시간 시계는 검수 쪽 게이트가 잰다.
            last_seen = deployment or {}
            await _log(
                "DEPLOY_UNRESOLVED: 배포가 종결 상태에 닿지 않았습니다 "
                f"(≥{DEPLOY_BUDGET_SECONDS}초). 검수는 계속 막힙니다.",
                {
                    "project": project_name,
                    "app_uuid": app_uuid,
                    "commit": last_seen.get("commit") or "",
                    "deployment_uuid": last_seen.get("deployment_uuid") or "",
                    "last_status": last_seen.get("status") or "unknown",
                },
            )
            return

        # outcome == _FAILED
        deployment = deployment or {}
        dep_uuid = deployment.get("deployment_uuid") or ""
        raw_logs = await coolify_service.get_deployment_logs(dep_uuid) if dep_uuid else ""
        # ⚠️ 분류는 **블록 전체**로, 로그에 남기는 것은 **발췌**로. 발췌를 분류에 쓰면
        # 진단 문구가 발췌 밖에 있을 때 조용히 오분류된다(꼬리 길이가 판정을 바꾼다).
        block = extract_failure_block(raw_logs)
        reason = extract_failure_reason(raw_logs)
        verdict = classify_failure(block)
        hint = transient_hint(block)
        await _log(
            f"DEPLOY_FAILED: {summarize_reason(reason)}",
            {
                "project": project_name,
                "commit": deployment.get("commit") or "",
                "deployment_uuid": dep_uuid,
                "verdict": verdict,
                "known_transient": hint,
                "attempt": attempt,
            },
        )

        if not auto_redeploy:
            return
        if verdict == DETERMINISTIC:
            # 다시 해도 같은 결과다 — 태우지 않는다. 사람이 볼 문제.
            # ⚠️ 태그를 `DEPLOY_FAILED` 로 재사용하지 않는다. 그러면 **한 번의 실패가 흔적
            # 2건으로 부풀어** 「흔적 수 = 실패 수」가 깨지고, 무엇보다 이 갈래가 재시도로
            # 복구된 갈래와 **태그 구성이 같아진다** — 자가복구가 불가능한 유일한 부류
            # (lockfile 류)에 알람이 안 붙는다는 뜻이다.
            await _log(
                "DEPLOY_NO_RETRY: 재배포하지 않습니다 (다시 해도 같은 결과인 실패)",
                {"project": project_name, "verdict": verdict},
            )
            await _report_stall_now(project_id, project_name, deployment, reason, attempt)
            return
        if attempt >= len(RETRY_DELAYS):
            await _log(
                f"DEPLOY_RETRY_EXHAUSTED: 자동 재배포 {attempt}회가 모두 실패했습니다",
                {"project": project_name},
            )
            await _report_stall_now(project_id, project_name, deployment, reason, attempt)
            return

        delay = RETRY_DELAYS[attempt]
        attempt += 1
        await _log(
            f"DEPLOY_RETRY: {delay}초 뒤 재배포합니다 ({attempt}/{len(RETRY_DELAYS)})",
            {"project": project_name},
        )
        await asyncio.sleep(delay)
        try:
            # ⚠️ `force=False` 가 맞다. 2026-08-20 실측: 그날의 실패는 이미지가 **만들어진
            # 뒤**에 났고(이미지 created 12:38:09 / 실패 12:38:18), 그래서 같은 커밋 재배포가
            # 완성 이미지를 재사용해 **9초**에 복구됐다. `force=true` 는 그 캐시를 버려
            # nixpkgs 를 다시 받게 만드는데, 그건 실측 실패 5건 중 1건의 원인(GitHub 429)을
            # 오히려 키운다. 빌드 도중 실패해 이미지가 없으면 어차피 새로 빌드된다.
            await coolify_service.deploy(app_uuid, force=False)
        except Exception as e:  # noqa: BLE001
            # ⚠️ 공백이 든 `DEPLOY_RETRY 실패:` 였다. 태그는 `TAG:` 꼴이어야 집계에 걸리므로
            # 그 형태로는 **어느 태그에도 안 걸려**, 출력이 「완전히 복구된 재시도」와
            # 바이트 단위로 같아진다(흔적 `DEPLOY_FAILED 1 · DEPLOY_RETRY 1`, 미해결 0).
            await _log(
                f"DEPLOY_RETRY_FAILED: 재배포 요청을 보내지 못했습니다 ({e})",
                {"project": project_name},
            )
            # ⚠️ 여기에도 stall 알림이 필요하다. 재배포를 **쏘지 못했다**는 것은 소진·결정적
            # 실패와 같은 **확정 사실**이지 다음 주기에 저절로 풀릴 일이 아닌데, 이 갈래만
            # `_report_stall_now` 를 부르지 않아 백스톱조차 없었다.
            # ⚠️ `attempt` 를 넘기지 않는다 — 바로 위에서 이미 올렸으므로 "1회 모두 실패"로
            # 나가는데, 이 갈래는 **한 번도 쏘지 못했다**. 빌드가 실패한 것과 재배포 요청이
            # 안 나간 것은 사람이 볼 곳이 다르다(Coolify 빌드 로그 ↔ 팩토리·API 도달성).
            await _report_stall_now(
                project_id, project_name, deployment, reason, "재배포 요청을 보내지 못함"
            )
            return
        # 직전 실패 배포를 다시 읽고 즉시 끝나지 않도록 건너뛴다.
        ignore_uuid = dep_uuid or ignore_uuid

    # Step 2: ping the live app to trigger _doInit (query() → initDb → ensureSchema).
    # Retry to ride out the cert/DNS propagation window: a freshly (re)created rc/prod
    # https domain isn't reachable for ~1 min after the deploy reports "finished"
    # (DNS-01 cert issuance + DNS propagation). dev (http://ip:port) succeeds on the
    # first attempt. Prefer /api/health (Fix B — app-agnostic initDb trigger); fall
    # back to protected routes whose auth path runs query() → initDb on older apps.
    import httpx
    cookies = {"next-auth.session-token": "factory-deploy-warmup"}
    reached = False
    health_ok = False
    # Retry until /api/health actually returns 200 (= cert ready AND app serving AND
    # initDb ran). A 5xx / connection error means the container is still booting or the
    # cert isn't up yet — keep retrying. (Earlier this stopped on the FIRST response — a
    # 502 ~11s after "finished" while the app was still booting — so initDb never ran.)
    # ~16 × 15s ≈ 4 min covers build-start + DNS-01 cert + app boot.
    for _ in range(16):
        status = None
        try:
            async with httpx.AsyncClient(timeout=20, follow_redirects=True) as client:
                try:
                    r = await client.get(f"{base_url}/api/health")
                    status = r.status_code
                except Exception:  # noqa: BLE001  (connection/cert not ready)
                    status = None
                if status == 200:
                    reached = health_ok = True
                elif status == 404:
                    # App is up but has no /api/health route (legacy) — trigger initDb via
                    # a protected route whose auth runs query() → initDb.
                    reached = True
                    for path in _WARM_PATHS:
                        if path == "/api/health":
                            continue
                        try:
                            await client.get(f"{base_url}{path}", cookies=cookies)
                        except Exception:  # noqa: BLE001
                            continue
                # 5xx / None (gateway/cert/app not ready) → fall through and retry
        except Exception:  # noqa: BLE001
            pass
        if reached:  # 200 (health) or 404 (legacy fallback done)
            break
        await asyncio.sleep(15)

    await _log(
        (
            "Deploy warm-up: /api/health 200 (ensureSchema triggered)" if health_ok
            else "Deploy warm-up ping sent (lazy DB init triggered)"
        ) if reached
        else "Deploy warm-up: app unreachable after deploy (cert/DNS not ready in time)",
        {"project": project_name, "base_url": base_url},
    )

    # Step 3: the app is up — hand it to Browser Test now instead of letting it wait
    # out the 10-minute poll. Measured (project 70, 6 deploys): of a 16분 11초
    # 배포완료→검수완료, **5분 33초 (34%) was pure idle** between the app answering
    # and the next scheduler tick. This does NOT change how often the test runs or
    # what it checks — only when it starts.
    #
    # ⚠️ **Opt-in, and the flag is the whole safety argument.** Warm-up is shared by
    # the ticket pipeline (dev) and the manual `/api/deploy/trigger` (dev + rc), and
    # only the pipeline may fire E2E:
    #   - **rc runs on PROD RDS** — an E2E sweep there writes test rows into real
    #     production data.
    #   - **a manual dev deploy is a human about to open that app.** Browser Test's
    #     `_cleanup_test_data` deleted `WHERE id > snapshot`, which could not tell a
    #     human's row from a test's; the 2026-08-10 sweep deleted a real signup
    #     account (unrecoverable). (Since 2026-10-09 it needs the run's data marker
    #     too — still not a reason to run it while a person is in the app.) Binding that sweep to a human's click buys
    #     nothing — all 6 measured deploys above came through the pipeline.
    # A bool defaulting to False means a future caller that forgets it is born with
    # the test OFF; an `environment="dev"` default would have it born ON.
    #
    # Also gated on `reached`: an app that never answered has nothing to test, and
    # the scheduled job picks it up once it does come up.
    if reached and trigger_browser_test:
        try:
            from app.services.browser_test_service import browser_test_service
            browser_test_service.trigger_after_deploy(project_id)
        except Exception as e:  # noqa: BLE001 — never let this break a deploy
            logger.warning(
                "[DeployWarmup] project=%s browser test trigger failed: %s", project_id, e
            )


def spawn_warmup(
    project_id: int,
    project_name: str,
    app_uuid: Optional[str],
    base_url: str,
    ticket_id: Optional[int] = None,
    trigger_browser_test: bool = False,
    auto_redeploy: bool = False,
) -> None:
    """Fire-and-forget warm-up (non-blocking, strong-ref'd). No-op without a loop.

    `trigger_browser_test` defaults to **off** on purpose — see `warmup_after_deploy`.
    """
    from app.services.deploy_mode import coolify_enabled, disabled_reason
    if not coolify_enabled():
        logger.info("[Warmup] Project#%s skipped: %s", project_id, disabled_reason())
        return
    try:
        task = asyncio.create_task(
            warmup_after_deploy(
                project_id, project_name, app_uuid, base_url, ticket_id,
                trigger_browser_test, auto_redeploy,
            )
        )
        _WARMUP_TASKS.add(task)
        task.add_done_callback(_WARMUP_TASKS.discard)
    except RuntimeError:
        # No running event loop (e.g. synchronous test context) — skip.
        pass
