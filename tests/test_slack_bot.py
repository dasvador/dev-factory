"""scripts/slack_bot.py — 명령 해석, 허용 목록(fail-closed), 채널 연결, 질문 답 전달."""
import importlib.util
from pathlib import Path

import pytest

_spec = importlib.util.spec_from_file_location(
    "slack_bot", Path(__file__).resolve().parents[1] / "scripts" / "slack_bot.py")
bot = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(bot)


class FakeFactory:
    base_url = "http://f"

    def __init__(self, answer=None):
        self.tickets, self.asked = [], []
        self.answer = answer or {"status": "completed", "answer_text": "답"}

    def projects(self):
        return [{"id": 206, "name": "memo-app", "is_active": True}]

    def upload_attachment(self, name, data, mime):
        self.uploads = getattr(self, "uploads", []) + [(name, data, mime)]
        return 100 + len(self.uploads)

    def register_ticket(self, pid, text, attachment_ids=None):
        self.tickets.append((pid, text) + ((attachment_ids,) if attachment_ids else ()))
        return {"status": "processing"}

    def ask(self, pid, text, files=None):
        self.asked.append((pid, text) + ((files,) if files else ()))
        return 7

    def question(self, qid):
        return self.answer


@pytest.fixture
def said(monkeypatch, tmp_path):
    monkeypatch.setattr(bot, "STATE_FILE", tmp_path / "state.json")
    monkeypatch.setattr(bot, "FACTORY_HOME", tmp_path)
    out = []
    return out, (lambda text, thread_ts=None: out.append(text))


def test_parse_command_strips_the_mention_and_maps_korean_verbs():
    assert bot.parse_command("<@U123> 질문 로그인 어떻게 돼?") == ("question", "로그인 어떻게 돼?")
    assert bot.parse_command("티켓 버튼 색 바꿔줘") == ("ticket", "버튼 색 바꿔줘")
    assert bot.parse_command("프로젝트 206") == ("project", "206")
    assert bot.parse_command("") == ("help", "")
    assert bot.parse_command("안녕") == ("help", "")


def test_an_empty_allow_list_refuses_everyone(said):
    out, say = said
    f = FakeFactory()
    bot.handle(f, set(), user="U1", channel="C1", text="티켓 뭔가", say=say)
    assert f.tickets == [] and "허용되지 않은" in out[0]


def test_a_ticket_needs_a_linked_project_then_goes_to_it(said):
    out, say = said
    f = FakeFactory()
    bot.handle(f, {"U1"}, user="U1", channel="C1", text="티켓 버튼 색", say=say)
    assert f.tickets == [] and "연결된 프로젝트가 없습니다" in out[-1]

    bot.handle(f, {"U1"}, user="U1", channel="C1", text="프로젝트 206", say=say)
    assert bot.channel_project("C1") == 206
    bot.handle(f, {"U1"}, user="U1", channel="C1", text="티켓 버튼 색", say=say)
    assert f.tickets == [(206, "버튼 색")]
    assert bot.channel_project("C2") is None                      # 채널마다 따로


def test_mention_files_go_up_as_ticket_attachments_and_question_files(said):
    out, say = said
    f = FakeFactory()
    bot.set_channel_project("C1", 206)
    files = [("a.png", b"img", "image/png")]
    bot.handle(f, {"U1"}, user="U1", channel="C1", text="티켓 이 화면", say=say, load_files=lambda: files)
    assert f.uploads == files and f.tickets == [(206, "이 화면", [101])] and "첨부 1개" in out[-1]
    bot.handle(f, {"U1"}, user="U1", channel="C1", text="질문 이건?", say=say, load_files=lambda: files)
    assert f.asked == [(206, "이건?", files)]


def test_files_of_a_refused_request_are_never_downloaded(said):
    out, say = said
    def boom():
        raise AssertionError("거절할 요청의 파일을 받았다")
    bot.handle(FakeFactory(), set(), user="U9", channel="C1", text="티켓 x", say=say, load_files=boom)
    assert "허용되지 않은" in out[-1]


