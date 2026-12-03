"""
Prod Health Monitor

prod 앱이 살아 있는지 팩토리에서 주기적으로 확인하고, 상태가 바뀔 때만 텔레그램으로 알린다.

⚠️ **감시는 반드시 감시 대상 밖에서 돈다.** 2026-08-14 minnanocare prod 박스가 메모리 고갈로
하드락돼 21분 23초간 다운됐는데(SSH 조차 응답 없음), 아무도 몰랐다 — 사람이 배포 버튼을 눌러
실패를 보고서야 알았다. 감시 프로그램이 그 박스 안에 있었다면 **같이 멈춰서 알림이 오지 않았을**
것이다. 그래서 이 감시는 팩토리(별도 서버)에서 대상 서버로 나가는 방향으로만 확인한다.

⚠️ **상태 변화(edge)에서만 알린다.** 매 확인마다 보내면 21분 다운에 21통이 온다. 알림이 많으면
사람이 무시하게 되고, 그러면 진짜 알림도 놓친다.

⚠️ **상태 전진은 전송 성공에 묶는다.** 전송이 실패했는데 상태만 `down` 으로 전진시키면 다음
주기부터 "이미 알렸다"로 억제되어 그 장애는 **영영 통보되지 않는다**(PR #217 리뷰 차단 1).
"""

import asyncio
import json
import logging
from dataclasses import dataclass, asdict
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Dict, Optional, Tuple

import httpx
from sqlalchemy import select

from app.models import async_session_maker, Project

logger = logging.getLogger(__name__)

STATE_FILE = Path(__file__).parent.parent.parent / "data" / "prod_health_state.json"

# 1회 실패는 일시적 네트워크 흔들림일 수 있다. 2회 연속이어야 다운으로 본다.
FAILURE_THRESHOLD = 2
REQUEST_TIMEOUT_SECONDS = 10.0

# prod URL 은 Coolify API 로 해석하므로 매 분 호출하지 않도록 캐시한다.
URL_CACHE_TTL_SECONDS = 1800

# 템플릿 보일러플레이트의 헬스 엔드포인트. 있으면 DB 커넥션까지 확인되므로 신호가 더 좋다.
HEALTH_PATH = "/api/health"

# ⚠️ Traefik 이 **어느 라우터에도 매칭되지 않는 Host** 에 돌려주는 응답. 컨테이너가 죽거나
# 지워지면 Coolify 라벨에서 나오던 라우터도 사라져 이 응답이 된다 = 사용자에게는 접속 불가.
# prod 박스 실측(2026-08-14): 없는 Host → 404 + 본문 "404 page not found", 정상 Host → 200.
TRAEFIK_NO_ROUTER_BODY = "404 page not found"

KST = timezone(timedelta(hours=9))


def _now() -> datetime:
    return datetime.now(KST)


@dataclass
class HealthState:
    """프로젝트 1개의 감시 상태. JSON 으로 그대로 저장된다."""
    status: str = "unknown"            # unknown | up | down
    consecutive_failures: int = 0
    down_since: Optional[str] = None   # ISO8601 (KST)
    # /api/health 가 한 번이라도 200 이었나. 그런 프로젝트는 이후 non-200 을 다운으로 본다
    # (없는 프로젝트에 강한 규칙을 적용하면 오경보가 나므로 상태로 구분한다).
    health_ok_seen: bool = False


