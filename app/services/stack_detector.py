"""저장소의 기술 스택 감지 (프로젝트 등록 인테이크의 1단계).

`project_type_utils.detect_project_type`은 mobile/web 이분법만 하고 Next.js를
구분하지 못한다. 여기서는 **배포 라우팅**에 쓸 수 있을 만큼 스택을 구체적으로
가른다:

- ``nextjs``       → 팩토리가 그대로 배포할 수 있는 유일한 스택 (Nixpacks + 포트 3000 계약)
- 그 외 웹 스택     → 지금은 보류(``needs_migration``), 향후 Next.js 이관 티켓의 입력

감지는 파일 존재 + package.json 의존성만 본다(실행 없음). 실패는 ``unknown``.
"""

import json
import logging
import os
from pathlib import Path
from typing import Tuple

logger = logging.getLogger(__name__)

# 감지 결과 값 — Project.detected_stack에 그대로 저장된다.
STACK_NEXTJS = "nextjs"
STACK_NODE = "node"            # Node이지만 Next가 아님 (express, vite SPA, nest 등)
STACK_REACT_NATIVE = "react_native"
STACK_FLUTTER = "flutter"
STACK_PYTHON = "python"        # fastapi / django / flask
STACK_JAVA = "java"            # spring 등
STACK_PHP = "php"              # laravel 등
STACK_RUBY = "ruby"            # rails 등
STACK_GO = "go"
STACK_STATIC = "static"        # 정적 HTML
STACK_UNKNOWN = "unknown"

# 사람이 읽는 라벨 (UI 노출용)
STACK_LABELS = {
    STACK_NEXTJS: "Next.js",
    STACK_NODE: "Node.js (Next.js 아님)",
    STACK_REACT_NATIVE: "React Native",
    STACK_FLUTTER: "Flutter",
    STACK_PYTHON: "Python",
    STACK_JAVA: "Java",
    STACK_PHP: "PHP",
    STACK_RUBY: "Ruby",
    STACK_GO: "Go",
    STACK_STATIC: "정적 사이트",
    STACK_UNKNOWN: "판별 불가",
}


# ---------------------------------------------------------------------------
# 스택 레지스트리 — 감지 마커 / 빌드 마커(이관 시 삭제 대상) / 프레임워크 판별을
# **한 곳**에서 파생시킨다. 새 스택(java/php/…) 자동화를 추가할 때 고쳐야 할 곳이
# 여기 한 군데가 되도록 하기 위함이다.
#
# - markers        : 이 파일이 있으면 그 스택이다 (detect_stack이 이 순서대로 본다)
# - build_markers  : 이관 후 **반드시 지워야 하는** 빌드 마커. 두 스택 마커가 공존하면
#                    Nixpacks가 provider를 잘못 고를 위험이 있다. markers의 상위집합.
# - frameworks     : {프레임워크명: [소스에서 찾을 시그니처, ...]} — 티켓 제목/지침 정확도용
# - source_ext     : 원본 소스 확장자(규모 가드 계산 + 삭제 안내에 사용)
#
# ⚠️ 순서가 중요하다: Laravel/Rails도 프런트 자산용 package.json을 갖는 일이 흔하므로
# Next 의존성(결정적 신호)을 먼저 보고, 그 다음 이 표를 순서대로 본다.
STACK_ORDER = [STACK_PHP, STACK_RUBY, STACK_JAVA, STACK_GO, STACK_PYTHON]

STACK_SPECS = {
    STACK_PHP: {
        "markers": ["composer.json"],
        "build_markers": ["composer.json", "composer.lock", "artisan"],
        "frameworks": {"laravel": ["laravel/framework"], "symfony": ["symfony/framework-bundle"]},
        "framework_files": ["composer.json"],
        "source_ext": [".php"],
    },
    STACK_RUBY: {
        "markers": ["Gemfile"],
        "build_markers": ["Gemfile", "Gemfile.lock", "config.ru", "Rakefile"],
        "frameworks": {"rails": ["rails"], "sinatra": ["sinatra"]},
        "framework_files": ["Gemfile"],
        "source_ext": [".rb"],
    },
    STACK_JAVA: {
        "markers": ["pom.xml", "build.gradle", "build.gradle.kts"],
        "build_markers": ["pom.xml", "build.gradle", "build.gradle.kts", "settings.gradle",
                          "settings.gradle.kts", "gradlew", "gradlew.bat", "mvnw", "mvnw.cmd"],
        "frameworks": {"spring": ["spring-boot", "springframework"]},
        "framework_files": ["pom.xml", "build.gradle", "build.gradle.kts"],
        "source_ext": [".java", ".kt"],
    },
    STACK_GO: {
        "markers": ["go.mod"],
        "build_markers": ["go.mod", "go.sum"],
        "frameworks": {"gin": ["gin-gonic/gin"], "echo": ["labstack/echo"]},
        "framework_files": ["go.mod"],
        "source_ext": [".go"],
    },
    STACK_PYTHON: {
        "markers": ["requirements.txt", "pyproject.toml", "manage.py", "Pipfile"],
        "build_markers": ["requirements.txt", "requirements-dev.txt", "pyproject.toml", "Pipfile",
                          "Pipfile.lock", "poetry.lock", "setup.py", "setup.cfg", "manage.py",
                          "Procfile", "runtime.txt"],
        "frameworks": {"django": ["django"], "fastapi": ["fastapi"], "flask": ["flask"]},
        "framework_files": [],  # 아래 _python_framework_files()가 루트 *.py를 훑는다
        "source_ext": [".py"],
    },
}

