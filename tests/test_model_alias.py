"""모델 별칭 표는 `model_alias.MODELS` 한 곳이다 — 일반판과 롱컨텍스트판이 같은 표에 있다."""
from app.services import context_budget, model_alias


def test_context_budget_uses_the_same_table():
    # 예전엔 롱컨텍스트 표가 context_budget 에 따로 있어서 "sonnet 이 무슨 모델인가"가 두 파일로 갈렸다
    assert context_budget.LONG_CONTEXT_MODELS is model_alias.LONG_CONTEXT_MODELS
    assert context_budget.DEFAULT_LONG_CONTEXT_MODEL == model_alias.DEFAULT_LONG_CONTEXT_MODEL


def test_every_alias_has_both_forms_and_they_are_derived_from_models():
    for alias, forms in model_alias.MODELS.items():
        assert set(forms) == {"standard", "long"}
        assert model_alias.MODEL_ALIASES[alias] == forms["standard"]
        assert model_alias.LONG_CONTEXT_MODELS[alias] == forms["long"]
        assert forms["long"].endswith("[1m]")


def test_sonnet_stays_on_4_6_and_opus_is_pinned():
    # sonnet-4-6 은 토큰 배율 때문에 일부러 고정 — 올리려면 tests/test_ticket_model_is_pinned.py 의 배율부터 다시 잴 것
    assert model_alias.resolve_model_alias("sonnet") == "claude-sonnet-4-6"
    # opus 는 CLI 에 맡기지 않고 고정
    assert model_alias.resolve_model_alias("opus") == "claude-opus-5"


def test_unknown_values_pass_through():
    for v in (None, "", "default", "haiku", "claude-opus-5[1m]"):
        assert model_alias.resolve_model_alias(v) == v
