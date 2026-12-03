"""
Bundle ID extraction utilities for mobile projects.

This module provides utilities for extracting app bundle IDs from
Flutter and React Native projects.
"""
from pathlib import Path
import re
import logging

logger = logging.getLogger(__name__)


def extract_bundle_id(project_path: str) -> str:
    """Extract app bundle ID from Flutter or React Native project.

    Attempts to extract the bundle ID from:
    1. Flutter iOS: ios/Runner.xcodeproj/project.pbxproj (PRODUCT_BUNDLE_IDENTIFIER)
    2. Android: android/app/build.gradle (applicationId)

    Args:
        project_path: Path to the project root directory

    Returns:
        Bundle ID string, or "com.example.app" as fallback
    """
    project_dir = Path(project_path)

    # Try Flutter iOS (ios/Runner.xcodeproj/project.pbxproj)
    ios_project = project_dir / "ios" / "Runner.xcodeproj" / "project.pbxproj"
    if ios_project.exists():
        try:
            with open(ios_project, 'r', encoding='utf-8') as f:
                content = f.read()
                match = re.search(r'PRODUCT_BUNDLE_IDENTIFIER\s*=\s*([^;]+);', content)
                if match:
                    bundle_id = match.group(1).strip()
                    # Skip test targets
                    if not bundle_id.endswith('Tests'):
                        logger.info(f"Extracted iOS bundle ID: {bundle_id}")
                        return bundle_id
        except Exception as e:
            logger.warning(f"Failed to extract iOS bundle ID: {e}")

    # Try Android (android/app/build.gradle)
    android_gradle = project_dir / "android" / "app" / "build.gradle"
    if android_gradle.exists():
        try:
            with open(android_gradle, 'r', encoding='utf-8') as f:
                content = f.read()
                match = re.search(r'applicationId\s+["\']([^"\']+)["\']', content)
                if match:
                    bundle_id = match.group(1).strip()
                    logger.info(f"Extracted Android bundle ID: {bundle_id}")
                    return bundle_id
        except Exception as e:
            logger.warning(f"Failed to extract Android bundle ID: {e}")

    # Fallback
    logger.warning("Could not extract bundle ID, using fallback")
    return "com.example.app"


class BundleUtils:
    """Utility class for extracting bundle IDs and package names from mobile projects."""

    @staticmethod
    def get_ios_bundle_id(project_path: str) -> str:
        """
        Extract iOS bundle ID from Flutter or React Native project.

        Args:
            project_path: Path to the project root directory

        Returns:
            iOS bundle ID string, or None if not found
        """
        project_dir = Path(project_path)

        # Try Flutter iOS (ios/Runner.xcodeproj/project.pbxproj)
        ios_project = project_dir / "ios" / "Runner.xcodeproj" / "project.pbxproj"
        if ios_project.exists():
            try:
                with open(ios_project, 'r', encoding='utf-8') as f:
                    content = f.read()
                    match = re.search(r'PRODUCT_BUNDLE_IDENTIFIER\s*=\s*([^;]+);', content)
                    if match:
                        bundle_id = match.group(1).strip()
                        # Skip test targets
                        if not bundle_id.endswith('Tests'):
                            logger.info(f"Extracted iOS bundle ID: {bundle_id}")
                            return bundle_id
            except Exception as e:
                logger.warning(f"Failed to extract iOS bundle ID: {e}")

        # Try Info.plist
        info_plist = project_dir / "ios" / "Runner" / "Info.plist"
        if info_plist.exists():
            try:
                with open(info_plist, 'r', encoding='utf-8') as f:
                    content = f.read()
                    # Look for CFBundleIdentifier
                    match = re.search(r'<key>CFBundleIdentifier</key>\s*<string>([^<]+)</string>', content)
                    if match:
                        bundle_id = match.group(1).strip()
                        # Skip variable references like $(PRODUCT_BUNDLE_IDENTIFIER)
                        if not bundle_id.startswith('$('):
                            logger.info(f"Extracted iOS bundle ID from Info.plist: {bundle_id}")
                            return bundle_id
            except Exception as e:
                logger.warning(f"Failed to extract iOS bundle ID from Info.plist: {e}")

        logger.warning("Could not extract iOS bundle ID")
        return None

    @staticmethod
    def get_android_package_name(project_path: str) -> str:
        """
        Extract Android package name from Flutter or React Native project.

        Args:
            project_path: Path to the project root directory

        Returns:
            Android package name string, or None if not found
        """
        project_dir = Path(project_path)

        # Try Android (android/app/build.gradle or build.gradle.kts)
        for gradle_file in ["build.gradle", "build.gradle.kts"]:
            android_gradle = project_dir / "android" / "app" / gradle_file
            if android_gradle.exists():
                try:
                    with open(android_gradle, 'r', encoding='utf-8') as f:
                        content = f.read()
                        # Try Kotlin DSL format first: applicationId = "..."
                        match = re.search(r'applicationId\s*=\s*["\']([^"\']+)["\']', content)
                        if not match:
                            # Try Groovy DSL format: applicationId "..."
                            match = re.search(r'applicationId\s+["\']([^"\']+)["\']', content)
                        if match:
                            package_name = match.group(1).strip()
                            logger.info(f"Extracted Android package name from {gradle_file}: {package_name}")
                            return package_name
                except Exception as e:
                    logger.warning(f"Failed to extract Android package name from {gradle_file}: {e}")

        # Try AndroidManifest.xml
        android_manifest = project_dir / "android" / "app" / "src" / "main" / "AndroidManifest.xml"
        if android_manifest.exists():
            try:
                with open(android_manifest, 'r', encoding='utf-8') as f:
                    content = f.read()
                    match = re.search(r'package="([^"]+)"', content)
                    if match:
                        package_name = match.group(1).strip()
                        logger.info(f"Extracted Android package name from AndroidManifest.xml: {package_name}")
                        return package_name
            except Exception as e:
                logger.warning(f"Failed to extract Android package name from AndroidManifest.xml: {e}")

        logger.warning("Could not extract Android package name")
        return None
