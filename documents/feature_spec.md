# API 카탈로그 기능 명세

## 개요

API 카탈로그는 외부 연동 API 서비스를 중앙에서 관리하는 기능이다. 티켓 실행 시 AI가 필요한 API 서비스와 키를 참조하며, 프로젝트별로 다른 키를 등록할 수 있다. Bearer 토큰, API 키 방식 외에 OAuth (client_id + client_secret) 인증 방식도 지원한다.

---

## 주요 기능

### 1. 카탈로그 관리 (CRUD)

- 서비스명, 설명, Base URL, 인증 방식(`auth_type`), 문서 URL(`docs_url`), 헤더 템플릿(`headers_template`), 공통 API 키를 등록·수정·삭제할 수 있다.
- **OAuth 자격증명 지원**: `auth_type`을 `oauth`로 설정하면 `client_id`와 `client_secret`을 등록·수정할 수 있다.
- **인증 방식 (`auth_type`) 허용 값**: `bearer`, `api_key`, `basic`, `custom`, `oauth`
- **서비스명 중복 방지**: 등록 및 수정 시 대소문자를 무시하고 동일한 서비스명이 있으면 `409 Conflict` 반환.
- **삭제 시 연관 데이터 정리**: 카탈로그 삭제 시 해당 카탈로그의 `project_api_keys`와 `api_catalog_usage_logs`도 함께 삭제.

### 2. 카탈로그 검색

- `GET /api/api-catalog/?search={keyword}` 로 서비스명 부분 검색 가능 (대소문자 무시).

### 3. 카탈로그 복제

- `POST /api/api-catalog/{id}/duplicate` 로 기존 카탈로그를 복제할 수 있다.
- 복제본 이름: `{원본명} (복사)`, 중복 시 `{원본명} (복사 2)` 형식으로 자동 증가.
- 복제본은 비활성화 상태(`is_active=false`)로 생성되며, 사용 이력은 복제하지 않는다.
- `client_id`, `client_secret`을 포함한 모든 자격증명이 함께 복제된다.

### 4. 사용 횟수 집계

- 목록 및 상세 조회 시 `usage_count` 필드로 해당 카탈로그의 누적 사용 횟수를 반환한다.
- 사용 이력은 `api_catalog_usage_logs` 테이블에 기록된다.

### 5. 사용 통계 조회

- `GET /api/api-catalog/usage-stats` 로 카탈로그별 총 사용 횟수, 마지막 사용 시각, 프로젝트별 사용 횟수를 조회할 수 있다.
- `catalog_id` 파라미터로 특정 카탈로그만 필터링 가능.

### 6. 프로젝트별 API 키 관리

- 카탈로그에 등록된 공통 키와 별개로, 프로젝트마다 다른 키를 등록할 수 있다.
- **일반 API 키**: `PUT /project-keys/{project_id}` 요청 시 문자열 값으로 전달.
- **OAuth 자격증명**: `PUT /project-keys/{project_id}` 요청 시 `{client_id, client_secret}` 객체로 전달.
- **키 우선순위**: 프로젝트 키 > 카탈로그 공통 키.
- `PUT /api/api-catalog/project-keys/{project_id}` 호출 시 빈 문자열 또는 빈 객체를 보내면 해당 프로젝트 키를 삭제한다.
- `GET /project-keys/{project_id}` 응답은 카탈로그 타입에 따라 형태가 다르다:
  - 일반 인증: 문자열 (`"sk-key"`)
  - OAuth 인증: 객체 (`{"api_key": null, "client_id": "...", "client_secret": "..."}`)

### 7. Autopilot: WAITING 티켓 자동 해제

- 프로젝트 API 키 저장(`PUT /project-keys/{project_id}`) 또는 카탈로그 수정(`PUT /{id}`) 후, `WAITING` 상태이며 `required_inputs`가 있는 티켓을 자동으로 점검한다.
- 차단 티켓(`blocked_by_ticket_id`)이 `COMPLETED`이고, 모든 required API 키가 채워진 경우 티켓 상태를 `REGISTERED`로 전환하여 다음 스케줄러 사이클에서 실행되도록 한다.
- **OAuth 자격증명 점검**: 일반 API 키뿐만 아니라 OAuth 자격증명(`client_id` + `client_secret`)도 충족 여부 검사에 포함된다.
  - 프로젝트 키에 `api_key` 또는 `client_id && client_secret`이 있으면 충족으로 판단.
  - 카탈로그 공통 자격증명은 `has_credentials` 프로퍼티로 확인 (`auth_type == oauth`이면 OAuth 기준, 아니면 api_key 기준).
- 스케줄러 사이클을 기다리지 않고 즉시 처리하여 응답성을 높인다.

### 8. 대시보드 서버 가동 시간 표시

- 대시보드(`/`) 상단에 서버 가동 시간을 실시간으로 표시한다.
- `GET /api/admin/uptime` 엔드포인트를 통해 가동 시간 데이터를 조회한다.
- 서버 시작 시각(`started_at`)과 경과 시간(`uptime_formatted`)을 함께 표시한다.
- 가동 시간 형식: `N일 N시간 N분 N초` (0인 단위는 생략, 초는 항상 표시).
- `app.main`의 `get_server_start_time()` 함수로 서버 시작 시각(Unix timestamp)을 가져오며, 서버 lifespan 시작 시점에 기록된다.
