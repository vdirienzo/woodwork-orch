#!/usr/bin/env python3
"""Contract tests: every cross-owner interface of docs/loop-v2.md §8.2 (C1-C23), with the REAL code
on BOTH sides (§10.6).

WHY: each unit suite proves its own module against the spec it read; nothing proves that the two
sides of an interface read the spec the same way. A contract test runs the producer for real (the
script, or the library function, that writes a field), then the consumer for real (the engine's
signal, the runner's consumption, the next script) on what the producer wrote, and asserts what
the consumer concludes. One class per contract, named after it (`C1` ... `C23`); the v2.2 QA
items of /tmp/ww-team/spec-changes-v2.1.md ("v2.2 - qa-integration") live in `V22`.

ISOLATION (RULES.md): ORCH_DIR is a TemporaryDirectory (asserted in setUp); the real state/,
crontab, product checkout and gh are never touched. GitHub is a gh stub OUTSIDE the PATH (GH_BIN)
answering from a prefix table and logging every call; git is synthetic repos under the temp dir
(a bare upstream `origin`, a bare `fork`, a clone as the worktree), with GIT_ALLOW_PROTOCOL=file so
no transport but the local one exists; cargo is a stub found first through a temp HOME (gate.py
puts ~/.cargo/bin first on its PATH); build.py is a file of the synthetic repo; the agent is an
AGENT_BIN stub. snapshot.py and adopt.py run only on fixtures (tests/fixtures/snapshot_raw, a
gitfacts read written here); gitfacts.py never runs. The only processes signalled are the ones a
test spawned (`sleep`, and the agent wrapper the real runner spawned for the test).

Findings these tests exposed (each kept as an `expectedFailure` naming its id; an unexpected
success makes the suite red, so a fix must remove the marker):
  QA-I-80  an answered ask left its manual task `new` forever (C16) - closed by observers' RN-6
           (work.py answer closes it) while this suite was written: the test stays, unmarked
  QA-I-81  a first publication in the snapshot's own second is not believed by pr_published,
           while item_gone already believes it (C8) - closed by the engine (one tie rule for
           both, workflow._newer: at or after fetched_at is newer): the test stays, unmarked

RUN: python3 -m unittest discover -s tests -p test_integration_contracts.py (with ORCH_DIR set to a
temp dir), or bash bin/test-all.sh test_integration_contracts.
"""
from __future__ import annotations

import contextlib
import fcntl
import hashlib
import io
import json
import os
import re
import signal
import subprocess
import sys
import tempfile
import time
import unittest
import warnings
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
BIN = ROOT / "bin"
FIXTURES = ROOT / "tests" / "fixtures"
RAW = FIXTURES / "snapshot_raw"
sys.path.insert(0, str(BIN))
import lease  # noqa: E402
import rules  # noqa: E402
import runner  # noqa: E402
import state as st  # noqa: E402
import work  # noqa: E402
import workflow  # noqa: E402

PY = sys.executable
UPSTREAM = "up/woodwork"
FORK_REPO = "me/woodwork"
OURS = "me"
BOT = "coderabbitai[bot]"
BRANCH = "fix/334-cutlist-scope"
KEY = "pr-340"
HELP = "https://github.com/TomasDJo/solidcraft-woodwork/blob/main/docs/usage.md#edit-a-cabinet"
MANIFEST = {"version": "0.6.0", "runtime": {"entries": [
    {"name": "settings-general", "input_schema": {"properties": {
        "about": {"oneOf": [{"title": "Woodwork"}]}, "tool": {"x-solidcraft-help": HELP}}}}]}}
ISSUE_BODY = "The cut list lists every body of the design as a board."
PR_BODY = "Closes #334\n\nNo picture: the cut list is unchanged.\n"
FINDING = "_⚠️ Potential issue_\n\nThe write of the cut list ignores its error: handle it."
# §1.3: the keys of a result, written once by agent_run.py or work.py record (C10, C16)
RESULT_KEYS = {"schema", "lease", "kind", "subject", "node", "visit", "started_at", "ended_at",
               "exit", "status", "status_line", "error", "error_kind", "session", "turns",
               "model", "head_before", "head", "tree", "progress", "dirty", "fork_head",
               "fork_read", "sha_claimed", "sha_mismatch", "tasks", "verdict", "report", "log",
               "consumed_at", "refused"}
ENV_KEYS = tuple(k for k, _kind, _d in rules.POLICY_KEYS) + (
    "ORCH_WRAPPER", "ORCH_DIR", "GH_BIN", "UPSTREAM_REPO", "FORK_REPO", "UPSTREAM_REMOTE", "BASE_BRANCH",
    "FORK_REMOTE", "AGENT_BIN", "STUB_MODE", "STUB_DIR", "STUB_TASKS", "LEASE_HEARTBEAT_S",
    "LEASE_TTL_S", "LEASE_BIND_S", "LANE_MAX_STEPS_WORK", "LANE_MAX_STEPS_OBSERVE",
    "LANE_MAX_STEPS_HEAVY", "LANE_BUDGET_WORK_S", "LANE_BUDGET_HEAVY_S", "RETRY_DELAY_S",
    "BACKOFF_CAP_S", "REAP_GRACE_S", "ORCH_JITTER_SEED", "ORCH_LOCK_GUARD", "WOODWORK_REPO",
    "WT_DIR", "ORCH_CRONTAB_FILE", "GIT_AUTHOR_NAME", "GIT_AUTHOR_EMAIL", "GIT_COMMITTER_NAME",
    "GIT_COMMITTER_EMAIL", "GIT_CONFIG_NOSYSTEM", "GIT_CONFIG_GLOBAL", "GIT_ALLOW_PROTOCOL",
    "GIT_TERMINAL_PROMPT", "AGENT_KILL_GRACE_S", "DISPATCH_NUDGES", "FETCH_TIMEOUT_S")


def iso(t: float | None = None) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() if t is None else t))


def sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def wait_for(predicate, timeout: float = 20.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.05)
    return bool(predicate())


def start_time(pid: int) -> int | None:
    try:
        return int(Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[19])
    except (OSError, IndexError, ValueError):
        return None


# --------------------------------------------------------------------------- the stubs

# gh, OUTSIDE the PATH: logs argv (and the file given with --input/--body-file), answers the first
# rule whose argv is a prefix of the call; no rule is a 404 (rc 1).
GH_STUB = r'''
import json, sys
from pathlib import Path
here = Path(__file__).resolve().parent
argv = sys.argv[1:]
entry = {"argv": argv}
for flag in ("--input", "--body-file"):
    if flag in argv and argv.index(flag) + 1 < len(argv):
        try:
            entry[flag] = Path(argv[argv.index(flag) + 1]).read_text(encoding="utf-8")
        except OSError:
            entry[flag] = None
with open(here / "gh-log.jsonl", "a", encoding="utf-8") as fh:
    fh.write(json.dumps(entry) + "\n")
for rule in json.loads((here / "gh-table.json").read_text(encoding="utf-8")):
    if argv[:len(rule["argv"])] == rule["argv"]:
        sys.stdout.write(rule.get("stdout", ""))
        sys.stderr.write(rule.get("stderr", ""))
        sys.exit(rule.get("rc", 0))
sys.stderr.write("gh stub: no rule for %s: Not Found (HTTP 404)\n" % json.dumps(argv))
sys.exit(1)
'''

# the agent (AGENT_BIN): an opencode-shaped JSON event stream. STUB_MODE: commit-done (commits,
# then DONE with an outcome per STUB_TASKS), commit-dirty (the same, and an untracked leftover),
# done (DONE, no commit), provider (a 429 error event), review-green (a review's VERDICT line).
# With STUB_DIR it records its environment.
AGENT_STUB = r'''
import json, os, subprocess, sys
mode = os.environ.get("STUB_MODE", "done")
tasks = [t for t in os.environ.get("STUB_TASKS", "").split(",") if t]
def emit(ev):
    print(json.dumps(ev), flush=True)
if os.environ.get("STUB_DIR"):
    with open(os.path.join(os.environ["STUB_DIR"], "agent-env.json"), "w") as fh:
        json.dump({k: os.environ.get(k) for k in ("CARGO_TARGET_DIR", "ORCH_NODE",
                   "ORCH_SUBJECT", "ORCH_VISIT", "PWD")} | {"cwd": os.getcwd()}, fh)
if mode == "provider":
    emit({"type": "error", "sessionID": "", "error": {"name": "APIError",
          "data": {"message": "429 Too Many Requests: rate limit exceeded"}}})
    sys.exit(1)
if mode in ("commit-done", "commit-dirty"):
    with open("fix.txt", "a", encoding="utf-8") as fh:
        fh.write("the fix\n")
    subprocess.run(["git", "add", "-A"], check=True)
    subprocess.run(["git", "commit", "-qm", "Cut list: handle the write error"], check=True)
if mode == "commit-dirty":
    with open("scratch.txt", "w", encoding="utf-8") as fh:
        fh.write("left behind\n")
lines = [f"task {t}: fixed" for t in tasks] + ["status: DONE"]
if mode == "review-green":
    lines = ["Spec and quality checked.", "VERDICT: spec ✅, quality approved", "status: DONE"]
emit({"type": "text", "sessionID": "ses_contract", "part": {"type": "text",
      "text": "\n".join(lines)}})
'''


def gh_reply(argv: list[str], payload=None, *, rc: int = 0, stdout: str | None = None,
             stderr: str = "") -> dict:
    return {"argv": argv, "rc": rc, "stderr": stderr,
            "stdout": stdout if stdout is not None else json.dumps(payload)}


def pr_row(number: int, sha: str, *, draft: bool = False, branch: str = BRANCH,
           body: str = PR_BODY) -> dict:
    """One row of the REST pull list, as publish.py's lookup (S7) reads it."""
    return {"number": number, "state": "open", "draft": draft, "body": body,
            "html_url": f"https://github.com/{UPSTREAM}/pull/{number}",
            "head": {"ref": branch, "sha": sha,
                     "repo": {"owner": {"login": OURS}, "full_name": FORK_REPO}},
            "base": {"ref": "develop"}}


# --------------------------------------------------------------------------- the synthetic repos

class Repo:
    """upstream (bare, `origin`) with develop; fork (bare, `fork`); the worktree, a clone of the
    upstream on BRANCH with one commit of the PR, pushed to the fork. No network transport."""

    def __init__(self, base: Path, branch: str = BRANCH):
        self.base, self.branch = base, branch
        self.up, self.fork, self.wt = base / "up.git", base / "fork.git", base / "wt"
        for bare in (self.up, self.fork):
            self.git(None, "init", "-q", "--bare", "-b", "develop", str(bare))
        seed = base / "seed"
        self.git(None, "init", "-q", "-b", "develop", str(seed))
        (seed / "docs").mkdir()
        (seed / "src").mkdir()
        (seed / "docs" / "usage.md").write_text("# Usage\n\n## Edit a cabinet\n", encoding="utf-8")
        (seed / "plugin.json").write_text(json.dumps(MANIFEST, indent=2) + "\n", encoding="utf-8")
        (seed / "src" / "lib.rs").write_text("pub fn cut_list() {}\n", encoding="utf-8")
        (seed / "build.py").write_text("import sys\nsys.exit(0)\n", encoding="utf-8")
        (seed / ".gitignore").write_text("target/\ndist/\n", encoding="utf-8")
        self.git(seed, "add", "-A")
        self.git(seed, "commit", "-qm", "base")
        self.git(seed, "remote", "add", "origin", str(self.up))
        self.git(seed, "push", "-q", "origin", "develop")
        self.git(None, "clone", "-q", str(self.up), str(self.wt))
        self.git(self.wt, "remote", "add", "fork", str(self.fork))
        self.git(self.wt, "checkout", "-q", "-b", branch)
        (self.wt / "src" / "lib.rs").write_text("pub fn cut_list() { /* ours */ }\n",
                                                encoding="utf-8")
        self.git(self.wt, "commit", "-qam", "Cut list: only Woodwork's own parts (#334)")
        self.git(self.wt, "push", "-q", "fork", branch)
        self.base_sha = self.rev("origin/develop")
        self.head0 = self.rev("HEAD")

    @staticmethod
    def git(cwd, *args: str) -> str:
        argv = ["git", *args] if cwd is None else ["git", "-C", str(cwd), *args]
        return subprocess.run(argv, check=True, capture_output=True, text=True,
                              env=dict(os.environ), timeout=60).stdout.strip()

    def rev(self, spec: str = "HEAD", where=None) -> str:
        return self.git(where or self.wt, "rev-parse", spec)

    def tree(self, spec: str = "HEAD") -> str:
        return self.rev(f"{spec}^{{tree}}")

    def fork_head(self) -> str | None:
        out = self.git(self.wt, "ls-remote", "--heads", "fork", f"refs/heads/{self.branch}")
        return out.split()[0] if out else None

    def commit(self, name: str = "fix.txt", text: str = "the fix\n",
               message: str = "Cut list: handle the write error") -> str:
        with open(self.wt / name, "a", encoding="utf-8") as fh:
            fh.write(text)
        self.git(self.wt, "add", "-A")
        self.git(self.wt, "commit", "-qm", message)
        return self.rev()


# --------------------------------------------------------------------------- the base case