# 루트에 이 파일이 있으면 requirements.txt가 없어도 파이썬 앱으로 본다.
# (실측: WooDangTT/household-ledger는 app.py + static/index.html 뿐이라 기존 마커로는
#  unknown으로 떨어졌다 — 작은 Flask 앱에서 흔한 형태다.)
PYTHON_ENTRY_FILES = ["app.py", "main.py", "wsgi.py", "asgi.py", "server.py", "run.py"]


def stack_label(stack: str) -> str:
    return STACK_LABELS.get(stack or "", STACK_UNKNOWN)


def build_markers(stack: str) -> list:
    """이관 시 삭제해야 하는 빌드 마커 목록 (없는 스택이면 빈 리스트)."""
    return list((STACK_SPECS.get(stack) or {}).get("build_markers") or [])


def source_extensions(stack: str) -> list:
    return list((STACK_SPECS.get(stack) or {}).get("source_ext") or [])


def _read_package_json(root: Path) -> dict:
    path = root / "package.json"
    if not path.exists():
        return {}
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except (json.JSONDecodeError, OSError) as e:
        logger.warning("package.json parse failed at %s: %s", path, e)
        return {}


def _all_deps(pkg: dict) -> dict:
    deps = pkg.get("dependencies") or {}
    dev = pkg.get("devDependencies") or {}
    out = {}
    if isinstance(deps, dict):
        out.update(deps)
    if isinstance(dev, dict):
        out.update(dev)
    return out


def is_nextjs(repo_dir: str) -> bool:
    """package.json이 next에 의존하면 Next.js로 본다.

    next.config.*나 scripts의 next 호출은 **보강 신호일 뿐 필수 조건이 아니다** —
    App Router 프로젝트 중 next.config 없이 도는 것이 흔하고, 빌드 스크립트를
    turbo/nx로 감싼 경우도 있다. 의존성 선언이 가장 오탐이 적다.
    """
    root = Path(repo_dir)
    return "next" in _all_deps(_read_package_json(root))


def detect_stack(repo_dir: str) -> str:
    """저장소 루트를 보고 스택 문자열을 반환한다.

    순서가 중요하다: Laravel/Rails 앱도 프런트 자산 빌드용 package.json을 갖는 일이
    흔하므로, **Next 의존성이라는 결정적 신호를 먼저** 확인하고 그 다음에 백엔드
    마커를 본다. 그래야 "composer.json이 있으니 php" 로 Next 앱을 오분류하거나
    반대로 Laravel을 node로 오분류하지 않는다.
    """
    try:
        root = Path(repo_dir)
        pkg = _read_package_json(root)
        deps = _all_deps(pkg)

        if "next" in deps:
            return STACK_NEXTJS

        # 백엔드 프레임워크 마커 (Next가 아님이 확정된 뒤에만, STACK_ORDER 순서로 본다)
        for stack in STACK_ORDER:
            for marker in STACK_SPECS[stack]["markers"]:
                if (root / marker).exists():
                    return stack

        if (root / "pubspec.yaml").exists():
            return STACK_FLUTTER

        if pkg:
            if "react-native" in deps or "expo" in deps:
                return STACK_REACT_NATIVE
            return STACK_NODE

        # 빌드 마커가 없는 파이썬 앱 — requirements.txt 없이 app.py 하나로 도는 소형
        # Flask 앱이 흔하다. package.json이 없음이 확정된 뒤에 보므로 오탐 위험이 낮다.
        if _python_entry_files(root):
            return STACK_PYTHON

        if (root / "index.html").exists():
            return STACK_STATIC

        return STACK_UNKNOWN
    except Exception as e:  # noqa: BLE001 — 감지 실패가 등록을 막지 않게 한다
        logger.warning("Stack detection failed for %s: %s", repo_dir, e)
        return STACK_UNKNOWN


