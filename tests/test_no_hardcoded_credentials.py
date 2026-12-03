"""
Regression test: Ensure no hardcoded credentials exist in prompt templates or documentation files.
"""
import os
import pytest

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

# Sensitive values that must never appear in prompt templates or docs
SENSITIVE_VALUES = [
    "factory-dev-1107",
]

# Pattern for OpenAI API keys (prefix is enough to detect)
OPENAI_KEY_PREFIX = "sk-proj-1uNI"


def _get_files_to_scan():
    """Collect prompt template .md files and CLAUDE.md for scanning."""
    files = []
    templates_dir = os.path.join(PROJECT_ROOT, "app", "prompt_templates")
    if os.path.isdir(templates_dir):
        for fname in os.listdir(templates_dir):
            if fname.endswith(".md"):
                files.append(os.path.join(templates_dir, fname))

    claude_md = os.path.join(PROJECT_ROOT, "CLAUDE.md")
    if os.path.isfile(claude_md):
        files.append(claude_md)

    return files


class TestNoHardcodedCredentials:
    """Verify that hardcoded credentials are not present in prompt templates or CLAUDE.md."""

    def test_no_hardcoded_mysql_password_in_templates(self):
        """MySQL password must not appear as a hardcoded fallback value."""
        for filepath in _get_files_to_scan():
            content = open(filepath, encoding="utf-8").read()
            for val in SENSITIVE_VALUES:
                assert val not in content, (
                    f"Hardcoded credential '{val}' found in {os.path.basename(filepath)}"
                )

    def test_no_openai_api_key_in_claude_md(self):
        """OpenAI API key must not be exposed in plain text in CLAUDE.md."""
        claude_md = os.path.join(PROJECT_ROOT, "CLAUDE.md")
        if not os.path.isfile(claude_md):
            pytest.skip("CLAUDE.md not found")
        content = open(claude_md, encoding="utf-8").read()
        assert OPENAI_KEY_PREFIX not in content, (
            f"OpenAI API key (prefix '{OPENAI_KEY_PREFIX}') found in CLAUDE.md"
        )