class Base(unittest.TestCase):
    """One ORCH_DIR (a TemporaryDirectory) per test, the environment saved and restored."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="ww-contracts-")
        self.addCleanup(self._tmp.cleanup)
        self.tmp = Path(self._tmp.name)
        self.orch = self.tmp / "orch"
        self.orch.mkdir()
        self._saved = {k: os.environ.get(k) for k in ENV_KEYS}
        for k in ENV_KEYS:
            os.environ.pop(k, None)
        self.addCleanup(self._restore)
        (self.tmp / "gitconfig").write_text("", encoding="utf-8")
        # ORCH_WRAPPER: the ticks stand for the cron's - a lane wrapper started them, so the
        # runner records this environment as the policy (runner.py RN-8)
        os.environ.update(
            ORCH_WRAPPER="pipeline.sh",
            ORCH_DIR=str(self.orch), GH_BIN=str(self.tmp / "not-on-path" / "gh"),
            UPSTREAM_REPO=UPSTREAM, FORK_REPO=FORK_REPO, LEASE_HEARTBEAT_S="0.2",
            GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@example.test", GIT_COMMITTER_NAME="t",
            GIT_COMMITTER_EMAIL="t@example.test", GIT_CONFIG_NOSYSTEM="1",
            GIT_CONFIG_GLOBAL=str(self.tmp / "gitconfig"), GIT_ALLOW_PROTOCOL="file",
            GIT_TERMINAL_PROMPT="0")
        self.assertEqual(Path(st.root()).resolve(), self.orch.resolve(),
                         "ORCH_DIR is not the temp dir: refusing to run")
        # cargo: gate.py puts ~/.cargo/bin first on its PATH, so the stub lives in a temp HOME
        self.home = self.tmp / "home"
        cargo = self.home / ".cargo" / "bin" / "cargo"
        cargo.parent.mkdir(parents=True)
        # CARGO_STUB_FAIL=test makes `cargo test` fail the way cargo reports a failing test
        cargo.write_text("#!/bin/sh\n"
                         'if [ -n "$CARGO_STUB_FAIL" ] && [ "$1" = "$CARGO_STUB_FAIL" ]; then\n'
                         "  echo 'test cut_list::writes ... FAILED'\n"
                         "  echo 'test result: FAILED. 0 passed; 1 failed'\n  exit 101\nfi\n"
                         "echo 'test result: ok. 1 passed; 0 failed'\nexit 0\n",
                         encoding="utf-8")
        cargo.chmod(0o755)
        self._ids = (lease.proc_start, lease.proc_pgid, lease.boot_id)
        self.addCleanup(self._unfake)

    def _restore(self) -> None:
        for key, value in self._saved.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value

    def _unfake(self) -> None:
        lease.proc_start, lease.proc_pgid, lease.boot_id = self._ids

    # -- processes ---------------------------------------------------------------------------
    def env(self, **extra) -> dict:
        return dict(os.environ, HOME=str(self.home), **extra)

    def script(self, name: str, *args: str, env: dict | None = None,
               timeout: float = 120) -> subprocess.CompletedProcess:
        path = BIN / name
        argv = ["bash", str(path), *args] if name.endswith(".sh") else [PY, str(path), *args]
        return subprocess.run(argv, capture_output=True, text=True, env=env or self.env(),
                              cwd=str(self.orch), timeout=timeout)

    def spawn_sleep(self) -> subprocess.Popen:
        """A process of this test, in its own session (it leads its group); killed on cleanup."""
        child = subprocess.Popen(["sleep", "60"], start_new_session=True,
                                 stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

        def reap():
            if child.poll() is None:
                os.kill(child.pid, signal.SIGKILL)
            child.wait(timeout=10)
        self.addCleanup(reap)
        return child

    # -- gh ------------------------------------------------------------------------------------
    def gh(self, *rules_: dict) -> Path:
        stub_dir = self.tmp / "not-on-path"
        stub_dir.mkdir(exist_ok=True)
        stub = stub_dir / "gh"
        stub.write_text(f"#!{PY}\n" + GH_STUB, encoding="utf-8")
        stub.chmod(0o755)
        (stub_dir / "gh-table.json").write_text(json.dumps(list(rules_)), encoding="utf-8")
        self.assertNotIn(str(stub_dir), os.environ.get("PATH", "").split(os.pathsep))
        os.environ["GH_BIN"] = str(stub)
        return stub

    def gh_calls(self) -> list[dict]:
        log = self.tmp / "not-on-path" / "gh-log.jsonl"
        return [json.loads(x) for x in log.read_text().splitlines()] if log.exists() else []

    def agent_stub(self, mode: str, tasks=()) -> Path:
        stub = self.tmp / "agent-stub"
        stub.write_text(f"#!{PY}\n" + AGENT_STUB, encoding="utf-8")
        stub.chmod(0o755)
        os.environ.update(AGENT_BIN=str(stub), STUB_MODE=mode, STUB_TASKS=",".join(tasks))
        return stub

    # -- the state -------------------------------------------------------------------------------
    def view(self, now: float | None = None):
        return workflow.View.load(now=time.time() if now is None else now)

    def sig(self, signal_id: str, key: str | None = KEY, view=None):
        return workflow.evaluate(view or self.view(), signal_id, key)

    def value(self, signal_id: str, key: str | None = KEY, view=None):
        return self.sig(signal_id, key, view)[0]

    def rec(self, key: str = KEY) -> dict:
        return st.read(f"work/{key}")

    def queue(self) -> list:
        return st.read("queue", []) or []

    def task(self, tid: str) -> dict | None:
        return next((t for t in self.queue() if t.get("id") == tid), None)

    def history(self) -> list[dict]:
        path = self.orch / "history.jsonl"
        return [json.loads(x) for x in path.read_text().splitlines()] if path.exists() else []

    def record_policy(self, **env) -> dict:
        """The runner is the policy's writer (§1.1): its tick step 2, from this environment."""
        for k, v in env.items():
            os.environ[k] = str(v)
        return runner.record_policy(runner.Ctx("work"), time.time())

    def repo(self) -> Repo:
        return Repo(self.tmp / "git")

    def item(self, repo: Repo, key: str = KEY, *, node: str = "waiting", measure: bool = True,
             **fields) -> dict:
        """A work record as adopt creates it (§1.3), then measured the way the runner measures
        it: work.measure with no lock, work.apply_measure in a transaction (C12)."""
        n = int(key.split("-")[1])
        rec = work.new_record(key, created_by="adopt", now=iso(time.time() - 3600),
                              pr=n if key.startswith("pr-") else None, issue=334, issues=[334],
                              title="Cut list: only Woodwork's own parts are listed as boards",
                              branch=repo.branch, worktree=str(repo.wt), node=node)
        head = repo.fork_head()
        rec.update(pr_known_since=iso(time.time() - 3600) if rec["pr"] else None,
                   fork_head=head, fork_head_at=iso(), fork_expect=head,
                   issue_bodies={"334": sha256(ISSUE_BODY)})
        rec.update(fields)
        st.write(f"work/{key}", rec, "test:seed")
        if measure:
            facts = work.measure(key)
            with st.transaction("test:measure") as tx:
                work.apply_measure(tx, key, facts)
        return self.rec(key)

    def snapshot(self, repo: Repo | None = None, *, fetched: float | None = None,
                 sha: str | None = None, draft: bool = False, mergeable=True,
                 comments=(), reviews=(), conversation=(), pushed: float | None = None,
                 issue_body: str = ISSUE_BODY, extra_issues=()) -> dict:
        """state/snapshot.json in the shape snapshot.py writes (contracts §6, C20)."""
        t = time.time() if fetched is None else fetched
        pushed_at = iso((pushed if pushed is not None else t - 1800))
        snap = {"schema": 1, "fetched_at": iso(t), "counts": {"issues_open": 1, "prs_open": 1},
                "issues": [{"number": 334, "title": "Cut list scope", "labels": [],
                            "state": "open", "updated_at": iso(t - 7200), "comments": 0,
                            "created_at": iso(t - 86400), "body": issue_body,
                            "body_sha256": sha256(issue_body)}]
                # an extra issue stands for one the loop may start: the accepted gate (#353/#389)
                + [{"number": n, "title": f"issue {n}", "labels": ["accepted"], "state": "open",
                    "updated_at": iso(t - 7200), "comments": 0, "created_at": iso(t - 86400),
                    "body": f"the body of #{n}", "body_sha256": sha256(f"the body of #{n}")}
                   for n in extra_issues],
                "prs": [{"number": 340, "title": "Cut list: only Woodwork's own parts",
                         "author": OURS, "head": BRANCH, "head_repo": FORK_REPO,
                         "base": "develop", "draft": draft,
                         "sha": sha or (repo.fork_head() if repo else "0" * 40),
                         "pushed_at": pushed_at, "created_at": iso(t - 86400),
                         "updated_at": pushed_at, "mergeable": mergeable,
                         "files": ["src/lib.rs"], "closing_issues": [334], "body": PR_BODY,
                         "body_sha256": sha256(PR_BODY)}],
                "issue_comments": {"340": list(conversation), "334": []},
                "pr_comments": {"340": list(comments)}, "pr_reviews": {"340": list(reviews)},
                "checks": {"340": {"status": "completed", "conclusion": "success"}}}
        st.write("snapshot", snap, "test:seed")
        return snap

    @staticmethod
    def inline(cid: int, *, body: str = FINDING, at: float | None = None, reply_to=None,
               author: str = BOT, path: str = "src/lib.rs", line: int = 1) -> dict:
        return {"id": cid, "author": author, "created_at": iso(at), "path": path, "line": line,
                "original_line": line, "in_reply_to_id": reply_to,
                "url": f"https://github.com/{UPSTREAM}/pull/340#discussion_r{cid}",
                "body": body, "body_sha256": sha256(body)}

    def triage(self, *args: str, first: bool = False) -> subprocess.CompletedProcess:
        """The real triage. first=False: a v2 triage already ran long ago (legacy_before in 2000),
        so what this snapshot shows is not legacy (B6)."""
        if not first and not (st.read("marks", {}) or {}).get("triage"):
            st.write("marks", {"triage": {"snapshot": "fetched:2000-01-01T00:00:00Z",
                                          "legacy_before": "2000-01-01T00:00:00Z",
                                          "at": "2000-01-01T00:00:00Z"}}, "test:seed")
        proc = self.script("triage.py", *args)
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        return proc

    def round_world(self, *, policy: dict | None = None, finding_id: int = 4756532939):
        """pr-340 at waiting with one new CodeRabbit finding queued by the real triage: the start
        of a fix round (§4.4 E7)."""
        repo = self.repo()
        self.record_policy(**(policy or {}))
        snap = self.snapshot(repo, comments=[self.inline(finding_id, at=time.time() - 600)])
        self.item(repo)
        self.triage()
        tid = f"cr-340-{finding_id}"
        self.assertIsNotNone(self.task(tid), "triage queued the finding")
        return repo, snap, tid


# =========================================================================== C1 state.py

class C1(Base):
    """tech-lead → all: the state.py v2 API - names, versions, WATERMARKS, history (§1.5, §2)."""

    def test_the_versions_the_engine_compares_are_the_ones_state_computes(self):
        """Producer: state.version / state.inputs (what a node marks). Consumer: View.versions
        (what the engine compares with equality, F11, F12, F13)."""
        repo = self.repo()
        self.snapshot(repo)
        self.item(repo)
        st.write("issues", {"334": {"number": 334}}, "test:seed")
        st.write("prs", {"340": {"number": 340}}, "test:seed")
        st.write("budget", {"schema": 2, "cap": 65536}, "test:seed")
        self.record_policy()
        (self.orch / "deps.json").write_text('{"blocked_by": {}}\n', encoding="utf-8")
        view = self.view()
        for node, sources in st.WATERMARKS.items():
            seen = st.inputs(node)
            self.assertEqual(set(seen), set(sources), node)
            for src in sources:
                self.assertEqual(seen[src], view.versions[src], f"{node}.{src}")
        # §1.5: every consumer compares versions through state.py, by equality - never a string
        # it builds (v2.3, QA-I-60 made the snapshot's version content-based)
        self.assertEqual(view.versions["snapshot"], st.version("snapshot"))
        # a mark of what was consumed is what makes the consumer's signal true - and stale after
        st.mark("triage", **st.inputs("triage"))
        self.assertTrue(self.value("triage_current", None))
        self.snapshot(repo, fetched=time.time() - 60)
        self.assertFalse(self.value("triage_current", None), "a new snapshot is a new version")

    def test_every_name_a_producer_builds_is_a_name_state_accepts(self):
        """rules' item keys (observers, runner) and lease.py's lease ids (results/<lease>,
        archive/results/<lease>) are names state.py accepts; anything else is refused (2)."""
        longest = rules.key_for_branch("feature/" + "x" * 80)
        self.assertLessEqual(len(longest), 64)
        for key in (rules.key_for_pr(340), rules.key_for_issue(380), longest,
                    rules.key_for_branch("Fix/Ünïcode branch")):
            self.assertTrue(rules.valid_key(key), key)
            self.assertTrue(st.valid_name(f"work/{key}"), key)
        for bad in ("pr-", "work", "PR-340", "pr-340-", "../x"):
            self.assertEqual(rules.valid_key(bad), st.valid_name(f"work/{bad}"), bad)
        for node in ("fix", "implement", "review"):
            doc = lease.acquire(longest, node, 1, 60)
            lid = doc["lease"]
            self.assertTrue(st.valid_name(doc["result"]), lid)
            self.assertEqual(doc["result"], f"results/{lid}")
            self.assertTrue(st.valid_name(f"archive/results/{lid}"), lid)
            self.assertEqual(workflow._subject_of(lid, workflow.load_graph()), longest,
                             "the engine reads the subject back from the lease id (B5)")
            lease.release(lid, "test")
        with self.assertRaises(st.StateUsage), contextlib.redirect_stderr(io.StringIO()):
            st.write("work/../escape", {}, "test")

    def test_a_transaction_logs_one_line_per_op_with_one_tx_and_the_engine_logs_decide(self):
        with st.transaction("test:two", item=KEY) as tx:
            tx.write("work/pr-1", {"key": "pr-1"})
            tx.write("work/pr-2", {"key": "pr-2"})
        lines = [h for h in self.history() if h["action"].startswith("test:two")]
        self.assertEqual(len(lines), 2)
        self.assertEqual(len({h["tx"] for h in lines}), 1, "one transaction id on every line")
        workflow.decide(self.view(), "work", log=True)
        decide = [h for h in self.history() if h["action"] == "decide"]
        self.assertEqual(len(decide), 1)
        self.assertLessEqual({"lane", "node", "subject", "sha", "accion", "edge", "why",
                              "skipped", "skipped_n"}, set(decide[0]))


# =========================================================================== C2 lease.py

class C2(Base):
    """tech-lead → runner, agents, ops, engine, observers: lease.py's API and CLI (§3.1)."""

    def lease_doc(self, n: int, pid_identity: dict, *, subject: str, node: str = "fix",
                  kind: str = "agent") -> dict:
        now = time.time()
        doc = {"schema": 2, "n": n, "state": "leased",
               "lease": f"L{time.strftime('%Y%m%dT%H%M%S', time.gmtime(now))}-{subject}-{node}-"
                        f"{n:04x}",
               "holder": {"subject": subject, "node": node if kind == "agent" else "v1-legacy",
                          "visit": 1 if kind == "agent" else None, "lane": "work", "kind": kind},
               **pid_identity, "acquired_at": iso(now), "bind_by": iso(now + 60),
               "started_at": iso(now), "heartbeat": iso(now),
               "ttl_s": 180 if kind == "agent" else 315360000,
               "deadline": iso(now + 3600) if kind == "agent" else None, "draining_since": None,
               "result": None, "last": None}
        if kind == "agent":
            doc["result"] = f"results/{doc['lease']}"
        st.write(f"slots/{n}", doc, "test:seed")
        return doc

    def test_signal_is_never_0_when_a_targeted_slot_is_unreadable_or_a_signal_is_refused(self):
        """v2.2 qa item 5 (OP-4/FD-4), with the NR-2 ruling: every readable lease is signalled
        first; then 6 for an unreadable slot (it may hold a lease), 1 for a refused signal (here
        "identity unknown"), and 0 for a v1-legacy lease, which is SKIPPED and reported - not
        ours to signal, never a failure (a refusal made every resume exit 1 for as long as a v1
        process lived)."""
        sleeper = self.spawn_sleep()
        ident = lease.identity(sleeper.pid)
        self.assertEqual(ident["pgid"], sleeper.pid, "the test's sleep leads its own group")
        self.lease_doc(1, ident, subject="pr-111")
        (self.orch / "state" / "slots" / "2.json").write_text("{ torn", encoding="utf-8")
        proc = self.script("lease.py", "signal", "--all", "CONT")
        self.assertEqual(proc.returncode, 6, proc.stdout + proc.stderr)
        self.assertRegex(proc.stdout, r"slot 1 \S+ pr-111/fix: signalled-(group|pid)")
        self.assertIn("slot 2: unreadable", proc.stdout)
        # NR-2: a v1-legacy lease is skipped and reported, exit 0 (the real lease.py CLI)
        self.lease_doc(2, ident, subject="pr-222", kind="v1-legacy")
        proc = self.script("lease.py", "signal", "--all", "CONT")
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertRegex(proc.stdout, r"slot 2 \S+ pr-222/v1-legacy: skipped:v1-legacy")
        self.assertNotIn("refused", proc.stdout)
        self.assertRegex(proc.stdout, r"slot 1 \S+ pr-111/fix: signalled-(group|pid)")
        # a refused signal is still 1: the identity cannot be checked (no boot id - lease.py's
        # documented injection point), so nothing is signalled and the v1-legacy lease is skipped
        out = io.StringIO()
        with mock.patch.object(lease, "boot_id", lambda: None), \
                contextlib.redirect_stdout(out):
            rc = lease.main(["signal", "--all", "CONT"])
        self.assertEqual(rc, 1, out.getvalue())
        self.assertRegex(out.getvalue(), r"slot 1 \S+ pr-111/fix: refused:identity unknown")
        self.assertRegex(out.getvalue(), r"slot 2 \S+ pr-222/v1-legacy: skipped:v1-legacy")
        self.assertIsNone(sleeper.poll(), "CONT never ends a process")

    def test_a_v1_legacy_lease_counts_against_slots_and_ends_only_with_its_process(self):
        """note 6: lease.py's v1-legacy semantics, read by the engine (slot_free through
        round_capacity), lease.acquire and the runner's reaper (no signal, no attempt)."""
        self.record_policy(SLOTS="2", MODEL_FIX="prov/model")
        repo = self.repo()
        self.item(repo)
        sleeper = self.spawn_sleep()
        agent = self.lease_doc(1, lease.identity(sleeper.pid), subject="pr-111")
        legacy = self.lease_doc(2, lease.identity(sleeper.pid), subject="pr-222",
                                kind="v1-legacy")
        self.assertFalse(self.value("round_capacity"), "2 of 2 slots are held")
        with self.assertRaises(lease.NoSlot):
            lease.acquire(KEY, "fix", 2, 60)
        lease.release(agent["lease"], "test")
        self.assertTrue(self.value("round_capacity"), "the v1-legacy lease alone holds one")
        self.assertEqual(lease.acquire(KEY, "fix", 2, 60)["n"], 1)
        # its process ends: the reaper frees it - no signal was ever sent, nothing is counted
        os.kill(sleeper.pid, signal.SIGKILL)
        sleeper.wait(timeout=10)
        reaped = runner.reap_all(time.time(), ctx=runner.Ctx("work"))
        mine = [r for r in reaped if r["lease"] == legacy["lease"]]
        self.assertEqual([(r["reason"], r["action"]) for r in mine], [("pid-gone", "released")])
        self.assertNotIn("orphans", mine[0], "a v1 process is never signalled, not even dead")
        self.assertEqual(st.read("slots/2")["state"], "free")
        self.assertEqual(st.read("attempts", {}) or {}, {}, "no attempt for a v1 process")


# =========================================================================== C3 rules.py

class C3(Base):
    """tech-lead (rules.py) → every owner: one rule, read the same by every side (§3.2)."""

    def test_one_definition_of_dirty_measure_engine_gate_e2e_and_publish(self):
        """M13, rules.DIRTY_ARGV: an untracked leftover is dirty for work.measure (the engine's
        tree_clean), unknown for gate.py and gate_e2e.py (never red), refused by publish S2."""
        repo = self.repo()
        self.snapshot(repo)
        self.item(repo, node="gate")
        (repo.wt / "leftover.txt").write_text("an agent's scratch file\n", encoding="utf-8")
        facts = work.measure(KEY)
        with st.transaction("test:measure") as tx:
            work.apply_measure(tx, KEY, facts)
        self.assertIs(self.rec()["dirty"], True)
        self.assertIs(self.value("tree_clean"), False)
        view = self.view()
        target = str(self.orch / "targets" / "lane-work")
        gate = self.script("gate.py", *workflow.render_args(view, "gate", KEY, "work"))
        self.assertEqual(gate.returncode, 6, gate.stdout + gate.stderr)
        self.assertIn("leftover.txt", json.loads(gate.stdout)["reason"])
        self.assertIn(target, workflow.render_args(view, "gate", KEY, "work"))
        e2e = self.script("gate_e2e.py", *workflow.render_args(view, "gate-e2e", KEY, "heavy"))
        self.assertEqual(e2e.returncode, 6, e2e.stdout + e2e.stderr)
        self.assertIn("the tree is dirty", json.loads(e2e.stdout)["reason"])
        self.assertIsNot(self.value("fast_current"), True, "an unknown verdict is no verdict")
        self.assertIsNot(self.value("e2e_current"), True)
        self.gh(gh_reply(["api", "-X", "GET", f"repos/{UPSTREAM}/pulls"],
                         [pr_row(340, repo.head0)]))
        pub = self.script("publish.py", "--update", "--worktree", str(repo.wt), "--branch",
                          BRANCH, "--item", KEY, "--gated-sha", repo.head0, "--expect-remote",
                          repo.head0)
        self.assertEqual(pub.returncode, 1, pub.stdout + pub.stderr)
        self.assertIn("uncommitted", pub.stdout + pub.stderr)
        self.assertEqual(repo.fork_head(), repo.head0, "nothing was pushed")

    def test_one_fetch_lock_for_gate_and_publish(self):
        """Minor 22, rules.FETCH_LOCK: while another fetch holds the lock (adopt's, say), gate.py
        and publish.py wait FETCH_TIMEOUT_S, then could not check (6) - never a stale base."""
        repo = self.repo()
        self.snapshot(repo)
        self.item(repo, node="gate")
        lock = self.orch / rules.FETCH_LOCK
        lock.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(lock, os.O_RDWR | os.O_CREAT, 0o644)
        self.addCleanup(os.close, fd)
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        env = self.env(FETCH_TIMEOUT_S="1")
        gate = self.script("gate.py", *workflow.render_args(self.view(), "gate", KEY, "work"),
                           env=env)
        self.assertEqual(gate.returncode, 6, gate.stdout + gate.stderr)
        self.assertIsNot(self.value("fast_current"), True)
        self.gh(gh_reply(["api", "-X", "GET", f"repos/{UPSTREAM}/pulls"],
                         [pr_row(340, repo.head0)]))
        pub = self.script("publish.py", "--update", "--worktree", str(repo.wt), "--branch",
                          BRANCH, "--item", KEY, "--gated-sha", repo.head0, "--expect-remote",
                          repo.head0, env=self.env(FETCH_TIMEOUT_S="1"))
        self.assertEqual(pub.returncode, 6, pub.stdout + pub.stderr)
        self.assertEqual(self.gh_calls(), [], "nothing past S1")


