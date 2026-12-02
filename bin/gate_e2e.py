#!/usr/bin/env python3
"""gate_e2e.py - the heavy gate of one item: `python3 build.py` with the real CLI, one at a time.

WHY: the fast gate (bin/gate.py) proves the unit level in minutes; the full suite drives the real
solidcraft-cli through every example, takes about a quarter of an hour and most of the machine.
So two of them must never overlap (F44: the heavy token is taken here, so a human running it by
hand cannot overlap the heavy lane either), and its verdict is a claim about ONE commit
(ids: reports/loop-graph-audit.md, docs/loop-v2.md §7.1):
  * a dirty tree (rules.DIRTY_ARGV, untracked files included: M13) says nothing about the commit:
    unknown, and nothing runs; HEAD and its tree are read before and after the build (F35's rule):
    a worktree that moved is unknown; a worktree on another branch than the item's is unknown (M11);
  * build.py rewriting a TRACKED file is red: the sample kitchen is how "the default did not move"
    is proved, and the canary moved. Leaving only untracked files is unknown: not the commit's
    fault, but the tree is no longer clean. Nothing is restored: a human may be editing, and a gate
    runs no destructive git;
  * a missing tool (solidcraft-cli, wasm-tools, cargo) or a build that cannot start (124/126/127)
    is unknown, never red;
  * the build runs in its own session with a timeout: a build that is cut leaves no cargo or
    solidcraft-cli behind (its whole process group is terminated, then killed).

WHAT
  1. flock(ORCH_DIR/rules.HEAVY_LOCK, LOCK_EX|LOCK_NB): held → 6, nothing measured or recorded
  2. the item's work record (its branch: M11); sha0, tree0; --expect-sha; a clean tree (M13)
  3. python3 build.py [NAME] in W, with CARGO_TARGET_DIR (--target-dir), WOODWORK_TEST_JOBS
     (--jobs, default the policy's E2E_TEST_JOBS) and a timeout (default 2640 s: the node's 2700 −
     60)
  4. rc 0 green; rc 124/126/127 or a missing tool unknown; any other rc red (the last 25 lines)
  5. after the build (rules.parse_porcelain): tracked paths changed → red; only untracked → unknown
  6. HEAD/tree after ≠ before → unknown
  7. the verdict file gates/<K>/<sha0>/e2e.json (or --out, temp + rename), then W:verdicts.e2e =
     {sha, tree, verdict, at, file, duration_s, summary, dirty_after, reason} in ONE state.py
     transaction, of facts measured before it opened (M15: nothing runs under the state lock)

USAGE
  python3 bin/gate_e2e.py --worktree W --item pr-340 --expect-sha <sha> --target-dir D
  python3 bin/gate_e2e.py --worktree W --item pr-340 --filter cutlist --timeout 900 --jobs 4
  The JSON verdict is printed on stdout; the build's own output goes to stderr.

EXIT CODES
  0 green   1 red   2 usage   6 unknown (could not check: never a red, never a green; also when
  another heavy build holds the token, or the verdict could not be recorded)
"""
from __future__ import annotations

import fcntl
import json
import os
import re
import signal
import subprocess
import sys
import tempfile
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import gate  # noqa: E402  (the work record's branch, the verdict file, the one transaction)
import rules  # noqa: E402

DEFAULT_TIMEOUT_S = 2700 - 60             # the gate-e2e node's timeout_s, minus a minute
EXCERPT_LINES = 25
HEX40 = re.compile(r"^[0-9a-f]{40}$")
SHA_ARG = re.compile(r"^[0-9a-f]{7,40}$")
FILTER = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/:-]*$")
MISSING_TOOL = re.compile(
    r"^.*\b(solidcraft-cli|wasm-tools|cargo)\b.*\b(not found|No such file or directory)\b.*$"
    r"|^.*\b(not found|No such file or directory)\b.*\b(solidcraft-cli|wasm-tools|cargo)\b.*$",
    re.IGNORECASE | re.MULTILINE)


class Cut(SystemExit):
    """A signal asked this gate to stop: the build is terminated first, nothing is recorded."""


