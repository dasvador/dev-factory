"""Tests for stack detection (프로젝트 등록 인테이크 1단계)."""

import json

import pytest

from app.services import stack_detector as sd


def _write(tmp_path, name, content):
    p = tmp_path / name
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(content if isinstance(content, str) else json.dumps(content))
    return p


class TestDetectStack:
    def test_nextjs_by_dependency(self, tmp_path):
        _write(tmp_path, "package.json", {"dependencies": {"next": "15.0.0", "react": "19"}})
        assert sd.detect_stack(str(tmp_path)) == sd.STACK_NEXTJS

    def test_nextjs_in_dev_dependencies(self, tmp_path):
        _write(tmp_path, "package.json", {"devDependencies": {"next": "^14"}})
        assert sd.detect_stack(str(tmp_path)) == sd.STACK_NEXTJS

    def test_nextjs_wins_over_backend_marker(self, tmp_path):
        # Laravel/Rails 앱도 프런트 자산용 package.json을 갖는 일이 흔하다.
        # next 의존성이 있으면 그게 결정적 신호여야 한다.
        _write(tmp_path, "package.json", {"dependencies": {"next": "15"}})
        _write(tmp_path, "composer.json", {"require": {}})
        assert sd.detect_stack(str(tmp_path)) == sd.STACK_NEXTJS

    def test_laravel_with_vite_package_json_is_php(self, tmp_path):
        # next가 없으면 package.json이 있어도 백엔드 마커가 이긴다.
        _write(tmp_path, "package.json", {"devDependencies": {"vite": "5", "axios": "1"}})
        _write(tmp_path, "composer.json", {"require": {"laravel/framework": "^11"}})
        assert sd.detect_stack(str(tmp_path)) == sd.STACK_PHP

    def test_rails(self, tmp_path):
        _write(tmp_path, "Gemfile", "source 'https://rubygems.org'\ngem 'rails'\n")
        assert sd.detect_stack(str(tmp_path)) == sd.STACK_RUBY

    def test_spring_maven(self, tmp_path):
        _write(tmp_path, "pom.xml", "<project/>")
        assert sd.detect_stack(str(tmp_path)) == sd.STACK_JAVA

    def test_spring_gradle_kts(self, tmp_path):
        _write(tmp_path, "build.gradle.kts", "plugins {}")
        assert sd.detect_stack(str(tmp_path)) == sd.STACK_JAVA

    def test_fastapi(self, tmp_path):
        _write(tmp_path, "requirements.txt", "fastapi\nuvicorn\n")
        assert sd.detect_stack(str(tmp_path)) == sd.STACK_PYTHON

    def test_go(self, tmp_path):
        _write(tmp_path, "go.mod", "module example.com/x\n")
        assert sd.detect_stack(str(tmp_path)) == sd.STACK_GO

    def test_plain_node(self, tmp_path):
        _write(tmp_path, "package.json", {"dependencies": {"express": "4"}})
        assert sd.detect_stack(str(tmp_path)) == sd.STACK_NODE

    def test_react_native(self, tmp_path):
        _write(tmp_path, "package.json", {"dependencies": {"react-native": "0.75"}})
        assert sd.detect_stack(str(tmp_path)) == sd.STACK_REACT_NATIVE

    def test_flutter(self, tmp_path):
        _write(tmp_path, "pubspec.yaml", "name: app\n")
        assert sd.detect_stack(str(tmp_path)) == sd.STACK_FLUTTER

    def test_static(self, tmp_path):
        _write(tmp_path, "index.html", "<html></html>")
        assert sd.detect_stack(str(tmp_path)) == sd.STACK_STATIC

    def test_empty_repo_unknown(self, tmp_path):
        assert sd.detect_stack(str(tmp_path)) == sd.STACK_UNKNOWN

    def test_broken_package_json_does_not_raise(self, tmp_path):
        _write(tmp_path, "package.json", "{ not json")
        assert sd.detect_stack(str(tmp_path)) == sd.STACK_UNKNOWN

    def test_missing_dir_returns_unknown(self):
        assert sd.detect_stack("/nonexistent/path/xyz") == sd.STACK_UNKNOWN


