# RAG 활성화(허용목록) 가이드

RAG 지식베이스(인제스트 + 전용 S3 버킷 생성)는 **허용된 `repo_key`에서만** 동작합니다.
게이트가 없으면 아무 프로젝트(특히 템플릿 repo `jang2su-prototype`를 공유하는 수십 개)에서
"KB 저장"을 눌렀을 때 무관한 데이터가 공유 스토어 `factory_rag`를 오염시키고, 전용 버킷이
마구 생성됩니다. 그래서 **repo_key 허용목록**으로 명시적으로 켭니다.

> 구현: `app/services/rag_ingest_service.py`
> 게이트 키: `RAG_ENABLED_REPO_KEYS`

---

## 1. 핵심 개념

- **왜 repo_key 기준인가**: RAG KB는 repository 단위로 공유됩니다. `repo_key`는
  `repository_url`을 정규화한 값(소문자, 스킴/`.git`/말미슬래시 제거, **브랜치 무시**)이라,
  같은 repo의 형제 프로젝트(예: minnanocare-jp의 #70 main / #80 dev / #218 dev2)가
  **하나의 키로 자동 포함**됩니다. project_id 목록과 달리 형제 프로젝트가 늘어도 추가 작업이 없습니다.
- **정규화 예**: `https://github.com/WooDangTT/minnanocare-jp.git` (또는 `...-jp`, 브랜치 무관)
  → `github.com/woodangtt/minnanocare-jp`

- **게이트가 막는 것**: 비허용 repo_key면
  - `ingest_file()` / `enqueue_url()` → **no-op**(청크 저장 X, OpenAI 임베딩 호출 X, 전용 버킷 생성 X)
  - API `POST /api/rag/sources/url` → 400
  - 프론트 "KB 저장" 토글 + "지식베이스" 버튼 → **비활성(disabled)**

---

## 2. 현재 허용된 repo

기본값(`app/services/rag_ingest_service.py`의 `_DEFAULT_ENABLED_REPO_KEYS`):

```
github.com/woodangtt/minnanocare-jp
```

→ minnanocare-jp의 #70 / #80 / #218 모두 활성. 그 외 프로젝트는 전부 비활성.

---

## 3. 새 repo에 RAG 켜는 법

### 방법 A — env 오버라이드 (코드 수정 없음, 권장)

서버 환경변수 `RAG_ENABLED_REPO_KEYS`(콤마 구분)를 설정하면 기본값을 **대체**합니다.
**env가 설정되면 기본값은 무시되므로, 기존 항목도 같이 적어야 합니다.**

로컬(`start-local.sh`가 읽는 `.env.local`)이나 배포 환경설정에 추가:

```bash
RAG_ENABLED_REPO_KEYS=github.com/woodangtt/minnanocare-jp,github.com/woodangtt/careplus
```

→ 저장 후 **서버 재시작**만 하면 적용. PR·배포 사이클 불필요.

> ⚠️ 값은 **정규화된 repo_key** 형태로 적습니다(소문자, `https://`/`.git` 없이, 브랜치 없이).
> 확신이 안 서면 Python에서 확인:
> ```bash
> python -c "import app.services.rag_ingest_service as r; print(r.normalize_repo_key('https://github.com/WooDangTT/careplus'))"
> ```

### 방법 B — 기본값(상수) 편집 (코드 수정 + 배포)

영구 기본값으로 박으려면 `_DEFAULT_ENABLED_REPO_KEYS`에 추가:

```python
_DEFAULT_ENABLED_REPO_KEYS = {
    "github.com/woodangtt/minnanocare-jp",
    "github.com/woodangtt/careplus",
}
```

→ 커밋 → PR → 머지 → **팩토리 재배포**.

---

## 4. S3 버킷과의 관계

활성 repo면 인제스트 시 **repo_key당 전용 버킷** `factory-rag-{저장소명}`이 멱등 생성됩니다
(예: `factory-rag-minnanocare-jp`, private + SSE-S3 + public 차단). 원본은
`rag/{repo_key}/{origin_hash}/{filename}` 키로 PUT되고 위치는 `rag_sources.s3_bucket/s3_key`에
기록됩니다. 자세한 동작은 `rag_ingest_service.py`의 "S3 원본 보관" 섹션 참조.

---

## 5. 확인 방법

```bash
# 특정 프로젝트가 활성인지 (API)
curl 'http://localhost:8888/api/rag/enabled?project_id=218'   # {"enabled": true}
curl 'http://localhost:8888/api/rag/enabled?project_id=206'   # {"enabled": false}  (memo-app)

# repo_key 직접 판정
python -c "import app.services.rag_ingest_service as r; print(r.is_rag_enabled('github.com/woodangtt/minnanocare-jp'))"
```

UI: `/auth-test`(대화하기)에서 비허용 프로젝트 대화를 열면 "KB 저장" 토글과 "지식베이스"
버튼이 회색(disabled)으로 표시됩니다.

---

## 5.5 배포 시 RAG env 주입 (리트리벌용)

리트리벌은 앱(minnanocare-jp)에서 하지만, 앱이 `factory_rag`에 접속·필터하려면 factory가 배포 시
env를 주입한다. **`CoolifyService.set_db_env`가 `is_rag_enabled_for_project` 게이트로
허용목록 프로젝트에만** 아래를 주입한다(비-RAG 앱엔 주입 안 함 → 불필요한 Prod RDS 크리덴셜 미전달):

| env | 값 | 비고 |
|-----|-----|------|
| `RAG_DB_HOST` | Prod RDS (`ENV_CONFIG["prod"]`) | factory_rag는 **단일 스토어로 Prod RDS**에 있음 → dev/rc/prod 모두 prod를 가리킴 |
| `RAG_DB_PORT`/`USER`/`PASSWORD` | Prod RDS 크리덴셜 | (권장: 전용 SELECT-only 유저) |
| `RAG_DB_NAME` | `factory_rag` | |
| `RAG_REPO_KEY` | 정규화된 repo_key | 앱이 `WHERE repo_key=?`로 자기 KB만 조회 |
| `RAG_EMBED_MODEL` | `text-embedding-3-small` | 색인=질의 모델 일치(내적 유효) |

일반 `DB_*`(앱 자기 DB, dev=Beta)는 그대로 두고 **`RAG_DB_*`만 별도로 Prod RDS의 factory_rag**를
가리킨다. dev 앱→Prod RDS 도달성·CREATE/GRANT 권한은 검증됨(메모리 `project_rag_prod_rds`).

## 6. 나중에 운영 규모가 커지면

제품이 많아져 비개발자가 켜고-끄려면, 게이트를 **DB 플래그 + 설정 UI**로 승급할 수 있습니다.
게이트는 `is_rag_enabled()` / `is_rag_enabled_for_project()` **한 군데**에 모여 있으므로,
그 함수 본문만 DB 조회로 바꾸면 호출부(인제스트/API/프론트)는 그대로 둔 채 이전됩니다.