class _Resp:
    def __init__(self, status, ctype, content=b"x"):
        self.status_code, self.headers, self.content = status, {"content-type": ctype}, content


def test_slack_login_html_instead_of_the_file_is_a_permission_error():
    """files:read 가 없으면 슬랙은 로그인 HTML 을 200 으로 준다 — 그걸 첨부로 올리면 안 된다."""
    f = [{"name": "a.png", "mimetype": "image/png", "size": 3, "url_private_download": "u"}]
    with pytest.raises(RuntimeError, match="files:read"):
        bot.download_slack_files(f, "t", get=lambda u: _Resp(200, "text/html; charset=utf-8"))
    got = bot.download_slack_files(f, "t", get=lambda u: _Resp(200, "image/png", b"png"))
    assert got == [("a.png", b"png", "image/png")]


def test_an_oversized_slack_file_is_refused_before_download():
    f = [{"name": "big.mov", "size": bot.MAX_SLACK_FILE_BYTES + 1, "url_private_download": "u"}]
    with pytest.raises(RuntimeError, match="MB"):
        bot.download_slack_files(f, "t", get=lambda u: pytest.fail("내려받으면 안 된다"))


def test_linking_an_unknown_project_is_refused(said):
    out, say = said
    bot.handle(FakeFactory(), {"U1"}, user="U1", channel="C1", text="프로젝트 999", say=say)
    assert bot.channel_project("C1") is None and "없습니다" in out[-1]


def test_a_question_answer_is_posted_in_chunks(said, monkeypatch):
    out, say = said
    monkeypatch.setattr(bot, "QUESTION_POLL_SECONDS", 0)
    long = "줄\n" * 3000
    bot._wait_answer(FakeFactory({"status": "completed", "answer_text": long}), 7, say, "ts")
    assert len(out) > 1 and "".join(out) == long and all(len(p) <= bot.SLACK_TEXT_LIMIT for p in out)


def test_a_failed_question_reports_the_reason(said, monkeypatch):
    out, say = said
    monkeypatch.setattr(bot, "QUESTION_POLL_SECONDS", 0)
    bot._wait_answer(FakeFactory({"status": "failed", "failure_reason": "timeout"}), 7, say, "ts")
    assert out == ["질문 #7 처리 실패: timeout"]


def test_chunk_text_splits_a_single_overlong_line():
    parts = bot.chunk_text("a" * 10, limit=4)
    assert parts == ["aaaa", "aaaa", "aa"]


def test_env_file_parsing(tmp_path):
    p = tmp_path / "e"
    p.write_text("# c\nSLACK_BOT_TOKEN=xoxb-1\n\nSLACK_ALLOWED_USERS= U1 , U2 \n")
    env = bot.load_env_file(p)
    assert env["SLACK_BOT_TOKEN"] == "xoxb-1"
    assert bot.allowed_users(env["SLACK_ALLOWED_USERS"]) == {"U1", "U2"}


# ------------------------------------------------------------------ ticket watch ----

class WatchFactory(FakeFactory):
    def __init__(self):
        super().__init__()
        self.active, self.done = {}, {}

    def active_tickets(self, pid):
        return {tid: t for tid, t in self.active.items() if t["project_id"] == pid}

    def ticket(self, tid):
        return self.done[tid]

    deployments: dict = {}
    ci: list = []

    def deployment(self, tid):
        return self.deployments.get(tid)

    def ci_requests(self, pid):
        return self.ci


@pytest.fixture
def posts(said):
    out = []
    return out, (lambda ch, text, ts: out.append((ch, ts, text)))


def _t(tid, pid=206, req=None, title="t", status="processing", **kw):
    return {"id": tid, "project_id": pid, "request_text": req, "title": title, "status": status, **kw}


