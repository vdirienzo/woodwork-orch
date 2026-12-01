#!/usr/bin/env python3
"""Tests for the dispatcher (bin/dispatch.py): the stream, the error inside a zero exit, the nudge."""
import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "bin"))
import dispatch  # noqa: E402


def events(*objs):
    return "\n".join(json.dumps(o) for o in objs) + "\n"


class Stream(unittest.TestCase):
    def test_the_text_and_the_session_are_read(self):
        out = events(
            {"type": "step_start", "sessionID": "ses_1", "part": {"type": "step-start"}},
            {"type": "message", "sessionID": "ses_1", "part": {"type": "text", "text": "hello"}},
        )
        text, session, error = dispatch.parse_stream(out)
        self.assertEqual(text, "hello")
        self.assertEqual(session, "ses_1")
        self.assertIsNone(error)

    def test_an_error_event_is_found_even_when_the_process_exited_zero(self):
        out = events({"type": "error", "sessionID": "ses_1",
                      "error": {"type": "provider.quota", "message": "no credits"}})
        text, session, error = dispatch.parse_stream(out)
        self.assertIn("no credits", error)
        self.assertEqual(text, "")

    def test_a_line_that_is_not_json_is_ignored(self):
        text, _, _ = dispatch.parse_stream("not json\n" + events(
            {"type": "message", "part": {"type": "text", "text": "ok"}}))
        self.assertEqual(text, "ok")


class Turns(unittest.TestCase):
    def setUp(self):
        self.wt = Path(tempfile.mkdtemp())
        self.brief = self.wt / "brief.md"
        self.prompt = self.wt / "prompt.md"
        self.brief.write_text("brief", encoding="utf-8")
        self.prompt.write_text("prompt", encoding="utf-8")

    def fake(self, replies):
        calls = []

        def run(argv, cwd, timeout):
            calls.append(argv)
            return replies.pop(0)

        return run, calls

    def go(self, replies, **kw):
        run, calls = self.fake(replies)
        t = dispatch.dispatch(1, "299", self.wt, self.brief, self.prompt, runner=run, **kw)
        return t, calls

    def test_a_done_verdict_with_a_sha(self):
        t, _ = self.go([(0, events({"type": "message", "sessionID": "ses_1", "part": {
            "type": "text", "text": "status: DONE\ncommit 05ba411abc"}}))])
        self.assertTrue(t.ok)
        self.assertEqual(t.verdict, "DONE")
        self.assertEqual(t.sha, "05ba411abc")

    def test_blocked_is_a_real_failure(self):
        t, _ = self.go([(0, events({"type": "message", "part": {
            "type": "text", "text": "status: BLOCKED\nwasm-tools missing"}}))])
        self.assertFalse(t.ok)
        self.assertEqual(t.code, 1)

    def test_a_quota_error_is_unknown_not_a_pass(self):
        t, _ = self.go([(0, events({"type": "error", "error": {
            "message": "Token Plan usage limit reached"}})),
                        (0, events({"type": "error", "error": {"message": "same"}}))])
        self.assertEqual(t.code, 6)
        self.assertIn("Token Plan", t.error)

    def test_no_verdict_nudges_the_same_session(self):
        first = events({"type": "message", "sessionID": "ses_9", "part": {
            "type": "text", "text": "let me instrument that"}})
        second = events({"type": "message", "sessionID": "ses_9", "part": {
            "type": "text", "text": "status: DONE"}})
        t, calls = self.go([(0, first), (0, second)], turn_cap=2)
        self.assertTrue(t.ok)
        self.assertEqual(len(calls), 2)
        self.assertIn("--session", calls[1])
        self.assertIn("ses_9", calls[1])
        self.assertIn("without a status line", calls[1][-1])

    def test_the_nudge_is_bounded_by_the_turn_cap(self):
        same = events({"type": "message", "sessionID": "ses_9", "part": {
            "type": "text", "text": "still thinking"}})
        t, calls = self.go([(0, same), (0, same), (0, same)], turn_cap=2)
        self.assertEqual(t.code, 6)
        self.assertEqual(len(calls), 2)

    def test_the_dry_run_prints_the_command(self):
        argv = dispatch.build_argv("minimax/MiniMax-M3.1-Flash", "issue-299", "m")
        self.assertIn("--standalone", argv)
        self.assertIn("--auto", argv)
        self.assertIn("--format", argv)
        self.assertIn("json", argv)
        self.assertEqual(argv[argv.index("-m") + 1], "minimax/MiniMax-M3.1-Flash")

    def test_a_missing_binary_is_unknown(self):
        def run(argv, cwd, timeout):
            return 127, "opencode: not found"
        t = dispatch.dispatch(1, "299", self.wt, self.brief, self.prompt, runner=run,
                              turn_cap=1)
        self.assertEqual(t.code, 6)


if __name__ == "__main__":
    unittest.main(verbosity=2)