class TestPackageManager:
    def test_npm_ci_requires_lockfile(self, tmp_path):
        _write(tmp_path, "package.json", {})
        _write(tmp_path, "package-lock.json", {})
        name, argv = sd.package_manager(str(tmp_path))
        assert argv == ["npm", "ci"]

    def test_falls_back_to_npm_install_without_lockfile(self, tmp_path):
        # 기존 빌드체크가 조용히 죽던 원인 중 하나: lockfile 없는 저장소에 npm ci.
        _write(tmp_path, "package.json", {})
        name, argv = sd.package_manager(str(tmp_path))
        assert argv == ["npm", "install"]

    def test_pnpm(self, tmp_path):
        _write(tmp_path, "pnpm-lock.yaml", "lockfileVersion: 9")
        _, argv = sd.package_manager(str(tmp_path))
        assert argv[0] == "pnpm"

    def test_yarn(self, tmp_path):
        _write(tmp_path, "yarn.lock", "")
        _, argv = sd.package_manager(str(tmp_path))
        assert argv[0] == "yarn"


class TestBuildScript:
    def test_present(self, tmp_path):
        _write(tmp_path, "package.json", {"scripts": {"build": "next build"}})
        assert sd.has_build_script(str(tmp_path)) is True

    def test_absent(self, tmp_path):
        _write(tmp_path, "package.json", {"scripts": {"dev": "next dev"}})
        assert sd.has_build_script(str(tmp_path)) is False


class TestPythonWithoutBuildMarkers:
    """requirements.txt 없이 app.py 하나로 도는 소형 Flask 앱 — 실측 형태.

    (WooDangTT/household-ledger가 정확히 이 모양이고, 보강 전에는 unknown으로 떨어졌다.)
    """

    def test_flask_app_without_requirements(self, tmp_path):
        _write(tmp_path, ".gitignore", "data.json\n")
        _write(tmp_path, "app.py", "from flask import Flask\napp = Flask(__name__)\n")
        _write(tmp_path, "static/index.html", "<html></html>")
        assert sd.detect_stack(str(tmp_path)) == sd.STACK_PYTHON
        assert sd.detect_framework(str(tmp_path), sd.STACK_PYTHON) == "flask"
        assert sd.describe_stack(str(tmp_path), sd.STACK_PYTHON) == "Python(Flask)"

    def test_arbitrary_root_py_counts(self, tmp_path):
        _write(tmp_path, "ledger.py", "print('hi')\n")
        assert sd.detect_stack(str(tmp_path)) == sd.STACK_PYTHON

    def test_node_wins_over_root_py(self, tmp_path):
        """package.json이 있으면 루트 .py 스크립트가 있어도 node다 (빌드 도구용 파이썬 스크립트)."""
        _write(tmp_path, "package.json", {"dependencies": {"express": "4"}})
        _write(tmp_path, "tool.py", "print(1)\n")
        assert sd.detect_stack(str(tmp_path)) == sd.STACK_NODE

    def test_nested_py_does_not_trigger(self, tmp_path):
        """루트가 아닌 .py만으로는 파이썬으로 보지 않는다 (스크립트 한 개 섞인 저장소 오탐 방지)."""
        _write(tmp_path, "scripts/util.py", "print(1)\n")
        _write(tmp_path, "index.html", "<html></html>")
        assert sd.detect_stack(str(tmp_path)) == sd.STACK_STATIC