def test_first_poll_only_seeds_then_a_finished_ticket_is_announced_in_the_channel(posts):
    out, post = posts
    bot.set_channel_project("C1", 206)
    f = WatchFactory()
    f.active = {1: _t(1)}
    bot.poll_tickets_once(f, post)
    assert out == []                                            # 기동 직후 몰아서 알리지 않음

    f.active = {}
    f.done = {1: _t(1, title="버튼 색", status="completed")}
    bot.poll_tickets_once(f, post)
    assert len(out) == 1 and out[0][0] == "C1" and out[0][1] is None
    assert "✅" in out[0][2] and "버튼 색" in out[0][2] and "detail=1" in out[0][2]


def test_a_slack_request_is_tied_to_its_ticket_and_answered_in_that_thread(posts):
    out, post = posts
    bot.set_channel_project("C1", 206)
    f = WatchFactory()
    bot.poll_tickets_once(f, post)                              # seed: 진행 중 없음
    bot.remember_request(206, "버튼 색 바꿔줘", "C1", "111.1")

    f.active = {5: _t(5, req="버튼 색 바꿔줘", title="버튼 색 변경")}
    bot.poll_tickets_once(f, post)
    assert out[-1][:2] == ("C1", "111.1") and "🎫" in out[-1][2]

    f.active = {}
    f.done = {5: _t(5, status="failed", title="버튼 색 변경", failure_reason="build")}
    bot.poll_tickets_once(f, post)
    assert out[-1][:2] == ("C1", "111.1") and "❌" in out[-1][2] and "build" in out[-1][2]


def test_canceled_tickets_and_unlinked_projects_are_silent(posts):
    out, post = posts
    bot.set_channel_project("C1", 206)
    f = WatchFactory()
    f.active = {1: _t(1), 2: _t(2, pid=999)}
    bot.poll_tickets_once(f, post)
    f.active = {}
    f.done = {1: _t(1, status="canceled"), 2: _t(2, pid=999, status="completed")}
    bot.poll_tickets_once(f, post)
    assert out == []


def _complete_slack_ticket(f, post, tid=5):
    """슬랙 요청 → 티켓 생성 → 완료까지 진행한 상태를 만든다."""
    bot.set_channel_project("C1", 206)
    bot.poll_tickets_once(f, post)
    bot.remember_request(206, "버튼 색", "C1", "111.1")
    f.active = {tid: _t(tid, req="버튼 색")}
    bot.poll_tickets_once(f, post)
    f.active = {}
    f.done = {tid: _t(tid, status="completed", commit_hash="c0ffee")}
    bot.poll_tickets_once(f, post)


def test_deploy_success_is_announced_once_in_the_same_thread(posts):
    out, post = posts
    f = WatchFactory()
    f.deployments, f.ci = {}, []
    _complete_slack_ticket(f, post)
    n = len(out)
    f.deployments = {5: {"status": "RUNNING"}}
    bot.poll_tickets_once(f, post)
    assert len(out) == n                                         # 진행 중엔 조용히
    f.deployments = {5: {"status": "SUCCEEDED", "deploy_url": "http://localhost:4000"}}
    bot.poll_tickets_once(f, post)
    bot.poll_tickets_once(f, post)
    assert len(out) == n + 1
    assert out[-1][:2] == ("C1", "111.1") and "🚀" in out[-1][2] and "localhost:4000" in out[-1][2]


def test_a_failed_deploy_reports_its_error(posts):
    out, post = posts
    f = WatchFactory()
    f.deployments, f.ci = {}, []
    _complete_slack_ticket(f, post)
    f.deployments = {5: {"status": "FAILED", "error_message": "port busy"}}
    bot.poll_tickets_once(f, post)
    assert "배포 실패" in out[-1][2] and "port busy" in out[-1][2]


