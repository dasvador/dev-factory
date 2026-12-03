"""Phase runtime: one `claude --print --output-format json` subprocess over pipes.

The session tests drive a fake CLI (`python -c ...`) that reads its prompt from stdin
and prints what the real CLI prints, so the transport, the JSON envelope handling and
process-group teardown are exercised for real — only the model is fake.
"""
import asyncio
import json
import os
import sys
import time
import unittest
import importlib.util
from pathlib import Path


MODULE_PATH = Path(__file__).resolve().parent.parent / "app" / "services" / "claude_pty_runtime.py"
SPEC = importlib.util.spec_from_file_location("claude_pty_runtime", MODULE_PATH)
claude_pty_runtime = importlib.util.module_from_spec(SPEC)
assert SPEC and SPEC.loader
SPEC.loader.exec_module(claude_pty_runtime)

MARKER_PREFIX = claude_pty_runtime.MARKER_PREFIX
PTYPhaseRequest = claude_pty_runtime.PTYPhaseRequest
PTYPhaseSession = claude_pty_runtime.PTYPhaseSession
PhaseWatchdogConfig = claude_pty_runtime.PhaseWatchdogConfig
parse_completion_marker = claude_pty_runtime.parse_completion_marker
parse_cli_json_envelope = claude_pty_runtime.parse_cli_json_envelope

_MARKER = MARKER_PREFIX + '{"status":"success","summary":"ok","changed_files":[],"tests_passed":true}'


def _envelope(result, *, is_error=False, **extra):
    """What `claude --print --output-format json` prints (trimmed to what we read)."""
    payload = {"type": "result", "subtype": "success", "is_error": is_error, "result": result}
    payload.update(extra)
    return json.dumps(payload, ensure_ascii=False)


def _fake_cli(stdout: str = "", *, exit_code: int = 0, before: str = "") -> list:
    """A fake CLI: reads the whole prompt from stdin into `prompt`, runs `before`,
    prints `stdout` verbatim, exits with `exit_code`."""
    body = (
        "import sys, json\n"
        "prompt = sys.stdin.read()\n"
        f"{before}\n"
        f"sys.stdout.write({stdout!r})\n"
        "sys.stdout.flush()\n"
        f"sys.exit({exit_code})\n"
    )
    return [sys.executable, "-c", body]


def _request(command, *, marker=True, timeout=10, prompt="do the thing"):
    return PTYPhaseRequest(
        session_key="test",
        phase_name="execute_ticket",
        command=command,
        prompt=prompt,
        cwd=os.getcwd(),
        env=os.environ.copy(),
        expect_completion_marker=marker,
        watchdog=PhaseWatchdogConfig(timeout_seconds=timeout, terminate_grace_seconds=1, kill_grace_seconds=1),
    )


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False


class CompletionMarkerParsingTests(unittest.TestCase):
    def test_parses_marker_and_strips_it_from_output(self):
        output = (
            "phase output\n"
            f'{MARKER_PREFIX}{{"status":"success","summary":"done","changed_files":["a.py"],"tests_passed":true}}'
        )
        payload, stripped, marker_found, duplicate = parse_completion_marker(output)
        self.assertTrue(marker_found)
        self.assertFalse(duplicate)
        self.assertEqual(payload["status"], "success")
        self.assertEqual(stripped, "phase output")

    def test_detects_duplicate_marker(self):
        output = (
            "phase output\n"
            f'{MARKER_PREFIX}{{"status":"success","summary":"done"}}\n'
            f'{MARKER_PREFIX}{{"status":"success","summary":"done again"}}'
        )
        payload, _, marker_found, duplicate = parse_completion_marker(output)
        self.assertTrue(marker_found)
        self.assertTrue(duplicate)
        self.assertEqual(payload["summary"], "done")

    def test_accepts_marker_without_wrapping_underscores(self):
        output = (
            "phase output\n"
            'AGENT_PHASE_DONE:{"status":"success","summary":"done","changed_files":[],"tests_passed":true}'
        )
        payload, stripped, marker_found, duplicate = parse_completion_marker(output)
        self.assertTrue(marker_found)
        self.assertFalse(duplicate)
        self.assertEqual(payload["summary"], "done")
        self.assertEqual(stripped, "phase output")

    def test_skips_prompt_template_example_marker(self):
        # If Claude quotes the prompt instructions back, the example marker
        # carries placeholder values that must not be mistaken for a real one.
        output = (
            'preamble\n'
            f'{MARKER_PREFIX}{{"status":"success","phase":"answer_project_question",'
            '"summary":"short summary","changed_files":["path/if/known"],"tests_passed":true}\n'
            'claude reasoning here\n'
            'AGENT_PHASE_DONE:{"status":"success","phase":"answer_project_question",'
            '"summary":"real answer","changed_files":[],"tests_passed":true}'
        )
        payload, _, marker_found, duplicate = parse_completion_marker(output)
        self.assertTrue(marker_found)
        self.assertFalse(duplicate)
        self.assertEqual(payload["summary"], "real answer")


