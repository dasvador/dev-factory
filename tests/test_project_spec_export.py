"""The dev appendix must never leave the system — not in an export, not in the API response.

Readers are QA and 기획자. The generator no longer writes an appendix, but specs created
before that still have one stored, so every path that hands a spec out strips it.
"""

import json
from datetime import datetime

import pytest

from app.api import project_spec as api

LEGACY = (
    "# 기능 사양서\n\n## 1. 인증\n- 로그인 화면에 「ログイン」 버튼이 있다.\n\n"
    "## 개발·운영 부록 (개발자용)\n\n### API·엔드포인트\n- `POST /api/auth/login`\n"
)


class _Spec:
    id = 7
    project_id = 218
    version = 4
    status = "completed"
    spec_markdown = LEGACY
    change_log = [{"id": 1, "title": "로그인"}]
    based_on_ticket_ids = [1]
    ticket_count = 1
    model = "opus"
    failure_reason = None
    kind = "ticket"
    source_data = None
    last_surveyed_commit = None
    created_time = datetime(2026, 7, 10, 14, 32, 50)
    updated_time = datetime(2026, 7, 14, 8, 33, 47)


class _ScreenSpec(_Spec):
    """v2 화면 기반 스펙 — export 는 증분 기준(source_data + last_surveyed_commit)을 담아야 한다."""
    kind = "screen"
    last_surveyed_commit = "abc1234def5678"
    source_data = {
        "screens": [{"id": "auth__login", "component_files": ["src/app/login/page.tsx"]}],
        "specs": {"auth__login": {"title": "로그인"}},
        "areas": {}, "flows": {}, "area_sections": {},
    }


class _Result:
    def __init__(self, obj):
        self._obj = obj

    def scalar_one_or_none(self):
        return self._obj


class _DB:
    """Answers the spec lookup, then the project lookup (json export)."""

    def __init__(self):
        self.calls = 0

    async def execute(self, *_a, **_k):
        self.calls += 1
        return _Result(_Spec() if self.calls == 1 else None)


@pytest.mark.asyncio
async def test_markdown_export_has_no_appendix():
    resp = await api.export_spec(7, format="md", db=_DB())
    body = resp.body.decode()
    assert "「ログイン」" in body
    assert "부록" not in body and "/api/auth/login" not in body


@pytest.mark.asyncio
async def test_json_export_has_no_appendix():
    resp = await api.export_spec(7, format="json", db=_DB())
    payload = json.loads(resp.body.decode())
    assert "「ログイン」" in payload["spec_markdown"]
    assert "부록" not in payload["spec_markdown"]
    assert payload["change_log"]  # change log still exported


def test_api_response_serves_product_spec_only():
    resp = api._to_response(_Spec(), project_name="care-dev2")
    assert "「ログイン」" in resp.spec_markdown
    assert "부록" not in resp.spec_markdown


class _ScreenDB:
    def __init__(self):
        self.calls = 0

    async def execute(self, *_a, **_k):
        self.calls += 1
        return _Result(_ScreenSpec() if self.calls == 1 else None)


@pytest.mark.asyncio
async def test_json_export_of_v2_carries_incremental_base():
    """전체 재조사 없이 import 만으로 증분이 되려면, export 가 증분 기준을 담아야 한다."""
    resp = await api.export_spec(7, format="json", db=_ScreenDB())
    payload = json.loads(resp.body.decode())
    assert payload["schema"] == 2
    assert payload["kind"] == "screen"
    assert payload["last_surveyed_commit"] == "abc1234def5678"
    # source_data 전체(화면 목록·스펙·영역)가 그대로 실려야 재조사 없이 기준이 된다.
    assert payload["source_data"]["screens"][0]["id"] == "auth__login"
    assert payload["source_data"]["specs"]["auth__login"]["title"] == "로그인"


@pytest.mark.asyncio
async def test_json_export_of_v1_omits_base():
    """v1(ticket) 은 증분 기준이 없다 — kind=ticket, source_data=None 이라 종전과 동일 동작."""
    resp = await api.export_spec(7, format="json", db=_DB())
    payload = json.loads(resp.body.decode())
    assert payload["kind"] == "ticket"
    assert payload["source_data"] is None
    assert payload["last_surveyed_commit"] is None
