"""텔레그램 알림 전송기 테스트.

관심사는 둘이다:
  1) 토큰을 **한 곳(기존 봇 .env)** 에서만 읽는가 — 복사본이 생기면 토큰 교체 시 한쪽이 죽는다.
  2) 토큰을 못 찾았을 때 **조용히 넘어가지 않는가** — 알림 시스템이 조용히 고장 나면,
     알림이 없는 상태를 "평온함"으로 착각하게 된다.
"""

import logging

import pytest

from app.services import telegram_alert_service as mod


@pytest.fixture(autouse=True)
def _clear_env(monkeypatch):
    monkeypatch.delenv("TELEGRAM_BOT_TOKEN", raising=False)
    monkeypatch.delenv("FACTORY_ALERT_CHAT_ID", raising=False)
    monkeypatch.delenv("FACTORY_BOT_ENV_FILE", raising=False)


class TestCredentialResolution:
    def test_환경변수가_최우선이다(self, monkeypatch):
        monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "env-token")
        monkeypatch.setenv("FACTORY_ALERT_CHAT_ID", "-111")
        assert mod.resolve_credentials() == ("env-token", "-111")

    def test_환경변수가_없으면_봇_env파일에서_읽는다(self, tmp_path, monkeypatch):
        env = tmp_path / ".env"
        env.write_text(
            'TELEGRAM_BOT_TOKEN="file-token"\n'
            "FACTORY_ALERT_CHAT_ID=-5255585534\n"
            "OTHER=x\n",
            encoding="utf-8",
        )
        monkeypatch.setenv("FACTORY_BOT_ENV_FILE", str(env))
        token, chat = mod.resolve_credentials()
        assert token == "file-token"      # 따옴표가 벗겨진다
        assert chat == "-5255585534"

    def test_주석과_빈줄을_무시한다(self, tmp_path, monkeypatch):
        env = tmp_path / ".env"
        env.write_text("# comment\n\nTELEGRAM_BOT_TOKEN=t\n", encoding="utf-8")
        monkeypatch.setenv("FACTORY_BOT_ENV_FILE", str(env))
        assert mod.resolve_credentials()[0] == "t"

    def test_env파일이_없으면_토큰은_None이고_chat은_기본값이다(self, tmp_path, monkeypatch):
        monkeypatch.setenv("FACTORY_BOT_ENV_FILE", str(tmp_path / "없는파일.env"))
        token, chat = mod.resolve_credentials()
        assert token is None
        assert chat == mod.FALLBACK_CHAT_ID


class TestSendFailsLoudly:
    @pytest.mark.asyncio
    async def test_토큰이_없으면_ERROR로_남기고_False를_돌려준다(self, tmp_path, monkeypatch, caplog):
        monkeypatch.setenv("FACTORY_BOT_ENV_FILE", str(tmp_path / "없는파일.env"))
        with caplog.at_level(logging.ERROR):
            ok = await mod.TelegramAlertService().send("🔴 테스트 알림")
        assert ok is False
        assert any(r.levelno >= logging.ERROR for r in caplog.records), "조용히 넘어가면 안 된다"

    @pytest.mark.asyncio
    async def test_전송_중_예외가_나도_밖으로_던지지_않는다(self, monkeypatch):
        """알림 실패가 감시 루프를 멈추면, 다음 장애도 감지하지 못하게 된다."""
        monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "t")
        monkeypatch.setenv("FACTORY_ALERT_CHAT_ID", "-1")

        class _Boom:
            async def __aenter__(self):
                raise RuntimeError("network down")

            async def __aexit__(self, *a):
                return False

        monkeypatch.setattr(mod.httpx, "AsyncClient", lambda **kw: _Boom())
        assert await mod.TelegramAlertService().send("x") is False
