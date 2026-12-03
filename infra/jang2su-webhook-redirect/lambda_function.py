"""
jang2su-webhook-redirect
========================

공통 inbound webhook 게이트웨이. VPN-only(인바운드 차단)인 dev/rc 배포 앱이
직접 받을 수 없는 server-to-server webhook(Stripe / LINE 메시징 / 기타 PG 콜백)을,
공개에서 받아 VPC NAT egress로 내부 앱에 그대로 relay 한다.

설계 원칙 (스마타베 store-webhook-redirect 차용):
  1. STATELESS — 라우팅 테이블 없음. 등록 path의 segment로 target URL을 조립.
  2. RAW RELAY — 서명검증/멱등/의미처리 일절 안 함. 원본 body + 헤더를 그대로 넘기고
     검증은 forward 대상 앱이 수행(Stripe=stripe-signature, LINE=X-Line-Signature).
     그래서 람다는 provider별 로직을 알 필요가 없다.
  3. provider 추가 = PROVIDER_PATHS 한 줄 + 재배포.

경로 스키마:
    /{provider}/{subdomain}/{env}
      예) /stripe/minnanocare/rc   /line/minnanocare/dev

  → target = https://{subdomain}.{env}.jan2s.ai{PROVIDER_PATHS[provider]}

prod(real)은 공개(`{name}.apps.jan2s.ai`)라 Stripe/LINE이 직접 닿으므로 프록시 대상 아님
(ALLOWED_ENVS에서 제외 → 들어오면 404).

진입점(Lambda Function URL / ALB target group) 양쪽 이벤트 포맷을 모두 처리한다.
"""

import base64
import json
import re

import urllib3

# provider → 내부 앱의 webhook 경로. 새 provider는 여기 한 줄 추가.
PROVIDER_PATHS = {
    "stripe": "/api/billing/webhook",   # 레거시(이미 배포된 minnanocare 등)
    "line": "/api/line/webhook",        # LINE Messaging API
}

# 프록시 경유 허용 환경. prod은 공개라 직접 수신 → 제외.
ALLOWED_ENVS = {"dev", "rc"}

# subdomain SSRF 가드: 공개 path의 segment를 호스트에 끼워넣으므로 엄격 제한.
_SUBDOMAIN_RE = re.compile(r"^[a-z0-9-]{1,63}$")

# 내부 앱 응답 대기. 람다 timeout은 이보다 크게(예: 10s) 설정할 것.
_UPSTREAM_TIMEOUT = 8.0

# 중계 시 제거할 hop-by-hop / 재계산 대상 헤더.
_STRIP_HEADERS = {"host", "content-length"}

_http = urllib3.PoolManager()


def _parse_request(event):
    """Function URL(payload v2.0) / ALB 이벤트를 (method, path, headers, body_bytes)로 정규화."""
    # path
    path = event.get("rawPath") or event.get("path") or ""

    # method
    method = (
        event.get("requestContext", {}).get("http", {}).get("method")  # Function URL v2
        or event.get("httpMethod")                                     # ALB
        or "POST"
    ).upper()

    # headers (양 포맷 모두 단일값 dict, 키는 소문자)
    headers = {k.lower(): v for k, v in (event.get("headers") or {}).items()}

    # body
    raw = event.get("body") or ""
    if event.get("isBase64Encoded"):
        body_bytes = base64.b64decode(raw)
    else:
        body_bytes = raw.encode("utf-8") if isinstance(raw, str) else (raw or b"")

    return method, path, headers, body_bytes


def _resp(status, message=None):
    body = json.dumps({"error": message}) if message else ""
    return {
        "statusCode": status,
        "headers": {"content-type": "application/json"},
        "body": body,
        "isBase64Encoded": False,
    }


def lambda_handler(event, context):
    method, path, headers, body_bytes = _parse_request(event)

    # path = /{provider}/{subdomain}/{env}
    parts = [p for p in path.strip("/").split("/") if p]
    if len(parts) != 3:
        return _resp(404, "bad path")
    provider, subdomain, env = parts[0].lower(), parts[1].lower(), parts[2].lower()

    if provider not in PROVIDER_PATHS:
        return _resp(404, "unknown provider")
    if env not in ALLOWED_ENVS:
        return _resp(404, "env not proxied")
    if not _SUBDOMAIN_RE.match(subdomain):
        return _resp(404, "bad subdomain")

    target_url = f"https://{subdomain}.{env}.jan2s.ai{PROVIDER_PATHS[provider]}"

    # 원본 헤더 그대로(서명 헤더 포함), 단 Host/Content-Length 제외 → urllib3가 재계산.
    forward_headers = {k: v for k, v in headers.items() if k not in _STRIP_HEADERS}

    # 시크릿/본문은 로깅하지 않음. 라우팅 메타만.
    print(f"[redirect] {provider}/{subdomain}/{env} -> {target_url}")

    try:
        upstream = _http.request(
            method,
            target_url,
            body=body_bytes,
            headers=forward_headers,
            timeout=urllib3.Timeout(connect=3.0, read=_UPSTREAM_TIMEOUT),
            retries=False,  # webhook은 provider가 재전송 책임. 프록시 중복 전송 금지.
        )
    except Exception as e:
        # 내부 앱 도달 실패 → 502. provider가 재시도하도록.
        print(f"[redirect][error] {target_url}: {e}")
        return _resp(502, "upstream unreachable")

    # 앱의 실제 status/body를 그대로 반환 → provider가 성공/실패(재시도)를 정확히 판단.
    return {
        "statusCode": upstream.status,
        "headers": {"content-type": upstream.headers.get("content-type", "application/json")},
        "body": upstream.data.decode("utf-8", errors="ignore"),
        "isBase64Encoded": False,
    }
