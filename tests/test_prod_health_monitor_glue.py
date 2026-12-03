"""run_once(글루) 테스트.

⚠️ 이 파일이 있는 이유: PR #217 리뷰에서 **차단 2건이 전부 `evaluate` 밖, 글루에 있었다.**
순수함수 테스트 19개가 전부 초록인데 `run_once` 를 부르는 테스트가 0건이라 잡히지 않았다.
(같은 저장소가 PR #184 에서 겪은 자리 — 순수함수는 초록인데 글루가 비어 있던 것.)
"""

import asyncio
from types import SimpleNamespace

import pytest

from app.services import prod_health_monitor as mod
from app.services.prod_health_monitor import HealthState, ProdHealthMonitor


@pytest.fixture
def state_file(tmp_path, monkeypatch):
    path = tmp_path / "prod_health_state.json"
    monkeypatch.setattr(mod, "STATE_FILE", path)
    return path


def _project(pid=70, name="minnanocare-jp"):
    return SimpleNamespace(id=pid, name=name)


class _Sender:
    """telegram_alert_service.send 대역. 성공/실패를 지정하고 호출을 센다."""

    def __init__(self, ok=True):
        self.ok = ok
        self.messages = []

    async def send(self, text):
        self.messages.append(text)
        return self.ok


def _wire(monkeypatch, monitor, projects, check_result, sender):
    async def targets():
        return projects

    async def _prod_url(project):
        return "https://www.minnanocare.jp"

    async def _check(url, state):
        return check_result

    monkeypatch.setattr(monitor, "targets", targets)
    monkeypatch.setattr(monitor, "_prod_url", _prod_url)
    monkeypatch.setattr(monitor, "_check", _check)
    monkeypatch.setattr(
        "app.services.telegram_alert_service.telegram_alert_service", sender, raising=False
    )


class TestSendFailureDoesNotAdvanceState:
    """[차단 1] 전송이 실패했는데 상태만 전진하면 그 장애는 영영 통보되지 않는다."""

    @pytest.mark.asyncio
    async def test_전송_실패시_다음_주기에_재시도한다(self, state_file, monkeypatch):
        monitor = ProdHealthMonitor()
        sender = _Sender(ok=False)  # 토큰 없음 / 네트워크 오류 등
        _wire(monkeypatch, monitor, [_project()], (False, "timeout", False), sender)

        for _ in range(7):
            await monitor.run_once()

        # 임계값(2회) 이후 매 주기 재시도돼야 한다. 예전 구현은 1회 보내고 0회였다.
        assert len(sender.messages) >= 5, (
            f"전송 실패 후 재시도가 없다 — 보낸 횟수 {len(sender.messages)}"
        )
        assert all("🔴" in m for m in sender.messages)

    @pytest.mark.asyncio
    async def test_전송_실패가_이어져도_상태는_down으로_굳지_않는다(self, state_file, monkeypatch):
        monitor = ProdHealthMonitor()
        sender = _Sender(ok=False)
        _wire(monkeypatch, monitor, [_project()], (False, "conn", False), sender)

        for _ in range(4):
            await monitor.run_once()

        states = monitor._load_states()
        # 상태가 저장돼 있다면 down 이어서는 안 된다(=억제 상태로 굳으면 안 된다).
        assert states.get("70", HealthState()).status != "down"

    @pytest.mark.asyncio
    async def test_전송이_성공하면_반복_알리지_않는다(self, state_file, monkeypatch):
        """스팸 금지 계약 — 반대 방향도 같이 고정한다."""
        monitor = ProdHealthMonitor()
        sender = _Sender(ok=True)
        _wire(monkeypatch, monitor, [_project()], (False, "timeout", False), sender)

        for _ in range(7):
            await monitor.run_once()

        assert len(sender.messages) == 1, f"다운 1건에 {len(sender.messages)}통이 갔다"
        assert monitor._load_states()["70"].status == "down"

    @pytest.mark.asyncio
    async def test_실패_1회로는_보내지_않는다(self, state_file, monkeypatch):
        monitor = ProdHealthMonitor()
        sender = _Sender(ok=True)
        _wire(monkeypatch, monitor, [_project()], (False, "timeout", False), sender)
        await monitor.run_once()
        assert sender.messages == []