class TestFrameworkDetection:
    @pytest.mark.parametrize("files,stack,expected", [
        ({"pom.xml": "<project>spring-boot-starter-web</project>"}, sd.STACK_JAVA, "spring"),
        ({"composer.json": '{"require":{"laravel/framework":"^11"}}'}, sd.STACK_PHP, "laravel"),
        ({"Gemfile": "gem 'rails'"}, sd.STACK_RUBY, "rails"),
        ({"requirements.txt": "Django==5.0", "manage.py": "import django"}, sd.STACK_PYTHON, "django"),
        ({"requirements.txt": "fastapi", "main.py": "from fastapi import FastAPI"}, sd.STACK_PYTHON, "fastapi"),
    ])
    def test_frameworks(self, tmp_path, files, stack, expected):
        for name, content in files.items():
            _write(tmp_path, name, content)
        assert sd.detect_framework(str(tmp_path), stack) == expected

    def test_unknown_framework_falls_back_to_plain_label(self, tmp_path):
        _write(tmp_path, "go.mod", "module x\n")
        assert sd.describe_stack(str(tmp_path), sd.STACK_GO) == sd.stack_label(sd.STACK_GO)


class TestSourceCounting:
    def test_counts_only_stack_extensions_and_skips_vendor(self, tmp_path):
        _write(tmp_path, "app.py", "x=1")
        _write(tmp_path, "pkg/mod.py", "y=2")
        _write(tmp_path, "venv/lib/dep.py", "z=3")        # 제외
        _write(tmp_path, "static/index.html", "<html>")   # 확장자 불일치
        assert sd.count_source_files(str(tmp_path), sd.STACK_PYTHON) == 2


class TestPythonFrameworkFromDependencies:
    """프레임워크 판별은 **의존성 선언**도 봐야 한다.

    루트 `*.py` 만 보면 계층을 나눈 프로젝트에서 판별이 통째로 실패한다. 실측:
    course-enrollment-fastapi 는 앱이 `app/main.py` 에 있어 루트에 .py 가 없고,
    `requirements.txt` 에 `fastapi==0.115.0` 이 있는데도 unknown 으로 떨어졌다.
    Django(`manage.py`)·Flask(`app.py`)는 루트에 진입점이 있어 우연히 통과했을 뿐이다.
    """

    def test_fastapi_detected_from_requirements_without_root_py(self, tmp_path):
        (tmp_path / "requirements.txt").write_text("fastapi==0.115.0\nuvicorn==0.30.6\n")
        pkg = tmp_path / "app"
        pkg.mkdir()
        (pkg / "main.py").write_text("from fastapi import FastAPI\napp = FastAPI()\n")

        assert sd.detect_stack(str(tmp_path)) == sd.STACK_PYTHON
        assert sd.detect_framework(str(tmp_path), sd.STACK_PYTHON) == "fastapi"
        assert sd.describe_stack(str(tmp_path), sd.STACK_PYTHON) == "Python(Fastapi)"

    def test_flask_detected_from_pyproject(self, tmp_path):
        (tmp_path / "pyproject.toml").write_text('[project]\ndependencies = ["flask>=3.0"]\n')
        pkg = tmp_path / "src"
        pkg.mkdir()
        (pkg / "web.py").write_text("import flask\n")
        assert sd.detect_framework(str(tmp_path), sd.STACK_PYTHON) == "flask"

    def test_root_entry_file_still_works(self, tmp_path):
        """종전 경로(루트 진입점)가 깨지지 않아야 한다 — household-ledger 형태."""
        (tmp_path / "app.py").write_text("from flask import Flask\napp = Flask(__name__)\n")
        assert sd.detect_framework(str(tmp_path), sd.STACK_PYTHON) == "flask"

    def test_django_manage_py_still_works(self, tmp_path):
        (tmp_path / "manage.py").write_text("from django.core.management import execute_from_command_line\n")
        assert sd.detect_framework(str(tmp_path), sd.STACK_PYTHON) == "django"

    def test_unknown_when_no_signal(self, tmp_path):
        (tmp_path / "requirements.txt").write_text("requests==2.32.0\n")
        assert sd.detect_framework(str(tmp_path), sd.STACK_PYTHON) == \
            sd.STACK_UNKNOWN
