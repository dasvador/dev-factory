"""Step 6 — which column a card is in."""
import types
from datetime import datetime, timedelta

from app.services.board import is_card, stage_of


def _t(**kw):
    base = {"id": 7, "status": "completed", "pr_state": None, "deploy_state": None,
            "work_branch": "ticket/7", "merged_at": None}
    return types.SimpleNamespace(**{**base, **kw})


def test_stage_of():
    now = datetime.now()
    assert stage_of(_t(status="registered")) == "접수"
    assert stage_of(_t(status="processing")) == "개발"
    assert stage_of(_t(pr_state="open")) == "검토"
    assert stage_of(_t(pr_state="checks_failed")) == "검토"
    assert stage_of(_t(pr_state="conflict")) == "확인 필요"
    assert stage_of(_t(status="failed")) == "확인 필요"
    assert stage_of(_t(pr_state="merged", deploy_state="failed")) == "확인 필요"
    assert stage_of(_t(pr_state="merged", merged_at=now)) == "staging"
    assert stage_of(_t(pr_state="merged", merged_at=now), promoted_at=now + timedelta(minutes=1)) == "prod"
    assert stage_of(_t(pr_state="merged", merged_at=now), promoted_at=now - timedelta(minutes=1)) == "staging"
    assert stage_of(_t(pr_state="closed")) is None
    assert stage_of(_t(status="canceled")) is None


def test_fix_tickets_are_not_cards():
    assert is_card(_t()) and is_card(_t(work_branch=None))
    assert not is_card(_t(id=9, work_branch="ticket/7"))
