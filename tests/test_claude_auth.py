"""FACTORY_CLAUDE_AUTH — the subscription → API-key switch. `auto` (the default) must leave today's
behaviour exactly as it is; `api_key` must keep the subscription out of every path that could
otherwise decide who pays."""
import pytest

from app.core import claude_auth
from app.services.sandbox_runner import DEFAULT_IMAGE as IMAGE, SandboxConfig, wrap_phase

CMD = ["claude", "--print"]


def _container_keys(command):
    head = command[:command.index(IMAGE)]
    return [head[i + 1] for i, a in enumerate(head) if a == "-e" and "=" not in head[i + 1]]


def _token_file(tmp_path):
    f = tmp_path / "claude_oauth_token"
    f.write_text("sk-ant-oat01-SUBSCRIPTION\n")
    return f


@pytest.mark.parametrize("value,mode", [(None, "auto"), ("", "auto"), ("API_KEY", "api_key"),
                                        ("subscription", "subscription"), ("keys", "auto")])
def test_the_mode_defaults_to_today(value, mode, monkeypatch):
    env = {} if value is None else {"FACTORY_CLAUDE_AUTH": value}
    assert claude_auth.auth_mode(env) == mode


def test_problems_name_a_typo_and_a_missing_key():
    assert claude_auth.problems({}) == []
    assert "not one of" in claude_auth.problems({"FACTORY_CLAUDE_AUTH": "keys"})[0]
    assert "ANTHROPIC_API_KEY is not set" in claude_auth.problems({"FACTORY_CLAUDE_AUTH": "api_key"})[0]
    assert claude_auth.problems({"FACTORY_CLAUDE_AUTH": "api_key", "ANTHROPIC_API_KEY": "sk-ant-api03-x"}) == []


# ------------------------------------------------------------------ host model CLIs ----

def test_host_cli_env_keeps_the_subscription_token_unless_api_key_mode():
    from app.services.claude_pty_runtime import model_cli_env
    base = {"PATH": "/bin", "CLAUDE_CODE_OAUTH_TOKEN": "sk-ant-oat01-x", "ANTHROPIC_API_KEY": "sk-ant-api03-y"}
    assert "CLAUDE_CODE_OAUTH_TOKEN" in model_cli_env(base_env=base)                     # auto: as today
    env = model_cli_env(base_env={**base, "FACTORY_CLAUDE_AUTH": "api_key"})
    assert "CLAUDE_CODE_OAUTH_TOKEN" not in env and env["ANTHROPIC_API_KEY"] == "sk-ant-api03-y"


# ------------------------------------------------------------------ containers ----

def test_a_chat_container_reads_the_token_file_only_outside_api_key_mode(tmp_path, monkeypatch):
    f = _token_file(tmp_path)
    monkeypatch.setattr("app.services.llm_trace.register_secret", lambda s: None)
    cfg = SandboxConfig(mode="docker", chat_mode="docker", auth_file=str(f))
    monkeypatch.delenv("FACTORY_CLAUDE_AUTH", raising=False)
    spec = wrap_phase(command=CMD, cwd="/tmp", env={}, phase_name="chat_turn", config=cfg)
    assert spec.env.get("CLAUDE_CODE_OAUTH_TOKEN") == "sk-ant-oat01-SUBSCRIPTION"          # auto: as today
    monkeypatch.setenv("FACTORY_CLAUDE_AUTH", "api_key")
    spec = wrap_phase(command=CMD, cwd="/tmp", env={"ANTHROPIC_API_KEY": "sk-ant-api03-y"},
                      phase_name="chat_turn", config=cfg)
    keys = _container_keys(spec.command)
    assert "CLAUDE_CODE_OAUTH_TOKEN" not in keys and "CLAUDE_CODE_OAUTH_TOKEN" not in spec.env
    assert "ANTHROPIC_API_KEY" in keys
    spec = wrap_phase(command=CMD, cwd="/tmp", env={}, phase_name="chat_turn", config=cfg)
    assert "CLAUDE_CODE_OAUTH_TOKEN" not in spec.env                                     # no key → no fallback


def test_a_ticket_container_does_not_pass_the_subscription_token_in_api_key_mode(monkeypatch):
    env = {"CLAUDE_CODE_OAUTH_TOKEN": "sk-ant-oat01-x", "ANTHROPIC_API_KEY": "sk-ant-api03-y"}
    cfg = SandboxConfig(mode="docker", auth_file="")
    monkeypatch.delenv("FACTORY_CLAUDE_AUTH", raising=False)
    assert "CLAUDE_CODE_OAUTH_TOKEN" in _container_keys(
        wrap_phase(command=CMD, cwd="/tmp/w", env=env, phase_name="execute_ticket", config=cfg).command)
    monkeypatch.setenv("FACTORY_CLAUDE_AUTH", "api_key")
    keys = _container_keys(wrap_phase(command=CMD, cwd="/tmp/w", env=env, phase_name="execute_ticket", config=cfg).command)
    assert "CLAUDE_CODE_OAUTH_TOKEN" not in keys and "ANTHROPIC_API_KEY" in keys