def test_ci_failure_means_no_deploy_and_says_so(posts):
    """CI 가 테스트·빌드로 막히면 배포 기록은 오지 않는다 — 그걸 알린다."""
    out, post = posts
    f = WatchFactory()
    f.deployments = {}
    f.ci = [{"commit_hash": "other", "status": "COMPLETED"},
            {"commit_hash": "c0ffee", "status": "ESCALATED", "escalation_reason": "build failed"}]
    _complete_slack_ticket(f, post)
    assert "CI" in out[-1][2] and "build failed" in out[-1][2]
    assert bot._read_state()["deploys"] == {}


def test_ci_completed_is_not_taken_as_deployed(posts):
    """CI COMPLETED 는 배포 성공이 아니다(배포 실패도 COMPLETED) — 배포 기록을 기다린다."""
    out, post = posts
    f = WatchFactory()
    f.deployments = {}
    f.ci = [{"commit_hash": "c0ffee", "status": "COMPLETED"}]
    _complete_slack_ticket(f, post)
    assert "🚀" not in out[-1][2] and "5" in bot._read_state()["deploys"]


def test_no_deploy_result_within_the_wait_is_reported(posts, monkeypatch):
    out, post = posts
    f = WatchFactory()
    f.deployments, f.ci = {}, []
    _complete_slack_ticket(f, post)
    monkeypatch.setattr(bot, "DEPLOY_WAIT_SECONDS", -1)
    bot.poll_tickets_once(f, post)
    assert "⚠️" in out[-1][2] and "배포 기록 없음" in out[-1][2]


def test_a_ticket_without_a_commit_waits_for_no_deploy(posts):
    out, post = posts
    f = WatchFactory()
    f.deployments, f.ci = {}, []
    bot.set_channel_project("C1", 206)
    f.active = {1: _t(1)}
    bot.poll_tickets_once(f, post)
    f.active, f.done = {}, {1: _t(1, status="completed")}       # commit_hash 없음(예: 변경 없음)
    bot.poll_tickets_once(f, post)
    assert bot._read_state().get("deploys") == {}


# ------------------------------------------------------------------ login watch ----

class GatewayFactory(FakeFactory):
    cooldown = None
    down = False

    def gateway(self):
        if self.down:
            raise RuntimeError("factory restarting")
        return {"cooldown": self.cooldown}


def test_a_lost_login_is_announced_once_in_every_channel_then_its_recovery(posts):
    out, post = posts
    bot.set_channel_project("C1", 206)
    bot.set_channel_project("C2", 207)
    f = GatewayFactory()
    bot.check_auth_once(f, post)
    assert out == []                                            # 평상시엔 조용함

    f.cooldown = {"until": "x", "reason": "auth: Failed to authenticate: OAuth session expired"}
    bot.check_auth_once(f, post)
    bot.check_auth_once(f, post)
    assert [c for c, _, _ in out] == ["C1", "C2"]
    assert "🔐" in out[0][2] and "OAuth session expired" in out[0][2]

    f.down = True                                               # 팩토리에 못 닿으면 상태 그대로
    bot.check_auth_once(f, post)
    assert len(out) == 2

    f.down, f.cooldown = False, None
    bot.check_auth_once(f, post)
    bot.check_auth_once(f, post)
    assert len(out) == 4 and all("✅" in t for _, _, t in out[2:])


def test_a_rate_limit_cooldown_is_not_a_lost_login(posts):
    out, post = posts
    bot.set_channel_project("C1", 206)
    f = GatewayFactory()
    f.cooldown = {"until": "x", "reason": "You've hit your limit · resets 9pm"}
    bot.check_auth_once(f, post)
    assert out == []


# ------------------------------------------------------------------ Bolt dispatch: ACK·멱등 ----
# 슬랙 없이 실제 Bolt 앱에 Socket Mode 요청을 그대로 넣는다(네트워크는 가짜 WebClient).

import threading as _th
import time as _time