# =========================================================================== the fix round, in steps

def no_spawn(*_a, **_k):
    raise AssertionError("no agent may be spawned here")


def no_run(*_a, **_k):
    raise AssertionError("no script may run here")


class Flow(Base):
    """The steps of a fix round, each one taken by the real producer (script or library), so a
    contract test can start where its producer is about to run."""

    def run_rendered(self, node: str, key: str = KEY, lane: str = "work", *extra: str,
                     expect: int | None = 0) -> subprocess.CompletedProcess:
        """The node's script with EXACTLY the argv the engine renders for it now (C5)."""
        view = self.view()
        nd = workflow._ix(view.graph)["nodes"][node]
        argv = workflow.render_args(view, node, key, lane)
        self.assertFalse([a for a in argv if "{" in a], f"{node}: an unrendered placeholder")
        proc = self.script(Path(nd["script"]).name, *argv, *extra)
        if expect is not None:
            self.assertEqual(proc.returncode, expect, f"{node} {argv}:\n{proc.stdout}\n"
                                                      f"{proc.stderr}")
        return proc

    def record_fix(self, tid: str, outcome: str = "fixed") -> subprocess.CompletedProcess:
        proc = self.script("work.py", "record", KEY, "fix", "--status", "DONE", "--task",
                           f"{tid}={outcome}")
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        return proc

    def consume(self) -> list[dict]:
        return runner.consume_results(time.time(), ctx=runner.Ctx("work"))

    def to_fixed(self, **kw):
        """take and brief run as the runner runs them (the real scripts, the argv the engine
        rendered), fix is a manual step (MODEL_FIX unset: its task and W:next - work.py record
        accepts a result only for a step the loop waits for, NR-12), the human commits and
        records the fix (work.py record), the runner consumes it: pr-340 is at fix, fix_done
        (E14 → gate)."""
        repo, snap, tid = self.round_world(**kw)
        tick = runner.tick("work", max_steps=3, executor=runner.run_subprocess,
                           spawner=no_spawn)
        self.assertEqual([(s["node"], s["outcome"]) for s in tick["steps"]],
                         [("take", "advanced"), ("brief", "advanced"), ("fix", "manual")])
        repo.commit()
        self.record_fix(tid)
        [done] = self.consume()
        self.assertEqual(done["outcome"], "advanced", done)
        self.measure()
        self.assertEqual((self.rec()["node"], self.value("fix_done")), ("fix", True))
        return repo, snap, tid

    def measure(self, key: str = KEY) -> None:
        facts = work.measure(key)
        with st.transaction("test:measure") as tx:
            work.apply_measure(tx, key, facts)

    def lookup(self, repo: Repo, *, sha: str | None = None) -> dict:
        return gh_reply(["api", "-X", "GET", f"repos/{UPSTREAM}/pulls"],
                        [pr_row(340, sha or repo.fork_head())])

    def publish_world(self, repo: Repo) -> None:
        """GitHub as the publication and the reply read it: the open PR (lookup), its two
        listings, the reply's POST, the PR itself (close)."""
        self.gh(self.lookup(repo),
                gh_reply(["api", "--paginate", "-X", "GET",
                          f"repos/{UPSTREAM}/pulls/340/comments"], []),
                gh_reply(["api", "--paginate", "-X", "GET",
                          f"repos/{UPSTREAM}/issues/340/comments"], []),
                gh_reply(["api", "-X", "POST"],
                         {"id": 9001, "html_url": "https://example.test/c/9001"}),
                gh_reply(["api", "-X", "GET", f"repos/{UPSTREAM}/pulls/340"],
                         {"number": 340, "state": "open", "merged_at": None, "closed_at": None,
                          "merged": False}))


class Observers(Flow):
    """adopt.py on the synthetic world: a gitfacts read written here (gitfacts.py never runs)."""

    def gitfacts(self, repo: Repo) -> Path:
        """A gitfacts read of the synthetic world (gitfacts.py itself never runs here)."""
        fork, head = repo.fork_head(), repo.rev()
        facts = {"schema": 1, "repo": str(repo.base / "seed"), "read_at": iso(),
                 "base": {"ref": "origin/develop", "sha": repo.base_sha, "fetched": True,
                          "fetched_at": iso()},
                 "fork": {"remote": "fork", "branches": {repo.branch: fork}},
                 "branches": {repo.branch: {
                     "head": head, "pushed": fork, "worktree": str(repo.wt), "local": True,
                     "fetched": True, "behind": 0, "ahead": 1, "stale": False,
                     "contains_base": True, "merge_base": repo.base_sha,
                     "files": ["src/lib.rs"]}},
                 "worktrees": [{"path": str(repo.wt), "branch": repo.branch, "head": head,
                                "tree": repo.tree(), "detached": False, "locked": False,
                                "prunable": False, "issue": 334, "dirty": False,
                                "dirty_files": 0}],
                 "errors": []}
        path = self.tmp / "gitfacts.json"
        path.write_text(json.dumps(facts), encoding="utf-8")
        return path

    def adopt(self, repo: Repo) -> subprocess.CompletedProcess:
        if not (self.orch / "deps.json").exists():
            (self.orch / "deps.json").write_text("{}\n", encoding="utf-8")
        proc = self.script("adopt.py", "--gitfacts", str(self.gitfacts(repo)))
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        return proc


# =========================================================================== C4 engine → runner

class C4(Flow):
    """engine → runner: View.load, decide, the --next --json document, render_args (§5)."""

    def test_the_cli_and_the_library_decide_the_same_and_the_runner_runs_exactly_that(self):
        self.round_world()
        doc = workflow.decide(self.view(), "work")
        self.assertEqual((doc["node"], doc["accion"], doc["subject"]), ("take", "run", KEY))
        self.assertEqual(doc["args"], ["take", "--item", KEY])
        self.assertEqual(doc["edge"].split()[0], "E7")
        cli = self.script("workflow.py", "--next", "--json", "--lane", "work")
        self.assertEqual(cli.returncode, 0, cli.stderr)
        out = json.loads(cli.stdout)
        for field in ("node", "accion", "subject", "sha", "tree", "visit", "run_visit", "kind",
                      "script", "args", "timeout_s", "efecto", "edge"):
            self.assertEqual(out[field], doc[field], field)
        seen = []

        def executor(argv, env, timeout_s, log_path, on_start):
            seen.append((list(argv), {k: env.get(k) for k in ("ORCH_LANE", "ORCH_NODE",
                                                              "ORCH_SUBJECT", "ORCH_VISIT")},
                         timeout_s))
            return runner.run_subprocess(argv, env, timeout_s, log_path, on_start)

        tick = runner.tick("work", max_steps=1, executor=executor, spawner=no_spawn)
        [(argv, env, timeout_s)] = seen
        self.assertEqual(argv, [PY, doc["script"], *doc["args"]])
        self.assertEqual(env, {"ORCH_LANE": "work", "ORCH_NODE": "take", "ORCH_SUBJECT": KEY,
                               "ORCH_VISIT": str(doc["run_visit"])})
        self.assertEqual(timeout_s, doc["timeout_s"])
        self.assertEqual([(s["node"], s["rc"], s["outcome"]) for s in tick["steps"]],
                         [("take", 0, "advanced")])
        rec = self.rec()
        self.assertEqual((rec["node"], rec["visit"], rec["next"], rec["running"]),
                         ("take", doc["run_visit"], None, None))
        decided = [h for h in self.history() if h["action"] == "decide"]
        self.assertEqual([(h["node"], h["subject"], h["accion"], h["edge"]) for h in decided],
                         [("take", KEY, "run", "E7")], "one decide line per decision (F74)")


# =========================================================================== C5 args → scripts

# docs/loop-v2.md v2.2, §4.2-§4.4: the catalog every owner coded against
SPEC_NODES = ("snapshot", "adopt", "triage", "select", "claim", "claimed", "waiting", "take",
              "brief", "fix", "implement", "review", "gate", "gate-e2e", "rebase", "publish",
              "publish-update", "reply", "done", "ask", "close")
SPEC_SIGNALS = (
    "snapshot_present", "snapshot_fresh", "snapshot_recent", "legacy_slots", "adopt_current",
    "triage_current", "selection_current", "selection_picks_issue", "claim_done", "item_gone",
    "item_closed", "worktree_present", "tree_clean", "head_in_sync", "pr_open", "pr_published",
    "pr_conflicts", "draft_idle", "issue_body_changed", "pr_body_present", "tasks_ready",
    "round_capacity", "round_open", "round_closed", "brief_current", "brief_stale", "fix_result",
    "fix_done", "round_all_dismissed", "agent_blocked", "implement_result", "implement_done",
    "review_finished", "review_green", "review_red", "rebase_result", "ask_result",
    "question_answered", "fast_current", "fast_stale", "fast_green", "fast_red", "behind_base",
    "rebase_required", "e2e_required", "e2e_current", "e2e_green", "e2e_red", "e2e_ok",
    "published_current", "replied", "fork_expect_known",
    "fork_unmoved",      # v2.3 (C-1): signal 53, a precondition of take and rebase
    "fix_in_worktree")   # the ruling (M-1 residue): signal 54, a precondition of publish-update
SPEC_EDGES = (  # in file order (§4.4: E20b, E20, E20c, … and E25b, E25, E25c, …)
    ("E1", "*", "close"), ("E2", "*", "ask"), ("E3", "*", "brief"), ("E4", "*", "ask"),
    ("E5", "claimed", "brief"), ("E6", "waiting", "rebase"), ("E7", "waiting", "take"),
    ("E8", "take", "brief"), ("E9", "brief", "brief"), ("E10", "brief", "fix"),
    ("E11", "brief", "implement"), ("E12", "fix", "ask"), ("E13", "fix", "reply"),
    ("E14", "fix", "gate"), ("E15", "implement", "ask"), ("E16", "implement", "review"),
    ("E17", "review", "ask"), ("E18", "review", "brief"), ("E19", "review", "gate"),
    ("E20b", "gate", "gate"), ("E20", "gate", "brief"), ("E20c", "gate", "brief"),
    ("E21", "gate", "rebase"), ("E22", "gate", "gate-e2e"), ("E23", "gate", "publish-update"),
    ("E24", "gate", "publish"), ("E25b", "gate-e2e", "gate"), ("E25", "gate-e2e", "brief"),
    ("E25c", "gate-e2e", "brief"), ("E26", "gate-e2e", "rebase"),
    ("E27", "gate-e2e", "publish-update"), ("E28", "gate-e2e", "publish"),
    ("E29", "rebase", "gate"), ("E30", "publish", "waiting"), ("E31", "publish-update", "reply"),
    ("E32", "publish-update", "waiting"), ("E33", "reply", "done"), ("E34", "done", "waiting"),
    ("E35", "ask", "brief"), ("E36", "ask", "brief"), ("E37", "ask", "waiting"))


class C5(Flow):
    """engine (workflow.json args) → every node script: the exact argv of each node (§4.3, §7)."""

    def test_the_catalog_is_the_specs_and_the_validator_agrees(self):
        """21 nodes, 41 edges (each with its id), 54 signals (v2.3 adds fork_unmoved, the
        orchestrator's ruling fix_in_worktree) - as the spec lists them, as `workflow.py
        --validate` counts them, and every signal with its evaluator (F50)."""
        proc = self.script("workflow.py", "--validate")
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn("OK 21 nodes, 41 edges, 54 signals", proc.stdout)
        graph = workflow.load_graph()
        self.assertEqual(workflow.validate(graph), [])
        self.assertEqual(tuple(n["id"] for n in graph["nodos"]), SPEC_NODES)
        self.assertEqual(tuple(sorted(x["id"] for x in graph["senales"])),
                         tuple(sorted(SPEC_SIGNALS)))
        self.assertEqual(tuple((e["id"], e["de"], e["a"]) for e in graph["aristas"]), SPEC_EDGES)
        self.assertEqual(sorted(workflow.EVALUATORS), sorted(SPEC_SIGNALS))
        listed = self.script("workflow.py", "--signals", "--json")
        self.assertEqual(listed.returncode, 0, listed.stderr)
        self.assertEqual(sorted(x["id"] for x in json.loads(listed.stdout)),
                         sorted(SPEC_SIGNALS))

    def realistic_view(self, repo: Repo):
        """An item that has everything every placeholder of §5.5 reads."""
        brief = self.orch / "briefs" / "work" / KEY / "r1-fix.md"
        brief.parent.mkdir(parents=True)
        brief.write_text("the brief\n", encoding="utf-8")
        body = self.orch / "reports" / "work" / KEY / "pr-body.md"
        body.parent.mkdir(parents=True)
        body.write_text(PR_BODY, encoding="utf-8")
        self.snapshot(repo)
        rec = self.item(repo, node="gate")
        rnd = {"n": 1, "tasks": ["cr-340-1"], "taken_at": iso(), "from_head": rec["head"],
               "from_fork": rec["fork_head"], "outcomes": {}, "replies": {}, "closed_at": None}
        fast = {"sha": rec["head"], "tree": rec["head_tree"], "verdict": "green", "at": iso()}
        rec.update(round=rnd, brief={"path": f"briefs/work/{KEY}/r1-fix.md", "at": iso(),
                                     "inputs": {}, "answers": []},
                   verdicts={"fast": fast, "e2e": None, "review": None})
        st.write(f"work/{KEY}", rec, "test:seed")
        self.record_policy(MODEL_FIX="prov/model", MODEL_IMPLEMENT="prov/model",
                           MODEL_REVIEW="prov/model")
        return self.view(), rec

    def test_every_rendered_flag_is_in_its_scripts_help(self):
        repo = self.repo()
        view, rec = self.realistic_view(repo)
        graph = workflow._ix(view.graph)["nodes"]
        helps: dict[str, str] = {}
        checked = []
        for nid, nd in graph.items():
            if not nd.get("script"):
                self.assertTrue(nd.get("modo") == "manual" or nd.get("kind") == "reposo", nid)
                continue
            name = Path(nd["script"]).name
            if name not in helps:
                proc = self.script(name, "--help")
                self.assertEqual(proc.returncode, 0, f"{name} --help: {proc.stderr}")
                helps[name] = proc.stdout + proc.stderr
            kw = {"lease": "L20261201T183012-pr-340-fix-7f3a",
                  "target_dir": str(self.orch / "targets" / "slot-1")} \
                if nd.get("kind") == "agent" else {}
            subject = None if nd.get("ambito") == "global" else KEY
            argv = workflow.render_args(view, nid, subject, nd.get("carril"), **kw)
            self.assertFalse([a for a in argv if "{" in a or "}" in a], f"{nid}: {argv}")
            for flag in [a for a in argv if a.startswith("--")]:
                self.assertRegex(helps[name], rf"(?<![\w-]){re.escape(flag)}(?![\w-])",
                                 f"{nid}: {flag} is not in {name} --help")
            if nid == "take":
                self.assertEqual(argv, ["take", "--item", KEY])
            if nid == "done":
                self.assertEqual(argv, ["done", "--item", KEY])
            checked.append(nid)
        self.assertEqual(sorted(checked), sorted(
            ["snapshot", "adopt", "triage", "select", "take", "brief", "fix", "implement",
             "review", "gate", "gate-e2e", "publish", "publish-update", "reply", "done",
             "close"]))
        fix = workflow.render_args(view, "fix", KEY, "work", lease="L1", target_dir="/t/slot-1")
        pairs = dict(zip(fix[0::2], fix[1::2]))
        self.assertEqual((pairs["--visit"], pairs["--worktree"], pairs["--branch"],
                          pairs["--brief"], pairs["--model"], pairs["--target-dir"]),
                         (str(rec["visit"] + 1), str(repo.wt), BRANCH,
                          str(self.orch / f"briefs/work/{KEY}/r1-fix.md"), "prov/model",
                          "/t/slot-1"))
        self.assertTrue(Path(pairs["--prompt"]).is_file(), "the prompt is an existing file")

    def test_each_item_script_accepts_its_rendered_argv_along_a_round(self):
        """take, brief, gate, gate-e2e, publish-update, reply, done, close: each run with exactly
        what the engine renders at that point of a round - and each exits 0."""
        repo, snap, tid = self.to_fixed()
        self.run_rendered("gate")
        self.run_rendered("gate-e2e", KEY, "heavy")
        self.publish_world(repo)
        self.run_rendered("publish-update")
        self.assertEqual(repo.fork_head(), self.rec()["published"]["sha"])
        self.run_rendered("reply")
        rec = self.rec()
        self.assertEqual(rec["round"]["replies"][tid]["comment_id"], 9001)
        self.assertIs(self.value("replied"), True)
        self.run_rendered("done")
        task = self.task(tid)
        sha = rec["published"]["sha"]
        self.assertEqual((task["status"], task["done_sha"]), ("done", sha))
        self.assertTrue(task["note"].startswith(f"fixed in {sha[:7]}"), task["note"])
        self.run_rendered("close")
        self.assertEqual(self.rec()["gone"]["state"], "open")
        self.assertIs(self.value("item_gone"), False, "close found it open after the snapshot")

    def test_the_observe_scripts_accept_their_rendered_argv(self):
        """snapshot --refresh, adopt, triage, select --write: on the real fixtures (snapshot.py
        and adopt.py never run without them, RULES.md)."""
        os.environ.update(UPSTREAM_REPO="TomasDJo/solidcraft-woodwork",
                          FORK_REPO="vdirienzo/solidcraft-woodwork")
        (self.orch / "deps.json").write_bytes((ROOT / "deps.json").read_bytes())
        view = self.view()
        argv = {n: workflow.render_args(view, n, None, "observe")
                for n in ("snapshot", "adopt", "triage", "select")}
        self.assertEqual(argv, {"snapshot": ["--refresh"], "adopt": [], "triage": [],
                                "select": ["--write"]})
        proc = self.script("snapshot.py", *argv["snapshot"], "--from-fixtures", str(RAW))
        self.assertEqual(proc.returncode, 0, proc.stderr)
        proc = self.script("adopt.py", *argv["adopt"], "--gitfacts",
                           str(FIXTURES / "adopt" / "gitfacts-real-2026-12-01.json"))
        self.assertEqual(proc.returncode, 0, proc.stderr)
        proc = self.script("triage.py", *argv["triage"])
        self.assertEqual(proc.returncode, 0, proc.stderr)
        proc = self.script("select.py", *argv["select"])
        self.assertEqual(proc.returncode, 0, proc.stderr)
        view = self.view()
        for nid in ("adopt", "triage", "select"):
            self.assertIs(workflow.hecho(view, nid, None), True, f"{nid} is done after its run")

    def test_publish_first_accepts_its_rendered_argv(self):
        """The first publication of an issue item (no PR yet): create, read the body back."""
        repo = self.repo()
        self.snapshot(repo, fetched=time.time() - 60)   # read a minute before the publication
        body = self.orch / "reports" / "work" / "issue-334" / "pr-body.md"
        body.parent.mkdir(parents=True)
        body.write_text(PR_BODY, encoding="utf-8")
        rec = self.item(repo, "issue-334", node="gate-e2e")
        verdict = {"sha": rec["head"], "tree": rec["head_tree"], "verdict": "green", "at": iso(),
                   "behind": 0, "files": ["src/lib.rs"]}
        rec["verdicts"] = {"fast": verdict, "e2e": dict(verdict), "review": None}
        st.write("work/issue-334", rec, "test:seed")
        doc = workflow.decide_for(self.view(), "work", "issue-334")
        self.assertEqual((doc["node"], doc["accion"], doc["edge"].split()[0]),
                         ("publish", "run", "E28"))
        runner._set_next("issue-334", doc, time.time(), "runner:run")   # §6.3 step 1 (B1)
        self.gh(gh_reply(["api", "-X", "GET", f"repos/{UPSTREAM}/pulls"], []),
                gh_reply(["pr", "create"], stdout=f"https://github.com/{UPSTREAM}/pull/400\n"),
                gh_reply(["api", f"repos/{UPSTREAM}/pulls/400"],
                         {"number": 400, "body": PR_BODY, "draft": False}))
        self.assertTrue(self.value("e2e_ok", "issue-334"))
        argv = workflow.render_args(self.view(), "publish", "issue-334", "work")
        self.assertIn("--first", argv)
        self.assertEqual(argv[argv.index("--expect-remote") + 1], repo.head0)
        self.run_rendered("publish", "issue-334")
        rec = self.rec("issue-334")
        self.assertEqual((rec["published"]["mode"], rec["pr"]), ("create", 400))
        self.assertGreater(rec["pr_known_since"], st.read("snapshot")["fetched_at"])
        self.assertGreater(rec["published"]["at"], st.read("snapshot")["fetched_at"])
        view = self.view()
        # the snapshot predates PR #400: the engine believes the publication, and does not take
        # the PR's absence from that older read for a merge (pr_known_since, F19)
        for sid, want in (("published_current", True), ("pr_published", True),
                          ("pr_open", False), ("item_gone", False)):
            self.assertIs(self.value(sid, "issue-334", view), want, sid)
        # E28 no longer holds (pr_published is now True: E27 would choose publish-update), but
        # the step the runner started advances through W:next (B1): publish never runs twice
        doc = workflow.decide_for(view, "work", "issue-334")
        self.assertEqual((doc["node"], doc["accion"], doc["edge"].split()[0]),
                         ("publish", "advance", "E28"))
        self.assertIn("W:next publish", doc["why"])