# ------------------------------------------------------------------ the isolated PR reviewer ----

def test_the_reviewer_prefers_the_subscription_today_and_the_key_in_api_key_mode(tmp_path, monkeypatch):
    from app.services import factory_verify
    monkeypatch.setenv("FACTORY_SANDBOX_AUTH_FILE", str(_token_file(tmp_path)))
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-api03-y")
    monkeypatch.delenv("FACTORY_CLAUDE_AUTH", raising=False)
    assert factory_verify._review_auth_env() == {"CLAUDE_CODE_OAUTH_TOKEN": "sk-ant-oat01-SUBSCRIPTION",
                                                 "ANTHROPIC_API_KEY": ""}                  # auto: as today
    monkeypatch.setenv("FACTORY_CLAUDE_AUTH", "api_key")
    assert factory_verify._review_auth_env() == {"ANTHROPIC_API_KEY": "sk-ant-api03-y", "CLAUDE_CODE_OAUTH_TOKEN": ""}
    monkeypatch.delenv("ANTHROPIC_API_KEY")
    assert factory_verify._review_auth_env() == {}                                       # no key: skip, not the token


# ------------------------------------------------------------------ rate limits ----

def test_the_cooldown_is_short_for_an_api_key_and_unchanged_otherwise():
    from app.services.llm_gateway import cooldown_seconds
    assert cooldown_seconds({}) == 900
    assert cooldown_seconds({"FACTORY_CLAUDE_AUTH": "api_key"}) == 60
    assert cooldown_seconds({"FACTORY_CLAUDE_AUTH": "api_key", "FACTORY_LLM_COOLDOWN_SECONDS": "300"}) == 300


def test_an_api_429_is_already_a_rate_limit_and_a_bare_identifier_is_not():
    """No new pattern: the API's 429 message says "rate limit" in words, which the existing loose
    list already catches on a failed call — and an identifier in a work summary must not stop every
    worker (review: adding "rate_limit_error" did exactly that)."""
    from app.services.llm_gateway import is_rate_limited
    err = ('API Error: 429 {"type":"error","error":{"type":"rate_limit_error","message":'
           '"Number of request tokens has exceeded your per-minute rate limit"}}')
    assert is_rate_limited("failed", err)
    assert not is_rate_limited("failed", "Patch failed; the handler maps rate_limit_error to a 429 page")


# ------------------------------------------------------------------ every model call ----

def test_every_call_env_blanks_the_subscription_token_only_in_api_key_mode(monkeypatch):
    """The ticket PTY phases, the SDK and the rule reviewer inherit the factory's whole env; the
    gateway's per-call env is merged last, so its empty values override the inherited token."""
    from app.services import llm_gateway as gw
    monkeypatch.setattr("app.services.llm_trace.cli_env", lambda **k: {"TRACEPARENT": "00-x"})
    h = gw.LlmCallHandle.__new__(gw.LlmCallHandle)
    h.trace_id, h.span_id, h.timeout_seconds, h.environ = "t", "s", 60, {}
    monkeypatch.delenv("FACTORY_CLAUDE_AUTH", raising=False)
    assert h.cli_env() == {"TRACEPARENT": "00-x"}                                       # auto: as today
    monkeypatch.setenv("FACTORY_CLAUDE_AUTH", "api_key")
    assert h.cli_env() == {"TRACEPARENT": "00-x", "CLAUDE_CODE_OAUTH_TOKEN": "", "CLAUDE_CODE_OAUTH_REFRESH_TOKEN": ""}
    inherited = {"CLAUDE_CODE_OAUTH_TOKEN": "sk-ant-oat01-x", "ANTHROPIC_API_KEY": "sk-ant-api03-y"}
    child = {**inherited, **h.cli_env()}                                                # how callers merge it
    assert child["CLAUDE_CODE_OAUTH_TOKEN"] == "" and child["ANTHROPIC_API_KEY"] == "sk-ant-api03-y"

    def boom(**k):
        raise RuntimeError("no tracing")
    monkeypatch.setattr("app.services.llm_trace.cli_env", boom)
    assert h.cli_env()["CLAUDE_CODE_OAUTH_TOKEN"] == ""                                  # even when tracing fails


def test_the_ticket_runtime_env_drops_the_token_in_api_key_mode():
    from app.services.claude_pty_runtime import build_runtime_env
    base = {"PATH": "/bin", "CLAUDE_CODE_OAUTH_TOKEN": "sk-ant-oat01-x"}
    assert build_runtime_env(base)["CLAUDE_CODE_OAUTH_TOKEN"] == "sk-ant-oat01-x"
    assert "CLAUDE_CODE_OAUTH_TOKEN" not in build_runtime_env({**base, "FACTORY_CLAUDE_AUTH": "api_key"})
