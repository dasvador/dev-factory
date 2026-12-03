"""project_settings 메일(Resend) 자격증명: 모델 · 마스킹 · 배포 env 주입.

한 row에 Resend의 두 경로가 산다 — 트랜잭션(SMTP)과 캠페인(Broadcasts REST API).
핵심 검증은 build_deploy_env_vars()가 각각을 정확한 env 계약으로 변환하는지다:
SMTP는 가이드 §11.4(SMTP_HOST/PORT/USER/PASS/FROM), 캠페인은 RESEND_API_KEY.
이 변환이 배포 앱이 자격증명을 받는 유일한 통로이기 때문.
"""
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.models.ps_mail_account import PsMailAccount
from app.project_settings.service import ProjectSettingsService
from app.project_settings.schemas import mask_secret, MailAccountResponse


class TestPsMailAccountModel:
    def test_fields(self):
        a = PsMailAccount(
            id=1, project_id=7, environment="dev", provider="smtp",
            smtp_host="smtp.resend.com", smtp_port=465, smtp_user="resend",
            smtp_pass="re_secret", smtp_from="no-reply@mail.minnanocare.jp",
        )
        assert a.smtp_host == "smtp.resend.com"
        assert a.smtp_port == 465
        assert a.smtp_user == "resend"
        assert a.smtp_from == "no-reply@mail.minnanocare.jp"

    def test_repr_has_project_id(self):
        a = PsMailAccount(id=1, project_id=7, provider="smtp")
        assert "7" in repr(a)


class TestMailSecretMasking:
    def test_mask_keeps_last_four(self):
        masked = mask_secret("re_abcd1234")
        assert masked is not None and masked.endswith("1234") and "re_abcd" not in masked

    def test_mask_none(self):
        assert mask_secret(None) is None

    def test_response_flags_presence(self):
        r = MailAccountResponse(
            project_id=1, environment="dev", provider="smtp",
            smtp_host="smtp.resend.com", has_smtp_pass=True, smtp_pass_masked="••••1234",
        )
        assert r.has_smtp_pass is True
        assert r.smtp_pass_masked == "••••1234"


def _svc_with(mail_account):
    """OAuth/결제는 비우고 메일만 주입한 ProjectSettingsService."""
    svc = ProjectSettingsService()
    svc.list_oauth_clients = AsyncMock(return_value=[])
    svc.get_payment_account = AsyncMock(return_value=None)
    svc.get_mail_account = AsyncMock(return_value=mail_account)
    svc.get_or_create_cron_secret = AsyncMock(return_value="test-cron")  # build_deploy_env_vars 신규 의존성
    svc.get_storage_account = AsyncMock(return_value=None)  # build_deploy_env_vars 신규 의존성
    return svc


class TestMailEnvInjection:
    @pytest.mark.asyncio
    async def test_injects_full_smtp_contract(self):
        svc = _svc_with(PsMailAccount(
            project_id=1, environment="dev", provider="smtp",
            smtp_host="smtp.resend.com", smtp_port=465, smtp_user="resend",
            smtp_pass="re_secret", smtp_from="no-reply@mail.minnanocare.jp",
        ))
        env = await svc.build_deploy_env_vars(MagicMock(), 1, "dev")
        assert env["SMTP_HOST"] == "smtp.resend.com"
        assert env["SMTP_PORT"] == "465"        # 문자열로 주입 (Coolify env는 문자열)
        assert env["SMTP_SECURE"] == "true"     # 465 → implicit TLS (Ticket #2165)
        assert env["SMTP_USER"] == "resend"
        assert env["SMTP_PASS"] == "re_secret"
        assert env["SMTP_FROM"] == "no-reply@mail.minnanocare.jp"

    @pytest.mark.asyncio
    async def test_smtp_secure_false_on_starttls_port(self):
        svc = _svc_with(PsMailAccount(
            project_id=1, environment="dev", provider="smtp",
            smtp_host="smtp.example.com", smtp_port=587, smtp_user="u",
            smtp_pass="p", smtp_from="x@y.com",
        ))
        env = await svc.build_deploy_env_vars(MagicMock(), 1, "dev")
        assert env["SMTP_PORT"] == "587"
        assert env["SMTP_SECURE"] == "false"    # 587 → STARTTLS, not implicit TLS

    @pytest.mark.asyncio
    async def test_omitted_when_no_mail_account(self):
        svc = _svc_with(None)
        env = await svc.build_deploy_env_vars(MagicMock(), 1, "dev")
        assert "SMTP_HOST" not in env  # 미설정 → 생략(앱은 graceful-disable)

    @pytest.mark.asyncio
    async def test_omitted_when_host_missing(self):
        # host 없이 from만 있는 불완전 행 → 주입하지 않음
        svc = _svc_with(PsMailAccount(
            project_id=1, environment="dev", provider="smtp",
            smtp_from="x@y.com",
        ))
        env = await svc.build_deploy_env_vars(MagicMock(), 1, "dev")
        assert "SMTP_HOST" not in env
        assert "SMTP_FROM" not in env