class TestTraefik404IsDown:
    """[차단 2] 컨테이너만 죽으면 Traefik 라우터가 사라져 404 가 된다 — prod 실측 확인."""

    @pytest.mark.asyncio
    async def test_라우터_부재_404는_다운이다(self, monkeypatch):
        monitor = ProdHealthMonitor()
        monkeypatch.setattr(mod.httpx, "AsyncClient", _fake_client({
            "/api/health": (404, mod.TRAEFIK_NO_ROUTER_BODY),
            "/": (404, mod.TRAEFIK_NO_ROUTER_BODY),
        }))
        ok, detail, _ = await monitor._check("https://x.example", HealthState())
        assert ok is False
        assert detail == "no_router"

    @pytest.mark.asyncio
    async def test_앱이_돌려주는_404는_다운이_아니다(self, monkeypatch):
        """앱의 404(Next.js 페이지)는 앱이 살아 있다는 뜻이다."""
        monitor = ProdHealthMonitor()
        monkeypatch.setattr(mod.httpx, "AsyncClient", _fake_client({
            "/api/health": (404, "<html>Not Found</html>"),
            "/": (404, "<html>이 페이지를 찾을 수 없습니다</html>"),
        }))
        ok, _, _ = await monitor._check("https://x.example", HealthState())
        assert ok is True

    @pytest.mark.asyncio
    async def test_로그인_게이트_401은_다운이_아니다(self, monkeypatch):
        monitor = ProdHealthMonitor()
        monkeypatch.setattr(mod.httpx, "AsyncClient", _fake_client({
            "/api/health": (401, ""), "/": (401, ""),
        }))
        ok, _, _ = await monitor._check("https://x.example", HealthState())
        assert ok is True

    @pytest.mark.asyncio
    async def test_5xx는_다운이다(self, monkeypatch):
        monitor = ProdHealthMonitor()
        monkeypatch.setattr(mod.httpx, "AsyncClient", _fake_client({
            "/api/health": (502, ""), "/": (502, ""),
        }))
        ok, _, _ = await monitor._check("https://x.example", HealthState())
        assert ok is False


class TestHealthEndpoint:
    @pytest.mark.asyncio
    async def test_health_200이면_정상이고_기록된다(self, monkeypatch):
        monitor = ProdHealthMonitor()
        monkeypatch.setattr(mod.httpx, "AsyncClient", _fake_client({
            "/api/health": (200, "ok"), "/": (200, "home"),
        }))
        ok, _, seen = await monitor._check("https://x.example", HealthState())
        assert ok is True and seen is True

    @pytest.mark.asyncio
    async def test_예전에_200이던_health가_깨지면_다운이다(self, monkeypatch):
        """페이지는 떠도 DB 풀이 말라 앱이 죽은 유형을 잡는다."""
        monitor = ProdHealthMonitor()
        monkeypatch.setattr(mod.httpx, "AsyncClient", _fake_client({
            "/api/health": (500, ""), "/": (200, "home"),
        }))
        ok, detail, _ = await monitor._check("https://x.example", HealthState(health_ok_seen=True))
        assert ok is False
        assert detail == "health_bad"

    @pytest.mark.asyncio
    async def test_health가_404면_강한_규칙을_풀고_루트로_떨어진다(self, monkeypatch):
        """⚠️ 리뷰 차단 — 이 가운데 칸이 비어 있었다(500+seen 과 404+미seen 만 덮여 있었다).

        앱 롤백 등으로 헬스 엔드포인트가 없어지면 서비스는 멀쩡한데 강한 규칙이 계속 걸려
        오경보가 나가고, health_ok_seen 이 스스로 풀리지 않아 그 상태가 영구가 된다."""
        monitor = ProdHealthMonitor()
        monkeypatch.setattr(mod.httpx, "AsyncClient", _fake_client({
            "/api/health": (404, "<html>Not Found</html>"),   # 엔드포인트가 사라짐
            "/": (200, "home"),                                # 서비스는 정상
        }))
        ok, kind, _ = await monitor._check("https://x.example", HealthState(health_ok_seen=True))
        assert ok is True, f"멀쩡한 서비스를 다운으로 봤다 (kind={kind})"

    @pytest.mark.asyncio
    async def test_그_완화가_컨테이너_부재를_되돌리지_않는다(self, monkeypatch):
        """404 완화가 차단 2(Traefik 404 = 다운)를 무력화하면 안 된다.
        컨테이너가 죽으면 루트에서도 Traefik 404 가 나오므로 no_router 로 잡힌다."""
        monitor = ProdHealthMonitor()
        monkeypatch.setattr(mod.httpx, "AsyncClient", _fake_client({
            "/api/health": (404, mod.TRAEFIK_NO_ROUTER_BODY),
            "/": (404, mod.TRAEFIK_NO_ROUTER_BODY),
        }))
        ok, kind, _ = await monitor._check("https://x.example", HealthState(health_ok_seen=True))
        assert ok is False and kind == "no_router"

    @pytest.mark.asyncio
    async def test_health_5xx는_seen이면_여전히_다운이다(self, monkeypatch):
        """완화는 404 에만 적용된다 — 5xx 는 앱이 깨진 것이므로 그대로 잡아야 한다."""
        monitor = ProdHealthMonitor()
        monkeypatch.setattr(mod.httpx, "AsyncClient", _fake_client({
            "/api/health": (503, ""), "/": (200, "home"),
        }))
        ok, kind, _ = await monitor._check("https://x.example", HealthState(health_ok_seen=True))
        assert ok is False and kind == "health_bad"

    @pytest.mark.asyncio
    async def test_health가_없던_프로젝트는_루트로_판정한다(self, monkeypatch):
        """엔드포인트가 없는 프로젝트에 강한 규칙을 적용하면 오경보가 난다."""
        monitor = ProdHealthMonitor()
        monkeypatch.setattr(mod.httpx, "AsyncClient", _fake_client({
            "/api/health": (404, "<html>없음</html>"), "/": (200, "home"),
        }))
        ok, _, seen = await monitor._check("https://x.example", HealthState(health_ok_seen=False))
        assert ok is True and seen is False


