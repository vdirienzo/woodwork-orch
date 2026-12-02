#!/usr/bin/env python3
"""Tests for the dispatcher (bin/dispatch.py, docs/loop-v2.md §7.2).

Findings: F23 (no cold nudge, a provider error is one call), F24 (DISPATCH_NUDGES, not MAX_TURNS),
F30 (a task id is not a sha), F31 (the last anchored status line), F32/F77 (the nudge argv is
built from parts).

No test spawns `opencode`: every turn goes through an injected runner (or a patched `_run`). The
turn-timeout tests run a stub agent (`python3 -c`) under a helper started in its OWN session, so
the only process group a signal can reach is one this test created; the helper sweeps its own
group before it exits. Nothing touches the network or the real state: `dispatch.ORCH` is a temp
dir for every test (asserted in setUp).
"""
from __future__ import annotations

import contextlib
import io
import json
import os
import signal
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
BIN = ROOT / "bin"
sys.path.insert(0, str(BIN))
import dispatch  # noqa: E402

# Every knob dispatch reads: removed for each test, so the machine's config never leaks in.
KNOBS = ("AGENT_BIN", "DISPATCH_NUDGES", "MAX_TURNS", "AGENT_TURN_TIMEOUT_S",
         "AGENT_KILL_GRACE_S", "MODEL_IMPLEMENT")

BASE = ["opencode", "run", "--standalone", "--auto", "--format", "json", "--archived"]


def events(*objs):
    return "\n".join(json.dumps(o) for o in objs) + "\n"


def text_ev(text, session="ses_9"):
    """A text event as `opencode run --format json` writes it (top-level sessionID, a part)."""
    ev = {"type": "text", "timestamp": 1764611640000,
          "part": {"id": "prt_1", "messageID": "msg_1", "type": "text", "text": text,
                   "time": {"start": 1764611640000, "end": 1764611641000}}}
    if session is not None:
        ev["sessionID"] = session
        ev["part"]["sessionID"] = session
    return ev


def error_ev(message, session="", kind="provider.quota"):
    """An error event; opencode writes `"sessionID": ""` when the error came before a session."""
    return {"type": "error", "timestamp": 1764611640000, "sessionID": session,
            "error": {"type": kind, "message": message}}