class TestCampaignApiKeyInjection:
    """캠페인(Broadcasts) REST API 키 — SMTP와 **독립**으로 주입돼야 한다."""

    @pytest.mark.asyncio
    async def test_injects_resend_api_key(self):
        svc = _svc_with(PsMailAccount(
            project_id=1, environment="dev", provider="smtp",
            smtp_host="smtp.resend.com", smtp_port=465, smtp_user="resend",
            smtp_pass="re_smtp", smtp_from="no-reply@mail.minnanocare.jp",
            resend_api_key="re_campaign",
        ))
        env = await svc.build_deploy_env_vars(MagicMock(), 1, "dev")
        assert env["RESEND_API_KEY"] == "re_campaign"
        assert env["SMTP_PASS"] == "re_smtp"   # 서로 다른 키여도 각자 제 자리로 간다

    @pytest.mark.asyncio
    async def test_injected_even_without_smtp_host(self):
        """⚠️ 이 테스트가 이 기능의 요점이다.

        어드민(#71)은 트랜잭션 메일을 보내지 않아 smtp_host가 비어 있다. 캠페인 키
        주입을 `if ma.smtp_host:` 블록 안에 두면 그런 앱은 키를 영원히 못 받는다.
        """
        svc = _svc_with(PsMailAccount(
            project_id=71, environment="rc", provider="smtp",
            resend_api_key="re_campaign_only",
        ))
        env = await svc.build_deploy_env_vars(MagicMock(), 71, "rc")
        assert env["RESEND_API_KEY"] == "re_campaign_only"
        assert "SMTP_HOST" not in env   # 트랜잭션 쪽은 여전히 생략

    @pytest.mark.asyncio
    async def test_omitted_when_unset(self):
        svc = _svc_with(PsMailAccount(
            project_id=1, environment="dev", provider="smtp",
            smtp_host="smtp.resend.com", smtp_port=465, smtp_pass="re_smtp",
        ))
        env = await svc.build_deploy_env_vars(MagicMock(), 1, "dev")
        assert "RESEND_API_KEY" not in env   # 미설정 → 앱은 캠페인 기능만 off

    @pytest.mark.asyncio
    async def test_omitted_when_no_row(self):
        svc = _svc_with(None)
        env = await svc.build_deploy_env_vars(MagicMock(), 1, "dev")
        assert "RESEND_API_KEY" not in env


