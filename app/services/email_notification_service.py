"""
Email Notification Service

Sends email notifications when tickets fail.
Uses Gmail SMTP with hardcoded credentials.
"""

import logging
from email.mime.text import MIMEText
from email.mime.multipart import MIMEMultipart

import aiosmtplib
from sqlalchemy import select

from app.models import async_session_maker, NotificationEmail

logger = logging.getLogger(__name__)

# SMTP Configuration (Gmail)
SMTP_HOST = "smtp.gmail.com"
SMTP_PORT = 587
SMTP_USER = "grooverider@example.com"
SMTP_PASSWORD = "qwwd nyln wjou vbdr"
SMTP_FROM = "Dev Factory <grooverider@example.com>"


class EmailNotificationService:
    async def _get_active_emails(self) -> list[str]:
        """Get all active notification email addresses from DB"""
        async with async_session_maker() as db:
            result = await db.execute(
                select(NotificationEmail.email).where(NotificationEmail.is_active == True)
            )
            return [row[0] for row in result.fetchall()]

    async def send_failure_notification(self, ticket) -> None:
        """
        Send email notification for a failed ticket.
        Fire-and-forget: logs errors but never raises exceptions.
        """
        try:
            recipients = await self._get_active_emails()
            if not recipients:
                logger.debug("No active notification emails configured, skipping notification")
                return

            project_name = ticket.project.name if ticket.project else "Unknown"
            subject = f"[{project_name}] 티켓 실패: #{ticket.id} {ticket.title}"

            body = f"""
<html>
<body style="font-family: Arial, sans-serif; color: #333;">
<h2 style="color: #dc3545;">티켓 처리 실패 알림</h2>
<table style="border-collapse: collapse; width: 100%; max-width: 600px;">
    <tr>
        <td style="padding: 8px; border: 1px solid #ddd; background: #f8f9fa; font-weight: bold; width: 120px;">티켓 ID</td>
        <td style="padding: 8px; border: 1px solid #ddd;">#{ticket.id}</td>
    </tr>
    <tr>
        <td style="padding: 8px; border: 1px solid #ddd; background: #f8f9fa; font-weight: bold;">제목</td>
        <td style="padding: 8px; border: 1px solid #ddd;">{ticket.title}</td>
    </tr>
    <tr>
        <td style="padding: 8px; border: 1px solid #ddd; background: #f8f9fa; font-weight: bold;">프로젝트</td>
        <td style="padding: 8px; border: 1px solid #ddd;">{project_name}</td>
    </tr>
    <tr>
        <td style="padding: 8px; border: 1px solid #ddd; background: #f8f9fa; font-weight: bold;">실패 사유</td>
        <td style="padding: 8px; border: 1px solid #ddd; color: #dc3545;">{ticket.failure_reason or 'Unknown'}</td>
    </tr>
</table>
<p style="margin-top: 16px; color: #666; font-size: 12px;">
    이 메일은 Dev Factory에서 자동으로 발송되었습니다.
</p>
</body>
</html>
"""

            msg = MIMEMultipart("alternative")
            msg["Subject"] = subject
            msg["From"] = SMTP_FROM
            msg["To"] = ", ".join(recipients)
            msg.attach(MIMEText(body, "html", "utf-8"))

            await aiosmtplib.send(
                msg,
                hostname=SMTP_HOST,
                port=SMTP_PORT,
                username=SMTP_USER,
                password=SMTP_PASSWORD,
                start_tls=True,
            )

            logger.info(f"Failure notification sent for ticket #{ticket.id} to {len(recipients)} recipient(s)")

        except Exception as e:
            logger.warning(f"Failed to send failure notification for ticket #{ticket.id} (host={SMTP_HOST}, port={SMTP_PORT}): {e}")


email_notification_service = EmailNotificationService()