@pytest.fixture
def no_slack(monkeypatch):
    """Bolt 는 요청마다 WebClient 를 새로 만든다 — 클래스에서 막아야 실제 슬랙으로 나가지 않는다."""
    from slack_sdk import WebClient
    from slack_sdk.web import SlackResponse
    calls = []

    def api_call(self, api_method, **kwargs):
        calls.append(api_method)
        data = {"ok": True, "ts": "9.9", "user_id": "UBOT", "bot_id": "BBOT",
                "team_id": "T1", "user": "factory", "url": "https://x/"}
        return SlackResponse(client=self, http_verb="POST", api_url=api_method, req_args={},
                             data=data, headers={}, status_code=200)

    monkeypatch.setattr(WebClient, "api_call", api_call)
    monkeypatch.setattr("slack_bolt.context.respond.respond.Respond.__call__",
                        lambda self, *a, **k: calls.append("respond"))
    return calls


def _fake_client():
    from slack_sdk import WebClient
    return WebClient(token="xoxb-test")


class SlowFactory(FakeFactory):
    """티켓 등록이 오래 걸려도(AI 분석 등) ACK 는 기다리지 않아야 한다."""
    delay = 3.0

    def register_ticket(self, pid, text, attachment_ids=None):
        _time.sleep(self.delay)
        return super().register_ticket(pid, text, attachment_ids)


def _app(factory):
    from slack_bolt.authorization import AuthorizeResult

    def authorize(**_):                                         # auth.test 를 부르지 않게
        return AuthorizeResult(enterprise_id=None, team_id="T1", bot_token="xoxb-test",
                               bot_id="BBOT", bot_user_id="UBOT")

    return bot.build_app(None, factory, {"U1"}, client=_fake_client(), authorize=authorize)


def _dispatch(app, body):
    from slack_bolt.request import BoltRequest
    return app.dispatch(BoltRequest(body=body, mode="socket_mode"))


def _mention(ts="111.1", text="<@UBOT> 티켓 버튼 색"):
    return {"type": "event_callback", "team_id": "T1", "api_app_id": "A1", "event_id": "Ev" + ts,
            "event": {"type": "app_mention", "user": "U1", "channel": "C1", "ts": ts, "text": text}}


def _command(trigger="tr1", text="티켓 버튼 색"):
    return {"command": "/dev", "text": text, "user_id": "U1", "channel_id": "C1", "team_id": "T1",
            "trigger_id": trigger, "api_app_id": "A1", "response_url": "https://hooks.slack.test/x"}


def _wait(cond, timeout=10):
    end = _time.monotonic() + timeout
    while _time.monotonic() < end and not cond():
        _time.sleep(0.05)
    return cond()


def test_command_is_acked_before_the_slow_factory_call_finishes(said, no_slack):
    bot.set_channel_project("C1", 206)
    f = SlowFactory()
    t0 = _time.monotonic()
    resp = _dispatch(_app(f), _command())
    acked = _time.monotonic() - t0
    assert resp.status == 200 and acked < 1.0, acked            # 3초짜리 등록을 기다리지 않음
    assert _wait(lambda: f.tickets) and f.tickets == [(206, "버튼 색")]


def test_mention_is_acked_before_the_slow_factory_call_finishes(said, no_slack):
    bot.set_channel_project("C1", 206)
    f = SlowFactory()
    t0 = _time.monotonic()
    resp = _dispatch(_app(f), _mention())
    assert resp.status == 200 and _time.monotonic() - t0 < 1.0
    assert _wait(lambda: f.tickets)


def test_a_redelivered_mention_registers_one_ticket(said, no_slack):
    bot.set_channel_project("C1", 206)
    f = FakeFactory()
    app = _app(f)
    for _ in range(3):                                          # 슬랙 재시도 3회
        assert _dispatch(app, _mention()).status == 200
    _wait(lambda: f.tickets); _time.sleep(0.3)
    assert f.tickets == [(206, "버튼 색")]

    _dispatch(app, _mention(ts="222.2"))                        # 다른 메시지는 새 요청
    assert _wait(lambda: len(f.tickets) == 2)