class Base(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp = Path(self._tmp.name)
        self.wt = self.tmp / "wt"
        self.wt.mkdir()
        self.brief = self.tmp / "brief.md"
        self.prompt = self.tmp / "prompt.md"
        self.brief.write_text("brief", encoding="utf-8")
        self.prompt.write_text("prompt", encoding="utf-8")
        saved = {k: os.environ.pop(k, None) for k in KNOBS}
        self.addCleanup(self._restore, saved)
        self.orch = self.tmp / "orch"
        patcher = mock.patch.object(dispatch, "ORCH", self.orch)
        patcher.start()
        self.addCleanup(patcher.stop)
        # A test that writes the orchestrator's real logs/ is worse than no test at all.
        self.assertEqual(dispatch.ORCH, self.orch, "dispatch.ORCH is not the temp dir: refusing to run")

    @staticmethod
    def _restore(saved):
        for key, value in saved.items():
            os.environ.pop(key, None)
            if value is not None:
                os.environ[key] = value

    def fake(self, replies):
        """A runner that answers from `replies` and records every argv; one call too many fails."""
        calls = []

        def run(argv, cwd, timeout):
            calls.append(list(argv))
            if not replies:
                raise AssertionError(f"call {len(calls)} was not expected: {argv}")
            return replies.pop(0)

        return run, calls

    def go(self, replies, **kw):
        run, calls = self.fake(list(replies))
        t = dispatch.dispatch(1, "299", self.wt, self.brief, self.prompt, runner=run, **kw)
        return t, calls


class Stream(Base):
    def test_the_text_and_the_session_are_read(self):
        out = events(
            {"type": "step_start", "sessionID": "ses_1", "part": {"type": "step-start"}},
            text_ev("hello", session="ses_1"),
        )
        text, session, error, kind = dispatch.parse_stream(out)
        self.assertEqual(text, "hello")
        self.assertEqual(session, "ses_1")
        self.assertIsNone(error)
        self.assertIsNone(kind)

    def test_an_error_event_is_a_provider_error_even_when_the_process_exited_zero(self):
        text, session, error, kind = dispatch.parse_stream(events(
            error_ev("no credits", session="ses_1")))
        self.assertIn("no credits", error)
        self.assertEqual(kind, "provider")
        self.assertEqual(text, "")

    def test_a_line_that_is_not_json_is_ignored(self):
        text, _, _, _ = dispatch.parse_stream("not json\n" + events(text_ev("ok")))
        self.assertEqual(text, "ok")

    def test_the_error_message_of_every_shape(self):
        table = [
            ({"type": "provider.quota", "message": "no credits"}, "provider.quota: no credits",
             "provider"),
            ({"name": "APIError", "data": {"message": "429 Too Many Requests"}},
             "APIError: 429 Too Many Requests", "provider"),
            ("Token Plan usage limit reached", "Token Plan usage limit reached", "provider"),
            ({"type": "unknown"}, '{"type": "unknown"}', "agent-error"),
            (None, "an error event without a message", "agent-error"),
        ]
        for shape, want, want_kind in table:
            with self.subTest(shape=shape):
                _, _, error, kind = dispatch.parse_stream(events({"type": "error", "error": shape}))
                self.assertEqual((error, kind), (want, want_kind))

    def test_provider_failures_beyond_the_quota_are_provider(self):
        # AG-3: 5xx and overloaded, billing, credit and payment, a model the provider does not
        # know, a request that timed out or a connection that broke: all the provider's side.
        # Typed APIError as opencode reports them, and by their words alone.
        for message in ("503 Service Unavailable", "500 Internal Server Error",
                        "529 {\"type\":\"overloaded_error\"}", "502 Bad Gateway",
                        "You exceeded your current billing hard limit", "insufficient_quota",
                        "Your account is not active, please check your billing details",
                        "payment method declined", "ProviderModelNotFoundError: model "
                        "minimax/MiniMax-M3.1-Flash not found", "unknown model: prov/x",
                        "model_not_found", "Request timed out", "ECONNRESET: socket hang up"):
            with self.subTest(message=message):
                self.assertEqual(dispatch.error_kind(message), "provider")
                _, _, _, kind = dispatch.parse_stream(events(
                    {"type": "error", "sessionID": "ses_1",
                     "error": {"type": "APIError", "message": message}}))
                self.assertEqual(kind, "provider")
        # opencode's own failures stay the agent's
        for message in ("unknown: Prompt was not promoted", "aborted: Session interrupted: user",
                        "unknown: tool bash failed: exit status 1",
                        "unknown: Session ended without a recorded outcome",
                        "unknown: the patch touched 512 lines"):
            with self.subTest(message=message):
                self.assertEqual(dispatch.error_kind(message), "agent-error")

    def test_a_bad_request_is_the_agents_own(self):
        # NR-10: a request the provider rejects as bad (400, invalid request, a malformed tool
        # call, a context too long), or a number that is no HTTP status, is the item's problem:
        # it must not cool the provider down for every item on that model.
        own = [("APIError", "This model's maximum context length is 200000 tokens. However, "
                            "your messages resulted in 231404 tokens"),
               ("APIError", "invalid_request_error: messages.3: tool_use ids must be unique"),
               ("APIError", "Bad Request"),
               ("APIError", "400 malformed tool call: the input is not JSON"),
               ("UnknownError", "the tool output was cut at 500 lines"),
               ("MessageAbortedError", "aborted after 429 steps"),
               ("UnknownError", "Session ended without a recorded outcome")]
        for name, message in own:
            with self.subTest(message=message):
                _, _, _, kind = dispatch.parse_stream(events(
                    {"type": "error", "sessionID": "ses_1",
                     "error": {"name": name, "data": {"message": message}}}))
                self.assertEqual(kind, "agent-error")
        # unless the bad request names quota, billing, credit or a model the provider lacks
        for message in ("APIError: 400 invalid_request_error: Your credit balance is too low",
                        "400 Bad Request: quota exceeded for this key",
                        "invalid_request_error: billing hard limit reached",
                        "400 Bad Request: model 'prov/x' not found"):
            with self.subTest(message=message):
                self.assertEqual(dispatch.error_kind(message), "provider")

    def test_an_author_is_not_an_auth_error(self):
        # Provider words match on word boundaries: a message about an author is the agent's own.
        for text in ("unknown: the commit author is not set",
                     "aborted: git refused the patch: Author identity unknown",
                     "unknown: authored-by trailer missing"):
            with self.subTest(text=text):
                self.assertEqual(dispatch.error_kind(text), "agent-error")

    def test_error_kinds(self):
        # The coordinator's rule (v2.1): provider only for a known provider failure; the rest of
        # the error events are the agent's own (opencode writes both as "type":"error").
        table = [
            ("provider.quota: can only afford 8789 of the 64000 tokens", "provider"),
            ("Token Plan usage limit reached", "provider"),
            ("APIError: 429 Too Many Requests", "provider"),
            ("HTTP 402 Payment Required", "provider"),
            ("insufficient credit balance", "provider"),
            ("rate limit exceeded", "provider"),
            ("rate_limit_error: slow down", "provider"),
            ("401 Unauthorized", "provider"),
            ("403 Forbidden", "provider"),
            ("authentication failed: invalid api key", "provider"),
            ("Authorization failed for this key", "provider"),
            ("auth: the key was revoked", "provider"),
            ("401 Unauthorised", "provider"),
            ("the model is overloaded", "provider"),
            ("unknown: Prompt was not promoted", "agent-error"),
            ("aborted: Session interrupted: user", "agent-error"),
            ("unknown: Session ended without a recorded outcome", "agent-error"),
            ("used 4021 of 4290 lines", "agent-error"),
            ("an error event without a message", "agent-error"),
        ]
        for text, want in table:
            with self.subTest(text=text):
                self.assertEqual(dispatch.error_kind(text), want)

    def test_the_last_anchored_status_line_wins(self):
        # F31: v1 took the FIRST status line; the agent's final word is the last one.
        t, _ = self.go([(0, events(text_ev("status: BLOCKED\nwasm-tools was missing, then I "
                                           "installed it\nstatus: DONE")))])
        self.assertEqual(t.verdict, "DONE")
        self.assertEqual(t.code, 0)
        self.assertEqual(t.status_line, "status: DONE")

    def test_a_status_inside_a_sentence_is_not_a_status_line(self):
        # F31: anchored. v1 read "status: DONE" out of this sentence and called the run green.
        t, calls = self.go([(0, events(text_ev("I will write status: DONE once the tests pass.")))],
                           turn_cap=1)
        self.assertEqual(t.code, 6)
        self.assertIsNone(t.verdict)
        self.assertEqual(len(calls), 1)

    def test_two_text_parts_keep_their_lines_apart(self):
        t, _ = self.go([(0, events(text_ev("I fixed it."), text_ev("status: DONE")))])
        self.assertEqual(t.verdict, "DONE")

    def test_status_of(self):
        table = [
            ("status: DONE", "DONE"),
            ("  Status: done  ", "DONE"),
            ("status: DONE_WITH_CONCERNS", "DONE_WITH_CONCERNS"),
            ("status: NEEDS_CONTEXT", "NEEDS_CONTEXT"),
            ("status: BLOCKED", "BLOCKED"),
            ("status: BLOCKED\nstatus: DONE", "DONE"),
            ("status: DONE\n\nThe report is reports/work/pr-340/r1-fix.md", "DONE"),
            ("I will end with status: DONE", None),
            ("status: BLOCKED: wasm-tools missing", None),
            ("**status: DONE**", None),
            ("`status: DONE`", None),
            ("status: DONE | DONE_WITH_CONCERNS | NEEDS_CONTEXT | BLOCKED", None),
            ("", None),
        ]
        for text, want in table:
            with self.subTest(text=text):
                self.assertEqual(dispatch.status_of(text), want)

    def test_a_task_id_is_not_a_sha(self):
        # F30: v1 took the first hex-looking token, the digits of the CodeRabbit comment id.
        t, _ = self.go([(0, events(text_ev(
            "Fixed cr-340-4756532939 in src/lib.rs, commit 193a30a\n"
            "task cr-340-4756532939: fixed\nstatus: DONE")))])
        self.assertEqual(t.sha, "193a30a")
        self.assertEqual(t.sha_claimed, "193a30a")

    def test_an_all_digit_sha_on_the_commit_line_is_claimed(self):
        # QA-I-08: 3.7% of abbreviated shas have no a-f letter ((10/16)^7). The anchored
        # `commit <sha>` line names a commit explicitly, so digits alone count there.
        table = [
            ("summary\ncommit 9879302\ntask cr-340-1: fixed\nstatus: DONE", "9879302"),
            ("commit " + "1234567890" * 4 + "\nstatus: DONE", "1234567890" * 4),
            ("  Commit 9879302  \nthen deadbee in free text\nstatus: DONE", "9879302"),
            ("commit 1111111\nmore work\ncommit 2222222\nstatus: DONE", "2222222"),
        ]
        for text, want in table:
            with self.subTest(text=text):
                self.assertEqual(dispatch.claimed_sha(text), want)
        t, _ = self.go([(0, events(text_ev("commit 9879302\ntask cr-340-1: fixed\nstatus: DONE")))])
        self.assertEqual((t.sha_claimed, t.sha), ("9879302", "9879302"))

    def test_the_same_digits_in_free_text_are_not_claimed(self):
        # without the commit line, the letter heuristic stays: digits alone are no claim, and a
        # CodeRabbit id never is one
        for text in ("the build 9879302 failed\nstatus: DONE",
                     "commit: 9879302 (a note, not the line)\nstatus: DONE",
                     "Fixed cr-340-4756532939\nstatus: DONE"):
            with self.subTest(text=text):
                self.assertIsNone(dispatch.claimed_sha(text))
        t, _ = self.go([(0, events(text_ev("the build 9879302 failed\nstatus: DONE")))])
        self.assertIsNone(t.sha_claimed)

    def test_claimed_sha(self):
        table = [
            ("Fixed cr-340-4756532939 in src/lib.rs, commit 193a30a", "193a30a"),
            ("commit 05ba411abc", "05ba411abc"),
            ("first a1b2c3d, then 9d2f1aa", "9d2f1aa"),
            ("c1418e0..193a30a", "193a30a"),
            ("9d2f1aa" + "0" * 33, "9d2f1aa" + "0" * 33),
            ("cr-340-4756532939", None),
            ("4756532939", None),
            ("discussion_r4758959549", None),
            ("issue-299", None),
            ("a" * 41, None),
            ("", None),
        ]
        for text, want in table:
            with self.subTest(text=text):
                self.assertEqual(dispatch.claimed_sha(text), want)


class Argv(Base):
    def test_the_first_turn_is_built_from_parts(self):
        self.assertEqual(dispatch.build_argv("minimax/MiniMax-M3.1-Flash", title="issue-299"),
                         BASE + ["--title", "issue-299", "-m", "minimax/MiniMax-M3.1-Flash"])

    def test_a_nudge_is_built_from_parts(self):
        self.assertEqual(dispatch.build_argv("minimax/MiniMax-M3.1-Flash", session="ses_9"),
                         BASE + ["--session", "ses_9", "-m", "minimax/MiniMax-M3.1-Flash"])

    def test_no_model_no_flag(self):
        self.assertEqual(dispatch.build_argv(None, title="issue-299"),
                         BASE + ["--title", "issue-299"])

    def test_a_title_and_a_session_together_are_refused(self):
        with self.assertRaises(ValueError):
            dispatch.build_argv(None, title="issue-299", session="ses_9")

    def test_agent_bin_names_the_cli(self):
        os.environ["AGENT_BIN"] = "/opt/stub/agent"
        self.assertEqual(dispatch.build_argv(None, title="t")[0], "/opt/stub/agent")


class Turns(Base):
    def test_a_done_verdict_with_a_sha(self):
        t, calls = self.go([(0, events(text_ev("status: DONE\ncommit 05ba411abc")))])
        self.assertTrue(t.ok)
        self.assertEqual(t.verdict, "DONE")
        self.assertEqual(t.sha, "05ba411abc")
        self.assertEqual(t.turns, 1)
        self.assertEqual(len(calls), 1)

    def test_blocked_is_a_real_failure(self):
        t, _ = self.go([(0, events(text_ev("wasm-tools missing\nstatus: BLOCKED")))])
        self.assertFalse(t.ok)
        self.assertEqual(t.code, 1)
        self.assertEqual(t.verdict, "BLOCKED")

    def test_the_first_turn_names_the_prompt_the_brief_and_the_status_line(self):
        _, calls = self.go([(0, events(text_ev("status: DONE")))])
        self.assertEqual(calls[0][:-1], BASE + ["--title", "issue-299"])
        message = calls[0][-1]
        self.assertIn(str(self.brief), message)
        self.assertIn(str(self.prompt), message)
        self.assertIn("status: BLOCKED", message)

    def test_the_title_can_name_the_lease(self):
        _, calls = self.go([(0, events(text_ev("status: DONE")))],
                           title="L20261201T183012-pr-340-fix-7f3a")
        self.assertEqual(calls[0][:-1], BASE + ["--title", "L20261201T183012-pr-340-fix-7f3a"])

    def test_a_provider_error_is_6_after_one_call(self):
        # F23: a session exists, so v1 nudged it: a second paid call against an empty account.
        t, calls = self.go([(0, events(error_ev("Token Plan usage limit reached", session="ses_1"))),
                            (0, events(error_ev("same", session="ses_1")))])
        self.assertEqual(len(calls), 1)
        self.assertEqual(t.code, 6)
        self.assertEqual(t.error_kind, "provider")
        self.assertIn("Token Plan", t.error)

    def test_an_error_before_a_session_is_6_after_one_call(self):
        # F23: the quota error of 2026-12-01 came before any session (exit 0); v1 then started a
        # COLD session whose only message was "finish the work".
        t, calls = self.go([(0, events(error_ev("can only afford 8789 of the 64000 tokens"))),
                            (0, events(text_ev("status: DONE", session="ses_cold")))])
        self.assertEqual(len(calls), 1)
        self.assertEqual(t.code, 6)
        self.assertEqual(t.error_kind, "provider")
        self.assertIsNone(t.session)

    def test_no_nudge_without_a_session_id(self):
        # F23: no verdict and nobody to nudge (non-JSON output, or a stream without a session).
        t, calls = self.go([(0, "I could not start: something went wrong\n"),
                            (0, events(text_ev("status: DONE", session="ses_cold")))])
        self.assertEqual(len(calls), 1)
        self.assertEqual(t.code, 6)
        self.assertEqual(t.error_kind, "no-verdict")

    def test_an_agent_error_is_6_after_one_call_and_not_a_provider_error(self):
        # opencode's own failure ("Prompt was not promoted"): stop, but do not cool the provider.
        t, calls = self.go([(1, events(error_ev("Prompt was not promoted", session="ses_1",
                                                kind="unknown"))),
                            (0, events(text_ev("status: DONE")))])
        self.assertEqual(len(calls), 1)
        self.assertEqual(t.code, 6)
        self.assertEqual(t.error_kind, "agent-error")
        self.assertIn("Prompt was not promoted", t.error)

    def test_a_provider_error_on_a_nudge_stops_there(self):
        t, calls = self.go([(0, events(text_ev("let me instrument that"))),
                            (0, events(error_ev("429 Too Many Requests", session="ses_9"))),
                            (0, events(text_ev("status: DONE")))])
        self.assertEqual(len(calls), 2)
        self.assertEqual(t.code, 6)
        self.assertEqual(t.error_kind, "provider")

    def test_a_verdict_and_a_provider_error_in_one_turn_is_6(self):
        # A stream that carries an error cannot be judged, whatever text came before it.
        t, calls = self.go([(0, events(text_ev("status: DONE"),
                                       error_ev("quota", session="ses_9")))])
        self.assertEqual(len(calls), 1)
        self.assertEqual(t.code, 6)
        self.assertEqual(t.error_kind, "provider")
        self.assertIsNone(t.verdict)

    def test_no_verdict_nudges_the_same_session(self):
        first = events(text_ev("let me instrument that"))
        second = events(text_ev("status: DONE"))
        t, calls = self.go([(0, first), (0, second)])
        self.assertTrue(t.ok)
        self.assertEqual(t.turns, 2)
        self.assertEqual(len(calls), 2)
        self.assertEqual(calls[1][:-1], BASE + ["--session", "ses_9"])
        self.assertIn("without a status line", calls[1][-1])

    def test_the_nudge_argv_is_rebuilt_without_a_stray_value(self):
        # F32 + F77: v1 filtered "--title" out of the argv and left its value behind, so
        # opencode read "issue-299" as the first word of the nudge.
        t, calls = self.go([(0, events(text_ev("let me instrument that"))),
                            (0, events(text_ev("status: DONE")))],
                           model="minimax/MiniMax-M3.1-Flash")
        self.assertEqual(len(calls), 2)
        self.assertNotIn("issue-299", calls[1])
        self.assertNotIn("--title", calls[1])
        self.assertEqual(calls[1].count("--archived"), 1)
        self.assertEqual(calls[1][:-1], BASE + ["--session", "ses_9",
                                                "-m", "minimax/MiniMax-M3.1-Flash"])

    def test_at_most_nudges_nudge_turns(self):
        same = (0, events(text_ev("still thinking")))
        t, calls = self.go([same] * 4, nudges=2)
        self.assertEqual(len(calls), 3)
        self.assertEqual(t.turns, 3)
        self.assertEqual(t.code, 6)
        self.assertEqual(t.error_kind, "no-verdict")
        self.assertTrue(all("--session" in c for c in calls[1:]))

    def test_zero_nudges_is_one_turn(self):
        t, calls = self.go([(0, events(text_ev("still thinking")))] * 2, nudges=0)
        self.assertEqual(len(calls), 1)
        self.assertEqual(t.code, 6)

    def test_turn_cap_is_a_deprecated_alias(self):
        same = (0, events(text_ev("still thinking")))
        t, calls = self.go([same] * 3, turn_cap=2)
        self.assertEqual(t.code, 6)
        self.assertEqual(len(calls), 2)

    def test_nudges_and_turn_cap_together_are_refused(self):
        with self.assertRaises(ValueError):
            self.go([], nudges=1, turn_cap=2)

    def test_a_missing_binary_is_unknown(self):
        t, calls = self.go([(127, "opencode: not found"), (127, "opencode: not found")])
        self.assertEqual(len(calls), 1)
        self.assertEqual(t.code, 6)
        self.assertEqual(t.error_kind, "not-found")

    def test_a_timed_out_turn_is_6_and_is_not_nudged(self):
        t, calls = self.go([(124, events(text_ev("working on it")) + "opencode: timed out\n"),
                            (0, events(text_ev("status: DONE")))])
        self.assertEqual(len(calls), 1)
        self.assertEqual(t.code, 6)
        self.assertEqual(t.error_kind, "timeout")
        self.assertIn("working on it", t.text)

    def test_a_crash_without_any_event_is_6(self):
        t, calls = self.go([(139, "Segmentation fault\n"), (0, events(text_ev("status: DONE")))])
        self.assertEqual(len(calls), 1)
        self.assertEqual(t.code, 6)
        self.assertEqual(t.error_kind, "crash")
        self.assertIn("Segmentation fault", t.error)

    def test_a_nonzero_exit_is_judged_by_the_stream(self):
        t, _ = self.go([(1, events(text_ev("status: DONE")))])
        self.assertEqual(t.code, 0)
        self.assertIsNone(t.error_kind)

    def test_every_turn_is_logged(self):
        log = self.tmp / "logs" / "agents" / "L1.log"
        self.go([(0, events(text_ev("thinking"))), (0, events(text_ev("status: DONE")))], log=log)
        body = log.read_text(encoding="utf-8")
        self.assertIn("--- turn 1 rc=0", body)
        self.assertIn("--- turn 2 rc=0", body)
        self.assertIn("thinking", body)

    def test_a_log_that_cannot_be_written_does_not_lose_the_verdict(self):
        blocker = self.tmp / "not-a-dir"
        blocker.write_text("", encoding="utf-8")
        err = io.StringIO()
        try:
            with contextlib.redirect_stderr(err):
                t, _ = self.go([(0, events(text_ev("status: DONE")))], log=blocker / "x.log")
        except OSError as exc:
            self.fail(f"the log failure escaped the dispatch: {exc}")
        self.assertEqual(t.code, 0)
        self.assertIn("cannot write", err.getvalue())


class Cli(Base):
    def args(self, *extra):
        return ["--slot", "1", "--issue", "299", "--worktree", str(self.wt), "--brief",
                str(self.brief), "--prompt", str(self.prompt), *extra]

    def main(self, argv, replies):
        """dispatch.main with `_run` replaced; returns (code, calls, stdout, stderr)."""
        run, calls = self.fake(list(replies))
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.object(dispatch, "_run", run), contextlib.redirect_stdout(out), \
                contextlib.redirect_stderr(err):
            try:
                code = dispatch.main(argv)
            except SystemExit as exc:
                code = exc.code
        return code, calls, out.getvalue(), err.getvalue()

    def test_nudges_default_to_dispatch_nudges_not_max_turns(self):
        # F24: v1 read --turn-cap from MAX_TURNS (40 in paths.sh): up to 40 nudges of an hour.
        os.environ["MAX_TURNS"] = "40"
        code, calls, out, _ = self.main(self.args(), [(0, events(text_ev("still thinking")))] * 40)
        self.assertEqual(len(calls), 3)
        self.assertEqual(code, 6)
        printed = json.loads(out.strip().splitlines()[-1])
        self.assertEqual(printed["turns"], 3)
        self.assertEqual(printed["error_kind"], "no-verdict")

    def test_dispatch_nudges_sets_the_default(self):
        os.environ["DISPATCH_NUDGES"] = "0"
        _, calls, _, _ = self.main(self.args(), [(0, events(text_ev("still thinking")))] * 3)
        self.assertEqual(len(calls), 1)

    def test_an_unreadable_dispatch_nudges_is_its_default(self):
        os.environ["DISPATCH_NUDGES"] = "two"
        _, calls, _, _ = self.main(self.args(), [(0, events(text_ev("still thinking")))] * 4)
        self.assertEqual(len(calls), 3)

    def test_the_nudges_flag(self):
        _, calls, _, _ = self.main(self.args("--nudges", "1"),
                                   [(0, events(text_ev("still thinking")))] * 3)
        self.assertEqual(len(calls), 2)

    def test_turn_cap_is_a_deprecated_alias_of_nudges(self):
        code, calls, _, err = self.main(self.args("--turn-cap", "2"),
                                        [(0, events(text_ev("still thinking")))] * 3)
        self.assertEqual(len(calls), 2)
        self.assertEqual(code, 6)
        self.assertIn("deprecated", err)

    def test_nudges_and_turn_cap_together_is_usage(self):
        code, calls, _, _ = self.main(self.args("--nudges", "1", "--turn-cap", "2"), [])
        self.assertEqual(code, 2)
        self.assertEqual(calls, [])

    def test_a_negative_count_is_usage(self):
        for extra in (("--nudges", "-1"), ("--turn-cap", "0")):
            with self.subTest(extra=extra):
                code, calls, _, _ = self.main(self.args(*extra), [])
                self.assertEqual(code, 2)
                self.assertEqual(calls, [])

    def test_the_timeout_defaults_to_agent_turn_timeout_s(self):
        os.environ["AGENT_TURN_TIMEOUT_S"] = "77"
        seen = []

        def run(argv, cwd, timeout):
            seen.append(timeout)
            return 0, events(text_ev("status: DONE"))

        with mock.patch.object(dispatch, "_run", run), \
                contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(dispatch.main(self.args()), 0)
        self.assertEqual(seen, [77])

    def test_an_issue_that_is_not_a_plain_name_is_usage(self):
        # --issue names the log file: "../x" would write outside logs/.
        argv = self.args()
        argv[argv.index("--issue") + 1] = "../escape"
        code, calls, _, _ = self.main(argv, [])
        self.assertEqual(code, 2)
        self.assertEqual(calls, [])
        self.assertFalse((self.orch / "escape-turn.log").exists())

    def test_a_zero_timeout_is_usage(self):
        code, calls, _, _ = self.main(self.args("--timeout", "0"), [])
        self.assertEqual(code, 2)
        self.assertEqual(calls, [])

    def test_a_missing_worktree_is_usage(self):
        argv = self.args()
        argv[argv.index("--worktree") + 1] = str(self.tmp / "no-such-worktree")
        code, calls, _, _ = self.main(argv, [])
        self.assertEqual(code, 2)
        self.assertEqual(calls, [])

    def test_the_dry_run_prints_the_first_command_and_runs_nothing(self):
        code, calls, out, _ = self.main(self.args("--dry-run", "--model", "minimax/M"), [])
        self.assertEqual(code, 0)
        self.assertEqual(calls, [])
        self.assertTrue(out.startswith("opencode run --standalone --auto --format json --archived "
                                       "--title issue-299 -m minimax/M "), out)

    def test_help_is_0(self):
        code, _, out, _ = self.main(["--help"], [])
        self.assertEqual(code, 0)
        self.assertIn("--nudges", out)

    def test_a_verdict_is_0_and_the_log_is_under_orch_dir(self):
        code, _, out, _ = self.main(self.args(), [(0, events(text_ev("commit 9d2f1aa\nstatus: DONE")))])
        self.assertEqual(code, 0)
        printed = json.loads(out.strip().splitlines()[-1])
        self.assertEqual(printed["verdict"], "DONE")
        self.assertEqual(printed["sha_claimed"], "9d2f1aa")
        self.assertTrue((self.orch / "logs" / "299-turn.log").is_file())


class Prompt(Base):
    """prompts/fix.md shows the final message an agent copies: the dispatcher must read it."""

    def example(self):
        blocks, block = [], None
        for line in (ROOT / "prompts" / "fix.md").read_text(encoding="utf-8").splitlines():
            if line.startswith("```"):           # a fence opens or closes a block
                if block is None:
                    block = []
                else:
                    blocks.append("\n".join(block))
                    block = None
            elif block is not None:
                block.append(line)
        finals = [b for b in blocks if "status:" in b]
        self.assertEqual(len(finals), 1, "fix.md shows one example final message")
        return finals[0]

    def test_the_example_final_message_is_read_as_done_with_its_commit(self):
        example = self.example()
        self.assertEqual(dispatch.status_of(example), "DONE")
        self.assertEqual(dispatch.claimed_sha(example), "9d2f1aa")
        self.assertTrue(example.rstrip("\n").splitlines()[-1].startswith("status: "),
                        "the status line is the last line")


# The helper runs dispatch._run in a session of its own (the test starts it with setsid), then
# sweeps ITS OWN process group, so a stray process never outlives the test and no signal ever
# reaches a process this test did not create.
HELPER = r'''
import json, os, re, signal, sys, time
sys.path.insert(0, sys.argv[1])
import dispatch
spec = json.loads(sys.argv[2])

def stat(pid):
    try:
        with open(f"/proc/{pid}/stat", encoding="utf-8") as fh:
            rest = fh.read().rsplit(")", 1)[1].split()
    except (OSError, IndexError):
        return None
    return rest[0], int(rest[2])

def members():
    me, pg = os.getpid(), os.getpgid(0)
    found = []
    for name in os.listdir("/proc"):
        if name.isdigit() and int(name) != me:
            st = stat(int(name))
            if st and st[1] == pg and st[0] not in ("Z", "X"):
                found.append(int(name))
    return found

class Interrupted(Exception):
    pass

def on_alarm(signum, frame):
    raise Interrupted()

if spec.get("alarm"):      # stands for a Ctrl-C, or agent_run's Terminated, in the middle of a turn
    signal.signal(signal.SIGALRM, on_alarm)
    signal.setitimer(signal.ITIMER_REAL, spec["alarm"])
t0 = time.monotonic()
try:
    rc, out = dispatch._run(spec["argv"], spec["cwd"], spec["timeout"], **spec.get("kw", {}))
except Interrupted:
    rc, out = "interrupted", ""
elapsed = time.monotonic() - t0
m = re.search(r"grandchild (\d+)", out)
gc = int(m.group(1)) if m else None
if gc is None and spec.get("pidfile") and os.path.exists(spec["pidfile"]):
    with open(spec["pidfile"], encoding="utf-8") as fh:
        gc = int(fh.read())
deadline = time.monotonic() + spec.get("settle", 0.0)
left = members()
while left and time.monotonic() < deadline:
    time.sleep(0.02)
    left = members()
for pid in left:            # every one is a process of this helper's own, new session
    try:
        os.kill(pid, signal.SIGKILL)
    except OSError:
        pass
print(json.dumps({"rc": rc, "out": out, "elapsed": elapsed, "gc": gc, "left": left,
                  "leader": os.getsid(0) == os.getpid()}))
'''

# The stub agent: a grandchild in the same process group, one event on stdout, then a long nap.
# Modes: plain | ignore-term (both ignore SIGTERM) | stop-grandchild (the grandchild is SIGSTOPped).
STUB = r'''
import json, os, signal, subprocess, sys, time
mode = sys.argv[1]
pidfile = sys.argv[2] if len(sys.argv) > 2 else None
ignore = mode == "ignore-term"
if ignore:
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
code = "import signal, time\n"
if ignore:
    code += "signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
code += "time.sleep(10)\n"
gc = subprocess.Popen([sys.executable, "-c", code])
if mode == "stop-grandchild":
    os.kill(gc.pid, signal.SIGSTOP)
if pidfile:
    with open(pidfile, "w", encoding="utf-8") as fh:
        fh.write(str(gc.pid))
print(json.dumps({"type": "text", "sessionID": "ses_t",
                  "part": {"type": "text", "text": f"grandchild {gc.pid}"}}), flush=True)
time.sleep(10)
'''


# A stub that records its pid, naps for argv[2] seconds, then reports DONE.
SLEEPER = r'''
import json, os, sys, time
with open(sys.argv[1], "w", encoding="utf-8") as fh:
    fh.write(str(os.getpid()))
time.sleep(float(sys.argv[2]))
print(json.dumps({"type": "text", "sessionID": "ses_f",
                  "part": {"type": "text", "text": "status: DONE"}}), flush=True)
'''


class Run(Base):
    """The default runner against real (harmless) processes this test spawns."""

    def helper(self, spec, *, stdin=subprocess.DEVNULL, during=None):
        env = dict(os.environ, AGENT_KILL_GRACE_S=str(spec.pop("grace", 2)))
        proc = subprocess.Popen([sys.executable, "-c", HELPER, str(BIN), json.dumps(spec)],
                                cwd=str(self.tmp), env=env, stdin=stdin, stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE, text=True, start_new_session=True)
        try:
            if during is not None:
                during(proc)
            out = proc.stdout.read()
            err = proc.stderr.read()
        finally:
            if proc.stdin:
                proc.stdin.close()
            proc.wait(timeout=60)
            proc.stdout.close()
            proc.stderr.close()
        self.assertEqual(proc.returncode, 0, err)
        report = json.loads(out)
        self.assertTrue(report["leader"], "the helper must lead its own session")
        return report

    def stub(self, mode="plain", *extra):
        return [sys.executable, "-c", STUB, mode, *extra]

    @staticmethod
    def wait_pid(pidfile: Path, timeout: float = 10.0) -> int:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            try:
                return int(pidfile.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                time.sleep(0.01)
        raise AssertionError(f"{pidfile} never named a pid")

    def test_a_turn_stops_when_its_abort_says_so(self):
        # AG-11: the caller (agent_run, on a lost lease) can end a running turn within a poll.
        flag = threading.Event()
        threading.Timer(0.3, flag.set).start()
        started = time.monotonic()
        rc, out = dispatch._run([sys.executable, "-c", "import time; time.sleep(30)"], self.tmp,
                                60, leader=False, poll=0.1, abort=flag.is_set)
        self.assertLess(time.monotonic() - started, 5)
        self.assertEqual(rc, 124)
        self.assertIn("aborted", out)

    def test_a_frozen_child_does_not_spend_its_turn(self):
        # Running time only (v2.1): the child is stopped for 2 s of a 1 s turn and still finishes.
        pidfile = self.tmp / "child.pid"

        def freeze():
            pid = self.wait_pid(pidfile)
            os.kill(pid, signal.SIGSTOP)          # this test's own child
            time.sleep(2.0)
            os.kill(pid, signal.SIGCONT)

        freezer = threading.Thread(target=freeze, daemon=True)
        freezer.start()
        rc, out = dispatch._run([sys.executable, "-c", SLEEPER, str(pidfile), "0.6"], self.tmp,
                                1.0, leader=False, poll=0.1)
        freezer.join(timeout=10)
        self.assertEqual(rc, 0, out)
        self.assertIn("status: DONE", out)

    def test_a_frozen_group_does_not_spend_its_turn(self):
        # pause --freeze stops the lease's whole group, the wrapper too: it cannot watch the
        # freeze, it only sees one long gap once it runs again, and that gap is not running time.
        pidfile = self.tmp / "child.pid"

        def freeze(proc):
            self.wait_pid(pidfile)
            os.killpg(proc.pid, signal.SIGSTOP)   # the helper's own new session: ours only
            time.sleep(2.0)
            os.killpg(proc.pid, signal.SIGCONT)

        report = self.helper({"argv": [sys.executable, "-c", SLEEPER, str(pidfile), "0.6"],
                              "cwd": str(self.tmp), "timeout": 1.0, "kw": {"poll": 0.1}},
                             during=freeze)
        self.assertEqual(report["rc"], 0, report["out"])
        self.assertIn("status: DONE", report["out"])

    def test_a_running_child_still_times_out_on_running_time(self):
        report = self.helper({"argv": self.stub(), "cwd": str(self.tmp), "timeout": 1.0,
                              "kw": {"poll": 0.1}, "settle": 1.0, "grace": 2})
        self.assertEqual(report["rc"], 124)
        self.assertLess(report["elapsed"], 1.0 + 1.5)

    def test_the_exit_code_and_both_streams(self):
        rc, out = dispatch._run([sys.executable, "-c",
                                 "import sys; print('{\"type\": \"text\"}'); "
                                 "sys.stderr.write('warn\\n'); sys.exit(3)"], self.tmp, 30)
        self.assertEqual(rc, 3)
        self.assertIn('{"type": "text"}', out)
        self.assertIn("warn", out)

    def test_a_missing_binary_is_127(self):
        rc, out = dispatch._run([str(self.tmp / "no-such-agent")], self.tmp, 30)
        self.assertEqual(rc, 127)
        self.assertIn("not found", out)

    def test_a_missing_directory_is_127_and_says_which(self):
        rc, out = dispatch._run([sys.executable, "-c", "pass"], self.tmp / "gone", 30)
        self.assertEqual(rc, 127)
        self.assertIn("gone", out)

    def test_a_file_that_cannot_run_is_126(self):
        agent = self.tmp / "agent"
        agent.write_text("#!/bin/sh\necho hi\n", encoding="utf-8")
        agent.chmod(0o644)
        rc, _ = dispatch._run([str(agent)], self.tmp, 30)
        self.assertEqual(rc, 126)

    def test_a_last_stdout_line_without_a_newline_keeps_its_event(self):
        code = ("import json, sys; sys.stdout.write(json.dumps({'type': 'text', 'sessionID': "
                "'ses_n', 'part': {'type': 'text', 'text': 'status: DONE'}})); "
                "sys.stderr.write('warn\\n')")
        rc, out = dispatch._run([sys.executable, "-c", code], self.tmp, 30)
        text, session, _, _ = dispatch.parse_stream(out)
        self.assertEqual((rc, session, text), (0, "ses_n", "status: DONE"))

    def test_the_agent_reads_no_stdin(self):
        # `opencode run` reads a stdin that is not a TTY; an inherited pipe would hang the turn.
        reader = [sys.executable, "-c", "import sys; d = sys.stdin.read(); print('stdin', len(d))"]
        report = self.helper({"argv": reader, "cwd": str(self.tmp), "timeout": 5},
                             stdin=subprocess.PIPE)
        self.assertEqual(report["rc"], 0, report["out"])
        self.assertIn("stdin 0", report["out"])
        self.assertLess(report["elapsed"], 4)

    def test_a_timeout_as_session_leader_stops_the_whole_group(self):
        report = self.helper({"argv": self.stub(), "cwd": str(self.tmp), "timeout": 1.5,
                              "settle": 1.0, "grace": 2})
        self.assertEqual(report["rc"], 124)
        self.assertIsNotNone(report["gc"], report["out"])   # the partial output is kept
        self.assertEqual(report["left"], [])                 # the grandchild went with the child
        self.assertLess(report["elapsed"], 1.5 + 2)          # TERM was enough: no grace wasted

    def test_a_member_that_ignores_term_is_killed_after_the_grace(self):
        report = self.helper({"argv": self.stub("ignore-term"), "cwd": str(self.tmp),
                              "timeout": 1.5, "settle": 1.0, "grace": 0.5})
        self.assertEqual(report["rc"], 124)
        self.assertIsNotNone(report["gc"], report["out"])
        self.assertEqual(report["left"], [])
        self.assertGreaterEqual(report["elapsed"], 1.5 + 0.5)

    def test_a_stopped_member_is_continued_to_take_its_term(self):
        # TERM stays pending on a stopped process; the CONT that follows lets it die at once
        # instead of waiting out the grace for a KILL.
        report = self.helper({"argv": self.stub("stop-grandchild"), "cwd": str(self.tmp),
                              "timeout": 1.5, "settle": 1.0, "grace": 3})
        self.assertEqual(report["rc"], 124)
        self.assertIsNotNone(report["gc"], report["out"])
        self.assertEqual(report["left"], [])
        self.assertLess(report["elapsed"], 1.5 + 2.0)

    def test_an_interrupted_turn_leaves_no_process_behind(self):
        pidfile = self.tmp / "gc.pid"
        report = self.helper({"argv": self.stub("plain", str(pidfile)), "cwd": str(self.tmp),
                              "timeout": 30, "alarm": 1.0, "pidfile": str(pidfile),
                              "settle": 1.0, "grace": 2})
        self.assertEqual(report["rc"], "interrupted")
        self.assertIsNotNone(report["gc"])
        self.assertEqual(report["left"], [])

    def test_a_timeout_outside_a_session_leader_stops_only_the_direct_child(self):
        report = self.helper({"argv": self.stub(), "cwd": str(self.tmp), "timeout": 1.5,
                              "kw": {"leader": False}, "grace": 2})
        self.assertEqual(report["rc"], 124)
        self.assertIsNotNone(report["gc"], report["out"])
        self.assertEqual(report["left"], [report["gc"]])     # v1: the grandchild survives


if __name__ == "__main__":
    unittest.main(verbosity=2)