class TestCampaignFromInjection:
    """캠페인 발신 주소(`CRM_MAIL_FROM`) — 키만으로는 못 보낸다(Resend REST 는 from 필수).

    ⚠️ 실측(2026-08-27): 어드민 #71 의 T2 가 `isCrmMailConfigured() = RESEND_API_KEY &&
    CRM_MAIL_FROM` 으로 구현됐는데 팩토리가 `CRM_MAIL_FROM` 을 주입하지 않아, 키가 있어도
    발송이 `mail_from_missing` 으로 죽는 상태였다.
    """

    @pytest.mark.asyncio
    async def test_uses_campaign_from_when_set(self):
        svc = _svc_with(PsMailAccount(
            project_id=71, environment="rc", provider="smtp",
            resend_api_key="re_campaign", campaign_from="news@mail.example.jp",
            smtp_from="no-reply@mail.example.jp",
        ))
        env = await svc.build_deploy_env_vars(MagicMock(), 71, "rc")
        assert env["CRM_MAIL_FROM"] == "news@mail.example.jp"   # 전용 값이 우선

    @pytest.mark.asyncio
    async def test_falls_back_to_smtp_from(self):
        """대개 같은 주소다 — 두 번 적게 하지 않는다."""
        svc = _svc_with(PsMailAccount(
            project_id=70, environment="dev", provider="smtp",
            smtp_host="smtp.resend.com", smtp_from="no-reply@mail.example.jp",
            resend_api_key="re_campaign",
        ))
        env = await svc.build_deploy_env_vars(MagicMock(), 70, "dev")
        assert env["CRM_MAIL_FROM"] == "no-reply@mail.example.jp"

    @pytest.mark.asyncio
    async def test_campaign_only_project_needs_no_smtp(self):
        """⚠️ 어드민(#71)은 트랜잭션 메일을 안 보내므로 smtp_host 가 비어 있다.

        그래도 캠페인 발신 주소는 나가야 한다 — 안 그러면 「캠페인을 쓰려고 SMTP 를
        채운다」는 앞뒤 안 맞는 절차가 된다.
        """
        svc = _svc_with(PsMailAccount(
            project_id=71, environment="rc", provider="smtp",
            resend_api_key="re_campaign", campaign_from="no-reply@mail.example.jp",
        ))
        env = await svc.build_deploy_env_vars(MagicMock(), 71, "rc")
        assert env["CRM_MAIL_FROM"] == "no-reply@mail.example.jp"
        assert "SMTP_HOST" not in env

    @pytest.mark.asyncio
    async def test_no_invented_default_when_both_missing(self):
        """주소를 지어내지 않는다 — 앱이 「미설정」으로 막는 게 맞는 동작이다."""
        svc = _svc_with(PsMailAccount(
            project_id=71, environment="rc", provider="smtp",
            resend_api_key="re_campaign",
        ))
        env = await svc.build_deploy_env_vars(MagicMock(), 71, "rc")
        assert env["RESEND_API_KEY"] == "re_campaign"
        assert "CRM_MAIL_FROM" not in env

    @pytest.mark.asyncio
    async def test_not_injected_without_campaign_key(self):
        """캠페인을 안 쓰는 앱(#70 트랜잭션 전용)에는 이 변수가 나가지 않는다."""
        svc = _svc_with(PsMailAccount(
            project_id=70, environment="prod", provider="smtp",
            smtp_host="smtp.resend.com", smtp_from="no-reply@mail.example.jp",
        ))
        env = await svc.build_deploy_env_vars(MagicMock(), 70, "prod")
        assert "CRM_MAIL_FROM" not in env
        assert env["SMTP_FROM"] == "no-reply@mail.example.jp"