def _on_signal(signum, _frame):
    raise Cut(6)


def git(wt: Path, *args) -> tuple[int, str, str]:
    """git with stdout and stderr apart: a warning must never read as a changed path (a false red)."""
    try:
        p = subprocess.run(["git", *args], cwd=str(wt), stdin=subprocess.DEVNULL,
                           capture_output=True, encoding="utf-8", errors="replace", timeout=120,
                           env=dict(os.environ, GIT_TERMINAL_PROMPT="0"))
        return p.returncode, p.stdout or "", p.stderr or ""
    except (OSError, subprocess.SubprocessError) as exc:
        return 127, "", str(exc)


def rev(wt: Path, spec: str) -> str | None:
    rc, out, _ = git(wt, "rev-parse", "--verify", "--quiet", spec)
    sha = out.strip()
    return sha if rc == 0 and HEX40.match(sha) else None


def heavy_token(orch: Path) -> int | None:
    """The heavy token (F44): a descriptor holding LOCK_EX, or None when another build holds it."""
    path = orch / rules.HEAVY_LOCK  # the one definition (contracts §1, §6.1)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(str(path), os.O_RDWR | os.O_CREAT, 0o660)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return fd
    except BlockingIOError:
        os.close(fd)
        return None


def _stop_group(proc: subprocess.Popen, grace: float) -> None:
    """TERM the build's process group, wait `grace`, then KILL whatever is left of it. The group is
    the build's own (a new session), so nothing else is ever signalled; its id cannot be reused
    while any member lives."""
    for sig, wait in ((signal.SIGTERM, grace), (signal.SIGKILL, 5.0)):
        try:
            os.killpg(proc.pid, sig)
        except ProcessLookupError:
            return
        try:
            proc.wait(timeout=wait)
        except subprocess.TimeoutExpired:
            pass


def run_build(wt: Path, argv: list[str], env: dict, timeout: float,
              grace: float) -> tuple[int, str, bool]:
    """(rc, output, timed out). The output is kept in a temp file (a long build's output would not
    fit a pipe) and echoed on stderr afterwards (the runner's node log keeps it)."""
    with tempfile.TemporaryFile() as log:
        try:
            proc = subprocess.Popen(argv, cwd=str(wt), stdin=subprocess.DEVNULL, stdout=log,
                                    stderr=subprocess.STDOUT, env=env, start_new_session=True)
        except FileNotFoundError:
            return 127, f"{argv[0]}: not found", False
        except OSError as exc:
            return 126, f"{argv[0]}: {exc}", False
        timed_out = False
        try:
            rc = proc.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            timed_out = True
            _stop_group(proc, grace)
            rc = 124
        except BaseException:  # a signal (Cut) or ^C while waiting: never leave the build behind
            _stop_group(proc, min(grace, 5.0))
            raise
        log.seek(0)
        text = log.read().decode("utf-8", errors="replace")
    sys.stderr.write(text)
    return rc, text, timed_out


def judge(rc: int, text: str, timed_out: bool, timeout: float) -> tuple[str, str | None]:
    """Step 4: the build's own verdict and its reason."""
    if timed_out:
        return "unknown", f"build.py timed out after {timeout:g}s: its process group was stopped"
    if rc == 0:
        return "green", None
    if gate.killed(rc, text):  # PG-3: the OOM killer or a human's kill is not the commit's fault
        return "unknown", f"the build was killed by a signal (exit {rc})"
    tool = MISSING_TOOL.search(text)
    if tool:
        return "unknown", f"a tool the build needs is missing: {tool.group(0).strip()[:200]}"
    if rc in (124, 126, 127):
        return "unknown", f"build.py could not run (exit {rc})"
    return "red", f"build.py exited {rc}"


