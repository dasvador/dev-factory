"""Jinja 템플릿에 인라인으로 박힌 <script> 가 문법적으로 유효한지 본다.

⚠️ 이 파일이 있는 이유(2026-08-27): 프로젝트 설정 화면의 confirm 문구에 `\n` 대신
**실제 개행**이 들어가 문자열이 끊겼다. JS 는 파일 단위로 파싱되므로 그 한 줄이
인라인 스크립트 **전체**를 죽였고, 화면은 오류를 띄우는 대신 Overview·상세가
「로딩중...」에 영구히 멈춘 채로 남았다 — 서버는 200 을 주고 로그도 깨끗하다.
파이썬 테스트는 템플릿을 문자열로만 보므로 53개가 전부 초록이었다.

태그 균형 검사로는 못 잡는다(HTML 은 멀쩡했다). 유일하게 확실한 판정은 실제
파서에 먹여 보는 것이라 `node --check` 를 쓴다. node 가 없으면 skip 한다 —
이 검사는 있으면 좋은 게 아니라 **없으면 화면이 통째로 죽는** 자리를 지킨다.
"""
import re
import shutil
import subprocess
import tempfile
from pathlib import Path

import pytest

TEMPLATE_DIR = Path(__file__).resolve().parent.parent / "app" / "templates"
NODE = shutil.which("node")

# Jinja 식 `{{ ... }}` 는 JS 자리에서 값이므로 리터럴로 바꿔 파싱한다.
# 제어 태그 `{% ... %}` 는 중립화할 방법이 없어(반쪽 블록이 나온다) 그 블록만 건너뛴다.
_JINJA_EXPR = re.compile(r"\{\{.*?\}\}", re.S)
_JINJA_STMT = re.compile(r"\{%.*?%\}", re.S)
_SCRIPT = re.compile(r"<script\b([^>]*)>(.*?)</script>", re.S)


def _inline_scripts():
    """(템플릿명, 블록번호, 스크립트 본문) — 외부 src 와 제어태그 포함 블록은 제외."""
    for path in sorted(TEMPLATE_DIR.glob("*.html")):
        for i, (attrs, body) in enumerate(_SCRIPT.findall(path.read_text(encoding="utf-8"))):
            if "src=" in attrs or "type=" in attrs and "javascript" not in attrs:
                continue
            if not body.strip() or _JINJA_STMT.search(body):
                continue
            yield path.name, i, _JINJA_EXPR.sub("0", body)


CASES = list(_inline_scripts())


@pytest.mark.skipif(NODE is None, reason="node 없음 — JS 문법 검사 skip")
@pytest.mark.parametrize("name,idx,body", CASES, ids=[f"{n}#{i}" for n, i, _ in CASES])
def test_inline_script_parses(name, idx, body):
    with tempfile.NamedTemporaryFile("w", suffix=".js", delete=False, encoding="utf-8") as f:
        f.write(body)
        tmp = f.name
    try:
        r = subprocess.run([NODE, "--check", tmp], capture_output=True, text=True)
    finally:
        Path(tmp).unlink(missing_ok=True)
    assert r.returncode == 0, (
        f"{name} 의 인라인 <script> #{idx} 가 파싱되지 않는다. 이 한 곳이 그 페이지의 "
        f"모든 JS 를 죽인다(화면은 「로딩중」에서 멈추고 서버는 200 을 준다).\n"
        + r.stderr.strip()
    )


def test_settings_page_is_actually_covered():
    """커버리지 자체를 고정한다 — 위 수집기가 조용히 0건이 되면 이 파일은 무의미해진다."""
    assert any(n == "project_settings.html" for n, _, _ in CASES), (
        "project_settings.html 의 인라인 스크립트가 수집되지 않았다"
    )
