# 프로젝트 자동 생성 API 사용 가이드

## 개요

프로젝트 자동 생성 API를 사용하면 템플릿 레포지토리에서 새 브랜치를 생성하고, 개발 문서(API 명세서, ERD, 와이어프레임 등)를 자동으로 업로드한 후, AI가 문서를 분석하여 기능을 구현하도록 티켓을 자동 등록할 수 있습니다.

## API 엔드포인트

```
POST http://localhost:8888/api/projects/
```

## 요청 형식

**Content-Type**: `multipart/form-data`

### 필수 파라미터

| 필드 | 타입 | 설명 | 예시 |
|------|------|------|------|
| `name` | string | 프로젝트 이름 | "Todo App" |
| `project_type` | string | 프로젝트 타입 | "mobile", "web", "api" |
| `repository_url` | string | 레포지토리 URL | "https://github.com/dasvador/project-default" |
| `auto_generate` | boolean | 자동 생성 여부 | true |

### 선택 파라미터

| 필드 | 타입 | 설명 | 기본값 |
|------|------|------|--------|
| `repository_branch` | string | 브랜치 이름 (수동 생성 시) | null |
| `is_active` | boolean | 활성화 여부 | true |
| `display_order` | integer | 표시 순서 | 0 |
| `documents` | file[] | 개발 문서 파일들 (여러 개) | null |

## 사용 예제

### 1. cURL

```bash
curl -X POST http://localhost:8888/api/projects/ \
  -F "name=Todo App" \
  -F "project_type=mobile" \
  -F "repository_url=https://github.com/dasvador/project-default" \
  -F "auto_generate=true" \
  -F "documents=@/path/to/api_spec.md" \
  -F "documents=@/path/to/erd_diagram.png" \
  -F "documents=@/path/to/wireframe.pdf"
```

**파일 없이 생성 (문서 업로드 생략)**:
```bash
curl -X POST http://localhost:8888/api/projects/ \
  -F "name=Simple App" \
  -F "project_type=web" \
  -F "repository_url=https://github.com/dasvador/project-default" \
  -F "auto_generate=true"
```

### 2. JavaScript (Fetch API)

```javascript
async function createProjectWithDocuments() {
  const formData = new FormData();

  // 프로젝트 정보
  formData.append('name', 'Todo App');
  formData.append('project_type', 'mobile');
  formData.append('repository_url', 'https://github.com/dasvador/project-default');
  formData.append('auto_generate', 'true');

  // 문서 파일 추가 (여러 개)
  const apiSpecFile = document.getElementById('apiSpec').files[0];
  const erdFile = document.getElementById('erd').files[0];
  const wireframeFile = document.getElementById('wireframe').files[0];

  if (apiSpecFile) formData.append('documents', apiSpecFile);
  if (erdFile) formData.append('documents', erdFile);
  if (wireframeFile) formData.append('documents', wireframeFile);

  try {
    const response = await fetch('http://localhost:8888/api/projects/', {
      method: 'POST',
      body: formData
      // Content-Type은 자동으로 설정됨 (multipart/form-data)
    });

    if (!response.ok) {
      throw new Error(`HTTP error! status: ${response.status}`);
    }

    const project = await response.json();
    console.log('프로젝트 생성 완료:', project);
    return project;
  } catch (error) {
    console.error('프로젝트 생성 실패:', error);
    throw error;
  }
}
```

**React 컴포넌트 예제**:
```jsx
import React, { useState } from 'react';

function ProjectAutoCreate() {
  const [files, setFiles] = useState([]);
  const [projectName, setProjectName] = useState('');
  const [projectType, setProjectType] = useState('mobile');
  const [loading, setLoading] = useState(false);

  const handleSubmit = async (e) => {
    e.preventDefault();
    setLoading(true);

    const formData = new FormData();
    formData.append('name', projectName);
    formData.append('project_type', projectType);
    formData.append('repository_url', 'https://github.com/dasvador/project-default');
    formData.append('auto_generate', 'true');

    // 여러 파일 추가
    files.forEach(file => {
      formData.append('documents', file);
    });

    try {
      const response = await fetch('http://localhost:8888/api/projects/', {
        method: 'POST',
        body: formData
      });

      if (response.ok) {
        const project = await response.json();
        alert(`프로젝트 생성 완료! ID: ${project.id}, Branch: ${project.repository_branch}`);
      } else {
        const error = await response.json();
        alert(`생성 실패: ${error.detail}`);
      }
    } catch (error) {
      alert(`오류 발생: ${error.message}`);
    } finally {
      setLoading(false);
    }
  };

  return (
    <form onSubmit={handleSubmit}>
      <input
        type="text"
        placeholder="프로젝트 이름"
        value={projectName}
        onChange={(e) => setProjectName(e.target.value)}
        required
      />

      <select value={projectType} onChange={(e) => setProjectType(e.target.value)}>
        <option value="mobile">Mobile</option>
        <option value="web">Web</option>
        <option value="api">API</option>
      </select>

      <input
        type="file"
        multiple
        accept=".md,.txt,.pdf,.png,.jpg"
        onChange={(e) => setFiles(Array.from(e.target.files))}
      />

      <button type="submit" disabled={loading}>
        {loading ? '생성 중...' : '프로젝트 생성'}
      </button>
    </form>
  );
}
```

### 3. Python (requests)

