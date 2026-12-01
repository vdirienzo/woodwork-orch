#!/usr/bin/env python3
"""dispatch.py - one turn of one agent in one slot, with the nudge that costs less than a re-run.

WHY: `opencode run` ends when the model writes text without calling a tool, so a turn can finish
with "let me instrument that" and no commit, no status, no push. The other orchestrator lost slots
that way and its fix is this one: check the run for a verdict, and if there is none, nudge the SAME
(warm) session once instead of paying for a cold one.

AND A TRAP THAT COSTS MORE: `opencode run` **exits 0 even when the provider answered with an
error**. The quota error of 2026-12-01 came back as a JSON event with `"type":"error"` and exit
code 0. So the verdict is read from the stream, never from the exit code.

USAGE
  python3 bin/dispatch.py --slot 1 --issue 299 --worktree ../solidcraft-woodwork/.worktrees/fix-299 \
      --brief briefs/299.md --prompt prompts/implement.md [--model m] [--turn-cap 3] [--dry-run]

EXIT CODES
  0 the agent left a verdict (DONE / DONE_WITH_CONCERNS)   1 a real failure (BLOCKED, NEEDS_CONTEXT)
  2 usage   6 the run could not be judged (quota, crash, no verdict after the nudge)
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path

ORCH = Path(os.environ.get("ORCH_DIR") or Path(__file__).resolve().parent.parent)
VERDICT = re.compile(r"status:\s*(DONE_WITH_CONCERNS|DONE|NEEDS_CONTEXT|BLOCKED)", re.IGNORECASE)
SHA = re.compile(r"\b([0-9a-f]{7,40})\b")
GOOD = {"DONE", "DONE_WITH_CONCERNS"}


@dataclass
class Turn:
    ok: bool
    code: int
    verdict: str | None
    sha: str | None
    text: str
    error: str | None
    session: str | None


def build_argv(model: str | None, title: str, message: str) -> list[str]:
    argv = [os.environ.get("AGENT_BIN", "opencode"), "run", "--standalone", "--auto",
            "--format", "json", "--archived", "--title", title]
    if model:
        argv += ["-m", model]
    return argv


def parse_stream(out: str) -> tuple[str, str | None, str | None]:
    """(the text the agent produced, the session id, the first error)."""
    texts, session, error = [], None, None
    for line in out.splitlines():
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            ev = json.loads(line)
        except json.JSONDecodeError:
            continue
        session = ev.get("sessionID") or session
        if ev.get("type") == "error" and error is None:
            err = ev.get("error") or {}
            error = err.get("message") or json.dumps(err)[:300]
        part = ev.get("part") or {}
        if part.get("type") == "text" and isinstance(part.get("text"), str):
            texts.append(part["text"])
        if ev.get("type") == "text" and isinstance(ev.get("text"), str):
            texts.append(ev["text"])
        if ev.get("type") == "message" and isinstance(ev.get("text"), str):
            texts.append(ev["text"])
    return "\n".join(texts).strip(), session, error


def one_turn(argv: list[str], message: str, cwd: Path, timeout: int,
             runner=None) -> tuple[int, str]:
    run = runner or _run
    return run(argv + [message], cwd, timeout)


def _run(argv, cwd, timeout):
    try:
        p = subprocess.run(argv, cwd=str(cwd), capture_output=True, text=True, timeout=timeout)
        return p.returncode, (p.stdout or "") + (p.stderr or "")
    except FileNotFoundError:
        return 127, f"{argv[0]}: not found"
    except subprocess.TimeoutExpired:
        return 124, f"{argv[0]}: timed out after {timeout}s"


def dispatch(slot: int, issue: str, worktree: Path, brief: Path, prompt: Path,
             model: str | None = None, turn_cap: int = 2, timeout: int = 3600,
             runner=None, log: Path | None = None) -> Turn:
    message = (f"Read {brief} and do exactly what it says. Your role and rules are in {prompt}. "
               f"When you are done, write your report and answer with the status line only.")
    argv = build_argv(model, f"issue-{issue}", message)
    text_all, session, error = [], None, None
    for turn in range(1, turn_cap + 1):
        message_turn = message if turn == 1 else (
            "Your turn ended without a status line. Do not explain: finish the work, or write "
            "`status: BLOCKED` with the reason. Answer with the status line only.")
        if turn > 1 and session:
            argv = [a for a in argv if not a.startswith("--title")] + ["--session", session]
            argv = [a for a in argv if a not in ("--archived",)] + ["--archived"]
        rc, out = one_turn(argv, message_turn, worktree, timeout, runner)
        if log:
            log.parent.mkdir(parents=True, exist_ok=True)
            with open(log, "a", encoding="utf-8") as fh:
                fh.write(f"--- turn {turn} rc={rc} ---\n{out}\n")
        text, session2, err = parse_stream(out)
        session = session2 or session
        error = error or err
        text_all.append(text)
        verdict = VERDICT.search(text)
        if verdict:
            status = verdict.group(1).upper()
            sha = None
            for m in SHA.finditer(text):
                sha = m.group(1)
                break
            return Turn(status in GOOD, 0 if status in GOOD else 1, status, sha,
                        "\n".join(text_all), error, session)
    return Turn(False, 6, None, None, "\n".join(text_all), error, session)


def main(argv: list[str]) -> int:
    import argparse
    ap = argparse.ArgumentParser()
    ap.add_argument("--slot", required=True, type=int)
    ap.add_argument("--issue", required=True)
    ap.add_argument("--worktree", required=True)
    ap.add_argument("--brief", required=True)
    ap.add_argument("--prompt", required=True)
    ap.add_argument("--model", default=os.environ.get("MODEL_IMPLEMENT") or None)
    ap.add_argument("--turn-cap", type=int, default=int(os.environ.get("MAX_TURNS", "2")))
    ap.add_argument("--timeout", type=int, default=3600)
    ap.add_argument("--dry-run", action="store_true")
    a = ap.parse_args(argv)
    if a.dry_run:
        print(" ".join(build_argv(a.model, f"issue-{a.issue}", "<message>")))
        return 0
    log = ORCH / "logs" / f"{a.issue}-turn.log"
    t = dispatch(a.slot, a.issue, Path(a.worktree).resolve(), Path(a.brief).resolve(),
                 Path(a.prompt).resolve(), a.model, a.turn_cap, a.timeout, log=log)
    if t.error and t.code != 0:
        print(f"dispatch: the run could not be judged: {t.error}", file=sys.stderr)
    print(json.dumps({"ok": t.ok, "verdict": t.verdict, "sha": t.sha, "session": t.session,
                      "error": t.error}, ensure_ascii=False))
    return t.code


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