# =========================================================================== C6 runner → publish

class C6(Flow):
    """runner → publish-gate: the runner runs publish.py --update with the argv the engine
    rendered, and the publication is the outcome its hecho_si reads (§4.3, §7.1)."""

    def test_a_runner_tick_publishes_the_round_with_its_from_fork_as_the_lease(self):
        repo, snap, tid = self.to_fixed()
        self.run_rendered("gate")
        self.run_rendered("gate-e2e", KEY, "heavy")
        rec = self.rec()
        runner.advance(runner.Ctx("work"), KEY, "gate", "E14", rec["visit"], time.time())
        rec = self.rec()
        runner.advance(runner.Ctx("heavy"), KEY, "gate-e2e", "E22", rec["visit"], time.time())
        self.publish_world(repo)
        from_fork = self.rec()["round"]["from_fork"]
        self.assertEqual(from_fork, repo.head0)
        doc = workflow.decide(self.view(), "work")
        self.assertEqual((doc["node"], doc["accion"], doc["edge"].split()[0]),
                         ("publish-update", "run", "E27"))
        seen = []

        def executor(argv, env, timeout_s, log_path, on_start):
            seen.append(list(argv))
            return runner.run_subprocess(argv, env, timeout_s, log_path, on_start)

        tick = runner.tick("work", max_steps=1, executor=executor, spawner=no_spawn)
        self.assertEqual(seen, [[PY, doc["script"], *doc["args"]]])
        self.assertEqual(seen[0][seen[0].index("--expect-remote") + 1], from_fork, "B3, C23")
        self.assertEqual([(s["node"], s["rc"], s["outcome"]) for s in tick["steps"]],
                         [("publish-update", 0, "advanced")])
        rec = self.rec()
        pushed = repo.fork_head()
        self.assertEqual((rec["node"], rec["published"]["sha"], rec["fork_expect"]),
                         ("publish-update", pushed, pushed))
        self.assertEqual(repo.git(repo.wt, "rev-list", "--count", f"{repo.base_sha}..{pushed}"),
                         "1", "one commit on the merge-base")
        self.assertEqual(repo.git(repo.wt, "rev-parse", f"{pushed}^{{tree}}"),
                         rec["verdicts"]["fast"]["tree"], "the gated tree was pushed")


# =========================================================================== C7 runner → gates

class C7(Flow):
    """runner → publish-gate: gate.py --item --expect-sha --target-dir --json (work lane) and
    gate_e2e.py --item --expect-sha --target-dir (heavy lane), run by the runner (§4.3, §7.1)."""

    def test_the_runner_gates_with_the_lanes_target_dir_and_the_measured_head(self):
        repo, snap, tid = self.to_fixed()
        seen = []

        def executor(argv, env, timeout_s, log_path, on_start):
            seen.append(list(argv))
            return runner.run_subprocess(argv, dict(env, HOME=str(self.home)), timeout_s,
                                         log_path, on_start)

        head = self.rec()["head"]
        tick = runner.tick("work", max_steps=1, executor=executor, spawner=no_spawn)
        self.assertEqual([(s["node"], s["rc"], s["outcome"]) for s in tick["steps"]],
                         [("gate", 0, "advanced")])
        argv = seen[0]
        self.assertEqual(argv[1], str(BIN / "gate.py"))
        self.assertEqual(argv[argv.index("--expect-sha") + 1], head)
        self.assertEqual(argv[argv.index("--target-dir") + 1],
                         str(self.orch / "targets" / "lane-work"), "F39, D-a")
        self.assertEqual(self.rec()["verdicts"]["fast"]["sha"], head)
        # the work lane leaves gate-e2e to the heavy lane (§6.12), which runs it
        doc = workflow.decide(self.view(), "work")
        self.assertIsNone(doc["node"])
        self.assertIn("next is gate-e2e (lane heavy)", json.dumps(doc["skipped"]))
        tick = runner.tick("heavy", executor=executor, spawner=no_spawn)
        self.assertEqual([(s["node"], s["rc"], s["outcome"]) for s in tick["steps"]],
                         [("gate-e2e", 0, "advanced")])
        argv = seen[1]
        self.assertEqual(argv[1], str(BIN / "gate_e2e.py"))
        self.assertEqual(argv[argv.index("--target-dir") + 1],
                         str(self.orch / "targets" / "lane-heavy"))
        self.assertEqual(argv[argv.index("--expect-sha") + 1], head)


# =========================================================================== C8 verdicts → engine

class C8(Observers):
    """publish-gate → engine, observers: W:verdicts.fast, W:verdicts.e2e, W:published, budget
    (§1.3, §4.2): what gate.py, gate_e2e.py and publish.py write is what the signals read."""

    def test_the_verdicts_are_current_for_the_measured_tree_and_stale_when_it_moves(self):
        repo = self.repo()
        self.snapshot(repo)
        rec = self.item(repo, node="gate")
        self.assertIs(self.value("fast_current"), False, "no verdict yet")
        self.run_rendered("gate")
        rec = self.rec()
        fast = rec["verdicts"]["fast"]
        self.assertEqual((fast["sha"], fast["tree"], fast["verdict"]),
                         (rec["head"], rec["head_tree"], "green"))
        self.assertTrue((self.orch / fast["file"]).is_file(), "gates/<key>/<sha>/fast.json")
        for sid, want in (("fast_current", True), ("fast_green", True), ("fast_red", False),
                          ("behind_base", False), ("rebase_required", False),
                          ("e2e_required", True), ("e2e_ok", False)):
            self.assertIs(self.value(sid), want, sid)
        budget = st.read("budget")
        self.assertEqual(budget["items"][KEY]["tree"], rec["head_tree"])
        self.assertEqual(budget["base_tip"]["sha"], repo.base_sha)
        self.run_rendered("gate-e2e", KEY, "heavy")
        e2e = self.rec()["verdicts"]["e2e"]
        self.assertEqual((e2e["tree"], e2e["verdict"]), (rec["head_tree"], "green"))
        for sid in ("e2e_current", "e2e_green", "e2e_ok"):
            self.assertIs(self.value(sid), True, sid)
        # the tree moves (a second writer): both verdicts are stale, the gate runs again (M1)
        repo.commit("other.txt", "x\n", "a second writer")
        self.measure()
        for sid, want in (("fast_current", False), ("fast_stale", True), ("e2e_current", False)):
            self.assertIs(self.value(sid), want, sid)
        rec = self.rec()
        runner.advance(runner.Ctx("heavy"), KEY, "gate-e2e", "E22", rec["visit"], time.time())
        doc = workflow.decide(self.view(), "work")
        self.assertEqual((doc["node"], doc["edge"].split()[0]), ("gate", "E25b"))

    def test_adopt_derives_the_prs_gate_from_the_items_verdict_of_that_tree(self):
        """C8 → observers (adopt): prs[n].gate is W:verdicts.fast when its tree is the PR head's
        tree, else unknown for the PR's sha (§1.3, D-d)."""
        repo = self.repo()
        self.snapshot(repo)
        self.item(repo, node="gate")
        self.run_rendered("gate")
        fast = self.rec()["verdicts"]["fast"]
        (self.orch / "deps.json").write_text("{}\n", encoding="utf-8")
        proc = self.script("adopt.py", "--gitfacts", str(self.gitfacts(repo)))
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        gate = st.read("prs")["340"]["gate"]
        self.assertEqual((gate["verdict"], gate["sha"], gate["tree"], gate["gated_sha"]),
                         ("green", repo.head0, fast["tree"], fast["sha"]))
        repo.commit()   # a local commit: the PR head (the fork) is still the gated tree
        repo.git(repo.wt, "push", "-q", "fork", BRANCH)
        snap = self.snapshot(repo, fetched=time.time() - 30)
        proc = self.script("adopt.py", "--gitfacts", str(self.gitfacts(repo)))
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertEqual(st.read("prs")["340"]["gate"],
                         {"verdict": "unknown", "sha": snap["prs"][0]["sha"]},
                         "a verdict is never used for another tree (I4)")

    def test_a_red_gate_is_briefed_and_its_sha_needs_a_new_commit(self):
        """gate (a red verdict, its file) → brief.py (the failing check in the next brief) →
        rules.brief_inputs (red.fast) → the engine (E20 gate → brief → E10 fix) → result_refusal
        (the red sha is no progress, B2)."""
        repo, snap, tid = self.to_fixed()
        proc = self.script("gate.py", *workflow.render_args(self.view(), "gate", KEY, "work"),
                           env=self.env(CARGO_STUB_FAIL="test"))
        self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
        rec = self.rec()
        fast = rec["verdicts"]["fast"]
        self.assertEqual((fast["verdict"], fast["failed"]), ("red", ["test"]))
        runner.advance(runner.Ctx("work"), KEY, "gate", "E14", rec["visit"], time.time())
        self.assertIs(self.value("fast_red"), True)
        self.assertIs(self.value("brief_stale"), True, "the red verdict is a brief input")
        doc = workflow.decide(self.view(), "work")
        self.assertEqual((doc["node"], doc["edge"].split()[0]), ("brief", "E20"))
        tick = runner.tick("work", max_steps=1, executor=runner.run_subprocess, spawner=no_spawn)
        self.assertEqual([(s["node"], s["outcome"]) for s in tick["steps"]],
                         [("brief", "advanced")])
        rec = self.rec()
        self.assertEqual(rec["brief"]["inputs"]["red"]["fast"], fast["sha"])
        brief = (self.orch / rec["brief"]["path"]).read_text()
        self.assertIn("test cut_list::writes ... FAILED", brief, "the failing check's excerpt")
        self.assertEqual(workflow.decide(self.view(), "work")["node"], "fix")
        tick = runner.tick("work", max_steps=1, executor=no_run, spawner=no_spawn)
        self.assertEqual([(s["node"], s["outcome"]) for s in tick["steps"]], [("fix", "manual")],
                         "the second fix of the round: a manual step the human may record")
        # a DONE on the red sha is no progress, for the human's record as for the runner
        proc = self.script("work.py", "record", KEY, "fix", "--status", "DONE", "--task",
                           f"{tid}=fixed")
        self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
        self.assertIn("no progress", proc.stdout + proc.stderr)

    def test_a_first_publication_in_the_snapshots_own_second_is_believed(self):
        # QA-I-81: publish --first writes published.at and pr_known_since with one-second
        # resolution (bin/publish.py S14); the engine believes the publication only when
        # published.at > S:fetched_at (bin/workflow.py _pr_published) but keeps the item when
        # fetched_at > pr_known_since fails (_item_gone): in a tie - the snapshot read started in
        # the second the PR was created - pr_published is False for a PR we just created and
        # verified, while item_gone already treats the same tie as "ours is newer" (F73's class of
        # second-resolution ties). Until the next snapshot, E3 (not E4) would route a body change.
        t = time.time()
        repo = self.repo()
        self.snapshot(repo, fetched=t)
        rec = self.item(repo, "issue-334", node="waiting")
        rec.update(pr=400, pr_known_since=iso(t),
                   published={"sha": rec["head"], "tree": rec["head_tree"], "at": iso(t),
                              "pr": 400, "mode": "create", "base_sha": repo.base_sha,
                              "behind": 0, "resumed": None})
        st.write("work/issue-334", rec, "test:seed")
        view = self.view()
        self.assertIs(self.value("item_gone", "issue-334", view), False)
        self.assertIs(self.value("pr_published", "issue-334", view), True)

    def test_select_reads_the_budget_the_gate_measured(self):
        """C8 → observers: select's room is cap − base_tip.packed − Σ max(0, items.delta)."""
        repo = self.repo()
        self.snapshot(repo)
        self.item(repo, node="gate")
        self.run_rendered("gate")
        budget = st.read("budget")
        proc = self.script("select.py", "--json")
        self.assertIn(proc.returncode, (0, 1), proc.stderr)
        out = json.loads(proc.stdout)
        want = budget["cap"] - budget["base_tip"]["packed"] \
            - max(0, budget["items"][KEY]["delta"])
        self.assertEqual(out.get("room"), want, out)


# =========================================================================== C9 runner → agents

