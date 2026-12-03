"""
Telegram Alert Service

FACTORY_All 그룹으로 운영 알림을 보낸다.

⚠️ **봇 프로세스에 얹지 않는다.** EC2 에는 이미 `factory-bot.service`(Claude 챗봇)가 돌고 있지만,
알림을 그 봇을 통해 보내면 **봇이 죽는 순간 알림도 같이 죽는다**. 같은 교훈이 이미
`/usr/local/bin/factory-bot-alert.sh` 에 반영돼 있다("봇 프로세스와 독립적으로 curl 로 텔레그램에
직접 알린다 (봇이 죽어 있어도 동작)"). 여기서도 Telegram HTTP API 를 직접 호출한다.

토큰은 **한 곳에만 존재**해야 한다. 새로 복사해 두면 토큰 교체 시 한쪽이 조용히 죽는다.
그래서 기존 봇의 `.env` 를 읽는다(환경변수가 있으면 그쪽 우선).
"""

import logging
import os
from pathlib import Path
from typing import Optional, Tuple

import httpx

logger = logging.getLogger(__name__)

# 기존 봇의 .env — 토큰/알림 채팅방의 단일 출처. 경로는 env 로 재정의 가능.
DEFAULT_BOT_ENV_FILE = "/home/ec2-user/telegram-bot/factory-bot/.env"

# factory-bot-alert.sh 와 동일한 최후 기본값(FACTORY_All 그룹). 채팅 ID 는 비밀이 아니다.
FALLBACK_CHAT_ID = "-5255585534"

TELEGRAM_API = "https://api.telegram.org"
SEND_TIMEOUT_SECONDS = 10.0


def _read_env_file(path: Path) -> dict:
    """KEY=VALUE 한 줄씩. 따옴표/CR 을 벗긴다(alert.sh 와 동일 규칙)."""
    values: dict = {}
    try:
        for raw in path.read_text(encoding="utf-8", errors="replace").splitlines():
            line = raw.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, _, value = line.partition("=")
            values[key.strip()] = value.strip().strip('"').strip("'").rstrip("\r")
    except Exception as e:  # noqa: BLE001 — 파일이 없거나 못 읽어도 호출자를 막지 않는다
        logger.debug("[Telegram] .env 읽기 실패 (%s): %s", path, e)
    return values


def resolve_credentials() -> Tuple[Optional[str], Optional[str]]:
    """(token, chat_id). 우선순위: 환경변수 → 봇 .env → chat_id 만 최후 기본값.

    토큰을 못 찾으면 **조용히 넘어가지 않고** 호출부가 크게 로그를 남기도록 None 을 돌려준다.
    알림 시스템이 조용히 고장 나면, 알림이 없는 상태를 "평온함"으로 착각하게 된다.
    """
    token = os.getenv("TELEGRAM_BOT_TOKEN")
    chat_id = os.getenv("FACTORY_ALERT_CHAT_ID")

    if not token or not chat_id:
        env_path = Path(os.getenv("FACTORY_BOT_ENV_FILE", DEFAULT_BOT_ENV_FILE))
        from_file = _read_env_file(env_path)
        token = token or from_file.get("TELEGRAM_BOT_TOKEN")
        chat_id = chat_id or from_file.get("FACTORY_ALERT_CHAT_ID")

    return token or None, chat_id or FALLBACK_CHAT_ID


class TelegramAlertService:
    async def send(self, text: str) -> bool:
        """알림 1건 전송. Fire-and-forget — 예외를 밖으로 던지지 않는다.

        Returns: 전송 성공 여부(호출부가 굳이 확인할 필요는 없다. 테스트/로그용)."""
        token, chat_id = resolve_credentials()
        if not token:
            # ERROR 레벨이 맞다 — 알림을 보내려 했는데 못 보낸 것은 조용히 넘길 일이 아니다.
            logger.error(
                "[Telegram] 봇 토큰을 찾지 못해 알림을 보내지 못했습니다. "
                "env TELEGRAM_BOT_TOKEN 또는 %s 를 확인하세요. 보내려던 내용: %s",
                os.getenv("FACTORY_BOT_ENV_FILE", DEFAULT_BOT_ENV_FILE),
                text[:200],
            )
            return False

        try:
            async with httpx.AsyncClient(timeout=SEND_TIMEOUT_SECONDS) as client:
                resp = await client.post(
                    f"{TELEGRAM_API}/bot{token}/sendMessage",
                    data={"chat_id": chat_id, "text": text},
                )
            if resp.status_code != 200:
                logger.warning(
                    "[Telegram] 전송 실패 status=%s body=%s", resp.status_code, resp.text[:200]
                )
                return False
            logger.info("[Telegram] 알림 전송됨 (chat=%s)", chat_id)
            return True
        except Exception as e:  # noqa: BLE001 — 알림 실패가 감시 루프를 멈추면 안 된다
            logger.warning("[Telegram] 전송 중 오류: %s", e)
            return False


telegram_alert_service = TelegramAlertService()
