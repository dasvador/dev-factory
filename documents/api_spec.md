# API 카탈로그 API 명세

## Base URL
`/api/api-catalog`

---

## 엔드포인트 목록

### GET /
**API 카탈로그 목록 조회**

| 파라미터 | 타입 | 필수 | 설명 |
|---------|------|------|------|
| `is_active` | boolean | 선택 | 활성화 여부 필터 |
| `search` | string | 선택 | 서비스명 부분 검색 (대소문자 무시) |

**Response** `200 OK`
```json
[
  {
    "id": 1,
    "service_name": "OpenAI",
    "description": "OpenAI GPT API",
    "base_url": "https://api.openai.com",
    "auth_type": "bearer",
    "docs_url": "https://platform.openai.com/docs",
    "headers_template": null,
    "has_api_key": true,
    "is_active": true,
    "usage_count": 42,
    "created_time": "2026-01-01T00:00:00",
    "updated_time": "2026-01-01T00:00:00"
  }
]
```

---

### GET /usage-stats
**API 카탈로그 사용 통계 조회**

| 파라미터 | 타입 | 필수 | 설명 |
|---------|------|------|------|
| `catalog_id` | integer | 선택 | 특정 카탈로그 필터. 미지정 시 전체 조회 |

**Response** `200 OK`
```json
[
  {
    "catalog_id": 1,
    "service_name": "OpenAI",
    "total_usage": 42,
    "last_used_at": "2026-03-31T12:00:00",
    "project_usage": [
      {"project_id": 1, "project_name": "My Project", "count": 30},
      {"project_id": 2, "project_name": "Another Project", "count": 12}
    ]
  }
]
```

---

### GET /{catalog_id}
**API 카탈로그 상세 조회**

**Response** `200 OK` — `ApiCatalogResponse` (usage_count 포함)

**Errors**
- `404` — 카탈로그를 찾을 수 없음

---

### GET /{catalog_id}/key
**공통 API 키 조회 (마스킹)**

일반 인증 타입의 경우 api_key만 반환하며, `auth_type`이 `oauth`인 경우 client_id와 client_secret도 함께 반환한다.

**Response** `200 OK` — 일반 인증 타입
```json
{"api_key": "sk-abc...", "masked_key": "sk-proj-1...xYZA"}
```

**Response** `200 OK` — OAuth 타입 (`auth_type == "oauth"`)
```json
{
  "api_key": null,
  "masked_key": null,
  "client_id": "my-client-id",
  "masked_client_id": "my-clie...d",
  "client_secret": "my-client-secret",
  "masked_client_secret": "my-clie...ret"
}
```

**Errors**
- `404` — 카탈로그를 찾을 수 없음

---

### GET /project-keys/{project_id}
**프로젝트에 저장된 API 키 목록 조회**

OAuth 자격증명이 있는 카탈로그는 객체 형태로, 일반 API 키는 문자열로 반환한다.

**Response** `200 OK`
```json
{
  "1": "sk-key-for-catalog-1",
  "3": {
    "api_key": null,
    "client_id": "my-client-id",
    "client_secret": "my-client-secret"
  }
}
```
- 키값이 문자열: 일반 API 키
- 키값이 객체: OAuth 자격증명 (`client_id`, `client_secret`, `api_key` 포함)

---

### PUT /project-keys/{project_id}
**프로젝트별 API 키 일괄 저장**

**Request Body**
```json
{
  "keys": {
    "1": "sk-new-key",
    "3": {
      "client_id": "my-client-id",
      "client_secret": "my-client-secret"
    },
    "5": ""
  }
}
```
- 문자열 값: 일반 API 키 저장
- 객체 값: OAuth 자격증명 저장 (`api_key`, `client_id`, `client_secret` 필드 지원)
- 빈 문자열 또는 모든 필드가 빈 객체: 해당 프로젝트 키 삭제
- 저장 완료 후 WAITING 상태 티켓의 차단 해제 여부를 자동으로 점검 (Autopilot)

**Response** `200 OK`
```json
{"message": "프로젝트 API 키가 저장되었습니다"}
```

---

### POST /
**API 카탈로그 등록**

**Request Body**
```json
{
  "service_name": "Stripe",
  "description": "결제 서비스",
  "base_url": "https://api.stripe.com",
  "api_key": "sk-stripe-key",
  "client_id": null,
  "client_secret": null,
  "auth_type": "bearer",
  "docs_url": "https://stripe.com/docs",
  "headers_template": null,
  "is_active": true
}
```
- `auth_type` 허용 값: `bearer`, `api_key`, `basic`, `custom`, `oauth`
- OAuth 서비스는 `auth_type: "oauth"`로 설정하고 `client_id`, `client_secret`에 자격증명 입력

**Response** `200 OK` — `ApiCatalogResponse` (usage_count=0)

**Errors**
- `409` — 동일한 서비스명이 이미 존재함
- `500` — DB 오류

---

### PUT /{catalog_id}
**API 카탈로그 수정**

**Request Body** — 수정할 필드만 포함 (Partial Update). `client_id`, `client_secret` 필드도 수정 가능.

**Response** `200 OK` — `ApiCatalogResponse`

**Errors**
- `404` — 카탈로그를 찾을 수 없음
- `409` — 변경하려는 서비스명이 이미 존재함
- `500` — DB 오류

---

### DELETE /{catalog_id}
**API 카탈로그 삭제**

- 관련 프로젝트 키(`project_api_keys`) 함께 삭제
- 관련 사용 로그(`api_catalog_usage_logs`) 함께 삭제

**Response** `200 OK`
```json
{"message": "API 카탈로그 'OpenAI'이(가) 삭제되었습니다"}
```

**Errors**
- `404` — 카탈로그를 찾을 수 없음

---

### POST /{catalog_id}/duplicate
**API 카탈로그 복제**

- 이름은 `{원본명} (복사)` 형식으로 자동 생성 (중복 시 숫자 suffix 추가)
- 복제본은 비활성화(`is_active=false`) 상태로 생성
- `client_id`, `client_secret`을 포함한 모든 자격증명이 복제됨
- 사용 로그는 복제하지 않음 (usage_count=0)

**Response** `200 OK` — `ApiCatalogResponse`

**Errors**
- `404` — 원본 카탈로그를 찾을 수 없음


---

# 어드민 API 명세

## Base URL
`/api/admin`

---

### GET /uptime
**서버 가동 시간 조회**

서버가 시작된 이후 경과한 시간(가동 시간)을 반환한다. 대시보드에서 서버 상태 확인 용도로 사용된다.

**Response** `200 OK` — `ServerUptimeResponse`
```json
{
  "uptime_seconds": 3661.5,
  "uptime_formatted": "1시간 1분 1초",
  "started_at": "2026-04-02T10:00:00+09:00"
}
```

| 필드 | 타입 | 설명 |
|------|------|------|
| `uptime_seconds` | float | 서버 가동 시간 (초 단위) |
| `uptime_formatted` | string | 사람이 읽기 쉬운 형식 (예: `1일 2시간 3분 4초`) |
| `started_at` | string \| null | 서버 시작 시각 (KST ISO 8601). 시작 시각을 알 수 없으면 `null` |
