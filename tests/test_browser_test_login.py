"""Browser Test E2E login: uses a per-project persistent account via the UI,
never reverse-engineers auth / touches the DB."""
import json

import pytest

from app.services import browser_test_service as bts
from app.services.browser_test_service import BrowserTestService


@pytest.fixture
def creds_file(tmp_path, monkeypatch):
    p = tmp_path / "creds.json"
    p.write_text(json.dumps({"80": {"email": "dev_common@example.com", "password": "12345678123$"}}))
    monkeypatch.setattr(bts, "_BROWSER_TEST_CREDS_PATH", p)
    return p


def test_load_credentials(creds_file):
    assert bts._load_test_credentials(80) == ("dev_common@example.com", "12345678123$")
    assert bts._load_test_credentials(999) is None  # not configured


def test_load_credentials_missing_file(tmp_path, monkeypatch):
    monkeypatch.setattr(bts, "_BROWSER_TEST_CREDS_PATH", tmp_path / "nope.json")
    assert bts._load_test_credentials(80) is None


def test_login_section_with_cred(creds_file):
    s = BrowserTestService()._login_section(80)
    assert "dev_common@example.com" in s
    assert "12345678123$" in s
    low = s.lower()
    assert "do not sign up" in low            # no signup (email code unreachable)
    assert "database" in low and "shell" in low  # no DB/shell hacking


def test_login_section_without_cred(creds_file):
    s = BrowserTestService()._login_section(999)
    assert "no E2E test account configured" in s


def test_full_prompt_uses_real_cred_no_hardcode(creds_file):
    p = BrowserTestService()._build_test_prompt(80, "FACTORY", "http://x", "desc", mode="full")
    assert "dev_common@example.com" in p
    assert "test@example.com" not in p     # old non-existent hardcoded account gone
    assert "Test1234!" not in p


def test_diff_prompt_uses_login_section(creds_file):
    diff_ctx = {
        "file_list": ["src/app/page.tsx"],
        "production_files": ["src/app/page.tsx"],
        "diff_text": "x", "base_commit": "a" * 12, "head_commit": "b" * 12,
    }
    p = BrowserTestService()._build_test_prompt(
        80, "FACTORY", "http://x", "desc", mode="diff", diff_context=diff_ctx)
    assert "dev_common@example.com" in p
    assert "test@example.com" not in p


# ---- never drive an identity provider's own sign-in page (Kakao ban, 2026-07-28) ----
#
# The agent used to click "카카오 로그인" and carry on into kauth.kakao.com. Running that
# every 10 minutes from the factory's IP got the shared dev account banned for the whole
# team, and only Kakao can lift it. The rule must hold in BOTH credential branches: having
# an email/password account is no license to fall back to social sign-in when it fails.

_PROVIDERS = ("Kakao", "Google", "LINE", "Naver", "Apple", "GitHub", "Facebook")


def _asserts_external_rule(text: str):
    low = text.lower()
    assert "never open an identity provider" in low
    assert "external oauth only" in low          # the bug title to report instead
    for provider in _PROVIDERS:
        assert provider in text


def test_login_section_forbids_external_oauth_with_cred(creds_file):
    _asserts_external_rule(BrowserTestService()._login_section(80))


def test_login_section_forbids_external_oauth_without_cred(creds_file):
    # p90 is this case: Kakao is the ONLY way in and no account is configured.
    s = BrowserTestService()._login_section(999)
    assert "no E2E test account configured" in s
    _asserts_external_rule(s)


def test_login_section_names_the_app_origin(creds_file):
    s = BrowserTestService()._login_section(80, "http://13.192.236.136:3090")
    assert "http://13.192.236.136:3090" in s
    # without a URL the rule still stands, just phrased generically
    assert "the app's own origin" in BrowserTestService()._login_section(80)


@pytest.mark.parametrize("project_id", [80, 999])  # with and without credentials
def test_both_prompts_carry_external_oauth_rule(creds_file, project_id):
    svc = BrowserTestService()
    full = svc._build_test_prompt(project_id, "FACTORY", "http://x", "desc", mode="full")
    diff = svc._build_test_prompt(
        project_id, "FACTORY", "http://x", "desc", mode="diff",
        diff_context={
            "file_list": ["src/app/page.tsx"],
            "production_files": ["src/app/page.tsx"],
            "diff_text": "x", "base_commit": "a" * 12, "head_commit": "b" * 12,
        },
    )
    for prompt in (full, diff):
        _asserts_external_rule(prompt)
        assert "http://x" in prompt  # the origin the agent must not leave
