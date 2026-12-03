# 프로젝트 연결 기능 마이그레이션 가이드

## 개요

모바일 프로젝트와 API 프로젝트 간의 1:1 연결 관계를 지원하기 위한 데이터베이스 마이그레이션입니다.

**변경 사항:**
- `projects` 테이블에 `connected_project_id` 컬럼 추가
- 모바일 프로젝트는 API 프로젝트를 선택하여 연결 가능
- API 프로젝트는 연결된 모바일 프로젝트를 표시 (읽기 전용)
- 양방향 자동 연결 지원

## 마이그레이션 실행

### 1. 서버 중지

```bash
./stop.sh
```

### 2. 백업 (권장)

**MySQL:**
```bash
mysqldump -h <host> -u <user> -p dev_factory > backup_before_connected_project.sql
```

**SQLite:**
```bash
cp data/dev_factory.db data/dev_factory.db.backup
```

### 3. 마이그레이션 실행

```bash
source venv/bin/activate
python3 run_migration_connected_project.py
```

스크립트는 자동으로 DB 타입을 감지하여 적절한 SQL을 실행합니다:
- **Local (SQLite)**: `migration_connected_project_sqlite.sql` 적용
- **Remote (MySQL)**: `migration_connected_project_mysql.sql` 적용

### 4. 서버 재시작

```bash
./start.sh
```

## 마이그레이션 검증

1. 설정 페이지 접속: http://localhost:8888/settings
2. "프로젝트 관리" 섹션 확장
3. 새로운 "연결된 프로젝트" 컬럼 확인
4. 모바일 프로젝트 편집 → API 프로젝트 선택 가능 확인
5. API 프로젝트 편집 → 연결된 모바일 프로젝트 표시 (읽기 전용) 확인

## 기능 설명

### 모바일 프로젝트 편집 시:
- "연결된 API 프로젝트" 드롭다운 표시
- 활성화된 API 프로젝트 목록에서 선택 가능
- "연결 안함" 선택 시 연결 해제

### API 프로젝트 편집 시:
- "연결된 모바일 프로젝트" 필드 표시 (읽기 전용)
- 직접 수정 불가 (모바일 프로젝트에서 연결해야 함)

### 양방향 자동 연결:
- 모바일 A를 API B에 연결하면, API B도 자동으로 모바일 A에 연결됨
- 기존 연결이 있었다면 자동으로 해제되고 새 연결로 대체됨

## 롤백 방법

### MySQL:
```bash
mysql -h <host> -u <user> -p dev_factory <<EOF
ALTER TABLE projects DROP COLUMN connected_project_id;
DROP INDEX idx_connected_project_id ON projects;
EOF
```

### SQLite:
```bash
# SQLite는 컬럼 삭제를 직접 지원하지 않으므로 백업 복원 권장
cp data/dev_factory.db.backup data/dev_factory.db
```

## 문제 해결

### "Duplicate column name" 오류
- 이미 마이그레이션이 적용된 상태입니다. 무시하고 진행하세요.

### DB 연결 실패
- `db_config.json` 파일이 올바른지 확인하세요
- MySQL 호스트, 포트, 비밀번호를 확인하세요

### 서버 재시작 후 오류
- 로그 확인: `tail -f logs/dev_factory.log`
- 마이그레이션 롤백 후 다시 시도

## 참고

- SQLAlchemy 모델도 자동으로 업데이트되었으므로 새로 설치하는 경우 마이그레이션 불필요
- `Base.metadata.create_all()`이 자동으로 `connected_project_id` 컬럼을 생성합니다