class TestCrmFooterInjection:
    """CRM 안내메일 고정 푸터(`CRM_SENDER_ADDRESS` · `CRM_INQUIRY_CONTACT`).

    ⚠️ 실측(2026-08-30 dev, 어드민 #71): 앱은 `crmTemplate.ts::resolveCrmFooterConfig` 로
    두 env 를 읽는데 팩토리가 `CRM_MAIL_FROM` 하나만 주입해서, 템플릿 모달의 고정 푸터가
    「미설정 (환경변수 필요)」였고 실제 본문의 `送信者住所:` / `お問い合わせ:` 뒤가 **공란**인
    채로 발송됐다. 발신 사업자 주소는 특정상거래법 표기라 이건 법적 표기 누락이다.
    앱은 제 몫을 했고(미설정이어도 행은 남긴다) **값을 넣을 자리가 팩토리에 없던 것**이 원인이다.
    """

    @pytest.mark.asyncio
    async def test_both_injected_when_set(self):
        svc = _svc_with(PsMailAccount(
            project_id=71, environment="rc", provider="smtp",
            resend_api_key="re_campaign", campaign_from="news@mail.example.jp",
            campaign_sender_address="〒100-0001 東京都千代田区1-1",
            campaign_inquiry_contact="support@example.jp",
        ))
        env = await svc.build_deploy_env_vars(MagicMock(), 71, "rc")
        assert env["CRM_SENDER_ADDRESS"] == "〒100-0001 東京都千代田区1-1"
        assert env["CRM_INQUIRY_CONTACT"] == "support@example.jp"

    @pytest.mark.asyncio
    async def test_inquiry_contact_may_be_a_url(self):
        """앱이 문자열로 그대로 쓰므로 메일 주소든 URL 이든 손대지 않는다."""
        svc = _svc_with(PsMailAccount(
            project_id=71, environment="rc", provider="smtp",
            resend_api_key="re_campaign",
            campaign_inquiry_contact="https://example.jp/contact",
        ))
        env = await svc.build_deploy_env_vars(MagicMock(), 71, "rc")
        assert env["CRM_INQUIRY_CONTACT"] == "https://example.jp/contact"

    @pytest.mark.asyncio
    async def test_no_invented_default_when_missing(self):
        """🔴 기본값을 지어내지 않는다 — 사업자 주소는 **틀린 값이 빈 값보다 나쁘다**.

        미설정이면 env 를 아예 안 넣고, 앱이 「미설정」 행을 남겨 운영자가 알아채게 한다.
        """
        svc = _svc_with(PsMailAccount(
            project_id=71, environment="rc", provider="smtp",
            resend_api_key="re_campaign", campaign_from="news@mail.example.jp",
        ))
        env = await svc.build_deploy_env_vars(MagicMock(), 71, "rc")
        assert "CRM_SENDER_ADDRESS" not in env
        assert "CRM_INQUIRY_CONTACT" not in env
        assert env["CRM_MAIL_FROM"] == "news@mail.example.jp"   # 기존 동작은 그대로

    @pytest.mark.asyncio
    async def test_each_is_independent(self):
        """한쪽만 채운 상태가 정상이다 — 한쪽이 비었다고 다른 쪽까지 빠지면 안 된다."""
        svc = _svc_with(PsMailAccount(
            project_id=71, environment="rc", provider="smtp",
            resend_api_key="re_campaign",
            campaign_sender_address="〒100-0001 東京都千代田区1-1",
        ))
        env = await svc.build_deploy_env_vars(MagicMock(), 71, "rc")
        assert env["CRM_SENDER_ADDRESS"] == "〒100-0001 東京都千代田区1-1"
        assert "CRM_INQUIRY_CONTACT" not in env

    @pytest.mark.asyncio
    async def test_campaign_only_project_needs_no_smtp(self):
        """어드민(#71)은 smtp_host 가 비어 있다 — 그래도 푸터는 나가야 한다.

        `CRM_MAIL_FROM` 이 SMTP 블록 밖에 있는 것과 같은 이유다(그 회귀가 실제로 있었다).
        """
        svc = _svc_with(PsMailAccount(
            project_id=71, environment="rc", provider="smtp",
            resend_api_key="re_campaign",
            campaign_sender_address="〒100-0001 東京都千代田区1-1",
            campaign_inquiry_contact="support@example.jp",
        ))
        env = await svc.build_deploy_env_vars(MagicMock(), 71, "rc")
        assert env["CRM_SENDER_ADDRESS"] == "〒100-0001 東京都千代田区1-1"
        assert env["CRM_INQUIRY_CONTACT"] == "support@example.jp"
        assert "SMTP_HOST" not in env

    @pytest.mark.asyncio
    async def test_not_injected_without_campaign_key(self):
        """푸터는 캠페인 메일에만 붙는다 — 트랜잭션 전용 앱(#70)에는 나갈 이유가 없다.

        `CRM_MAIL_FROM` 과 같은 블록·같은 게이트다.
        """
        svc = _svc_with(PsMailAccount(
            project_id=70, environment="prod", provider="smtp",
            smtp_host="smtp.resend.com", smtp_from="no-reply@mail.example.jp",
            campaign_sender_address="〒100-0001 東京都千代田区1-1",
            campaign_inquiry_contact="support@example.jp",
        ))
        env = await svc.build_deploy_env_vars(MagicMock(), 70, "prod")
        assert "CRM_SENDER_ADDRESS" not in env
        assert "CRM_INQUIRY_CONTACT" not in env