class Agents(Observers):
    """Helpers for the tests that run the real agent wrapper."""

    def kill_if_ours(self, pid: int, start: int | None) -> None:
        """Cleanup: the wrapper the runner spawned for this test, only while it is that very
        process (its start time), and its group (it leads its own session)."""
        if start is not None and start_time(pid) == start:
            with contextlib.suppress(ProcessLookupError, PermissionError):
                os.killpg(pid, signal.SIGKILL)

    def at_brief(self, **kw):
        """take and brief, run by the runner itself (real scripts): pr-340 waits at brief."""
        repo, snap, tid = self.round_world(**kw)
        tick = runner.tick("work", max_steps=2, executor=runner.run_subprocess,
                           spawner=no_spawn)
        self.assertEqual([(s["node"], s["outcome"]) for s in tick["steps"]],
                         [("take", "advanced"), ("brief", "advanced")])
        return repo, snap, tid

    def wrapper(self, *, visit: int | None = None, mode: str = "commit-done", tasks=()):
        """What act_spawn does (§6.6) - W:next aside: acquire, render, start - with the real
        wrapper in the foreground. Returns (lease id, the process)."""
        view = self.view()
        doc = workflow.decide(view, "work")
        self.assertEqual((doc["node"], doc["accion"]), ("fix", "spawn"), doc["why"])
        held = lease.acquire(KEY, "fix", 1, 3600, visit=doc["run_visit"])
        argv = workflow.render_args(view, "fix", KEY, "work", lease=held["lease"],
                                    target_dir=str(self.orch / "targets" / "slot-1"))
        if visit is not None:
            argv[argv.index("--visit") + 1] = str(visit)
        self.agent_stub(mode, tasks)
        proc = self.script("agent_run.py", *argv,
                           env=self.env(CARGO_TARGET_DIR=str(self.orch / "targets" / "slot-1")))
        return held["lease"], proc


class C9(Agents):
    """runner → agents: the agent_run.py argv the engine renders after lease.acquire, and the lease
    protocol: runner acquire → wrapper bind → heartbeat → release with the result (§6.6, §7.2)."""

    def test_the_runner_spawns_the_rendered_wrapper_and_the_lease_protocol_holds(self):
        repo, snap, tid = self.at_brief(policy={"MODEL_FIX": "prov/model"})
        self.agent_stub("commit-done", [tid])
        os.environ["STUB_DIR"] = str(self.tmp)
        spawned = []

        def spawner(argv, env, log_path):
            with warnings.catch_warnings():
                warnings.simplefilter("ignore", ResourceWarning)
                pid = runner.spawn_detached(argv, env, log_path)
            self.addCleanup(self.kill_if_ours, pid, start_time(pid))
            spawned.append((list(argv), pid, Path(log_path)))
            return pid

        visit = self.rec()["visit"]
        tick = runner.tick("work", executor=no_run, spawner=spawner)
        self.assertEqual([(s["node"], s["outcome"]) for s in tick["steps"]],
                         [("fix", "spawned")])
        [(argv, pid, log)] = spawned
        acquired = [h for h in self.history() if h["action"] == "lease:acquire"]
        self.assertEqual([(h["subject"], h["node"], h["slot"]) for h in acquired],
                         [(KEY, "fix", 1)])
        lid = acquired[0]["lease"]
        self.assertEqual(argv[:2], [PY, str(BIN / "agent_run.py")])
        self.assertEqual(argv[2:], workflow.render_args(
            self.view(), "fix", KEY, "work", lease=lid,
            target_dir=str(self.orch / "targets" / "slot-1")), "the engine renders, the runner "
                                                              "executes (§5.5, §6.6)")
        self.assertEqual(log, self.orch / "logs" / "agents" / f"{lid}.log")
        self.assertTrue(wait_for(lambda: st.read(f"results/{lid}") is not None),
                        f"no result; the wrapper's log:\n{log.read_text() if log.exists() else ''}")
        self.assertTrue(wait_for(lambda: st.read("slots/1")["state"] == "free"))
        self.assertTrue(wait_for(lambda: Path(f"/proc/{pid}").exists() is False
                                 or Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1]
                                 .split()[0] in ("Z", "X")), "the wrapper exits")
        bound = [h for h in self.history() if h["action"] == "lease:bind"]
        self.assertEqual([(h["lease"], h["pid"]) for h in bound], [(lid, pid)],
                         "the wrapper bound the lease with its own pid (the group leader)")
        slot = st.read("slots/1")
        self.assertEqual((slot["last"]["lease"], slot["last"]["outcome"]), (lid, "DONE"))
        self.assertEqual(slot["last"]["holder"], {"subject": KEY, "node": "fix",
                                                  "visit": visit + 1, "lane": "work",
                                                  "kind": "agent"})
        env = json.loads((self.tmp / "agent-env.json").read_text())
        self.assertEqual(env["CARGO_TARGET_DIR"], str(self.orch / "targets" / "slot-1"), "F39")
        self.assertEqual(os.path.realpath(env["cwd"]), os.path.realpath(repo.wt))
        r = st.read(f"results/{lid}")
        self.assertEqual(set(r), RESULT_KEYS, "C10: the §1.3 result")
        self.assertEqual((r["lease"], r["kind"], r["subject"], r["node"], r["visit"], r["exit"],
                          r["status"], r["model"]),
                         (lid, "agent", KEY, "fix", visit + 1, 0, "DONE", "prov/model"))
        self.assertEqual((r["head"], r["tree"], r["head_before"], r["progress"], r["dirty"]),
                         (repo.rev(), repo.tree(), self.rec()["round"]["from_head"], True,
                          False))
        self.assertEqual(r["tasks"], {tid: {"outcome": "fixed", "note": ""}})
        # C10: the runner reads it - busy until consumed (B5), then the advance into fix (B1)
        self.assertIn("not consumed", json.dumps(workflow.decide(self.view(), "work")))
        [done] = self.consume()
        self.assertEqual((done["lease"], done["outcome"]), (lid, "advanced"))
        rec = self.rec()
        self.assertEqual((rec["node"], rec["visit"], rec["results"]["fix"]["lease"]),
                         ("fix", visit + 1, lid))
        self.assertEqual(rec["round"]["outcomes"][tid]["outcome"], "fixed")
        self.assertTrue((self.orch / "state" / "archive" / "results" / f"{lid}.json").is_file())
        doc = workflow.decide(self.view(), "work")
        self.assertEqual((doc["node"], doc["edge"].split()[0]), ("gate", "E14"))

    def test_a_holder_mismatch_is_an_exit_2_result_the_runner_escalates(self):
        """note 7: the wrapper runs nothing for a lease held for another visit; its exit-2 result
        (under the holder's item) escalates at once, and work.py resume closes the question."""
        self.at_brief(policy={"MODEL_FIX": "prov/model"})
        visit = self.rec()["visit"]
        lid, proc = self.wrapper(visit=visit + 7)
        self.assertEqual(proc.returncode, 2, proc.stdout + proc.stderr)
        self.assertFalse((self.tmp / "agent-env.json").exists(), "nothing ran")
        r = st.read(f"results/{lid}")
        self.assertEqual((r["exit"], r["subject"], r["node"], r["visit"]),
                         (2, KEY, "fix", visit + 1))
        [done] = self.consume()
        self.assertEqual(done["outcome"], "escalated")
        rec = self.rec()
        q = rules.question_id(KEY, "fix", rec["visit"], 1)
        self.assertEqual((rec["parked"]["wake_on"], rec["parked"]["task"]), ("human", q))
        question = self.task(q)
        self.assertEqual((question["kind"], question["node"], question["subject"],
                          question["visit"], question["n"], question["pr"], question["status"],
                          question["resume"]),
                         ("question", "fix", KEY, rec["visit"], 1, 340, "new",
                          f"python3 bin/work.py resume {KEY}"), "C15: §1.3's question task")
        self.assertIn(q, self.script("task.py", "list", "--kind", "question").stdout)
        self.assertEqual(st.read("attempts", {}) or {}, {}, "no attempt: a runner bug")
        proc = self.script("work.py", "resume", KEY)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual((self.task(q)["status"], self.rec()["parked"]), ("done", None))


# =========================================================================== C10 agents → runner

class C10(Agents):
    """agents → runner: results/<lease>.json, its error_kind (§1.3, §6.7, AG-3)."""

    def test_a_provider_error_backs_off_node_and_provider_and_never_counts_an_attempt(self):
        self.at_brief(policy={"MODEL_FIX": "prov/model", "PROVIDER_MANUAL_AFTER": "1"})
        lid, proc = self.wrapper(mode="provider")
        self.assertEqual(proc.returncode, 6, proc.stdout + proc.stderr)
        r = st.read(f"results/{lid}")
        self.assertEqual(set(r), RESULT_KEYS)
        self.assertEqual((r["exit"], r["status"], r["error_kind"], r["model"]),
                         (6, None, "provider", "prov/model"))
        self.assertEqual(st.read("slots/1")["state"], "free", "released with its result")
        [done] = self.consume()
        self.assertEqual(done["outcome"], "backoff")
        backoff = st.read("backoff", {})
        self.assertEqual({k: v["failures"] for k, v in backoff.items()},
                         {f"node:fix:{KEY}": 1, "provider:prov/model": 1})
        self.assertNotIn(f"fix:{KEY}", st.read("attempts", {}) or {}, "6 is never an attempt")
        self.assertEqual(self.rec()["node"], "brief", "no outcome: the item did not move")
        doc = workflow.decide(self.view(), "work")
        self.assertEqual((doc["node"], doc["accion"]), ("fix", "manual"), doc["why"])
        self.assertIn("cooling", doc["manual"]["reason"], "D2/M7: rules.provider_cooling")

    def test_a_reviews_verdict_line_becomes_the_verdict_the_engine_routes_on(self):
        """C10's VERDICT parsing: agent_run reads `VERDICT: spec ✅, quality approved` as green,
        the runner records W:verdicts.review for the tree, review_green routes E19 to gate."""
        repo, snap, tid = self.at_brief(policy={"MODEL_REVIEW": "prov/model"})
        rec = self.rec()
        held = lease.acquire(KEY, "review", 1, 3600, visit=rec["visit"] + 1)
        view = self.view()
        argv = workflow.render_args(view, "review", KEY, "work", lease=held["lease"],
                                    target_dir=str(self.orch / "targets" / "slot-1"))
        self.agent_stub("review-green")
        proc = self.script("agent_run.py", *argv)
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        r = st.read(f"results/{held['lease']}")
        self.assertEqual((r["node"], r["status"], r["verdict"], r["head"], r["progress"]),
                         ("review", "DONE", "green", rec["head"], False))
        [done] = self.consume()
        self.assertEqual(done["outcome"], "advanced")
        rec = self.rec()
        self.assertEqual((rec["node"], rec["verdicts"]["review"]["verdict"],
                          rec["verdicts"]["review"]["tree"], rec["verdicts"]["review"]["by"]),
                         ("review", "green", rec["head_tree"], "agent"))
        for sid, want in (("review_finished", True), ("review_green", True),
                          ("review_red", False)):
            self.assertIs(self.value(sid), want, sid)
        doc = workflow.decide(self.view(), "work")
        self.assertEqual((doc["node"], doc["edge"].split()[0]), ("gate", "E19"))


# =========================================================================== C11 brief → engine

class C11(Flow):
    """agents (brief.py) → engine: W:brief.inputs == rules.brief_inputs(…), the brief path the
    wrapper is given (§3.2, §7.2)."""

    def test_the_brief_records_what_the_engine_compares_and_a_new_body_makes_it_stale(self):
        repo, snap, tid = self.round_world()
        self.run_rendered("take")
        self.assertIs(self.value("brief_current"), False)
        self.run_rendered("brief")
        rec = self.rec()
        view = self.view()
        want = rules.brief_inputs(rec, view.queue, view.snapshot, view.answers)
        self.assertEqual(rec["brief"]["inputs"], want)
        self.assertEqual(rec["brief"]["path"], f"briefs/work/{KEY}/r1-fix.md")
        brief = self.orch / rec["brief"]["path"]
        self.assertIn(FINDING, brief.read_text(), "the finding verbatim (F42)")
        self.assertIs(self.value("brief_current", view=view), True)
        self.assertIs(workflow.hecho(view, "brief", KEY), True)
        args = workflow.render_args(view, "fix", KEY, "work", lease="L1", target_dir="/t")
        self.assertEqual(args[args.index("--brief") + 1], str(brief))
        again = self.run_rendered("brief")
        self.assertEqual(self.rec()["brief"], rec["brief"], f"unchanged inputs, no write: {again}")
        # CodeRabbit edits the finding: triage refreshes the task's body sha, the brief is stale
        edited = FINDING + "\n\nAlso close the file."
        snap["pr_comments"]["340"][0].update(body=edited, body_sha256=sha256(edited))
        st.write("snapshot", snap, "test:edit")
        self.triage()
        self.assertEqual(self.task(tid)["body_sha256"], sha256(edited))
        self.assertIs(self.value("brief_current"), False)
        self.assertIs(self.value("brief_stale"), True, "E9: brief → brief")


# =========================================================================== C12 observers → engine

class C12(Observers):
    """observers → engine, runner: work records (adopt), work.measure + apply_measure,
    work.close_item, work.migrate_v1, the v2 fields of issues/prs (§1.3, §1.7, §7.3)."""

    def test_adopt_creates_the_item_the_engine_routes_and_measure_keeps_it_true(self):
        repo = self.repo()
        snap = self.snapshot(repo)
        self.adopt(repo)
        rec = self.rec()
        self.assertEqual((rec["node"], rec["visit"], rec["pr"], rec["issue"], rec["branch"],
                          rec["worktree"], rec["created_by"]),
                         ("waiting", 0, 340, 334, BRANCH, str(repo.wt), "adopt"))
        self.assertEqual((rec["fork_head"], rec["fork_expect"]), (repo.head0, repo.head0), "B3")
        self.assertEqual((rec["head"], rec["head_tree"], rec["dirty"], rec["on_branch"]),
                         (repo.head0, repo.tree(), False, True))
        self.assertEqual(rec["pr_known_since"], snap["fetched_at"])
        self.assertEqual(rec["issue_bodies"], {"334": sha256(ISSUE_BODY)})
        prs, issues = st.read("prs"), st.read("issues")
        self.assertEqual((prs["340"]["state"], prs["340"]["work"]), ("open", KEY))
        self.assertEqual((issues["334"]["work"], issues["334"]["reads"]), (KEY, "waiting"))
        view = self.view()
        for sid, want in (("adopt_current", True), ("worktree_present", True),
                          ("tree_clean", True), ("head_in_sync", True), ("pr_open", True),
                          ("pr_published", True), ("item_gone", False),
                          ("issue_body_changed", False)):
            self.assertIs(self.value(sid, KEY if sid != "adopt_current" else None, view), want,
                          sid)
        # the runner's measure (real git, no lock) agrees with what adopt read: nothing to write
        self.assertEqual(work.measure_all(), [])
        before = (self.orch / "state" / "work" / f"{KEY}.json").read_bytes()
        self.adopt(repo)   # a second run: the mark only (F11), the record untouched
        self.assertEqual((self.orch / "state" / "work" / f"{KEY}.json").read_bytes(), before)
        # facts change: a checkout -b (M11) and a local commit not pushed (B3/B7)
        repo.git(repo.wt, "checkout", "-q", "-b", "scratch")
        self.assertEqual(work.measure_all(), [KEY])
        self.assertIs(self.value("worktree_present"), False, "HEAD is not the item's branch")
        repo.git(repo.wt, "checkout", "-q", BRANCH)
        repo.commit()
        work.measure_all()
        self.assertEqual((self.value("worktree_present"), self.value("head_in_sync")),
                         (True, False))

    def test_adopt_never_refreshes_fork_expect_and_publish_refuses_the_other_writer(self):
        """B3 across observers, engine and publish-gate: an external push to the fork is an
        observation (fork_head) - never what the loop vouches for (fork_expect) - so the update
        names the old head and exits 6, and nothing is overwritten."""
        repo = self.repo()
        self.snapshot(repo)
        self.adopt(repo)
        external = repo.git(repo.wt, "commit-tree", repo.tree(), "-p", repo.head0, "-m",
                            "someone else's commit")
        repo.git(repo.wt, "push", "-q", "fork", f"{external}:refs/heads/{BRANCH}")
        self.adopt(repo)
        rec = self.rec()
        self.assertEqual((rec["fork_head"], rec["fork_expect"]), (external, repo.head0))
        self.assertIs(self.value("head_in_sync"), False)
        argv = workflow.render_args(self.view(), "publish-update", KEY, "work")
        self.assertEqual(argv[argv.index("--expect-remote") + 1], repo.head0)
        self.assertNotIn("--gated-sha", argv, "no verdict: {gated_sha} renders to nothing")
        argv += ["--gated-sha", repo.head0]                  # a human's run names the sha
        self.gh(self.lookup(repo, sha=external))
        proc = self.script("publish.py", *argv)
        self.assertEqual(proc.returncode, 6, proc.stdout + proc.stderr)
        self.assertIn("another writer", proc.stdout + proc.stderr)
        self.assertEqual(repo.fork_head(), external, "nothing was overwritten")
        self.assertIsNone(self.rec()["published"])

    def test_adopt_migrates_a_v1_slot_that_the_engine_and_lease_refuse(self):
        repo = self.repo()
        self.snapshot(repo)
        v1 = {"n": 1, "state": "working", "branch": BRANCH, "worktree": str(repo.wt),
              "issue": 334, "sha_pushed": repo.head0, "pid": None}
        st.write("slots/1", v1, "test:v1")
        self.assertIs(self.value("legacy_slots", None), True)
        self.assertIs(self.value("adopt_current", None), False)
        with self.assertRaises(lease.NoSlot):
            lease.acquire(KEY, "fix", 1, 60)
        self.adopt(repo)
        self.assertEqual(st.read("slots/1"), {"schema": 2, "n": 1, "state": "free", "last": None})
        archived = json.loads((self.orch / "state" / "archive" / "slots-v1" / "1.json")
                              .read_text())
        self.assertEqual(archived, v1, "the v1 bytes are moved, never rewritten")
        self.assertEqual(self.rec()["legacy_slot"], v1)
        self.assertIs(self.value("legacy_slots", None), False)
        self.assertIs(self.value("adopt_current", None), True)
        self.assertEqual(lease.acquire(KEY, "fix", 1, 60)["n"], 1)

    def test_close_confirms_with_github_and_close_item_is_what_the_engine_reads(self):
        repo = self.repo()
        self.snapshot(repo)
        self.item(repo)
        lease.acquire("pr-111", "fix", 1, 3600, visit=1)     # another item's lease
        st.write("queue", [
            {"id": "cr-340-1", "kind": "coderabbit", "pr": 340, "issue": None, "status": "taken",
             "taken_by": KEY, "source": "inline", "legacy": False, "stale": False},
            {"id": "cr-340-2", "kind": "coderabbit", "pr": 340, "issue": None, "status": "new",
             "source": "inline", "legacy": False, "stale": False},
            {"id": "man-fix-pr-340-x-v1", "kind": "manual", "node": "fix", "subject": KEY,
             "visit": 1, "status": "new"},
            {"id": "cr-999-3", "kind": "coderabbit", "pr": 999, "issue": None, "status": "new"}],
            "test:seed")
        # the PR left GitHub's open list (merged): the snapshot says so, close confirms
        snap = self.snapshot(repo, fetched=time.time() - 5)
        snap["prs"] = []
        st.write("snapshot", snap, "test:merged")
        self.assertIs(self.value("item_gone"), True)
        doc = workflow.decide(self.view(), "work")
        self.assertEqual((doc["node"], doc["subject"], doc["edge"].split()[0]),
                         ("close", KEY, "E1"))
        merged_at = iso()
        self.gh(gh_reply(["api", "-X", "GET", f"repos/{UPSTREAM}/pulls/340"],
                         {"number": 340, "state": "closed", "merged": True,
                          "merged_at": merged_at, "closed_at": merged_at}))
        self.run_rendered("close")
        rec = self.rec()
        self.assertEqual((rec["closed"]["outcome"], rec["closed"]["by"]), ("merged", "close"))
        self.assertEqual((rec["gone"]["state"], rec["gone"]["merged"]), ("closed", True))
        statuses = {t["id"]: t["status"] for t in self.queue()}
        self.assertEqual(statuses, {"cr-340-1": "dismissed", "cr-340-2": "dismissed",
                                    "man-fix-pr-340-x-v1": "dismissed", "cr-999-3": "new"})
        self.assertEqual(st.read("slots/1")["holder"]["subject"], "pr-111",
                         "another item's lease is not touched")
        view = self.view()
        self.assertIs(self.value("item_closed", view=view), True)
        doc = workflow.decide(view, "work")
        self.assertNotIn(KEY, json.dumps(doc), "a closed item is never enumerated (M16)")
        self.assertTrue(repo.wt.is_dir(), "D4: nothing is deleted")


