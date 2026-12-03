"""
Project Type Detection Utility

Detects whether a project is mobile (Flutter/React Native) or web (React).
Used for conditional loading of test guides and templates.
"""

import json
import os
from pathlib import Path
from typing import Literal


ProjectType = Literal["mobile", "web"]
ProjectFramework = Literal["flutter", "react_native", "react", "unknown"]


def detect_project_type(project_path: str) -> ProjectType:
    """
    Detect whether the project is mobile or web.

    Detection logic:
    1. pubspec.yaml exists → mobile (Flutter)
    2. package.json has react-native → mobile (React Native)
    3. package.json exists without react-native → web (React)
    4. Default → mobile (backwards compatibility)

    Args:
        project_path: Path to the project directory

    Returns:
        "mobile" or "web"
    """
    path = Path(project_path)

    # Check for Flutter project (pubspec.yaml)
    pubspec_path = path / "pubspec.yaml"
    if pubspec_path.exists():
        return "mobile"

    # Check package.json for React Native or React
    package_json_path = path / "package.json"
    if package_json_path.exists():
        try:
            with open(package_json_path, "r", encoding="utf-8") as f:
                package_data = json.load(f)

            dependencies = package_data.get("dependencies", {})
            dev_dependencies = package_data.get("devDependencies", {})
            all_deps = {**dependencies, **dev_dependencies}

            # React Native check
            if "react-native" in all_deps:
                return "mobile"

            # Pure React (web)
            if "react" in all_deps:
                return "web"
        except (json.JSONDecodeError, IOError):
            pass

    # Default to mobile for backwards compatibility
    return "mobile"


def get_project_framework(project_path: str) -> ProjectFramework:
    """
    Get the specific framework used in the project.

    Args:
        project_path: Path to the project directory

    Returns:
        "flutter", "react_native", "react", or "unknown"
    """
    path = Path(project_path)

    # Check for Flutter
    pubspec_path = path / "pubspec.yaml"
    if pubspec_path.exists():
        return "flutter"

    # Check package.json
    package_json_path = path / "package.json"
    if package_json_path.exists():
        try:
            with open(package_json_path, "r", encoding="utf-8") as f:
                package_data = json.load(f)

            dependencies = package_data.get("dependencies", {})
            dev_dependencies = package_data.get("devDependencies", {})
            all_deps = {**dependencies, **dev_dependencies}

            if "react-native" in all_deps:
                return "react_native"

            if "react" in all_deps:
                return "react"
        except (json.JSONDecodeError, IOError):
            pass

    return "unknown"


def get_web_app_base_url(project_path: str, default_port: int = 3000) -> str:
    """
    Extract the base URL for web app testing.

    Attempts to detect the port from package.json scripts.
    Falls back to localhost:3000.

    Args:
        project_path: Path to the project directory
        default_port: Default port if not detected

    Returns:
        Base URL string (e.g., "http://localhost:3000")
    """
    path = Path(project_path)
    package_json_path = path / "package.json"

    if package_json_path.exists():
        try:
            with open(package_json_path, "r", encoding="utf-8") as f:
                package_data = json.load(f)

            scripts = package_data.get("scripts", {})

            # Check common dev script names
            for script_name in ["dev", "start", "serve"]:
                script = scripts.get(script_name, "")

                # Look for port in script (e.g., --port 3001, -p 5173)
                if "--port" in script:
                    parts = script.split("--port")
                    if len(parts) > 1:
                        port_part = parts[1].strip().split()[0]
                        if port_part.isdigit():
                            return f"http://localhost:{port_part}"

                if "-p " in script:
                    parts = script.split("-p ")
                    if len(parts) > 1:
                        port_part = parts[1].strip().split()[0]
                        if port_part.isdigit():
                            return f"http://localhost:{port_part}"

                # Vite default port
                if "vite" in script.lower():
                    return "http://localhost:5173"

                # Next.js default port
                if "next" in script.lower():
                    return "http://localhost:3000"
        except (json.JSONDecodeError, IOError):
            pass

    return f"http://localhost:{default_port}"