def _python_entry_files(root: Path) -> list:
    """루트의 파이썬 진입점 후보. 알려진 이름 우선, 없으면 임의의 루트 *.py."""
    try:
        named = [f for f in PYTHON_ENTRY_FILES if (root / f).exists()]
        if named:
            return named
        return sorted(f.name for f in root.glob("*.py"))
    except Exception:  # noqa: BLE001
        return []


def _framework_haystack(root: Path, stack: str) -> str:
    """프레임워크 판별에 쓸 텍스트를 모은다(파일 읽기만, 실행 없음)."""
    spec = STACK_SPECS.get(stack) or {}
    files = list(spec.get("framework_files") or [])
    if stack == STACK_PYTHON:
        # 의존성 선언을 **먼저** 본다. 루트 *.py 만 보면 계층을 나눈 프로젝트
        # (앱이 `app/main.py` 에 있고 루트에 .py 가 없는 형태)에서 판별이 통째로 실패한다.
        # 실측: course-enrollment-fastapi 는 requirements.txt 에 `fastapi==0.115.0` 이
        # 있는데도 unknown 으로 떨어졌다 — Django(manage.py) · Flask(app.py) 는 루트에
        # 진입점이 있어 우연히 통과하고 있었을 뿐이다.
        files = ["requirements.txt", "pyproject.toml", "Pipfile", "setup.py"] + files
        files = files + _python_entry_files(root)[:10]
    chunks = []
    for name in files:
        f = root / name
        try:
            if f.exists() and f.is_file():
                chunks.append(f.read_text(encoding="utf-8", errors="replace")[:20000])
        except OSError:
            continue
    return "\n".join(chunks).lower()


def detect_framework(repo_dir: str, stack: str) -> str:
    """스택 안에서 프레임워크를 좁힌다 (flask/django/spring/laravel/rails ...).

    티켓 제목과 이관 지침의 정확도를 위한 부가 정보일 뿐이므로, 판별 실패는
    ``unknown``이고 절대 예외를 던지지 않는다.
    """
    try:
        spec = STACK_SPECS.get(stack)
        if not spec:
            return STACK_UNKNOWN
        hay = _framework_haystack(Path(repo_dir), stack)
        if not hay:
            return STACK_UNKNOWN
        # 더 구체적인 프레임워크가 먼저 오도록 표의 선언 순서를 따른다
        for name, signatures in (spec.get("frameworks") or {}).items():
            if any(sig.lower() in hay for sig in signatures):
                return name
        return STACK_UNKNOWN
    except Exception as e:  # noqa: BLE001
        logger.warning("Framework detection failed for %s (%s): %s", repo_dir, stack, e)
        return STACK_UNKNOWN


def describe_stack(repo_dir: str, stack: str) -> str:
    """사람이 읽는 스택 표기 — "Python(Flask)" 처럼 프레임워크까지."""
    label = stack_label(stack)
    fw = detect_framework(repo_dir, stack)
    return f"{label}({fw.capitalize()})" if fw and fw != STACK_UNKNOWN else label


def count_source_files(repo_dir: str, stack: str) -> int:
    """원본 소스 파일 수 (규모 가드용). vendor/의존성 디렉토리는 제외."""
    skip = {".git", "node_modules", "vendor", "venv", ".venv", "__pycache__",
            "target", "build", "dist", ".gradle", ".idea"}
    exts = set(source_extensions(stack))
    if not exts:
        return 0
    n = 0
    try:
        for f in Path(repo_dir).rglob("*"):
            if f.is_file() and f.suffix in exts and not (skip & set(f.parts)):
                n += 1
    except Exception:  # noqa: BLE001
        return n
    return n


def package_manager(repo_dir: str) -> Tuple[str, list]:
    """설치 명령을 고른다. (표시용 이름, argv)

    lockfile이 없으면 ``npm ci``는 반드시 실패한다 — 기존 빌드체크가 조용히
    죽던 원인 중 하나였다. lockfile이 없으면 ``npm install``로 떨어뜨린다.
    """
    root = Path(repo_dir)
    if (root / "pnpm-lock.yaml").exists():
        return "pnpm install", ["pnpm", "install", "--frozen-lockfile"]
    if (root / "yarn.lock").exists():
        return "yarn install", ["yarn", "install", "--frozen-lockfile"]
    if (root / "package-lock.json").exists():
        return "npm ci", ["npm", "ci"]
    return "npm install", ["npm", "install"]


def has_build_script(repo_dir: str) -> bool:
    scripts = _read_package_json(Path(repo_dir)).get("scripts") or {}
    return isinstance(scripts, dict) and "build" in scripts


def env_flag(name: str, default: int) -> int:
    """정수 env 오버라이드 (타임아웃 튜닝용)."""
    try:
        return int(os.getenv(name, "") or default)
    except ValueError:
        return default