# =========================================================================== C13 marks, selection

class C13(Observers):
    """observers → engine: marks.adopt, marks.triage and the selection make adopt_current,
    triage_current and selection_current true, and a new input makes them stale (§1.5)."""

    def test_the_observers_marks_and_selection_are_what_the_engine_compares(self):
        repo = self.repo()
        self.snapshot(repo)
        self.record_policy()
        for sid in ("adopt_current", "triage_current", "selection_current"):
            self.assertIs(self.value(sid, None), False, sid)
        self.adopt(repo)
        self.assertIs(self.value("adopt_current", None), True)
        self.triage(first=True)
        self.assertIs(self.value("triage_current", None), True)
        self.assertEqual(st.read("marks")["triage"]["legacy_before"],
                         st.read("snapshot")["fetched_at"], "B6: the first v2 run's cutoff")
        proc = self.script("select.py", "--write")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        sel = st.read("selection")
        self.assertEqual(sel["inputs"], st.inputs("select"))
        self.assertIs(self.value("selection_current", None), True)
        self.assertIs(self.value("claim_done", None), False)
        proc = self.script("select.py", "--write")
        self.assertEqual(st.read("selection"), sel, "the same inputs: nothing written (N1)")
        view = self.view()
        for nid in ("adopt", "triage", "select"):
            self.assertIs(workflow.hecho(view, nid, None), True, nid)
        self.assertIsNone(workflow.decide(view, "observe")["node"], "every observer is done")
        # GitHub is read again: adopt and triage are due, select is not (its inputs are the
        # observers' outputs, not the snapshot)
        self.snapshot(repo, fetched=time.time() - 60)   # another read: another version
        view = self.view()
        self.assertEqual([self.value(s, None, view) for s in ("adopt_current", "triage_current",
                                                               "selection_current")],
                         [False, False, True])
        self.assertEqual(workflow.decide(view, "observe")["node"], "adopt")


# =========================================================================== C14 take / done

class C14(Flow):
    """observers (task.py) → runner: take --item and done --item write what take's and done's
    hecho_si read (round_open, round_closed), and take takes what tasks_ready names (§7.3)."""

    def test_take_takes_what_tasks_ready_names_and_done_closes_what_round_closed_reads(self):
        repo = self.repo()
        self.record_policy(ROUND_TASKS_MAX="2")
        t = time.time()
        maintainer = {"id": 77, "author": "up", "created_at": iso(t - 500), "body": "Rename it.",
                      "body_sha256": sha256("Rename it."), "url": "https://example.test/77"}
        self.snapshot(repo, pushed=t - 1800, conversation=[maintainer],
                      comments=[self.inline(15, at=t - 3000, body="An old finding."),
                                self.inline(13, at=t - 400, body="Third."),
                                self.inline(11, at=t - 600, body="First."),
                                self.inline(12, at=t - 500, body="Second.")])
        self.item(repo)
        st.write("marks", {"triage": {"snapshot": "absent", "legacy_before": iso(t - 2000),
                                      "at": iso(t - 2000)}}, "test:seed")
        self.triage()
        kinds = {x["id"]: (x["kind"], bool(x.get("legacy"))) for x in self.queue()}
        self.assertEqual(kinds, {"cr-340-11": ("coderabbit", False),
                                 "cr-340-12": ("coderabbit", False),
                                 "cr-340-13": ("coderabbit", False),
                                 "cr-340-15": ("coderabbit", True),
                                 "mt-340-77": ("maintainer", False)})
        view = self.view()
        ready = [x["id"] for x in rules.tasks_ready_for(self.rec(), view.queue)]
        self.assertEqual(ready, ["cr-340-11", "cr-340-12", "cr-340-13"], "F70, Q2, B6")
        self.assertIn("cr-340-11, cr-340-12, cr-340-13", self.sig("tasks_ready", view=view)[1])
        self.assertIs(workflow.hecho(view, "take", KEY), False)
        self.run_rendered("take")
        rnd = self.rec()["round"]
        self.assertEqual((rnd["n"], rnd["tasks"], rnd["from_head"], rnd["from_fork"]),
                         (1, ["cr-340-11", "cr-340-12"], repo.head0, repo.head0), "Q3, B3")
        self.assertEqual({x["id"]: (x["status"], x.get("taken_by")) for x in self.queue()
                          if x["id"] in rnd["tasks"]},
                         {"cr-340-11": ("taken", KEY), "cr-340-12": ("taken", KEY)})
        view = self.view()
        self.assertIs(self.value("round_open", view=view), True)
        self.assertIs(workflow.hecho(view, "take", KEY), True, "I8: take is never re-run")
        self.run_rendered("take")
        self.assertEqual(self.rec()["round"], rnd, "an open round: take changes nothing")
        # the runner then takes the steps the system takes: the advance into take (its outcome
        # is recorded, I8), brief, and fix - a manual step (MODEL_FIX unset), the only one a
        # human may record (NR-12: its W:next and its manual task)
        tick = runner.tick("work", max_steps=3, executor=runner.run_subprocess,
                           spawner=no_spawn)
        self.assertEqual([(s["node"], s["accion"], s["outcome"]) for s in tick["steps"]],
                         [("take", "advance", "advanced"), ("brief", "run", "advanced"),
                          ("fix", "manual", "manual")])
        self.assertEqual(self.rec()["round"]["tasks"], rnd["tasks"])
        # the human dismisses both (no commit), the runner applies it: E13 fix → reply
        proc = self.script("work.py", "record", KEY, "fix", "--status", "DONE", "--task",
                           "cr-340-11=dismissed:not a defect", "--task",
                           "cr-340-12=dismissed:already handled by the caller")
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertEqual(self.consume()[0]["outcome"], "advanced")
        self.assertIs(self.value("round_all_dismissed"), True)
        self.assertEqual(workflow.decide(self.view(), "work")["edge"].split()[0], "E13")
        self.run_rendered("done")
        view = self.view()
        self.assertIs(self.value("round_closed", view=view), True)
        self.assertIs(workflow.hecho(view, "done", KEY), True)
        notes = {x["id"]: (x["status"], x.get("note")) for x in self.queue()}
        self.assertEqual(notes["cr-340-11"], ("dismissed", "not a defect"))
        self.assertEqual(notes["cr-340-12"], ("dismissed", "already handled by the caller"))
        self.assertEqual(notes["cr-340-13"][0], "new")
        self.assertEqual(notes["mt-340-77"][0], "new", "a maintainer's task stays for a human")
        self.assertIs(self.value("tasks_ready", view=view), True, "the next round's task")


# =========================================================================== C15 manual tasks

class C15(Agents):
    """runner → observers: the manual and question task shapes (§1.3, §6.9) - the id the engine
    names, the task the runner writes, what task.py lists and work.py records against."""

    def test_the_manual_task_the_engine_names_is_written_by_the_runner_and_read_by_the_human(self):
        repo, snap, tid = self.at_brief()
        doc = workflow.decide(self.view(), "work")
        self.assertEqual((doc["node"], doc["accion"]), ("fix", "manual"))
        m = doc["manual"]
        rec = self.rec()
        self.assertEqual(m["task_id"], rules.manual_task_id("fix", KEY, rec["head"],
                                                            doc["run_visit"]))
        tick = runner.tick("work", executor=no_run, spawner=no_spawn)
        self.assertEqual([(s["node"], s["outcome"]) for s in tick["steps"]], [("fix", "manual")])
        task = self.task(m["task_id"])
        self.assertEqual((task["kind"], task["node"], task["subject"], task["visit"],
                          task["sha"], task["retry"], task["pr"], task["issue"],
                          task["status"]),
                         ("manual", "fix", KEY, doc["run_visit"], rec["head"], 0, 340, 334,
                          "new"))
        self.assertEqual(task["instruction"], m["instruction"])
        self.assertEqual(task["reason"], "MODEL_FIX is not set (D2)")
        self.assertEqual(task["brief"], rec["brief"]["path"])
        self.assertIn(f"python3 bin/work.py record {KEY} fix --status DONE --task {tid}=",
                      task["record"])
        rec = self.rec()
        self.assertEqual((rec["parked"]["reason"], rec["parked"]["wake_on"],
                          rec["parked"]["task"]), ("manual:fix", "result", m["task_id"]))
        self.assertEqual(rec["manual"]["fix"]["task"], m["task_id"])
        listed = self.script("task.py", "list", "--kind", "manual")
        self.assertIn(m["task_id"], listed.stdout)
        refused = self.script("task.py", "done", m["task_id"])
        self.assertEqual(refused.returncode, 1, "only the runner closes a manual task (§6.9)")
        repo.commit()
        self.record_fix(tid)
        [name] = st.list_names("results/")
        r = st.read(name)
        self.assertEqual(set(r), RESULT_KEYS | {"note", "task"},
                         "C16: §1.3's result, plus the manual task and the note of §7.3")
        self.assertEqual((r["kind"], r["task"], r["head_before"]),
                         ("manual", m["task_id"], rec["round"]["from_head"]))
        [done] = self.consume()
        self.assertEqual(done["outcome"], "advanced")
        self.assertEqual(self.task(m["task_id"])["status"], "done")
        rec = self.rec()
        self.assertEqual((rec["node"], rec["parked"], rec["manual"]), ("fix", None, {}))


# =========================================================================== C16 humans → runner

    def test_the_claim_task_the_runner_writes_is_the_one_work_py_claim_closes(self):
        """M8 across observers (adopt, select, work.py claim), engine and runner: select picks a
        free issue, the global claim becomes man-claim-issue-<N>-none-v0, and the claim closes
        exactly that task, consumes the selection and creates the item at claimed."""
        repo = self.repo()
        self.record_policy()
        self.snapshot(repo, extra_issues=(380,))
        self.adopt(repo)
        self.assertEqual(st.read("issues")["380"].get("work"), None)
        proc = self.script("select.py", "--write")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(st.read("selection")["pick"].get("issue"), 380, st.read("selection"))
        doc = workflow.decide(self.view(), "work")
        self.assertEqual((doc["node"], doc["accion"], doc["subject"]),
                         ("claim", "manual", "issue-380"))
        self.assertEqual(doc["manual"]["task_id"], "man-claim-issue-380-none-v0")
        tick = runner.tick("work", executor=no_run, spawner=no_spawn)
        self.assertEqual([(s["node"], s["outcome"]) for s in tick["steps"]],
                         [("claim", "manual")])
        task = self.task("man-claim-issue-380-none-v0")
        self.assertEqual((task["node"], task["subject"], task["issue"], task["status"]),
                         ("claim", "issue-380", 380, "new"))
        wt = repo.base / "wt-380"
        repo.git(repo.wt, "worktree", "add", "-q", "-b", "fix/380-x", str(wt), "origin/develop")
        proc = self.script("work.py", "claim", "--issue", "380", "--branch", "fix/380-x",
                           "--worktree", str(wt), "--no-check")
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        task = self.task("man-claim-issue-380-none-v0")
        self.assertEqual((task["status"], task["note"]), ("done", "claimed as issue-380"))
        sel = st.read("selection")
        self.assertEqual((sel["consumed_by"], self.value("claim_done", None)), ("humano", True))
        self.assertEqual((self.rec("issue-380")["node"], self.rec("issue-380")["branch"]),
                         ("claimed", "fix/380-x"))
        self.measure("issue-380")
        doc = workflow.decide(self.view(), "work")
        self.assertEqual((doc["node"], doc["subject"], doc["edge"].split()[0]),
                         ("brief", "issue-380", "E5"))

    def test_a_new_manual_fix_is_withdrawn_once_the_node_runs_automatically(self):
        """§6.9: the runner dismisses a `new` manual task of an agent node, and unparks its item,
        when effective_mode is auto again and rules.provider_withdrawable says so (M7)."""
        repo, snap, tid = self.at_brief()
        runner.tick("work", executor=no_run, spawner=no_spawn)
        [task] = [t for t in self.queue() if t["kind"] == "manual"]
        self.record_policy(MODEL_FIX="prov/model")
        self.assertEqual(runner.withdraw_manual(runner.Ctx("work"), time.time()), [task["id"]])
        task = self.task(task["id"])
        self.assertEqual((task["status"], task["note"]),
                         ("dismissed", "the node runs automatically again"))
        rec = self.rec()
        self.assertEqual((rec["parked"], rec["manual"], rec["next"]), (None, {}, None))
        doc = workflow.decide(self.view(), "work")
        self.assertEqual((doc["node"], doc["accion"]), ("fix", "spawn"))