class TestCrmFooterPersistence:
    """저장 규약: 비밀이 아니므로 **빈 문자열 = 명시적 클리어**(「미설정」으로 되돌리기)."""

    async def _upsert(self, existing, data):
        from app.project_settings.schemas import MailAccountUpdate
        svc = ProjectSettingsService()
        svc.get_mail_account = AsyncMock(return_value=existing)
        svc.log_audit = AsyncMock()
        db = AsyncMock()
        db.add = MagicMock()
        return await svc.upsert_mail_account(db, 71, "rc", MailAccountUpdate(**data))

    @pytest.mark.asyncio
    async def test_saves_values(self):
        a = PsMailAccount(project_id=71, environment="rc", provider="smtp")
        await self._upsert(a, {
            "campaign_sender_address": "〒100-0001 東京都千代田区1-1",
            "campaign_inquiry_contact": "https://example.jp/contact",
        })
        assert a.campaign_sender_address == "〒100-0001 東京都千代田区1-1"
        assert a.campaign_inquiry_contact == "https://example.jp/contact"

    @pytest.mark.asyncio
    async def test_blank_clears(self):
        """티켓 검증 항목: 「값을 비우고 저장하면 종전과 같이 미설정으로 돌아간다」."""
        a = PsMailAccount(project_id=71, environment="rc", provider="smtp",
                          campaign_sender_address="old", campaign_inquiry_contact="old")
        await self._upsert(a, {"campaign_sender_address": "", "campaign_inquiry_contact": ""})
        assert a.campaign_sender_address is None
        assert a.campaign_inquiry_contact is None

    @pytest.mark.asyncio
    async def test_omitted_field_is_untouched(self):
        """None = '변경 없음'. SMTP 폼 저장이 푸터를 지우면 안 된다."""
        a = PsMailAccount(project_id=71, environment="rc", provider="smtp",
                          campaign_sender_address="kept", campaign_inquiry_contact="kept")
        await self._upsert(a, {"smtp_host": "smtp.resend.com"})
        assert a.campaign_sender_address == "kept"
        assert a.campaign_inquiry_contact == "kept"

    @pytest.mark.asyncio
    async def test_footer_save_does_not_clear_campaign_from(self):
        """`CRM_MAIL_FROM` 의 기존 동작을 바꾸지 않는다."""
        a = PsMailAccount(project_id=71, environment="rc", provider="smtp",
                          campaign_from="news@mail.example.jp")
        await self._upsert(a, {"campaign_sender_address": "〒100-0001"})
        assert a.campaign_from == "news@mail.example.jp"