```python
import requests

def create_project_with_documents(
    name: str,
    project_type: str,
    document_paths: list[str] = None
):
    """
    프로젝트 자동 생성 API 호출

    Args:
        name: 프로젝트 이름
        project_type: 프로젝트 타입 ('mobile', 'web', 'api')
        document_paths: 업로드할 문서 파일 경로 리스트

    Returns:
        dict: 생성된 프로젝트 정보
    """
    url = "http://localhost:8888/api/projects/"

    # Form 데이터
    data = {
        'name': name,
        'project_type': project_type,
        'repository_url': 'https://github.com/dasvador/project-default',
        'auto_generate': 'true',
        'is_active': 'true',
        'display_order': '0'
    }

    # 파일 준비
    files = []
    if document_paths:
        for path in document_paths:
            files.append(
                ('documents', open(path, 'rb'))
            )

    try:
        response = requests.post(url, data=data, files=files)
        response.raise_for_status()

        project = response.json()
        print(f"✅ 프로젝트 생성 완료!")
        print(f"  - ID: {project['id']}")
        print(f"  - 이름: {project['name']}")
        print(f"  - 브랜치: {project['repository_branch']}")
        print(f"  - URL: {project['repository_url']}")

        return project

    except requests.exceptions.HTTPError as e:
        print(f"❌ HTTP 오류: {e}")
        print(f"  응답: {e.response.text}")
        raise
    except Exception as e:
        print(f"❌ 오류 발생: {e}")
        raise
    finally:
        # 파일 핸들 닫기
        for _, file_obj in files:
            file_obj.close()

# 사용 예시
if __name__ == "__main__":
    # 문서 파일과 함께 생성
    project = create_project_with_documents(
        name="Todo App",
        project_type="mobile",
        document_paths=[
            "/path/to/api_spec.md",
            "/path/to/erd_diagram.png",
            "/path/to/wireframe.pdf"
        ]
    )

    # 문서 없이 생성
    # project = create_project_with_documents(
    #     name="Simple App",
    #     project_type="web"
    # )
```

### 4. Postman 사용법

1. **새 요청 생성**
   - Method: `POST`
   - URL: `http://localhost:8888/api/projects`

2. **Body 탭 선택**
   - `form-data` 선택

3. **필드 추가**
   | KEY | VALUE | TYPE |
   |-----|-------|------|
   | name | Todo App | Text |
   | project_type | mobile | Text |
   | repository_url | https://github.com/dasvador/project-default | Text |
   | auto_generate | true | Text |
   | documents | (파일 선택) | File |
   | documents | (파일 선택) | File |
   | documents | (파일 선택) | File |

4. **Send 클릭**

## 응답 형식

### 성공 응답 (201 Created)

```json
{
  "id": 123,
  "name": "Todo App",
  "project_type": "mobile",
  "repository_url": "https://github.com/dasvador/project-default",
  "repository_branch": "project_123",
  "connected_project_id": null,
  "is_active": true,
  "display_order": 0
}
```

### 실패 응답

**400 Bad Request** - 브랜치 생성 실패:
```json
{
  "detail": "브랜치 생성 실패: GitHub 인증 실패: GITHUB_TOKEN 환경 변수를 설정하세요"
}
```

**409 Conflict** - 중복된 프로젝트 이름:
```json
{
  "detail": "Project with this name already exists"
}
```

## 자동 실행 과정

프로젝트가 생성되면 다음 과정이 자동으로 진행됩니다:

1. ✅ **템플릿에서 브랜치 생성**
   - 브랜치 이름: `project_{프로젝트ID}`
   - 템플릿: `dasvador/project-default` (main 브랜치)

2. ✅ **문서 업로드** (파일이 있는 경우)
   - `documents/` 디렉토리에 파일 추가
   - Git commit & push

3. ✅ **티켓 자동 등록** (문서가 있는 경우)
   - 티켓 내용: "documents 디렉토리의 개발 문서(API 명세, ERD, 스펙문서, 와이어프레임)를 참고해서 모든 기능을 구현해줘"
   - 상태: REGISTERED
   - AI가 문서를 분석하여 자동으로 구현 시작

## 지원 파일 형식

문서 파일로 업로드 가능한 형식:
- **마크다운**: `.md`, `.markdown`
- **텍스트**: `.txt`
- **이미지**: `.png`, `.jpg`, `.jpeg`, `.gif`, `.svg`
- **문서**: `.pdf`
- **스프레드시트**: `.csv`, `.xlsx`

## 주의사항

1. **GITHUB_TOKEN 환경 변수 필수**
   - 브랜치 생성 및 푸시를 위해 필요
   - 설정되지 않으면 브랜치 생성 실패

2. **파일 크기 제한**
   - 개별 파일 최대 크기: 10MB (권장)
   - 총 업로드 크기: 50MB (권장)

3. **브랜치 이름**
   - 자동 생성된 브랜치: `project_{프로젝트ID}`
   - 중복 방지를 위해 프로젝트 ID 사용

4. **비동기 처리**
   - 티켓 자동 등록은 백그라운드에서 실행
   - 프로젝트 생성 API는 즉시 응답

## 문제 해결

### 브랜치 생성 실패
```
브랜치 생성 실패: GitHub 인증 실패: GITHUB_TOKEN 환경 변수를 설정하세요
```
**해결**: GITHUB_TOKEN 환경 변수 설정

### 문서 업로드 실패
- 네트워크 연결 확인
- 파일 경로 및 권한 확인
- 파일 크기 확인

### 티켓 자동 등록 안 됨
- 로그 확인: `tail -f logs/dev_factory.log`
- 티켓 목록에서 REGISTERED 상태 확인
- Ticket Executor가 실행 중인지 확인

## 관련 문서

- [CLAUDE.md](../CLAUDE.md) - 시스템 아키텍처 전체 문서
- [API 스키마](../app/api/schemas.py) - 데이터 모델 정의
- [프로젝트 API](../app/api/projects.py) - 소스 코드