# 실패 유형 → (증상, 원인, 먼저 볼 것).
# ⚠️ 이 표가 알림의 값어치다. "응답 없음" 한 줄만 보내면 새벽에 받은 사람이 어디부터 봐야
# 할지 모른다. 유형마다 봐야 할 곳이 완전히 다르다 — 박스가 죽은 것과 컨테이너만 죽은 것은
# 사용자에게 똑같이 "접속 불가"지만 확인할 화면이 다르다.
FAILURE_KINDS = {
    "timeout": (
        "사이트가 열리지 않습니다 (연결 시간 초과)",
        "서버가 응답하지 않습니다 — 박스 자체 문제로 보입니다",
        "Lightsail 인스턴스 상태",
    ),
    "conn": (
        "사이트가 열리지 않습니다 (연결 실패)",
        "서버에 연결되지 않습니다 — 박스 다운 또는 네트워크 문제",
        "Lightsail 인스턴스 상태",
    ),
    "no_router": (
        "사이트가 열리지 않습니다 (404)",
        "서버는 살아있으나 앱 컨테이너가 없습니다 — 배포 실패/컨테이너 종료 의심",
        "Coolify 배포 상태",
    ),
    "app_error": (
        "사이트에서 오류가 납니다 (서버 오류)",
        "앱이 5xx 를 돌려줍니다 — 앱 내부 오류",
        "앱 로그",
    ),
    "health_bad": (
        "화면은 뜨지만 앱이 정상 동작하지 않습니다",
        "헬스 체크가 실패합니다 — DB 커넥션 등 내부 의존성 문제 의심",
        "앱 로그 · DB 커넥션",
    ),
    "unknown": (
        "사이트에 접속되지 않습니다",
        "원인을 특정하지 못했습니다",
        "앱 로그 · Coolify 배포 상태",
    ),
}


def _fmt_duration(seconds: float) -> str:
    total = int(round(seconds))
    h, rem = divmod(total, 3600)
    m, s = divmod(rem, 60)
    if h:
        return f"{h}시간 {m}분 {s}초"
    if m:
        return f"{m}분 {s}초"
    return f"{s}초"


def project_label(project_name: str, project_id: int) -> str:
    """알림 제목에 쓰는 이름. 팩토리 프로젝트명 + 번호 + 환경.

    팀이 프로젝트를 번호로 부르므로(`70번`, `#3342`) 번호를 함께 적으면 어느 서비스인지
    바로 특정된다. 실제 서비스명(みんなのケア 등)은 팩토리에 저장하는 필드가 없고, 굳이
    컬럼을 늘리지 않아도 주소 줄이 그 역할을 한다."""
    return f"{project_name} (#{project_id}) PROD"


def build_test_message(target_labels: list, now: Optional[datetime] = None) -> str:
    """테스트 발송 문구. 장애 알림과 **같은 틀**을 쓴다 — 평소 보던 모양과 다르면
    정작 장애 때 눈에 익지 않는다.

    감시 대상 목록을 함께 실어 "배선이 정상인가"와 "무엇을 감시 중인가"를 한 번에
    확인시킨다. 대상이 0개면 그 사실 자체가 알아야 할 정보다(켜는 것을 잊은 상태)."""
    now = now or _now()
    watching = ", ".join(target_labels) if target_labels else "없음 — 프로젝트 편집에서 켜주세요"
    return (
        f"🔔 Dev Factory 알림 테스트\n\n"
        f"감시 중  {watching}\n"
        f"발송     {now.strftime('%Y-%m-%d %H:%M:%S')} KST\n\n"
        f"실제 장애가 아닙니다. 장애가 나면 이 방으로 이렇게 알림이 옵니다."
    )


def evaluate(
    state: HealthState,
    ok: bool,
    kind: str,
    project_name: str,
    url: str,
    now: Optional[datetime] = None,
    project_id: int = 0,
) -> Tuple[HealthState, Optional[str]]:
    """상태 전이 판정 — **순수 함수**(네트워크·파일 접근 없음).

    서버를 실제로 죽여보며 검증할 수 없으므로, 알림이 언제 가고 언제 안 가는지는 이 함수의
    테스트로 보장한다. 반환값의 두 번째가 None 이면 알림을 보내지 않는다.

    ⚠️ 반환된 상태는 **알림 전송에 성공했을 때만** 저장해야 한다(호출부 계약). 실패했는데
    저장하면 다음 주기에 "이미 알렸다"로 억제되어 그 장애는 영영 통보되지 않는다.
    """
    now = now or _now()
    new = HealthState(**asdict(state))
    label = project_label(project_name, project_id)

    if ok:
        new.consecutive_failures = 0
        if state.status == "down":
            # 복구 — 다운타임을 계산해 1통만 보낸다.
            downtime_line = ""
            if state.down_since:
                try:
                    started = datetime.fromisoformat(state.down_since)
                    downtime_line = (
                        f"다운타임 {_fmt_duration((now - started).total_seconds())}"
                        f" ({started.strftime('%H:%M:%S')} → {now.strftime('%H:%M:%S')})\n"
                    )
                except (ValueError, TypeError):
                    # 상태파일이 손상돼도 복구 사실 자체는 알려야 한다(다운타임만 생략).
                    downtime_line = ""
            new.status = "up"
            new.down_since = None
            return new, (
                f"✅ {label} 복구\n\n"
                f"서비스   {url}\n"
                f"{downtime_line}"
                f"복구     {now.strftime('%Y-%m-%d %H:%M:%S')} KST"
            )
        new.status = "up"
        new.down_since = None
        return new, None

    # 실패
    new.consecutive_failures = state.consecutive_failures + 1
    if state.status == "down":
        # 이미 다운으로 알렸다 — 반복 알림 금지.
        return new, None

    if new.consecutive_failures < FAILURE_THRESHOLD:
        # 아직 판단 보류(일시적 오류일 수 있다). 상태는 그대로 둔다.
        return new, None

    new.status = "down"
    new.down_since = now.isoformat()
    symptom, cause, check_first = FAILURE_KINDS.get(kind, FAILURE_KINDS["unknown"])
    return new, (
        f"🔴 {label} 접속 불가\n\n"
        f"서비스   {url}\n"
        f"증상     {symptom}\n"
        f"원인     {cause}\n"
        f"감지     {now.strftime('%Y-%m-%d %H:%M')} KST "
        f"({new.consecutive_failures}회 연속 실패)\n\n"
        f"먼저 볼 것: {check_first}"
    )


