"""팩토리 자신의 저장소 위치 — WooDangTT 조직 소멸 후 개인 계정(dasvador)으로 (2026-10-03).

템플릿 저장소 주소가 여섯 곳에 박혀 있었다. 이제 `app/core/repo_defaults.py` 한 곳이고,
`FACTORY_TEMPLATE_REPO_URL` 로 바꿀 수 있다. DB 설정 없이 도는 보일러플레이트 푸시 스크립트만
같은 변수·기본값을 따로 읽는다 — 그 둘이 어긋나지 않게 여기서 묶는다.
"""
import os
import re
import subprocess
import sys
from pathlib import Path

from app.core import repo_defaults

ROOT = Path(__file__).resolve().parent.parent


def test_the_template_default_and_override():
    assert repo_defaults.template_repo_url({}) == "https://github.com/dasvador/project-default"
    assert repo_defaults.template_repo_url({"FACTORY_TEMPLATE_REPO_URL": "https://github.com/x/y/"}) \
        == "https://github.com/x/y"
    assert repo_defaults.FACTORY_REPO == "dasvador/dev-factory"


def test_every_user_of_the_template_reads_the_one_setting():
    from app.services.github_service import GitHubService

    assert GitHubService.TEMPLATE_REPO_URL == repo_defaults.template_repo_url()
    spec_gen = (ROOT / "app/api/spec_gen.py").read_text(encoding="utf-8")
    # per stack since the stack choice (#69) — the Next.js stack still lands on the one setting
    assert '"repository_url": template_for_stack(stack),' in spec_gen
    assert repo_defaults.template_for_stack(None) == repo_defaults.template_for_stack("nextjs") \
        == repo_defaults.template_repo_url()


def test_the_standalone_push_script_has_the_same_default_and_variable():
    env = {k: v for k, v in os.environ.items() if k != "FACTORY_TEMPLATE_REPO_URL"}
    code = ("import importlib.util, sys; s = importlib.util.spec_from_file_location('p', sys.argv[1]); "
            "m = importlib.util.module_from_spec(s); s.loader.exec_module(m); print(m.TEMPLATE_REPO_URL)")
    script = str(ROOT / "scripts/push_boilerplate_to_template.py")
    out = subprocess.run([sys.executable, "-c", code, script], capture_output=True, text=True, env=env, timeout=60)
    assert out.stdout.strip() == repo_defaults.DEFAULT_TEMPLATE_REPO_URL, out.stderr
    out = subprocess.run([sys.executable, "-c", code, script], capture_output=True, text=True,
                         env={**env, "FACTORY_TEMPLATE_REPO_URL": "https://github.com/x/t"}, timeout=60)
    assert out.stdout.strip() == "https://github.com/x/t", out.stderr


def test_no_live_reference_to_the_gone_org_remains():
    """Comments may still mention WooDangTT as history; code must not point at it."""
    offenders = []
    for base in ("app", "scripts"):
        for path in (ROOT / base).rglob("*.py"):
            for n, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
                code = line.split("#", 1)[0]
                if re.search(r"""["']https://github\.com/WooDangTT/|["']WooDangTT["']|["']WooDangTT/""", code):
                    offenders.append(f"{path.relative_to(ROOT)}:{n}")
    assert not offenders, offenders
