"""project_settings 모듈.

dev-factory의 기존 프로젝트에 결제(Stripe)/인증(OAuth) secret·config를 관리하는
운영 기능. jang2su-hub를 참고하되, 허브를 폐기하지 않고 dev-factory 컨벤션에 맞춰
새로 개발한 격리 모듈이다.

service-direct-call 모델: 여기에는 secret/config만 저장하고, 런타임
(checkout/sign-in/webhook)은 배포된 서비스가 직접 처리한다. dev-factory에는
런타임 endpoint가 없다.
"""

from .service import project_settings_service

__all__ = ["project_settings_service"]