def run_e2e(a, wt: Path, res: dict, jobs: int, target: str | None, timeout: float,
            grace: float) -> None:
    """Steps 2-6, filling `res`. Every early stop is an unknown with its reason."""
    def unknown(reason: str) -> None:
        res.update(verdict="unknown", reason=reason)

    branch, why = gate.item_branch(a.item)
    if why:
        return unknown(why)
    sha0 = rev(wt, "HEAD^{commit}")
    tree0 = rev(wt, f"{sha0}^{{tree}}") if sha0 else None
    if not sha0 or not tree0:
        return unknown(f"HEAD of {wt} could not be read")
    res.update(sha=sha0, tree=tree0)
    rc, out, _ = git(wt, "symbolic-ref", "--short", "-q", "HEAD")
    current = out.strip() if rc == 0 else ""
    if current != branch:
        return unknown(f"the worktree has {current or 'a detached HEAD'} checked out, not "
                       f"{branch} (M11): the build did not run")
    if a.expect_sha and not sha0.startswith(a.expect_sha.lower()):
        return unknown(f"HEAD is {sha0}, expected {a.expect_sha}: the build did not run")
    rc, out, err = git(wt, *rules.DIRTY_ARGV[1:])
    if rc != 0:
        return unknown(f"`{' '.join(rules.DIRTY_ARGV)}` failed: {err.strip()[:200]}")
    if out.strip():
        return unknown("the tree is dirty, so the build would not be the commit's (M13): "
                       + "; ".join(l.strip() for l in out.splitlines()[:8]))
    if not (wt / "build.py").is_file():
        return unknown(f"{wt} has no build.py: nothing to run")
    env = dict(os.environ, WOODWORK_TEST_JOBS=str(jobs), GIT_TERMINAL_PROMPT="0")
    env["PATH"] = os.pathsep.join([str(Path.home() / ".cargo" / "bin"), env.get("PATH", "")])
    if target:
        env["CARGO_TARGET_DIR"] = target
    argv = [sys.executable, "build.py"] + ([a.filter] if a.filter else [])
    rc, text, timed_out = run_build(wt, argv, env, timeout, grace)
    lines = [l for l in text.splitlines() if l.strip()]
    res.update(exit=rc, summary=(lines[-1].strip()[:200] if lines else f"exit {rc}"),
               excerpt=text.strip().splitlines()[-EXCERPT_LINES:] if rc else [])
    verdict, reason = judge(rc, text, timed_out, timeout)
    # 5-6. what the build left, and the commit it ran on
    sha1 = rev(wt, "HEAD^{commit}")
    tree1 = rev(wt, f"{sha1}^{{tree}}") if sha1 else None
    rc_s, out_s, err_s = git(wt, *rules.DIRTY_ARGV[1:])
    if (sha1, tree1) != (sha0, tree0):
        return unknown(f"the worktree moved during the build: HEAD was {sha0}, is "
                       f"{sha1 or 'unreadable'}")
    if rc_s != 0:
        return unknown(f"the tree could not be read after the build: {err_s.strip()[:200]}")
    left = rules.parse_porcelain(out_s)
    res["dirty_after"] = left["tracked"]
    if left["tracked"]:
        verdict, reason = "red", ("build.py rewrote tracked files (the canary moved; nothing was "
                                  "restored): " + ", ".join(left["tracked"][:20]))
    elif left["untracked"] and verdict != "red":
        verdict, reason = "unknown", ("build.py left untracked files (the tree is no longer "
                                      "clean; nothing was removed): "
                                      + ", ".join(left["untracked"][:20]))
    res.update(verdict=verdict, reason=reason)


def e2e_record(res: dict) -> dict | None:
    """W:verdicts.e2e (§1.3); None without a commit to attach it to (the last verdict stands)."""
    if not res.get("sha") or not res.get("tree"):
        return None
    return {key: res.get(key) for key in ("sha", "tree", "verdict", "at", "file", "duration_s",
                                          "summary", "dirty_after", "reason")}