class TestStatePruning:
    @pytest.mark.asyncio
    async def test_대상에서_빠지면_상태를_지운다(self, state_file, monkeypatch):
        """스위치를 껐다 켜는 사이의 다운이 '이미 알림'으로 억제되거나,
        오래 꺼 뒀다 켤 때 '다운타임 3일'이 찍히는 것을 막는다."""
        monitor = ProdHealthMonitor()
        sender = _Sender(ok=True)
        _wire(monkeypatch, monitor, [_project()], (False, "timeout", False), sender)
        await monitor.run_once()
        await monitor.run_once()
        assert "70" in monitor._load_states()

        # 스위치 off → 대상에서 빠짐
        async def _none():
            return []
        monkeypatch.setattr(monitor, "targets", _none)
        await monitor.run_once()
        assert "70" not in monitor._load_states()


class TestConcurrency:
    @pytest.mark.asyncio
    async def test_확인은_동시에_돈다(self, state_file, monkeypatch):
        """순차면 6개 동시 다운 시 1주기가 60초가 되어 다음 주기가 스킵된다."""
        monitor = ProdHealthMonitor()
        sender = _Sender(ok=True)
        projects = [_project(pid=i, name=f"p{i}") for i in range(6)]

        in_flight = {"now": 0, "max": 0}

        async def targets():
            return projects

        async def _prod_url(project):
            return f"https://p{project.id}.example"

        async def _check(url, state):
            in_flight["now"] += 1
            in_flight["max"] = max(in_flight["max"], in_flight["now"])
            await asyncio.sleep(0.05)
            in_flight["now"] -= 1
            return True, "ok", False

        monkeypatch.setattr(monitor, "targets", targets)
        monkeypatch.setattr(monitor, "_prod_url", _prod_url)
        monkeypatch.setattr(monitor, "_check", _check)
        monkeypatch.setattr(
            "app.services.telegram_alert_service.telegram_alert_service", sender, raising=False
        )

        await monitor.run_once()
        assert in_flight["max"] >= 2, f"동시 실행 최대 {in_flight['max']} — 순차로 돌고 있다"


class TestUrlCacheFallback:
    @pytest.mark.asyncio
    async def test_무효화해도_폴백이_살아있다(self, monkeypatch):
        """⚠️ 리뷰 지적 — invalidate_url 이 pop 이면 다음 주기에 Coolify 까지 죽어 있을 때
        돌아갈 값이 없어져 **확인 자체가 건너뛰어진다**. 지우지 않고 만료만 시켜야 한다."""
        monitor = ProdHealthMonitor()
        project = _project()
        monitor._url_cache[project.id] = ("https://cached.example", mod._now())

        monitor.invalidate_url(project.id)  # 확인 실패 → 재해석 유도

        async def _boom(p):
            raise RuntimeError("coolify down")

        monkeypatch.setattr(
            "app.services.batch_scheduler_service.batch_scheduler_service._prod_base_url", _boom
        )
        assert await monitor._prod_url(project) == "https://cached.example", (
            "무효화가 폴백까지 지웠다 — 그 주기에 감시가 조용히 꺼진다"
        )

    @pytest.mark.asyncio
    async def test_무효화하면_재해석을_시도한다(self, monkeypatch):
        """만료만 시키는 것이지 캐시를 계속 쓰는 게 아니다 — FQDN 변경 오경보를 막아야 한다."""
        monitor = ProdHealthMonitor()
        project = _project()
        monitor._url_cache[project.id] = ("https://old.example", mod._now())
        monitor.invalidate_url(project.id)

        async def _fresh(p):
            return "https://new.example"

        monkeypatch.setattr(
            "app.services.batch_scheduler_service.batch_scheduler_service._prod_base_url", _fresh
        )
        assert await monitor._prod_url(project) == "https://new.example"

    @pytest.mark.asyncio
    async def test_해석_실패시_만료된_캐시라도_쓴다(self, monkeypatch):
        """Coolify 가 죽었다고 감시가 조용히 꺼지면, 정작 그때가 장애일 확률이 높다."""
        monitor = ProdHealthMonitor()
        project = _project()
        monitor._url_cache[project.id] = ("https://cached.example", mod._now() - mod.timedelta(days=1))

        async def _boom(p):
            raise RuntimeError("coolify down")

        monkeypatch.setattr(
            "app.services.batch_scheduler_service.batch_scheduler_service._prod_base_url", _boom
        )
        assert await monitor._prod_url(project) == "https://cached.example"


# ---- httpx 대역 ----------------------------------------------------------------

def _fake_client(routes):
    """{경로: (status, body)} 를 돌려주는 httpx.AsyncClient 대역."""

    class _Resp:
        def __init__(self, status, text):
            self.status_code = status
            self.text = text

    class _Client:
        def __init__(self, **kw):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def get(self, url):
            for path, (status, body) in routes.items():
                if path != "/" and url.endswith(path):
                    return _Resp(status, body)
            status, body = routes["/"]
            return _Resp(status, body)

    return _Client