class TestCampaignKeyPersistence:
    """secret 계열 규약: 빈 값은 기존 키를 지우지 않는다(마스킹 표시 그대로 저장 눌러도 안전)."""

    async def _upsert(self, existing, data):
        from app.project_settings.schemas import MailAccountUpdate
        svc = ProjectSettingsService()
        svc.get_mail_account = AsyncMock(return_value=existing)
        svc.log_audit = AsyncMock()
        db = AsyncMock()
        db.add = MagicMock()
        return await svc.upsert_mail_account(db, 71, "rc", MailAccountUpdate(**data))

    @pytest.mark.asyncio
    async def test_saves_new_key(self):
        a = PsMailAccount(project_id=71, environment="rc", provider="smtp")
        await self._upsert(a, {"resend_api_key": "re_new"})
        assert a.resend_api_key == "re_new"

    @pytest.mark.asyncio
    async def test_blank_keeps_existing(self):
        a = PsMailAccount(project_id=71, environment="rc", provider="smtp",
                          resend_api_key="re_kept")
        await self._upsert(a, {"resend_api_key": ""})
        assert a.resend_api_key == "re_kept"

    @pytest.mark.asyncio
    async def test_campaign_save_does_not_clear_smtp(self):
        """캠페인 폼은 SMTP 필드를 보내지 않는다 — None은 '변경 없음'이어야 한다."""
        a = PsMailAccount(project_id=70, environment="dev", provider="smtp",
                          smtp_host="smtp.resend.com", smtp_pass="re_smtp")
        await self._upsert(a, {"resend_api_key": "re_campaign"})
        assert a.smtp_host == "smtp.resend.com"
        assert a.smtp_pass == "re_smtp"


class TestCampaignKeyMasking:
    def test_response_flags_presence(self):
        r = MailAccountResponse(
            project_id=71, environment="rc", provider="smtp",
            has_resend_api_key=True, resend_api_key_masked="••••9abc",
        )
        assert r.has_resend_api_key is True
        assert r.resend_api_key_masked.endswith("9abc")

    def test_default_absent(self):
        r = MailAccountResponse(project_id=71, environment="rc", provider="smtp")
        assert r.has_resend_api_key is False
        assert r.resend_api_key_masked is None

    def test_response_builder_carries_campaign_key(self):
        """⚠️ 위 두 테스트는 응답 **모델**만 본다 — 변환 함수 `_mail_response()` 는 안 지난다.

        그 글루가 빠지면 배지가 영구히 「미설정」으로 떠서 운영자가 이미 저장된 키를
        또 넣는다. 고장이 조용하므로 변환을 직접 태운다. (PR #249 리뷰 N1)
        """
        from app.api.project_settings import _mail_response
        # status를 명시하는 이유: 컬럼의 default="active"는 DB insert 시점에 적용되므로
        # 저장하지 않은 객체는 None이다(실제 row는 항상 값을 갖는다).
        r = _mail_response(PsMailAccount(
            project_id=71, environment="rc", provider="smtp",
            resend_api_key="re_abcd1234", campaign_from="no-reply@mail.example.jp",
            status="active",
        ))
        assert r.has_resend_api_key is True
        assert r.resend_api_key_masked.endswith("1234")
        assert "re_abcd" not in r.resend_api_key_masked   # 평문이 새지 않는다
        # 발신 주소는 비밀이 아니라 평문으로 실린다 — 이게 빠지면 화면 입력칸이 늘 비어 보여서
        # 이미 저장된 주소를 사람이 또 넣게 된다(키 배지와 같은 종류의 조용한 고장).
        assert r.campaign_from == "no-reply@mail.example.jp"

    def test_response_builder_carries_footer_values(self):
        """푸터 두 값도 `_mail_response()` 를 통과해야 한다.

        ⚠️ 이 글루가 빠지면 화면 입력칸이 **늘 비어 보이고**, 저장부가 그 칸을 항상
        전송하므로 다음 저장에서 **이미 저장된 법적 표기가 조용히 지워진다**.
        (발신 주소 배지와 같은 종류의 조용한 고장이라 변환을 직접 태운다.)
        """
        from app.api.project_settings import _mail_response
        r = _mail_response(PsMailAccount(
            project_id=71, environment="rc", provider="smtp",
            campaign_sender_address="〒100-0001 東京都千代田区1-1",
            campaign_inquiry_contact="https://example.jp/contact",
            status="active",
        ))
        assert r.campaign_sender_address == "〒100-0001 東京都千代田区1-1"
        assert r.campaign_inquiry_contact == "https://example.jp/contact"