class C16(Agents):
    """humans (work.py) → runner: results/M… (kind manual) and answers[].answer (§1.3, §1.8)."""

    def test_a_rebase_by_hand_is_recorded_and_the_advance_vouches_for_the_fork_head(self):
        """E6 (pr_conflicts from the snapshot's mergeable) → a manual rebase task (runner) → the
        human rebases and records it (work.py) → the runner's advance from waiting into rebase
        vouches for the fork head (B3) → E29 → gate → publish-update leases that head."""
        repo = self.repo()
        seed = repo.base / "seed"
        with open(seed / "docs" / "usage.md", "a", encoding="utf-8") as fh:
            fh.write("\nUpstream moved.\n")
        repo.git(seed, "commit", "-qam", "upstream: a new paragraph")
        repo.git(seed, "push", "-q", "origin", "develop")
        self.record_policy()
        self.snapshot(repo, mergeable=False)
        self.item(repo)
        self.assertIs(self.value("pr_conflicts"), True)
        tick = runner.tick("work", executor=no_run, spawner=no_spawn)
        self.assertEqual([(s["node"], s["outcome"]) for s in tick["steps"]],
                         [("rebase", "manual")])
        rec = self.rec()
        self.assertEqual((rec["manual"]["rebase"]["sha"], rec["parked"]["wake_on"]),
                         (repo.head0, "result"))
        repo.git(repo.wt, "fetch", "-q", "origin")
        repo.git(repo.wt, "rebase", "-q", "origin/develop")
        proc = self.script("work.py", "record", KEY, "rebase", "--status", "DONE")
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        task = rec["manual"]["rebase"]["task"]
        [done] = self.consume()
        self.assertEqual(done["outcome"], "advanced")
        self.assertEqual(self.task(task)["status"], "done", "the runner closes it on consume")
        rec = self.rec()
        self.assertEqual((rec["node"], rec["fork_expect"], rec["fork_head"]),
                         ("rebase", repo.head0, repo.head0), "B3: the advance vouches for it")
        self.assertNotEqual(rec["head"], repo.head0)
        self.assertEqual(workflow.decide(self.view(), "work")["edge"].split()[0], "E29")
        self.run_rendered("gate")
        self.assertIs(self.value("behind_base"), False, "the rebased branch holds the base")
        self.run_rendered("gate-e2e", KEY, "heavy")
        argv = workflow.render_args(self.view(), "publish-update", KEY, "work")
        self.assertEqual(argv[argv.index("--expect-remote") + 1], repo.head0)
        self.gh(self.lookup(repo))
        self.run_rendered("publish-update")
        pushed = repo.fork_head()
        self.assertEqual(repo.git(repo.wt, "rev-list", "--count",
                                  f"{repo.rev('origin/develop')}..{pushed}"), "1")
        self.assertEqual(self.rec()["fork_expect"], pushed)

    def test_an_issue_body_answer_acknowledges_the_body_and_the_falsified_edge_still_advances(self):
        """E4 asks when the issue body moves after publication; `work.py answer` (source
        issue-body) records the answer AND the new body sha, which falsifies E4 - W:next still
        advances the item through ask (B1), then E37 takes it back to waiting."""
        repo = self.repo()
        self.snapshot(repo)
        self.item(repo)
        self.record_policy()
        self.snapshot(repo, issue_body=ISSUE_BODY + " Also the edge banding.")
        self.assertIs(self.value("issue_body_changed"), True)
        tick = runner.tick("work", executor=no_run, spawner=no_spawn)
        self.assertEqual([(s["node"], s["outcome"]) for s in tick["steps"]], [("ask", "manual")])
        rec = self.rec()
        aid = rules.ask_id(KEY, rec["visit"] + 1)
        ask = st.read("answers")[aid]
        self.assertEqual((ask["source"], ask["about"]),
                         ("issue-body", {"334": sha256(ISSUE_BODY + " Also the edge banding.")}))
        proc = self.script("work.py", "answer", KEY, "--text", "the PR still answers it")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(self.rec()["issue_bodies"]["334"],
                         sha256(ISSUE_BODY + " Also the edge banding."), "acknowledged")
        self.assertIs(self.value("issue_body_changed"), False, "the edge that asked is gone")
        tick = runner.tick("work", executor=no_run, spawner=no_spawn)
        self.assertEqual([(s["node"], s["outcome"]) for s in tick["steps"]],
                         [("ask", "advanced"), ("waiting", "advanced")])
        self.assertEqual(self.rec()["node"], "waiting")

    def test_a_blocked_record_asks_and_the_answer_wakes_the_item_into_its_brief(self):
        repo, snap, tid = self.at_brief()
        runner.tick("work", executor=no_run, spawner=no_spawn)        # the manual fix task
        proc = self.script("work.py", "record", KEY, "fix", "--status", "BLOCKED", "--note",
                           "which error type does the caller expect?")
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        tick = runner.tick("work", executor=runner.run_subprocess, spawner=no_spawn)
        self.assertEqual([(s["node"], s["outcome"]) for s in tick["steps"]], [("ask", "manual")])
        rec = self.rec()
        self.assertIs(self.value("agent_blocked"), True)
        aid = rules.ask_id(KEY, rec["visit"] + 1)
        ask = st.read("answers")[aid]
        self.assertEqual((ask["subject"], ask["node"], ask["visit"], ask["source"], ask["answer"]),
                         (KEY, "fix", rec["visit"] + 1, "agent", None))
        self.assertEqual((rec["parked"]["wake_on"], rec["parked"]["node"]), ("answer", "ask"))
        ask_task = ask["task"]
        self.assertEqual(self.task(ask_task)["kind"], "manual")
        self.assertEqual(runner.tick("work", executor=no_run, spawner=no_spawn)["steps"], [],
                         "parked: it waits for the answer")
        proc = self.script("work.py", "answer", KEY, "--text", "a std::io::Error, propagated")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIs(self.value("ask_result"), True)
        tick = runner.tick("work", max_steps=2, executor=runner.run_subprocess, spawner=no_spawn)
        self.assertEqual([(s["node"], s["outcome"]) for s in tick["steps"]],
                         [("ask", "advanced"), ("brief", "advanced")])
        rec = self.rec()
        self.assertEqual(rec["brief"]["inputs"]["answers"], [aid])
        self.assertIn("a std::io::Error, propagated",
                      (self.orch / rec["brief"]["path"]).read_text())
        self.assertIsNone(rec["parked"])

    def test_an_answered_ask_leaves_no_open_manual_task(self):
        """§6.9's gap, the ask's manual task (QA-I-80, found here; closed by observers' RN-6 while
        this suite was written): the ask has no result for the runner to consume, so `work.py
        answer` closes the ask's own task - an answered question is no open work in task.py or
        report.sh."""
        self.at_brief()
        runner.tick("work", executor=no_run, spawner=no_spawn)
        self.script("work.py", "record", KEY, "fix", "--status", "BLOCKED", "--note", "?")
        runner.tick("work", executor=runner.run_subprocess, spawner=no_spawn)
        aid = rules.ask_id(KEY, self.rec()["visit"] + 1)
        ask_task = st.read("answers")[aid]["task"]
        self.assertEqual(self.task(ask_task)["status"], "new")
        self.script("work.py", "answer", KEY, "--text", "propagate it")
        runner.tick("work", max_steps=2, executor=runner.run_subprocess, spawner=no_spawn)
        self.assertEqual(self.rec()["node"], "brief", "the answer was consumed")
        task = self.task(ask_task)
        self.assertNotIn(task["status"], ("new", "taken"), "an answered question is not open work")
        self.assertIn(aid, task["note"])


# =========================================================================== C17 ops → runner

class Ops(Base):
    """The ops scripts' environment: the crontab is a temp file, and a refusing, logging
    `crontab` comes first on the PATH and is CRONTAB (OP-5): neither may ever be reached."""

    def ops_env(self) -> dict:
        failsafe = self.tmp / "failsafe-bin" / "crontab"
        if not failsafe.exists():
            failsafe.parent.mkdir()
            failsafe.write_text(f"#!/bin/sh\necho \"$*\" >> {self.tmp / 'crontab.calls'}\n"
                                "exit 97\n", encoding="utf-8")
            failsafe.chmod(0o755)
            self.addCleanup(lambda: self.assertFalse((self.tmp / "crontab.calls").exists(),
                                                     "a crontab command was reached"))
        return self.env(ORCH_CRONTAB_FILE=str(self.tmp / "crontab"), CRONTAB=str(failsafe),
                        PATH=f"{failsafe.parent}{os.pathsep}{os.environ.get('PATH', '')}")

    def sh(self, name: str, *args: str) -> subprocess.CompletedProcess:
        proc = subprocess.run(["bash", str(BIN / name), *args], capture_output=True, text=True,
                              env=self.ops_env(), cwd=str(self.orch), timeout=120)
        return proc


