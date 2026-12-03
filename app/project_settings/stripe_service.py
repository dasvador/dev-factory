"""Stripe API 연동 (project_settings).

프로젝트별로 저장된 secret_key로 Stripe Product/Price를 생성한다. Single Account
모델이라 acct_/Connect 파라미터는 쓰지 않는다. stripe SDK는 동기이므로
`asyncio.to_thread`로 감싸 이벤트 루프를 막지 않는다. 프로젝트마다 secret_key가
다를 수 있으므로 모듈 전역 `stripe.api_key` 대신 `StripeClient(api_key=...)`를 쓴다.
"""
import asyncio
import logging
from typing import Optional

import stripe

logger = logging.getLogger(__name__)


class StripeService:
    """Stripe = 상품/가격의 단일 출처(source of truth). 우리는 생성/삭제하지 않고
    조회만 한다. 상품은 Stripe 대시보드에서 관리하고, 우리 DB엔 price 참조만 저장."""

    async def _run(self, fn):
        try:
            return await asyncio.to_thread(fn)
        except stripe.StripeError as e:  # type: ignore[attr-defined]
            msg = getattr(e, "user_message", None) or str(e)
            raise RuntimeError(f"Stripe API 오류: {msg}") from e

    async def verify_key(self, secret_key: str) -> dict:
        """sk로 balance 조회 → 키 유효성 검증 (account id 불필요).
        livemode로 live/test 키 구분."""
        def _do():
            client = stripe.StripeClient(secret_key)
            bal = client.balance.retrieve()
            available = [
                {"amount": a.amount, "currency": a.currency}
                for a in (getattr(bal, "available", None) or [])
            ]
            return {"livemode": bool(getattr(bal, "livemode", False)), "available": available}
        return await self._run(_do)

    async def create_test_checkout(
        self, secret_key: str, mode: str, currency: str, amount: int,
        success_url: str, cancel_url: str, price_id: Optional[str] = None,
        interval: str = "month",
    ) -> dict:
        """테스트 checkout 세션 생성. mode='payment'(단건) 또는 'subscription'(정기).
        price_id가 있으면 그걸로(모드에 맞는 가격이어야 함), 없으면 ad-hoc price_data.
        subscription ad-hoc은 recurring interval을 붙인다."""
        def _do():
            client = stripe.StripeClient(secret_key)
            if price_id:
                line_items = [{"price": price_id, "quantity": 1}]
            else:
                price_data = {
                    "currency": currency,
                    "product_data": {"name": "[연동 테스트] " + ("구독" if mode == "subscription" else "checkout")},
                    "unit_amount": amount,
                }
                if mode == "subscription":
                    price_data["recurring"] = {"interval": interval}
                line_items = [{"price_data": price_data, "quantity": 1}]
            session = client.checkout.sessions.create(params={
                "mode": mode,
                "line_items": line_items,
                "success_url": success_url,
                "cancel_url": cancel_url,
            })
            return {"id": session.id, "url": session.url}
        return await self._run(_do)

    async def list_products(self, secret_key: str, limit: int = 100) -> list:
        """활성 Stripe 상품 + 각 상품의 활성 가격 목록(라이브). import picker용."""
        def _do():
            client = stripe.StripeClient(secret_key)
            products = client.products.list(params={"active": True, "limit": limit}).data
            out = []
            for p in products:
                prices = client.prices.list(params={"product": p.id, "active": True, "limit": 20}).data
                out.append({
                    "id": p.id,
                    "name": p.name,
                    "prices": [{
                        "id": pr.id,
                        "amount": pr.unit_amount,
                        "currency": pr.currency,
                        "interval": (pr.recurring.interval if getattr(pr, "recurring", None) else "one_time"),
                    } for pr in prices],
                })
            return out
        return await self._run(_do)

    async def retrieve_price(self, secret_key: str, price_id: str) -> dict:
        """price_id로 가격+상품 조회 → import 시 스냅샷 확보(서버측 재검증)."""
        def _do():
            client = stripe.StripeClient(secret_key)
            price = client.prices.retrieve(price_id, params={"expand": ["product"]})
            prod = price.product
            product_id = prod.id if hasattr(prod, "id") else prod
            return {
                "product_id": product_id,
                "name": getattr(prod, "name", None) if hasattr(prod, "id") else None,
                "price_id": price.id,
                "amount": price.unit_amount,
                "currency": price.currency,
                "interval": (price.recurring.interval if getattr(price, "recurring", None) else "one_time"),
            }
        return await self._run(_do)

    async def create_refund(self, secret_key: str, payment_intent: str) -> dict:
        """주어진 PaymentIntent를 환불 → refund 권한/키 검증."""
        def _do():
            client = stripe.StripeClient(secret_key)
            refund = client.refunds.create(params={"payment_intent": payment_intent})
            return {"id": refund.id, "status": refund.status, "amount": refund.amount}
        return await self._run(_do)


stripe_service = StripeService()