class TestMailAuditPayload:
    """감사 로그는 **어느 필드가** 바뀌었는지 남긴다 — 값은 남기지 않는다. (PR #249 리뷰 N3)"""

    async def _upsert_capture(self, existing, data):
        from app.project_settings.schemas import MailAccountUpdate
        svc = ProjectSettingsService()
        svc.get_mail_account = AsyncMock(return_value=existing)
        svc.log_audit = AsyncMock()
        db = AsyncMock()
        db.add = MagicMock()
        await svc.upsert_mail_account(db, 71, "rc", MailAccountUpdate(**data))
        return svc.log_audit.await_args.kwargs["payload"]

    @pytest.mark.asyncio
    async def test_campaign_only_save_is_distinguishable(self):
        a = PsMailAccount(project_id=71, environment="rc", provider="smtp")
        payload = await self._upsert_capture(a, {"resend_api_key": "re_new"})
        assert payload["changed"] == ["resend_api_key"]

    @pytest.mark.asyncio
    async def test_secret_value_never_logged(self):
        a = PsMailAccount(project_id=71, environment="rc", provider="smtp")
        payload = await self._upsert_capture(a, {"resend_api_key": "re_topsecret"})
        assert "re_topsecret" not in repr(payload)

    @pytest.mark.asyncio
    async def test_campaign_from_change_is_recorded(self):
        """발신 주소 변경도 감사에 남아야 한다.

        ⚠️ 기존 감사 테스트가 `resend_api_key` 저장만 봐서, 발신 주소가 `changed` 에서
        빠져도 아무도 몰랐다(변이: `changed.append("campaign_from")` 제거 → 전부 green).
        탭에 저장 폼이 둘인 이상 「무엇이 바뀌었나」의 절반이 비면 감사가 절반만 산다.
        """
        a = PsMailAccount(project_id=71, environment="rc", provider="smtp")
        payload = await self._upsert_capture(a, {"campaign_from": "news@mail.example.jp"})
        assert "campaign_from" in payload["changed"]

    @pytest.mark.asyncio
    async def test_footer_changes_are_recorded(self):
        """푸터 두 값의 변경도 감사에 남아야 한다.

        발신 사업자 주소는 법적 표기라 「누가 언제 무엇을 바꿨나」가 특히 필요하다.
        (변이 검사: `changed.append("campaign_sender_address")` 제거 → 이 테스트만 빨개진다.)
        """
        a = PsMailAccount(project_id=71, environment="rc", provider="smtp")
        payload = await self._upsert_capture(a, {
            "campaign_sender_address": "〒100-0001 東京都千代田区1-1",
            "campaign_inquiry_contact": "support@example.jp",
        })
        assert "campaign_sender_address" in payload["changed"]
        assert "campaign_inquiry_contact" in payload["changed"]

    @pytest.mark.asyncio
    async def test_blank_secret_is_not_reported_as_changed(self):
        a = PsMailAccount(project_id=71, environment="rc", provider="smtp",
                          resend_api_key="re_kept")
        payload = await self._upsert_capture(a, {"resend_api_key": ""})
        assert "resend_api_key" not in payload["changed"]