class ProdHealthMonitor:
    def __init__(self) -> None:
        self._url_cache: Dict[int, Tuple[str, datetime]] = {}

    # ----- 상태 저장 (파일) -----
    def _load_states(self) -> Dict[str, HealthState]:
        try:
            raw = json.loads(STATE_FILE.read_text(encoding="utf-8"))
            return {k: HealthState(**v) for k, v in raw.items()}
        except FileNotFoundError:
            return {}
        except Exception as e:  # noqa: BLE001 — 깨진 상태파일이 감시를 멈추면 안 된다
            logger.warning("[ProdHealth] 상태파일을 읽지 못해 초기화합니다: %s", e)
            return {}

    def _save_states(self, states: Dict[str, HealthState]) -> None:
        try:
            STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
            STATE_FILE.write_text(
                json.dumps({k: asdict(v) for k, v in states.items()}, indent=2, ensure_ascii=False),
                encoding="utf-8",
            )
        except Exception as e:  # noqa: BLE001
            logger.warning("[ProdHealth] 상태파일 저장 실패: %s", e)

    # ----- 대상/주소 -----
    async def targets(self) -> list:
        """감시 대상 = 활성 + prod 앱 보유 + 프로젝트 스위치 on.

        전역 스위치는 두지 않는다 — 스위치가 2단이면 "켰는데 왜 알림이 안 오지"가 생긴다.
        켜고 끄는 곳은 프로젝트 편집 한 곳뿐이다."""
        async with async_session_maker() as db:
            result = await db.execute(
                select(Project).where(
                    Project.is_active == True,  # noqa: E712 — SQLAlchemy 관용구
                    Project.prod_coolify_app_uuid.isnot(None),
                    Project.prod_health_alert_enabled == True,  # noqa: E712
                )
            )
            return list(result.scalars().all())

    async def _prod_url(self, project) -> Optional[str]:
        """Coolify FQDN 해석(캐시). ⚠️ 해석에 실패해도 **만료된 캐시라도 쓴다** —
        Coolify 가 죽었다고 감시가 조용히 꺼지면, 정작 그때가 장애일 확률이 높다."""
        cached = self._url_cache.get(project.id)
        if cached and (_now() - cached[1]).total_seconds() < URL_CACHE_TTL_SECONDS:
            return cached[0]
        try:
            from app.services.batch_scheduler_service import batch_scheduler_service
            url = await batch_scheduler_service._prod_base_url(project)
        except Exception as e:  # noqa: BLE001
            url = None
            logger.warning("[ProdHealth] prod URL 해석 실패 project=%s: %s", project.id, e)
        if url:
            self._url_cache[project.id] = (url, _now())
            return url
        if cached:
            logger.warning(
                "[ProdHealth] URL 재해석 실패 — 만료된 캐시를 사용합니다 project=%s", project.id
            )
            return cached[0]
        return None

    def invalidate_url(self, project_id: int) -> None:
        """확인이 실패했을 때 호출 — FQDN 이 바뀐 경우 30분간 오경보가 나는 것을 막는다.

        ⚠️ **지우지 않고 만료만 시킨다**(PR #217 리뷰). 지워버리면 다음 주기에 Coolify 까지
        죽어 있을 때 `_prod_url` 이 돌아갈 값이 없어져 **확인 자체가 건너뛰어진다** — 정작
        그때가 장애일 확률이 높은데 감시가 조용히 꺼지는 셈이다. 타임스탬프만 과거로 밀면
        재해석을 시도하되 실패 시 만료 캐시로 폴백하는 경로가 그대로 산다."""
        cached = self._url_cache.get(project_id)
        if cached:
            self._url_cache[project_id] = (
                cached[0],
                _now() - timedelta(seconds=URL_CACHE_TTL_SECONDS + 1),
            )

    # ----- 확인 -----
    async def _check(self, url: str, state: HealthState) -> Tuple[bool, str, bool]:
        """(정상 여부, 사유, health_ok_seen).

        ⚠️ **404 를 무조건 정상으로 보면 안 된다.** Traefik 은 매칭되는 라우터가 없으면 404 를
        주고, Coolify 라우터는 컨테이너 라벨에서 나온다 — 즉 **컨테이너만 죽은 장애**(OOM kill,
        배포 실패)가 404 로 나타난다. 사용자에게는 접속 불가인데 감시는 초록이 된다.
        prod 실측(2026-08-14): 없는 Host → 404 + 본문 `404 page not found`, 정상 Host → 200.

        규칙:
          1) `/api/health` 를 먼저 본다. 200 이면 정상(DB 커넥션까지 확인된다).
             한 번이라도 200 이었던 프로젝트는 이후 non-200 을 다운으로 본다.
          2) 헬스 엔드포인트가 없는(=한 번도 200 이 아니었던) 프로젝트는 `/` 로 떨어진다.
             거기서는 5xx + Traefik 라우터 부재(404)만 다운으로 본다.

        ⚠️ **404 는 "엔드포인트가 사라진 것"이지 "앱이 깨진 것"이 아니다**(PR #217 리뷰 차단).
        앱 롤백 등으로 헬스 엔드포인트가 없어지면 서비스는 멀쩡한데 강한 규칙이 계속 걸려
        「앱 로그·DB 커넥션을 보라」는 오경보가 나가고, `health_ok_seen` 은 스스로 풀리지 않아
        그 상태가 영구가 된다(복구 알림도 영영 오지 않는다). 그래서 404 면 강한 규칙을 풀고
        루트로 떨어뜨린다. 이 완화가 위의 「404 를 정상으로 보지 말 것」을 되돌리지는 않는다 —
        컨테이너가 죽어 Traefik 이 404 를 주는 경우는 **루트에서 no_router 로 그대로 잡힌다.**
        """
        health_ok_seen = state.health_ok_seen
        try:
            async with httpx.AsyncClient(
                timeout=REQUEST_TIMEOUT_SECONDS, follow_redirects=False
            ) as client:
                # 1) 헬스 엔드포인트
                try:
                    hresp = await client.get(url.rstrip("/") + HEALTH_PATH)
                    if hresp.status_code == 200:
                        return True, "ok", True
                    if health_ok_seen and hresp.status_code != 404:
                        # 예전에 200 이던 엔드포인트가 5xx 등을 돌려준다 = 앱 이상.
                        # 404 는 여기서 판정하지 않는다 — 엔드포인트가 없어진 것일 수 있고,
                        # 정말 컨테이너가 죽은 것이면 아래 루트에서 no_router 로 잡힌다.
                        return False, "health_bad", True
                except httpx.TimeoutException:
                    if health_ok_seen:
                        return False, "timeout", True
                except Exception:  # noqa: BLE001 — 연결 자체가 안 되면 아래 `/` 확인이 판정한다
                    pass

                # 2) 루트
                resp = await client.get(url)
                if resp.status_code >= 500:
                    return False, "app_error", health_ok_seen
                if resp.status_code == 404 and TRAEFIK_NO_ROUTER_BODY in resp.text[:200]:
                    return False, "no_router", health_ok_seen
                return True, "ok", health_ok_seen
        except httpx.TimeoutException:
            return False, "timeout", health_ok_seen
        except Exception:  # noqa: BLE001
            return False, "conn", health_ok_seen

    # ----- 스케줄러 진입점 -----
    async def run_once(self) -> None:
        """1주기 감시. 어떤 실패도 밖으로 던지지 않는다(스케줄러를 멈추면 안 된다)."""
        from app.services.deploy_mode import coolify_enabled, disabled_reason
        if not coolify_enabled():
            logger.debug("[ProdHealth] skipped: %s", disabled_reason())
            return
        try:
            projects = await self.targets()
        except Exception as e:  # noqa: BLE001
            logger.warning("[ProdHealth] 대상 조회 실패: %s", e)
            return

        states = self._load_states()

        # 감시 대상에서 빠진 프로젝트의 상태는 버린다. 남겨두면 스위치를 껐다 켜는 사이의
        # 다운이 "이미 알림"으로 억제되거나, 오래 꺼 뒀다 켤 때 "다운타임 3일"이 찍힌다.
        live_keys = {str(p.id) for p in projects}
        pruned = [k for k in states if k not in live_keys]
        for k in pruned:
            states.pop(k, None)
        changed = bool(pruned)

        if not projects:
            if changed:
                self._save_states(states)
            return

        # 확인은 동시에 — 순차로 하면 N개가 동시에 죽었을 때 1주기가 N×타임아웃까지 늘어나
        # 다음 주기가 통째로 스킵된다(APScheduler max_instances 기본 1).
        async def _one(project):
            url = await self._prod_url(project)
            if not url:
                return project, None, None
            state = states.get(str(project.id), HealthState())
            return project, url, await self._check(url, state)

        results = await asyncio.gather(
            *[_one(p) for p in projects], return_exceptions=True
        )

        checked = []
        for item in results:
            if isinstance(item, Exception):
                logger.warning("[ProdHealth] 확인 중 오류: %s", item)
                continue
            project, url, outcome = item
            if url is None or outcome is None:
                # 주소를 모르면 판단하지 않는다 — 없는 사실로 알림을 만들지 않는다.
                continue
            checked.append((project, url, outcome))

        # 전부 동시에 실패했다면 팩토리 쪽 네트워크를 먼저 의심하는 게 맞다. 개별 알림 N통에
        # 그 힌트를 한 줄 붙여 사람이 바로 가려낼 수 있게 한다.
        all_down_hint = ""
        if len(checked) >= 2 and all(not outcome[0] for _, _, outcome in checked):
            all_down_hint = f"\n⚠️ 감시 대상 {len(checked)}개가 동시 실패 — 팩토리 쪽 네트워크일 수 있습니다"

        for project, url, (ok, kind, health_ok_seen) in checked:
            key = str(project.id)
            try:
                if not ok:
                    # FQDN 이 바뀐 경우 만료 전까지 오경보가 나므로 다음 주기에 재해석시킨다.
                    self.invalidate_url(project.id)

                before = states.get(key, HealthState())
                after, alert = evaluate(
                    before, ok, kind, project.name, url, project_id=project.id
                )
                after.health_ok_seen = health_ok_seen

                if alert:
                    from app.services.telegram_alert_service import telegram_alert_service
                    if not await telegram_alert_service.send(alert + all_down_hint):
                        # ⚠️ 상태를 전진시키지 않는다 — 전진시키면 다음 주기에 "이미 알렸다"로
                        #    억제되어 이 장애는 영영 통보되지 않는다. 다음 주기에 재시도된다.
                        logger.error(
                            "[ProdHealth] 알림 전송 실패 — 상태를 전진시키지 않고 다음 주기에 재시도합니다 project=%s",
                            project.id,
                        )
                        continue
                    logger.warning("[ProdHealth] 상태 변화 알림 project=%s kind=%s", project.id, kind)

                states[key] = after
                changed = True
            except Exception as e:  # noqa: BLE001 — 한 프로젝트의 실패가 나머지를 막지 않는다
                logger.warning("[ProdHealth] 처리 중 오류 project=%s: %s", project.id, e)

        if changed:
            self._save_states(states)


prod_health_monitor = ProdHealthMonitor()