def main(argv: list[str]) -> int:
    import argparse
    ap = argparse.ArgumentParser(prog="gate_e2e.py", description="The heavy gate of one item: "
                                 "python3 build.py, one at a time (docs/loop-v2.md §7.1).",
                                 epilog="exit: 0 green, 1 red, 2 usage, 6 unknown")
    ap.add_argument("--worktree", required=True)
    ap.add_argument("--item", required=True, help="the work item its verdict is recorded in")
    ap.add_argument("--expect-sha", help="the commit the caller wants gated (else unknown)")
    ap.add_argument("--target-dir", help="CARGO_TARGET_DIR of the build")
    ap.add_argument("--out", help="the verdict file (default gates/<item>/<sha>/e2e.json)")
    ap.add_argument("--timeout", default=None, help=f"seconds (default {DEFAULT_TIMEOUT_S})")
    ap.add_argument("--jobs", default=None, help="WOODWORK_TEST_JOBS (default $E2E_TEST_JOBS)")
    ap.add_argument("--filter", default=None, help="one case: python3 build.py NAME")
    a = ap.parse_args(argv)
    if not rules.valid_key(a.item):
        ap.error(f"--item {a.item!r} is not a work item key")
    if a.expect_sha is not None and not SHA_ARG.match(a.expect_sha.lower()):
        ap.error(f"--expect-sha must be a commit sha (7 to 40 hex digits), not {a.expect_sha!r}")
    try:
        timeout = float(a.timeout) if a.timeout is not None else float(DEFAULT_TIMEOUT_S)
        jobs = int(a.jobs) if a.jobs is not None else int(rules.policy_from_env()["E2E_TEST_JOBS"])
    except ValueError:
        ap.error("--timeout takes seconds and --jobs a whole number")
    if timeout <= 0 or jobs < 1:
        ap.error("--timeout must be above 0 and --jobs at least 1")
    if a.filter is not None and not FILTER.match(a.filter):
        ap.error(f"--filter {a.filter!r} is not a case name (it would read as an option)")
    try:
        grace = float(os.environ.get("REAP_GRACE_S") or 30)
    except ValueError:
        grace = 30.0
    wt = Path(a.worktree).resolve()
    target = str(Path(a.target_dir).resolve()) if a.target_dir else None
    orch = gate.orch_dir()
    res = {"verdict": "unknown", "reason": None, "sha": None, "tree": None, "item": a.item,
           "worktree": str(wt), "target_dir": target, "jobs": jobs, "filter": a.filter,
           "timeout_s": timeout, "exit": None, "summary": None, "excerpt": [], "dirty_after": [],
           "duration_s": 0, "at": None}
    signal.signal(signal.SIGTERM, _on_signal)
    t0 = time.monotonic()
    try:
        fd = heavy_token(orch)                                             # 1
    except OSError as exc:
        print(f"gate_e2e: the heavy token {orch / rules.HEAVY_LOCK} cannot be opened: {exc}",
              file=sys.stderr)
        return 6
    if fd is None:
        res["reason"] = (f"another heavy build is running ({orch / rules.HEAVY_LOCK}): nothing "
                         "was done")
        print(f"gate_e2e: {res['reason']}", file=sys.stderr)
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 6
    try:
        run_e2e(a, wt, res, jobs, target, timeout, grace)                  # 2-6
    finally:
        os.close(fd)  # closing the descriptor hands the token to the next build
    res.update(duration_s=int(time.monotonic() - t0), at=gate.now_iso())
    path = gate.verdict_path(a.out, a.item, res["sha"] or "", "e2e")       # 7
    if path is not None:
        res["file"] = gate.shown(path)
        try:
            gate.write_verdict(path, res)
        except OSError as exc:
            res.update(verdict="unknown", file=None,
                       reason=f"the verdict file {path} could not be written: {exc}")
    entry = e2e_record(res)
    res["recorded"] = None
    if entry is not None:
        why = gate.record_verdict(a.item, "e2e", entry, sha=res["sha"], verdict=res["verdict"])
        res["recorded"] = why is None
        if why:
            res["record_error"] = why
            print(f"gate_e2e: {why}", file=sys.stderr)
    print(json.dumps(res, ensure_ascii=False, indent=2))
    if res["recorded"] is False:
        return 6
    return {"green": 0, "red": 1, "unknown": 6}[res["verdict"]]


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