class CliJsonEnvelopeTests(unittest.TestCase):
    def test_parses_result_envelope(self):
        env = parse_cli_json_envelope(_envelope("OK") + "\n")
        self.assertEqual(env["result"], "OK")

    def test_non_envelope_stdout_is_none(self):
        # `claude --version`, a CLI that died before printing, or some other JSON.
        self.assertIsNone(parse_cli_json_envelope("2.1.281 (Claude Code)"))
        self.assertIsNone(parse_cli_json_envelope('{"type":"assistant"}'))
        self.assertIsNone(parse_cli_json_envelope('{"type":"result", truncated'))
        self.assertIsNone(parse_cli_json_envelope(""))


@unittest.skipUnless(os.name == "posix", "process-group teardown is POSIX")
class PhaseSessionTests(unittest.IsolatedAsyncioTestCase):
    async def test_result_text_marker_and_usage_come_from_the_envelope(self):
        stdout = _envelope(
            "작업 요약: 파일 2개 수정\n" + _MARKER,
            num_turns=3, total_cost_usd=0.0123, session_id="cli-sess-1",
            usage={"output_tokens": 20},
        )
        result = await PTYPhaseSession(_request(_fake_cli(stdout))).run()

        self.assertEqual(result.status, "success")
        self.assertTrue(result.marker_found)
        self.assertEqual(result.output_text, "작업 요약: 파일 2개 수정")  # marker stripped
        self.assertEqual(result.cli_result["num_turns"], 3)
        self.assertEqual(result.cli_result["usage"], {"output_tokens": 20})
        self.assertNotIn("result", result.cli_result)
        # usage lands in the session log too, not only on the result object
        events = [json.loads(l) for l in Path(result.event_log_path).read_text(encoding="utf-8").splitlines()]
        self.assertEqual(events[-1]["event_type"], "session_finished")
        self.assertEqual(events[-1]["payload"]["cli_total_cost_usd"], 0.0123)

    async def test_prompt_is_delivered_on_stdin_in_full(self):
        # ~1 MB is far past any pipe buffer: the stdin writer and the stdout
        # readers must run concurrently or this deadlocks.
        big = "가" * 350_000
        cmd = [sys.executable, "-c",
               "import sys, json; p = sys.stdin.read(); "
               "print(json.dumps({'type':'result','is_error':False,'result':'len=%d' % len(p)}))"]
        result = await PTYPhaseSession(_request(cmd, marker=False, prompt=big)).run()
        self.assertEqual(result.status, "success")
        self.assertEqual(result.output_text, f"len={len(big)}")

    async def test_is_error_fails_the_phase_and_keeps_the_message(self):
        # The real CLI's shape for a bad model: is_error + message in `result` + exit 1.
        msg = "There's an issue with the selected model (claude-nonexistent-9)."
        stdout = _envelope(msg, is_error=True, api_error_status=404)
        result = await PTYPhaseSession(_request(_fake_cli(stdout, exit_code=1))).run()
        self.assertEqual(result.status, "failed")
        self.assertIn("404", result.failure_reason)
        self.assertIn("selected model", result.failure_reason)
        # claude_service's string guards read output_text/raw_output_text — the text stays there
        self.assertEqual(result.output_text, msg)
        self.assertIn(msg, result.raw_output_text)

    async def test_is_error_on_exit_zero_still_fails(self):
        # Don't lean on the exit code: a limit notice can come back with exit 0.
        stdout = _envelope("You've hit your Sonnet limit · resets 9pm", is_error=True)
        result = await PTYPhaseSession(_request(_fake_cli(stdout))).run()
        self.assertEqual(result.status, "failed")
        self.assertIn("Sonnet limit", result.output_text)

    async def test_marker_status_error_fails_the_phase(self):
        stdout = _envelope(MARKER_PREFIX + '{"status":"error","summary":"could not build"}')
        result = await PTYPhaseSession(_request(_fake_cli(stdout))).run()
        self.assertEqual(result.status, "failed")
        self.assertEqual(result.failure_reason, "could not build")

    async def test_missing_marker_with_output_succeeds(self):
        result = await PTYPhaseSession(_request(_fake_cli(_envelope("done, no marker")))).run()
        self.assertEqual(result.status, "success")
        self.assertEqual(result.output_text, "done, no marker")

    async def test_empty_result_without_marker_fails(self):
        result = await PTYPhaseSession(_request(_fake_cli(_envelope("")))).run()
        self.assertEqual(result.status, "failed")
        self.assertIn("output empty", result.failure_reason)

    async def test_plain_stdout_command_is_passed_through(self):
        # `claude --version` has no JSON envelope.
        cmd = [sys.executable, "-c", "print('2.1.281 (Claude Code)')"]
        result = await PTYPhaseSession(_request(cmd, marker=False, prompt="")).run()
        self.assertEqual(result.status, "success")
        self.assertEqual(result.output_text, "2.1.281 (Claude Code)")
        self.assertIsNone(result.cli_result)

    async def test_nonzero_exit_without_envelope_fails(self):
        cmd = _fake_cli("", exit_code=2, before="sys.stderr.write('boom')")
        result = await PTYPhaseSession(_request(cmd)).run()
        self.assertEqual(result.status, "failed")
        self.assertEqual(result.exit_code, 2)
        self.assertIn("boom", result.raw_output_text)

    async def test_missing_cli_is_a_failed_result_not_an_exception(self):
        result = await PTYPhaseSession(_request(["/nonexistent/claude-xyz"])).run()
        self.assertEqual(result.status, "failed")
        self.assertIn("not found", result.failure_reason)

    async def test_timeout_kills_the_whole_process_group(self):
        cmd = _fake_cli("", before=(
            "import subprocess, time\n"
            "child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])\n"
            "print(child.pid, flush=True)\n"
            "time.sleep(60)"
        ))
        session = PTYPhaseSession(_request(cmd, timeout=1))
        started = time.monotonic()
        result = await session.run()
        self.assertEqual(result.status, "failed")
        self.assertTrue(result.timed_out)
        self.assertLess(time.monotonic() - started, 15)
        # output read before the kill is kept
        grandchild = int(result.raw_output_text.split()[0])
        await asyncio.sleep(0.2)
        self.assertFalse(_alive(grandchild), "grandchild survived the timeout")
        with self.assertRaises(ProcessLookupError):
            os.killpg(session.process.pid, 0)

    async def test_detached_grandchild_holding_stdout_does_not_block_completion(self):
        # A ticket can leave a server running in its own session with our stdout
        # inherited. Completion is the CLI exiting, not pipe EOF.
        cmd = _fake_cli(_envelope("finished"), before=(
            "import subprocess\n"
            "subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)'], start_new_session=True)"
        ))
        started = time.monotonic()
        result = await PTYPhaseSession(_request(cmd, marker=False, timeout=60)).run()
        self.assertEqual(result.status, "success")
        self.assertEqual(result.output_text, "finished")
        self.assertLess(time.monotonic() - started, 15)  # EOF grace, not the 60s timeout

    async def test_child_left_holding_stdout_does_not_turn_success_into_timeout(self):
        # The review's repro: on Python 3.11+ process.wait() also waits for the pipes,
        # so a same-group child still holding stdout made a finished run time out.
        # Completion must follow the CLI's exit, and the leftover child gets killed.
        cmd = _fake_cli(_envelope("finished"), before=(
            "import subprocess\n"
            "child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])\n"
            "sys.stderr.write('child=%d\\n' % child.pid)"
        ))
        started = time.monotonic()
        result = await PTYPhaseSession(_request(cmd, marker=False, timeout=30)).run()
        self.assertEqual(result.status, "success")
        self.assertFalse(result.timed_out)
        self.assertEqual(result.output_text, "finished")
        self.assertLess(time.monotonic() - started, 15)
        child = int(result.raw_output_text.split("child=")[1].split()[0])
        await asyncio.sleep(0.2)
        self.assertFalse(_alive(child), "leftover child not cleaned up")

    async def test_cancel_before_spawn_is_honoured(self):
        # cancel() can land while create_subprocess_exec is still being awaited;
        # there is no process to signal then, so run() must check afterwards.
        session = PTYPhaseSession(_request(_fake_cli(_envelope("ran anyway"), before="import time; time.sleep(30)"), timeout=60))
        await session.cancel(reason="ticket_canceled")
        started = time.monotonic()
        result = await session.run()
        self.assertEqual(result.status, "canceled")
        self.assertLess(time.monotonic() - started, 10)
        self.assertNotEqual(result.output_text, "ran anyway")

    async def test_cli_death_without_envelope_reports_stderr(self):
        cmd = _fake_cli("", exit_code=3, before="sys.stderr.write('Error: config dir not writable')")
        result = await PTYPhaseSession(_request(cmd, marker=False)).run()
        self.assertEqual(result.status, "failed")
        self.assertIn("exit code 3", result.failure_reason)
        self.assertIn("config dir not writable", result.failure_reason)

    async def test_notice_printed_before_the_envelope_is_ignored(self):
        stdout = "Update available: 2.2.0\n" + _envelope("the answer\n" + _MARKER)
        result = await PTYPhaseSession(_request(_fake_cli(stdout))).run()
        self.assertEqual(result.status, "success")
        self.assertEqual(result.output_text, "the answer")
        self.assertIsNotNone(result.cli_result)

    async def test_cli_that_ignores_stdin_logs_no_asyncio_error(self):
        cmd = [sys.executable, "-c", "import json; print(json.dumps({'type':'result','is_error':False,'result':'ok'}))"]
        with self.assertNoLogs("asyncio", level="ERROR"):
            result = await PTYPhaseSession(_request(cmd, marker=False, prompt="x" * 5_000_000)).run()
            await asyncio.sleep(0.1)
        self.assertEqual(result.status, "success")

    async def test_cancel_stops_a_running_session(self):
        session = PTYPhaseSession(_request(_fake_cli("", before="import time; time.sleep(60)"), timeout=60))
        task = asyncio.ensure_future(session.run())
        await asyncio.sleep(0.5)
        await session.cancel(reason="ticket_canceled")
        result = await asyncio.wait_for(task, timeout=15)
        self.assertEqual(result.status, "canceled")
        self.assertTrue(result.canceled)

    async def test_cancelling_the_awaiting_task_kills_the_cli(self):
        session = PTYPhaseSession(_request(_fake_cli("", before="import time; time.sleep(60)"), timeout=60))
        task = asyncio.ensure_future(session.run())
        await asyncio.sleep(0.5)
        pid = session.process.pid
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        await asyncio.sleep(0.2)
        self.assertFalse(_alive(pid), "CLI orphaned after task cancellation")


class CommandShapeTests(unittest.TestCase):
    def test_print_phase_requests_json_output(self):
        cmd = claude_pty_runtime.build_claude_command(
            claude_cmd="claude", extra_args=[*claude_pty_runtime.CLAUDE_PRINT_JSON_ARGS])
        self.assertIn("--print", cmd)
        self.assertEqual(cmd[cmd.index("--output-format") + 1], "json")

    def test_no_pty_left_in_the_runtime(self):
        src = MODULE_PATH.read_text(encoding="utf-8")
        for token in ("import pty", "openpty", "termios", "tty.setraw"):
            self.assertNotIn(token, src)


if __name__ == "__main__":
    unittest.main()
