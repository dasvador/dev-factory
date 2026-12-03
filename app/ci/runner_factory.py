"""Runner factory - language detection and runner instantiation"""

import os
import json
import logging
from typing import Dict, Optional, Type

from app.ci.base_runner import BaseTestRunner

logger = logging.getLogger(__name__)


class LanguageDetector:
    """Detect project language and framework"""

    LANGUAGE_FILES = {
        "requirements.txt": "python",
        "pyproject.toml": "python",
        "Pipfile": "python",
        "package.json": "javascript",
        "build.gradle": "java",
        "build.gradle.kts": "kotlin",
        "pom.xml": "java",
        "go.mod": "go",
        "pubspec.yaml": "dart",
        "Package.swift": "swift",
    }

    @classmethod
    def detect_language(cls, project_path: str) -> Dict[str, str]:
        result = {
            "language": "unknown",
            "build_tool": "unknown",
            "framework": "unknown",
            "platform": "backend",
            "test_framework": "unknown",
        }

        for filename, language in cls.LANGUAGE_FILES.items():
            filepath = os.path.join(project_path, filename)
            if os.path.exists(filepath):
                result["language"] = language
                result["build_tool"] = filename.split(".")[0]
                break

        result["framework"] = cls._detect_framework(project_path, result["language"])
        result["platform"] = cls._infer_platform(result)
        result["test_framework"] = cls._infer_test_framework(result)

        return result

    @classmethod
    def _detect_framework(cls, path: str, language: str) -> str:
        if language == "python":
            req_file = os.path.join(path, "requirements.txt")
            if os.path.exists(req_file):
                try:
                    content = open(req_file).read().lower()
                    if "fastapi" in content:
                        return "fastapi"
                    if "django" in content:
                        return "django"
                    if "flask" in content:
                        return "flask"
                except Exception:
                    pass
        elif language in ("javascript", "typescript"):
            pkg_file = os.path.join(path, "package.json")
            if os.path.exists(pkg_file):
                try:
                    pkg = json.load(open(pkg_file))
                    deps = {**pkg.get("dependencies", {}), **pkg.get("devDependencies", {})}
                    if "next" in deps:
                        return "nextjs"
                    if "react-native" in deps:
                        return "react-native"
                    if "react" in deps:
                        return "react"
                    if "vue" in deps:
                        return "vue"
                    if "express" in deps:
                        return "express"
                except Exception:
                    pass
        elif language == "dart":
            return "flutter"
        return "unknown"

    @classmethod
    def _infer_platform(cls, detection: Dict) -> str:
        framework = detection.get("framework", "")
        if framework in ("react-native", "flutter"):
            return "app"
        if framework in ("nextjs", "react", "vue"):
            return "web"
        return "backend"

    @classmethod
    def _infer_test_framework(cls, detection: Dict) -> str:
        lang = detection.get("language", "")
        framework = detection.get("framework", "")
        mapping = {
            "python": "pytest",
            "javascript": "jest",
            "typescript": "jest",
            "java": "junit5",
            "kotlin": "junit5",
            "go": "go_test",
            "swift": "xctest",
            "dart": "flutter_test",
        }
        return mapping.get(lang, "unknown")


class RunnerFactory:
    """Factory for creating test runners"""

    _runners: Dict[str, Type[BaseTestRunner]] = {}

    @classmethod
    def register(cls, language: str, runner_class: Type[BaseTestRunner]):
        cls._runners[language] = runner_class

    @classmethod
    def get_runner(
        cls,
        project_path: str,
        test_name: str = "",
        test_type: str = "unit",
    ) -> Optional[BaseTestRunner]:
        detection = LanguageDetector.detect_language(project_path)
        language = detection["language"]
        return cls.get_runner_by_language(
            language, test_name, test_type, detection.get("platform", "backend")
        )

    @classmethod
    def get_runner_by_language(
        cls,
        language: str,
        test_name: str = "",
        test_type: str = "unit",
        platform: str = "backend",
    ) -> Optional[BaseTestRunner]:
        runner_class = cls._runners.get(language)
        if not runner_class:
            logger.warning(f"No runner for language: {language}")
            return None
        return runner_class(test_name=test_name, test_type=test_type, platform=platform)

    @classmethod
    def list_supported_languages(cls):
        return list(cls._runners.keys())

    @classmethod
    def is_supported(cls, language: str) -> bool:
        return language in cls._runners


def _register_runners():
    """Auto-register available runners."""
    try:
        from app.ci.backend_runner import BackendTestRunner
        RunnerFactory.register("python", BackendTestRunner)
    except ImportError:
        pass
    try:
        from app.ci.web_runner import WebTestRunner
        RunnerFactory.register("javascript", WebTestRunner)
        RunnerFactory.register("typescript", WebTestRunner)
    except ImportError:
        pass
    try:
        from app.ci.flutter_runner import FlutterTestRunner
        RunnerFactory.register("dart", FlutterTestRunner)
    except ImportError:
        pass


_register_runners()
