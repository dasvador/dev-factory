# 데이터베이스 스키마

## api_catalogs

외부 연동 API 서비스 카탈로그 관리 테이블.

| 컬럼 | 타입 | NULL | 기본값 | 설명 |
|------|------|------|--------|------|
| `id` | INT | NOT NULL | AUTO_INCREMENT | PK |
| `service_name` | VARCHAR(255) | NOT NULL | — | 서비스명 (예: OpenAI, Stripe). 대소문자 무시 유일성 보장 (앱 레벨) |
| `description` | TEXT | NULL | — | 서비스 설명 |
| `base_url` | VARCHAR(512) | NULL | — | API Base URL |
| `api_key` | VARCHAR(1024) | NULL | — | 카탈로그 공통 API 키 |
| `client_id` | VARCHAR(1024) | NULL | — | OAuth Client ID |
| `client_secret` | VARCHAR(1024) | NULL | — | OAuth Client Secret |
| `auth_type` | VARCHAR(50) | NULL | — | 인증 방식 (`bearer`, `api_key`, `basic`, `custom`, `oauth`) |
| `docs_url` | VARCHAR(512) | NULL | — | API 문서 URL |
| `headers_template` | TEXT | NULL | — | 요청 헤더 템플릿 (JSON 문자열) |
| `is_active` | BOOLEAN | NOT NULL | TRUE | 활성화 여부 |
| `created_time` | DATETIME | NOT NULL | KST now | 생성 시각 |
| `updated_time` | DATETIME | NOT NULL | KST now | 수정 시각 (onupdate) |

**Properties (앱 레벨)**:
- `has_api_key`: `api_key`가 등록되어 있는지 여부
- `has_oauth_credentials`: `client_id`와 `client_secret`이 모두 등록되어 있는지 여부
- `has_credentials`: 인증 정보 등록 여부. `auth_type == "oauth"`이면 `has_oauth_credentials`, 아니면 `has_api_key`

---

## api_catalog_usage_logs

티켓에서 API 카탈로그를 사용할 때 기록하는 이력 테이블.

| 컬럼 | 타입 | NULL | 기본값 | 설명 |
|------|------|------|--------|------|
| `id` | INT | NOT NULL | AUTO_INCREMENT | PK |
| `catalog_id` | INT | NOT NULL | — | `api_catalogs.id` 참조 (앱 레벨 FK) |
| `ticket_id` | INT | NOT NULL | — | `tickets.id` 참조 (앱 레벨 FK) |
| `project_id` | INT | NULL | — | `projects.id` 참조. 시스템 티켓은 NULL 가능 |
| `used_at` | DATETIME | NOT NULL | KST now | 사용 시각 |

> FK 제약은 DB 레벨에서 없음. 앱 레벨에서 관리.

---

## project_api_keys

프로젝트별 API 키 관리 테이블. 일반 API 키와 OAuth 자격증명을 모두 저장할 수 있다.

| 컬럼 | 타입 | NULL | 설명 |
|------|------|------|------|
| `id` | INT | NOT NULL | PK |
| `project_id` | INT | NOT NULL | `projects.id` 참조 |
| `api_catalog_id` | INT | NOT NULL | `api_catalogs.id` 참조 |
| `api_key` | VARCHAR(1024) | NULL | 프로젝트별 API 키 |
| `client_id` | VARCHAR(1024) | NULL | 프로젝트별 OAuth Client ID |
| `client_secret` | VARCHAR(1024) | NULL | 프로젝트별 OAuth Client Secret |
| `created_time` | DATETIME | NOT NULL | 생성 시각 |
| `updated_time` | DATETIME | NOT NULL | 수정 시각 |

UNIQUE: `(project_id, api_catalog_id)`

**키 우선순위**: `project_api_keys` > `api_catalogs` 공통 자격증명

**저장 규칙**:
- 일반 인증: `api_key`에 키 저장, `client_id`/`client_secret`은 NULL
- OAuth 인증: `client_id`/`client_secret`에 저장, `api_key`는 NULL 또는 별도 Bearer 토큰
- `api_key`, `client_id`, `client_secret` 모두 없으면 레코드 삭제 처리