def test_concurrent_deliveries_of_one_mention_register_one_ticket(said, no_slack):
    """여러 연결로 같은 이벤트가 동시에 와도(스레드 경쟁) 한 번만 처리한다."""
    bot.set_channel_project("C1", 206)
    f = FakeFactory()
    app = _app(f)
    ts = [_th.Thread(target=_dispatch, args=(app, _mention())) for _ in range(8)]
    for t in ts:
        t.start()
    for t in ts:
        t.join()
    _wait(lambda: f.tickets); _time.sleep(0.3)
    assert f.tickets == [(206, "버튼 색")]


def test_a_redelivered_command_registers_one_ticket_but_a_new_one_does(said, no_slack):
    bot.set_channel_project("C1", 206)
    f = FakeFactory()
    app = _app(f)
    _dispatch(app, _command("tr1"))
    _dispatch(app, _command("tr1"))
    _wait(lambda: f.tickets); _time.sleep(0.3)
    assert len(f.tickets) == 1
    _dispatch(app, _command("tr2"))                             # 사람이 다시 입력한 것은 새 요청
    assert _wait(lambda: len(f.tickets) == 2)


def test_dedup_survives_a_restart(said, monkeypatch):
    """기록은 파일에 남는다 — launchd 가 봇을 다시 띄운 뒤 같은 이벤트가 와도 무시한다."""
    assert bot.claim_event("mention:C1:1.1") is True
    monkeypatch.setattr(bot, "_state_lock", bot._StateLock())  # 새 프로세스처럼 메모리 상태 없이
    assert bot.claim_event("mention:C1:1.1") is False
    assert bot.claim_event("mention:C1:1.1", ttl=0) is True     # TTL 이 지나면 다시 받는다


def test_branch_flow_pr_link_fix_ticket_and_merge_in_the_request_thread(posts):
    """Branch flow: completion shows the PR, a fix ticket on the branch joins the thread, the
    merge is announced once and ends the tracking — no deploy tracking for these tickets."""
    out, post = posts
    f = WatchFactory()
    bot.set_channel_project("C1", 206)
    bot.poll_tickets_once(f, post)
    bot.remember_request(206, "배너 문구", "C1", "111.1")
    f.active = {5: _t(5, req="배너 문구")}
    bot.poll_tickets_once(f, post)
    pr = "https://github.com/acme/shop/pull/9"
    f.active = {}
    f.done = {5: _t(5, status="completed", commit_hash="c0ffee", work_branch="ticket/5",
                    commit_url=pr, pr_state="open")}
    bot.poll_tickets_once(f, post)
    assert pr in out[-1][2] and out[-1][1] == "111.1"
    assert "5" not in bot._read_state()["deploys"] and "5" in bot._read_state()["prs"]

    f.active = {6: _t(6, title="[PR Check] check 실패: Ticket #5", work_branch="ticket/5")}
    bot.poll_tickets_once(f, post)
    assert "🔧" in out[-1][2] and out[-1][1] == "111.1"          # fix ticket in the same thread

    f.active = {}
    f.done[6] = _t(6, status="completed", work_branch="ticket/5", commit_url=pr)
    f.done[5]["pr_state"], f.done[5]["deploy_state"] = "merged", "waiting"
    bot.poll_tickets_once(f, post)
    assert "🔀" in out[-1][2] and out[-1][1] == "111.1"
    n = len(out)
    bot.poll_tickets_once(f, post)
    assert len(out) == n and "5" in bot._read_state()["prs"]       # merged once, now the deploy
    f.done[5]["deploy_state"] = "succeeded"
    bot.poll_tickets_once(f, post)
    assert "🚀" in out[-1][2] and out[-1][1] == "111.1"
    n = len(out)
    bot.poll_tickets_once(f, post)
    assert len(out) == n and "5" not in bot._read_state()["prs"]   # once, then untracked