class TestMailColumnMigrations:
    """⚠️ `_COLUMN_MIGRATIONS` 항목이 빠지면 조용히 배포 전체가 망가진다.

    `_ensure_columns` 는 실패를 WARNING 으로 삼키고 기동을 계속하는데, 모델은 이미 컬럼을
    선언한 뒤라 `select(PsMailAccount)` 가 1054 로 던진다. 그 호출이 `build_deploy_env_vars`
    한가운데 있고 구간별 try 가 없어서 빌더가 통째로 중단되고, `build_settings_env_vars` 가
    fail-open 으로 `{}` 를 준다 — 그 배포는 메일만이 아니라 **OAuth·Stripe·S3·CRON_SECRET
    까지 전부 빠진 채** 나간다. 로그는 WARNING 두 줄뿐이다.

    PR #249·#251 리뷰가 두 번 연속 「지워도 green」이라고 지적한 자리라 여기서 못박는다.
    """

    def _migrated_columns(self):
        from app.models.database import _COLUMN_MIGRATIONS
        return {col for table, col, _ddl in _COLUMN_MIGRATIONS if table == "ps_mail_accounts"}

    def test_campaign_columns_are_migrated(self):
        cols = self._migrated_columns()
        assert "resend_api_key" in cols   # PR #249
        assert "campaign_from" in cols    # PR #251
        assert "campaign_sender_address" in cols    # #3806
        assert "campaign_inquiry_contact" in cols   # #3806

    def test_every_new_model_column_has_a_migration(self):
        """원 CREATE 에 없던 컬럼은 전부 마이그레이션에 있어야 한다.

        위 테스트는 이름 2개를 고정할 뿐이라 **다음에 추가되는 컬럼**은 또 무방비다.
        `_BASELINE` 은 최초 릴리스 시점의 컬럼 집합이고, 그 뒤 모델에 붙은 것은
        기존 DB 에 자동으로 생기지 않으므로 반드시 마이그레이션이 필요하다.
        """
        from app.models.ps_mail_account import PsMailAccount
        _BASELINE = {
            "id", "project_id", "environment", "provider",
            "smtp_host", "smtp_port", "smtp_user", "smtp_pass", "smtp_from",
            "status", "created_time", "updated_time",
        }
        declared = {c.name for c in PsMailAccount.__table__.columns}
        added = declared - _BASELINE
        missing = added - self._migrated_columns()
        assert not missing, (
            f"ps_mail_accounts 에 추가된 컬럼 {sorted(missing)} 이(가) "
            f"app/models/database.py 의 _COLUMN_MIGRATIONS 에 없다. "
            f"기존 DB 에는 컬럼이 안 생기고, 그 배포는 메일뿐 아니라 "
            f"OAuth·Stripe·S3·CRON_SECRET 까지 전부 빠진 채 나간다."
        )


class TestCrmFooterSettingsScreen:
    """설정 화면 배선 — 입력칸이 없거나 id 가 어긋나면 이 기능은 **넣을 자리가 없다**.

    ⚠️ 이 티켓의 원인이 정확히 「값을 넣을 자리가 팩토리에 없었다」이므로 화면 쪽도 못박는다.
    JS 는 파일 단위로 파싱되지만 `getElementById(...)` 가 null 이면 그 **핸들러만** 죽는다 —
    저장을 눌러도 아무 일이 안 일어나고 오류도 안 뜬다. `test_template_js_syntax.py` 는
    문법만 보므로 id 어긋남은 못 잡는다.
    """

    def _html(self):
        from pathlib import Path
        return (Path(__file__).resolve().parent.parent
                / "app" / "templates" / "project_settings.html").read_text(encoding="utf-8")

    def test_inputs_exist(self):
        html = self._html()
        assert 'id="mail-campaign-sender-address"' in html
        assert 'id="mail-campaign-inquiry-contact"' in html

    def test_values_are_backfilled_on_load(self):
        """되채우지 않으면 다음 저장이 이미 저장된 값을 지운다(저장부가 항상 전송한다)."""
        html = self._html()
        assert "m.campaign_sender_address" in html
        assert "m.campaign_inquiry_contact" in html

    def test_values_are_sent_on_save(self):
        html = self._html()
        assert "campaign_sender_address: senderAddress" in html
        assert "campaign_inquiry_contact: inquiryContact" in html

    def test_empty_guard_counts_the_footer_fields(self):
        """⚠️ 캠페인 폼의 「전부 비었으면 저장 안 함」 가드에 푸터 두 칸이 들어가야 한다.

        빠지면 발신 주소를 ① SMTP From 폴백으로 쓰는 프로젝트(캠페인 From 칸이 빈 채로
        정상)가 **푸터만 저장할 길이 없다** — 저장을 눌러도 토스트만 뜨고 끝난다.
        """
        html = self._html()
        assert "if (!key && !from && !senderAddress && !inquiryContact)" in html

    def test_redeploy_notice_is_present(self):
        """env 는 배포 시점에 박힌다 — 안 적으면 「넣었는데 왜 그대로냐」가 반복된다."""
        html = self._html()
        assert "재배포해야 앱에 반영됩니다" in html