class C17(Ops, Flow):
    """ops → runner, tech-lead: the lane wrappers in crons.txt, the locks/loop-paused JSON, the
    calls to lease.py (§6.1, §6.11, §7.5)."""

    def test_each_lane_wrapper_runs_the_runner_on_its_lane(self):
        graph = workflow.load_graph()
        crons = workflow._crons(BIN / "crons.txt")
        for lane, conf in graph["carriles"].items():
            path = ROOT / conf["script"]
            self.assertTrue(path.stat().st_mode & 0o111, f"{path} has its mode bit")
            self.assertEqual(crons[conf["cron"]], conf["script"], lane)
            self.assertIn(f'exec python3 "$HERE/runner.py" --lane {lane} "$@"', path.read_text())
            proc = subprocess.run(["bash", str(path), "--dry-run"], capture_output=True,
                                  text=True, env=self.ops_env(), timeout=120)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            first = proc.stdout.splitlines()[0]
            self.assertEqual(first.split("\t")[0], "snapshot" if lane == "observe"
                             else "NOTHING ELIGIBLE", f"{lane}: {first}")
        self.assertFalse((self.orch / "history.jsonl").exists(), "a dry run writes nothing")

    def test_the_marker_loop_pause_writes_is_what_lease_the_engine_and_the_runner_read(self):
        repo, snap, tid = self.round_world()
        stuck = work.new_record("pr-341", created_by="adopt", now=iso(time.time() - 7200),
                                pr=341, branch="fix/341-x", worktree=str(self.tmp / "gone"),
                                node="gate")
        stuck.update(node_since=iso(time.time() - 7200), head="a" * 40, head_tree="b" * 40,
                     dirty=True, on_branch=True, fork_head="a" * 40, fork_expect="a" * 40)
        st.write("work/pr-341", stuck, "test:seed")
        self.assertEqual(workflow.decide(self.view(), "work")["accion"], "escalate",
                         "the stall rule (B7), when not paused")
        proc = self.sh("loop_pause.sh", "pause", "--freeze")
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        marker = json.loads((self.orch / "locks" / "loop-paused").read_text())
        self.assertEqual(marker["mode"], "freeze")
        self.assertRegex(marker["paused_at"], r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ$")
        self.assertEqual((lease.pause_mode(), lease.paused_frozen()), ("freeze", True))
        view = self.view()
        self.assertEqual((view.paused, view.pause_mode), (marker, "freeze"))
        doc = workflow.decide(view, "work")
        self.assertIsNone(doc["node"], "F15: no effectful node and no escalation while paused")
        self.assertIn("paused (freeze): efecto local", json.dumps(doc["skipped"]))
        tick = runner.tick("work", executor=no_run, spawner=no_spawn)
        self.assertEqual(tick["steps"], [])
        self.assertEqual([t for t in self.queue() if t.get("kind") == "question"], [])
        proc = self.sh("loop_pause.sh", "resume")
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertFalse((self.orch / "locks" / "loop-paused").exists())
        self.assertIsNone(lease.pause_mode())
        block = (self.tmp / "crontab").read_text()
        for conf in workflow.load_graph()["carriles"].values():
            self.assertIn(f"cron-{conf['cron']}.lock bash {conf['script']}", block)
        doc = workflow.decide(self.view(), "work")
        self.assertEqual((doc["accion"], doc["subject"]), ("escalate", "pr-341"))


# =========================================================================== C18 crons.txt

class C18(Ops):
    """ops → engine: the bin/crons.txt format the validator reads (check 10) is the one the
    installer turns into the crontab block (§5.9, §7.5)."""

    def test_the_validator_and_the_installer_read_one_register(self):
        graph = workflow.load_graph()
        self.assertEqual(workflow.validate(graph), [])
        crons = workflow._crons(BIN / "crons.txt")
        proc = self.sh("install_crontab.sh", "--dry-run")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        block = proc.stdout.splitlines()
        self.assertEqual((block[0], block[-1]), ("# BEGIN woodwork-orch", "# END woodwork-orch"))
        jobs = [line for line in block if "flock -n -o" in line]
        self.assertEqual(len(jobs), len(crons), "one line per registered job")
        schedules = {}
        for line in (BIN / "crons.txt").read_text().splitlines():
            if line.strip() and not line.lstrip().startswith("#"):
                name, schedule, script = re.match(r'^(\S+)\s+"([^"]+)"\s+(\S+)$',
                                                  line.strip()).groups()
                schedules[name] = (schedule, script)
        for name, script in crons.items():
            schedule = schedules[name][0]
            [line] = [j for j in jobs if f"cron-{name}.lock" in j]
            self.assertTrue(line.startswith(schedule + " "), line)
            self.assertIn(f"flock -n -o {self.orch}/locks/cron-{name}.lock bash {script}", line)
        for lane, conf in graph["carriles"].items():
            self.assertEqual(crons[conf["cron"]], conf["script"], lane)
        self.assertFalse((self.tmp / "crontab").exists(), "--dry-run writes nothing")


# =========================================================================== C19 reply → triage

class Fixtures(Flow):
    """The real 2026-12-01 GitHub read (tests/fixtures/snapshot_raw) through the real snapshot.py,
    with the repository's real owners (only names: GitHub is a stub)."""

    RUP = "TomasDJo/solidcraft-woodwork"

    def real_snapshot(self) -> dict:
        os.environ.update(UPSTREAM_REPO=self.RUP, FORK_REPO="vdirienzo/solidcraft-woodwork")
        proc = self.script("snapshot.py", "--refresh", "--from-fixtures", str(RAW))
        self.assertEqual(proc.returncode, 0, proc.stderr)
        return st.read("snapshot")

    def published_round(self, key: str, pr: int, tid: str, outcome=None) -> dict:
        """An item whose round has an outcome and whose publication is current (reply's input)."""
        head, tree = "9d2f1aa" + "1" * 33, "4be1" + "2" * 36
        rec = work.new_record(key, created_by="adopt", now=iso(time.time() - 3600), pr=pr,
                              branch=f"fix/{pr}-x", node="publish-update")
        rec.update(head=head, head_tree=tree, fork_head=head, fork_expect=head, visit=7,
                   round={"n": 1, "tasks": [tid], "taken_at": iso(time.time() - 600),
                          "from_head": "c" * 40, "from_fork": "c" * 40,
                          "outcomes": {tid: outcome or {"outcome": "fixed", "note": "",
                                                        "by": "agent"}},
                          "replies": {}, "closed_at": None},
                   published={"sha": head, "tree": tree, "at": iso(), "pr": pr,
                              "mode": "update", "base_sha": None, "behind": 0, "resumed": None})
        st.write(f"work/{key}", rec, "test:seed")
        return rec

    def reply_gh(self, *prs: int) -> None:
        rules_ = []
        for pr in prs:
            for where in ("pulls", "issues"):
                rules_.append(gh_reply(["api", "--paginate", "-X", "GET",
                                        f"repos/{self.RUP}/{where}/{pr}/comments"], []))
        rules_.append(gh_reply(["api", "-X", "POST"],
                               {"id": 9001, "html_url": "https://example.test/c/9001"}))
        self.gh(*rules_)

    def triage_on(self, snap: dict) -> set[str]:
        """The real triage on a later snapshot, from an empty queue: the ids it queues."""
        path = self.tmp / f"snapshot-{len(list(self.tmp.glob('snapshot-*')))}.json"
        path.write_text(json.dumps(snap), encoding="utf-8")
        st.write("queue", [], "test:empty")
        self.triage("--snapshot", str(path))
        return {t["id"] for t in self.queue()}


class C19(Fixtures):
    """runner (reply.py) → observers (triage.py): a reply carries the finding's URL, the task
    marker, and quotes its first non-markup line; triage reads the URL, the id or the marker as an
    answer, and a quote only when it names exactly one finding of the PR (OB-2, §7.3, §7.4)."""

    def test_a_real_coderabbit_body(self):
        snap = self.real_snapshot()
        self.triage()
        mine = {"pr-361": ("crrev-361-6134346818", 361, 6134346818),
                "pr-340": ("crrev-340-6134430808", 340, 6134430808)}
        others = {"crrev-361-6127004480", "crrev-340-6129142168", "crrev-340-6107947365"}
        queued = {t["id"] for t in self.queue()}
        self.assertLessEqual({tid for tid, _, _ in mine.values()} | others, queued)
        posted = {}
        for key, (tid, pr, rid) in mine.items():
            review = next(r for r in snap["pr_reviews"][str(pr)] if r["id"] == rid)
            self.assertEqual(review["body"].splitlines()[0], "<!-- coderabbit-ai-generated:v1 -->",
                             "a real CodeRabbit body")
            self.published_round(key, pr, tid)
            self.reply_gh(pr)
            proc = self.script("reply.py", "--item", key)
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            [post] = [c for c in self.gh_calls() if "POST" in c["argv"]
                      and f"repos/{self.RUP}/issues/{pr}/comments" in c["argv"]]
            body = json.loads(post["--input"])["body"]
            lines = body.splitlines()
            # the first line that says something, verbatim - never the shared HTML comment
            self.assertEqual(lines[0], "> ### 🏛️ Architecture findings (3)")
            self.assertEqual(lines[1], review["url"])
            self.assertIn(f"<!-- woodwork-orch reply task={tid} sha=", body)
            posted[pr] = body
            (self.tmp / "not-on-path" / "gh-log.jsonl").unlink()
        # the next read of GitHub holds our two replies: each answers its finding, and only it
        later = json.loads(json.dumps(snap))
        for pr, body in posted.items():
            later["issue_comments"][str(pr)].append(
                {"id": 9000 + pr, "author": "vdirienzo", "created_at": iso(), "body": body,
                 "body_sha256": sha256(body), "url": f"https://example.test/c/{9000 + pr}"})
        queued = self.triage_on(later)
        for tid, _, _ in mine.values():
            self.assertNotIn(tid, queued, f"{tid}: answered by its reply")
        self.assertLessEqual(others, queued, "a reply answers no other finding of its PR")
        # the quote alone: it answers the PR-340 review (its first line is that review's only),
        # and nothing on PR 361, whose two reviews share their first line (OB-2)
        bare = json.loads(json.dumps(snap))
        for pr, body in posted.items():
            bare["issue_comments"][str(pr)].append(
                {"id": 9100 + pr, "author": "vdirienzo", "created_at": iso(),
                 "body": body.splitlines()[0], "body_sha256": "x",
                 "url": f"https://example.test/c/{9100 + pr}"})
        queued = self.triage_on(bare)
        self.assertNotIn("crrev-340-6134430808", queued)
        self.assertLessEqual({"crrev-361-6134346818", "crrev-361-6127004480"}, queued)


# =========================================================================== C20 snapshot → triage

class C20(Fixtures):
    """observers (snapshot.py) → observers (triage.py): pr_comments[].in_reply_to_id (F45)."""

    def test_snapshot_keeps_in_reply_to_id_and_triage_reads_threads_by_it(self):
        snap = self.real_snapshot()
        raw, kept = {}, {}
        for path in sorted((RAW / "pulls").glob("*/comments.json")):
            for c in json.loads(path.read_text()):
                raw[c["id"]] = c.get("in_reply_to_id")
        for rows in snap["pr_comments"].values():
            for c in rows:
                kept[c["id"]] = c["in_reply_to_id"]
        self.assertEqual(kept, raw, "every inline comment keeps its thread")
        self.assertTrue(any(v for v in kept.values()), "the fixture has replies in threads")
        self.triage()
        queued = {t["id"] for t in self.queue()}
        rabbit_replies = [f"cr-{pr}-{c['id']}" for pr, rows in snap["pr_comments"].items()
                          for c in rows if c["in_reply_to_id"] and "coderabbit" in c["author"]]
        self.assertTrue(rabbit_replies)
        self.assertFalse(set(rabbit_replies) & queued, "CodeRabbit's replies are no findings")
        self.assertLessEqual({"cr-340-4752432815", "cr-340-4756532939"}, queued)
        # our reply in one finding's thread answers that thread only
        later = json.loads(json.dumps(snap))
        later["pr_comments"]["340"].append(
            {"id": 9555, "author": "vdirienzo", "created_at": iso(), "path": "src/lib.rs",
             "line": 1, "original_line": 1, "in_reply_to_id": 4756532939,
             "url": "https://example.test/9555", "body": "Fixed in 9d2f1aa.",
             "body_sha256": sha256("Fixed in 9d2f1aa.")})
        queued = self.triage_on(later)
        self.assertNotIn("cr-340-4756532939", queued)
        self.assertIn("cr-340-4752432815", queued, "a reply answers its own thread only")


# =========================================================================== C21 triage → many

class C21(Fixtures):
    """observers (triage.py) → runner (reply.py), agents (brief.py), engine: the task fields
    `source` (inline | review | conversation) and `legacy` (§1.3, §7.3, B6, M9)."""

    def test_the_first_v2_triage_queues_legacy_that_no_round_takes_until_promoted(self):
        self.real_snapshot()
        self.triage(first=True)
        rabbit = [t for t in self.queue() if t["kind"] == "coderabbit"]
        self.assertTrue(rabbit)
        for t in rabbit:
            self.assertEqual(t["source"], rules.task_source(t), t["id"])
            self.assertEqual(t["source"], "review" if t["id"].startswith("crrev-")
                             else "inline" if t.get("path") else "conversation", t["id"])
            self.assertEqual((t["legacy"], t["stale"]), (True, True), t["id"])
        rec = work.new_record(KEY, created_by="adopt", now=iso(), pr=340, branch=BRANCH)
        rec.update(head="c1418e03e4846e62ec3831e981f3e4a8009d7700", head_tree="t" * 40)
        st.write(f"work/{KEY}", rec, "test:seed")
        self.assertEqual(rules.tasks_ready_for(rec, self.queue()), [])
        self.assertIs(self.value("tasks_ready"), False)
        proc = self.script("task.py", "take", "--item", KEY)
        self.assertEqual(proc.returncode, 1, "a legacy task is for a human (B6)")
        proc = self.script("task.py", "promote", "cr-340-4756532939")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual([t["id"] for t in rules.tasks_ready_for(rec, self.queue())],
                         ["cr-340-4756532939"])
        self.assertIs(self.value("tasks_ready"), True)
        self.triage()
        self.assertIs(self.task("cr-340-4756532939")["legacy"], False,
                      "after its first run triage never writes legacy again")

    def test_brief_and_reply_find_each_finding_by_its_source(self):
        repo = self.repo()
        t = time.time()
        review = {"id": 222, "author": BOT, "submitted_at": iso(t - 500), "state": "COMMENTED",
                  "body": "<!-- coderabbit-ai-generated:v1 -->\n\n**The review's own finding.**",
                  "body_sha256": "x", "url": "https://example.test/340/review-222"}
        talk = {"id": 333, "author": BOT, "created_at": iso(t - 400),
                "body": "The conversation's finding, outside the diff.", "body_sha256": "x",
                "url": "https://example.test/340/333"}
        self.snapshot(repo, comments=[self.inline(111, at=t - 600)], reviews=[review],
                      conversation=[talk])
        self.item(repo)
        self.triage()
        sources = {x["id"]: x["source"] for x in self.queue()}
        self.assertEqual(sources, {"cr-340-111": "inline", "crrev-340-222": "review",
                                   "cr-340-333": "conversation"}, "M9: cr- names two sources")
        # take and brief as the runner runs them (the real scripts, the rendered argv), then
        # fix, a manual step: the one a human may record (NR-12)
        tick = runner.tick("work", max_steps=3, executor=runner.run_subprocess,
                           spawner=no_spawn)
        self.assertEqual([(s["node"], s["outcome"]) for s in tick["steps"]],
                         [("take", "advanced"), ("brief", "advanced"), ("fix", "manual")])
        brief = (self.orch / self.rec()["brief"]["path"]).read_text()
        for body in (FINDING, "**The review's own finding.**", talk["body"]):
            self.assertIn(body, brief)
        proc = self.script("work.py", "record", KEY, "fix", "--status", "DONE",
                           *[a for tid in sources for a in ("--task", f"{tid}=dismissed:no")])
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.consume()
        self.publish_world(repo)
        self.run_rendered("reply")
        paths = sorted(next(a for a in c["argv"] if a.startswith("repos/"))
                       for c in self.gh_calls() if "POST" in c["argv"])
        self.assertEqual(paths, [f"repos/{UPSTREAM}/issues/340/comments",
                                 f"repos/{UPSTREAM}/issues/340/comments",
                                 f"repos/{UPSTREAM}/pulls/340/comments/111/replies"])
        self.assertIs(self.value("replied"), True)


# =========================================================================== C22 the refusal rule

class C22(Agents):
    """tech-lead (rules) → observers (work.py record), runner (§6.7): one acceptance rule,
    rules.result_refusal, applied before writing a result and before applying one."""

    def manual_then_automatic(self) -> tuple:
        """The step both producers face: fix is first a manual task the loop waits for (its
        W:next, NR-12: the only step a human may record); then MODEL_FIX is set, and the
        runner's own withdrawal (§6.9) hands the same step to an agent."""
        repo, snap, tid = self.at_brief()
        tick = runner.tick("work", max_steps=1, executor=no_run, spawner=no_spawn)
        self.assertEqual([(s["node"], s["outcome"]) for s in tick["steps"]], [("fix", "manual")])
        self.assertEqual(self.rec()["next"]["node"], "fix")
        return repo, snap, tid

    def to_automatic(self) -> None:
        self.record_policy(MODEL_FIX="prov/model")
        withdrawn = runner.withdraw_manual(runner.Ctx("work"), time.time())
        self.assertEqual(len(withdrawn), 1, "the manual fix task was withdrawn")
        self.assertIsNone(self.rec()["parked"])

    def test_no_progress_is_refused_by_the_record_and_by_the_runner_with_one_reason(self):
        repo, snap, tid = self.manual_then_automatic()
        proc = self.script("work.py", "record", KEY, "fix", "--status", "DONE", "--task",
                           f"{tid}=fixed")
        self.assertEqual(proc.returncode, 1)
        self.assertIn("refused: no progress", proc.stderr + proc.stdout)
        self.assertEqual(st.list_names("results/"), [], "work.py writes nothing it refuses")
        self.to_automatic()
        lid, proc = self.wrapper(mode="done", tasks=[tid])        # an agent that did not commit
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        r = st.read(f"results/{lid}")
        want = rules.result_refusal("fix", r, self.rec())
        self.assertTrue(want and want.startswith("no progress"), want)
        self.assertIn(want, proc.stderr + proc.stdout + json.dumps(r) + want)
        [done] = self.consume()
        self.assertEqual(done["outcome"], "attempt")
        archived = json.loads((self.orch / "state" / "archive" / "results" / f"{lid}.json")
                              .read_text())
        self.assertEqual(archived["refused"], want, "the runner refuses for the same reason")
        self.assertEqual(st.read("attempts")[f"fix:{KEY}"]["count"], 1)
        self.assertEqual(self.rec()["node"], "brief", "a refused result moves nothing")

    def test_a_dirty_done_is_refused_by_the_record_and_escalated_by_the_runner(self):
        repo, snap, tid = self.manual_then_automatic()
        repo.commit()
        (repo.wt / "scratch.txt").write_text("left behind\n", encoding="utf-8")
        proc = self.script("work.py", "record", KEY, "fix", "--status", "DONE", "--task",
                           f"{tid}=fixed")
        self.assertEqual(proc.returncode, 1)
        self.assertIn("refused: dirty", proc.stderr + proc.stdout)
        (repo.wt / "scratch.txt").unlink()
        self.to_automatic()
        lid, proc = self.wrapper(mode="commit-dirty", tasks=[tid])
        r = st.read(f"results/{lid}")
        self.assertIs(r["dirty"], True)
        self.assertTrue(rules.result_refusal("fix", r, self.rec()).startswith("dirty"))
        [done] = self.consume()
        self.assertEqual(done["outcome"], "escalated", "B7: only a human cleans a worktree")
        self.assertNotIn(f"fix:{KEY}", st.read("attempts", {}) or {}, "no attempt")
        self.assertEqual(self.rec()["parked"]["wake_on"], "human")


# =========================================================================== C23 --expect-remote

class C23(Flow):
    """publish-gate → engine, runner: publish.py --update requires --expect-remote; the value is
    {fork_expect}; S14 writes fork_expect = the fork's commit it published (§5.5, §7.1, B3)."""

    def test_update_without_expect_remote_is_2_and_touches_nothing(self):
        repo = self.repo()
        self.snapshot(repo)
        self.item(repo, node="gate-e2e")
        self.gh(self.lookup(repo))
        before = (self.orch / "state" / "work" / f"{KEY}.json").read_bytes()
        proc = self.script("publish.py", "--update", "--worktree", str(repo.wt), "--branch",
                           BRANCH, "--item", KEY, "--gated-sha", repo.head0)
        self.assertEqual(proc.returncode, 2, proc.stdout + proc.stderr)
        self.assertEqual(self.gh_calls(), [], "a usage error reads nothing")
        self.assertEqual(repo.fork_head(), repo.head0)
        self.assertEqual((self.orch / "state" / "work" / f"{KEY}.json").read_bytes(), before)

    def test_fork_expect_renders_from_the_round_then_from_what_publish_recorded(self):
        repo, snap, tid = self.to_fixed()
        view = self.view()
        args = workflow.render_args(view, "publish-update", KEY, "work")
        rnd = self.rec()["round"]
        self.assertEqual(args[args.index("--expect-remote") + 1], rnd["from_fork"])
        self.run_rendered("gate")
        self.run_rendered("gate-e2e", KEY, "heavy")
        self.publish_world(repo)
        self.run_rendered("publish-update")
        pushed = repo.fork_head()
        self.assertNotEqual(pushed, rnd["from_fork"])
        rec = self.rec()
        self.assertEqual((rec["fork_expect"], rec["fork_head"], rec["published"]["sha"]),
                         (pushed, pushed, pushed), "S14")
        self.assertIs(self.value("published_current"), True)
        self.run_rendered("reply")
        self.run_rendered("done")
        args = workflow.render_args(self.view(), "publish-update", KEY, "work")
        self.assertEqual(args[args.index("--expect-remote") + 1], pushed,
                         "no open round: the head the loop vouched for")

    def test_without_fork_expect_no_publication_is_decided(self):
        """fork_expect_known is a precondition of both publications (B3, PG-1): the argv that
        would lack --expect-remote is never rendered for a run."""
        repo = self.repo()
        self.snapshot(repo)
        rec = self.item(repo, node="gate-e2e", fork_expect=None)
        verdict = {"sha": rec["head"], "tree": rec["head_tree"], "verdict": "green", "at": iso()}
        rec["verdicts"] = {"fast": verdict, "e2e": dict(verdict), "review": None}
        st.write(f"work/{KEY}", rec, "test:seed")
        view = self.view()
        self.assertIs(self.value("fork_expect_known", view=view), False)
        # waiting longer than STALL_AFTER_S (node_since an hour ago): a question, never the run
        doc = workflow.decide(view, "work")
        self.assertEqual((doc["node"], doc["accion"], doc.get("stall")),
                         ("publish-update", "escalate", True))
        self.assertIn("stalled: fork_expect_known is False", doc["why"])
        self.assertEqual(doc["args"], [])
        rec["node_since"] = iso()
        st.write(f"work/{KEY}", rec, "test:recent")
        doc = workflow.decide(self.view(), "work")
        self.assertIsNone(doc["node"], "it waits")
        self.assertIn("precondition fork_expect_known=False", json.dumps(doc["skipped"]))
        argv = workflow.render_args(view, "publish-update", KEY, "work")
        self.assertNotIn("--expect-remote", argv)
        self.gh(self.lookup(repo))
        proc = self.script("publish.py", *argv)
        self.assertEqual(proc.returncode, 2, "it would be a usage error: B3")


# =========================================================================== v2.2 qa items

class V22(Observers):
    """The v2.2 QA items of spec-changes-v2.1.md ("v2.2 - qa-integration")."""

    def test_a_savepoint_around_close_item_commits_no_half_close(self):
        """(1) FD-3: a helper that writes into the tx it is given is undone only by a savepoint;
        the outer transaction then commits its own writes and nothing of the close."""
        repo = self.repo()
        self.item(repo, measure=False)
        st.write("queue", [{"id": "cr-340-1", "kind": "coderabbit", "pr": 340, "status": "new"}],
                 "test:seed")
        (self.orch / "state" / "work" / "pr-341.json").write_text("{ torn", encoding="utf-8")
        caught = None
        with st.transaction("test:outer") as tx:
            tx.write("backoff", {"node:x:-": {"failures": 1}})
            try:
                with st.transaction("test:savepoint") as sp:
                    work.close_item(sp, KEY, "abandoned", "humano", "first")
                    work.close_item(sp, "pr-341", "abandoned", "humano", "second")
            except work.CouldNotCheck as exc:
                caught = exc
        self.assertIsNotNone(caught)
        self.assertIsNone(self.rec().get("closed"), "the first close was undone with its savepoint")
        self.assertEqual(self.task("cr-340-1")["status"], "new")
        self.assertEqual(st.read("backoff"), {"node:x:-": {"failures": 1}}, "the outer's own write")
        self.assertFalse((self.orch / "state" / ".journal.json").exists())

    def test_a_corrupt_concept_never_wedges_a_writer_and_merge_still_refuses(self):
        """(2) FD-1: one hand-edited concept; a two-op transaction lands whole with no journal
        left; read_many and a reader's replay go on; merge() / orch_state.py still exit 6."""
        st.write("queue", [], "test:seed")
        (self.orch / "state" / "answers.json").write_text("{ torn", encoding="utf-8")
        with st.transaction("test:two") as tx:
            tx.write("work/pr-1", {"key": "pr-1"})
            tx.write("queue", [{"id": "t-1", "status": "new"}])
        self.assertFalse((self.orch / "state" / ".journal.json").exists())
        self.assertEqual((st.read("work/pr-1"), st.read("queue")),
                         ({"key": "pr-1"}, [{"id": "t-1", "status": "new"}]))
        cut = st.read_many(("answers", "queue"), prefixes=("work/",))
        self.assertIsInstance(cut["answers"][0], st.Corrupt)
        self.assertEqual(cut["work/pr-1"][0], {"key": "pr-1"})
        # a writer died after its journal: the next reader finishes it, corrupt concept or not
        text = json.dumps({"key": "pr-777"}, indent=2, sort_keys=True) + "\n"
        (self.orch / "state" / ".journal.json").write_text(json.dumps(
            {"tx": "t-crashed", "action": "test:crashed", "at": iso(),
             "ops": [{"op": "write", "name": "work/pr-777", "text": text}],
             "history": [{"ts": iso(), "action": "test:crashed:work/pr-777", "tx": "t-crashed"}]}),
            encoding="utf-8")
        cut = st.read_many(prefixes=("work/",))
        self.assertEqual(cut["work/pr-777"][0], {"key": "pr-777"})
        self.assertFalse((self.orch / "state" / ".journal.json").exists())
        self.assertIn("test:crashed:work/pr-777", [h["action"] for h in self.history()])
        for argv in (["orch_state.py"], ["state.py", "merge"], ["workflow.py", "--next", "--json",
                                                                 "--lane", "work"]):
            proc = self.script(*argv)
            self.assertEqual(proc.returncode, 6, f"{argv}: {proc.stdout} {proc.stderr}")

    def test_a_claim_of_the_draft_pr_adopt_saw_takes_over_its_item(self):
        """(5) two open items never hold one PR: adopt made pr-340 for our draft PR; the claim
        with --pr 340 takes that item over (OB-3); two holders is exit 6 (OB-5)."""
        repo = self.repo()
        snap = self.snapshot(repo, draft=True)
        self.adopt(repo)
        self.assertEqual((self.rec()["node"], self.rec()["visit"]), ("waiting", 0))
        proc = self.script("work.py", "claim", "--issue", "334", "--branch", BRANCH,
                           "--worktree", str(repo.wt), "--pr", "340", "--no-check")
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        records = {n: st.read(n) for n in st.list_names("work/")}
        holders = [n for n, r in records.items() if r.get("pr") == 340 and not r.get("closed")]
        self.assertEqual(holders, [f"work/{KEY}"])
        rec = self.rec()
        self.assertEqual((rec["node"], rec["visit"], rec["issue"]), ("claimed", 1, 334))
        self.adopt(repo)
        self.assertEqual(st.list_names("work/"), [f"work/{KEY}"], "adopt finds it by its PR")
        self.assertEqual(workflow.decide(self.view(), "work")["edge"].split()[0], "E5")
        twin = work.new_record("issue-334", created_by="humano", now=iso(), issue=334, pr=340,
                               branch=BRANCH, worktree=str(repo.wt), node="claimed")
        st.write("work/issue-334", twin, "test:legacy-data")
        proc = self.script("work.py", "claim", "--issue", "334", "--branch", BRANCH,
                           "--worktree", str(repo.wt), "--pr", "340", "--no-check")
        self.assertEqual(proc.returncode, 6, proc.stdout + proc.stderr)


if __name__ == "__main__":
    unittest.main()
