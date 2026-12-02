#!/usr/bin/env python3
"""Regressions of the [R] findings of reports/loop-graph-audit.md (loop-v2.md §9 "R:", §10.5).

WHY: a finding marked [R] is closed only when a test reproduces the original defect against the
audited code AND proves the required behaviour of the current code on the same scenario. Unit
suites prove each module alone; these tests replay the audit's sandbox: the same stale local
develop, the same `--update` without an open PR, the same corrupt state file, the same slot
files v1's adopt wrote from the real fixtures of 2026-12-01.

WHAT: one class per finding (F01, F03, F10-F15, F17, F18, F23, F30, F32), one test named as §9
says. Each test has two halves:
  v1  the files of c6ce49f (the audited commit), extracted once per process with read-only
      `git show c6ce49f:<path>` into a temp dir and run as subprocesses (never imported here:
      they share module names with bin/). The half asserts the DEFECT the audit found.
  v2  the current code, on the same scenario: the REQUIRED behaviour.
Without git or without the commit the v1 half is a skipped subtest - never a failure - and the
v2 half still runs.

ISOLATION (RULES.md): every ORCH_DIR is a TemporaryDirectory (asserted before any script runs,
v1 and v2 alike: v1's state.py defaults to the real checkout); GH_BIN and AGENT_BIN are stubs
OUTSIDE the PATH that log their argv and answer from a table; git is synthetic repos under the
temp dir (a bare origin whose develop is ahead of the local clone's develop, a bare fork) with
GIT_ALLOW_PROTOCOL=file and a private git config; nothing reaches the network, the real state,
the crontab or the product checkout, and no test signals any process.

USAGE: bash bin/test-all.sh test_regressions   (or python3 -m unittest tests.test_regressions_v1)
"""
from __future__ import annotations

import calendar
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
BIN = ROOT / "bin"
sys.path.insert(0, str(BIN))
import lease  # noqa: E402  (v2, in process: the current code only)
import rules  # noqa: E402
import runner  # noqa: E402
import state  # noqa: E402
import work  # noqa: E402
import workflow  # noqa: E402

V1_COMMIT = "c6ce49f"
V1_EXTRA = ("workflow.json", "deps.json",
            "tests/fixtures/adopt/gitfacts-real-2026-12-01.json",
            "tests/fixtures/adopt/snapshot-real-2026-12-01.json")
ISO = "%Y-%m-%dT%H:%M:%SZ"
# Every knob a script under test reads: removed from this process (and never passed to a child)
# so that the developer's environment cannot change a scenario.
SCRUB = tuple(k for k, _kind, _d in rules.POLICY_KEYS) + (
    "ORCH_DIR", "GH_BIN", "AGENT_BIN", "UPSTREAM_REPO", "FORK_REPO", "UPSTREAM_REMOTE",
    "FORK_REMOTE", "BASE_BRANCH", "MAX_TURNS", "ORCH_JITTER_SEED", "LANE_MAX_STEPS_WORK",
    "LANE_BUDGET_WORK_S", "RETRY_DELAY_S", "BACKOFF_CAP_S", "LEASE_TTL_S", "LEASE_BIND_S",
    "LEASE_HEARTBEAT_S", "SNAPSHOT_MAX_AGE_MIN", "TRIAGE_MAX_AGE_MIN")

PUBLISH = BIN / "publish.py"
WORKFLOW = BIN / "workflow.py"
DISPATCH = BIN / "dispatch.py"
AGENT_RUN = BIN / "agent_run.py"
ADOPT = BIN / "adopt.py"
TRIAGE = BIN / "triage.py"
SELECT = BIN / "select.py"


def iso(t: float) -> str:
    return time.strftime(ISO, time.gmtime(t))


# --------------------------------------------------------------------------- the v1 tree

class V1Tree:
    """bin/ of c6ce49f, its graph, its deps.json and the adopt fixtures of 2026-12-01, extracted
    once per process with read-only git (`git ls-tree`, `git show`): nothing in the checkout
    changes. None (with the reason) when git or the commit is not there."""

    def __init__(self):
        self.root: Path | None = None
        self.why: str | None = None

    @staticmethod
    def _git(*args) -> subprocess.CompletedProcess:
        env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
        return subprocess.run(["git", "-C", str(ROOT), *args], capture_output=True, env=env,
                              timeout=60)

    def ensure(self) -> Path | None:
        if self.root is not None or self.why is not None:
            return self.root
        if shutil.which("git") is None:
            self.why = "git is not installed"
            return None
        tmp = None
        try:
            if self._git("cat-file", "-e", f"{V1_COMMIT}^{{commit}}").returncode != 0:
                self.why = f"the commit {V1_COMMIT} is not in this checkout"
                return None
            listed = self._git("ls-tree", "--name-only", V1_COMMIT, "bin/")
            names = listed.stdout.decode().split() if listed.returncode == 0 else []
            if not names:
                self.why = f"git ls-tree {V1_COMMIT} bin/ listed nothing"
                return None
            tmp = Path(tempfile.mkdtemp(prefix="ww-v1-tree-"))
            for rel in (*names, *V1_EXTRA):
                blob = self._git("show", f"{V1_COMMIT}:{rel}")
                if blob.returncode != 0:
                    raise OSError(f"git show {V1_COMMIT}:{rel}: {blob.stderr.decode()[:200]}")
                path = tmp / rel
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(blob.stdout)
        except (OSError, subprocess.SubprocessError) as exc:
            if tmp is not None:
                shutil.rmtree(tmp, ignore_errors=True)
            self.why = f"the v1 files could not be extracted: {exc}"
            return None
        self.root = tmp
        return tmp

    def cleanup(self) -> None:
        if self.root is not None:
            shutil.rmtree(self.root, ignore_errors=True)
            self.root = None


V1 = V1Tree()


def tearDownModule():  # noqa: N802 - unittest's name
    V1.cleanup()


# --------------------------------------------------------------------------- the publish world

UPSTREAM = "TomasDJo/solidcraft-woodwork"
OWNER = "vdirienzo"
BRANCH = "fix/334-cutlist-scope"
TITLE = "Cut list: only Woodwork's own parts are listed as boards"
SUBJECT1 = "Cut list: only Woodwork's own parts are listed as boards (#334)"
SUBJECT2 = "Cut list: the test for a body the user made"
BODY = "Closes #334\n\nNo picture: the cut list is unchanged.\n"
OURS = ["src/cutlist.rs", "tests/cutlist.rs"]
UPSTREAM_FILES = ["docs/banner.png", "examples/kitchen.sc", "scripts/claim/claim.js",
                  "src/upstream.rs"]

GH_STUB = r'''
import json, sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
argv = sys.argv[1:]
with open(HERE / "gh-log.jsonl", "a", encoding="utf-8") as fh:
    fh.write(json.dumps({"argv": argv}) + "\n")
table = json.loads((HERE / "gh-table.json").read_text(encoding="utf-8"))
counts_file = HERE / "gh-counts.json"
counts = json.loads(counts_file.read_text()) if counts_file.exists() else {}
for i, rule in enumerate(table):
    want = rule["argv"]
    if argv[:len(want)] == want:
        n = counts.get(str(i), 0)
        counts[str(i)] = n + 1
        counts_file.write_text(json.dumps(counts))
        reply = rule["replies"][min(n, len(rule["replies"]) - 1)]
        sys.stdout.write(reply.get("stdout", ""))
        sys.stderr.write(reply.get("stderr", ""))
        sys.exit(reply.get("rc", 0))
sys.stderr.write("gh stub: no rule for %s\n" % json.dumps(argv))
sys.exit(97)
'''


def reply(stdout="", rc=0, stderr="") -> dict:
    return {"stdout": stdout, "rc": rc, "stderr": stderr}


def pr_row(number=340, sha="0" * 40, draft=False) -> dict:
    """One row of the REST pull request list (F02's lookup)."""
    return {"number": number, "state": "open", "draft": draft, "body": BODY,
            "html_url": f"https://github.com/{UPSTREAM}/pull/{number}",
            "head": {"ref": BRANCH, "sha": sha,
                     "repo": {"owner": {"login": OWNER},
                              "full_name": f"{OWNER}/solidcraft-woodwork"}},
            "base": {"ref": "develop"}}


def lookup(rows) -> dict:
    """v2's REST lookup: `gh api -X GET repos/<upstream>/pulls -f head=… -f state=open`."""
    return {"argv": ["api", "-X", "GET", f"repos/{UPSTREAM}/pulls"],
            "replies": [reply(json.dumps(rows))]}


def v1_pr_list(rows) -> dict:
    """v1's `gh pr list --head owner:branch`: GraphQL matches the bare branch name, so against the
    real GitHub it never found our PR (F02); the stub answers what GitHub answered."""
    return {"argv": ["pr", "list"], "replies": [reply(json.dumps([{"number": r["number"]}
                                                                    for r in rows]))]}


def create(number=99, answer=None) -> dict:
    return {"argv": ["pr", "create"],
            "replies": [answer or reply(f"https://github.com/{UPSTREAM}/pull/{number}\n")]}


def readback(number: int) -> list:
    """The body read back: v1's `--jq .body` first (the more specific argv), then v2's JSON."""
    return [{"argv": ["api", f"repos/{UPSTREAM}/pulls/{number}", "--jq", ".body"],
             "replies": [reply(BODY)]},
            {"argv": ["api", f"repos/{UPSTREAM}/pulls/{number}"],
             "replies": [reply(json.dumps({"number": number, "body": BODY, "draft": False}))]}]


class Repos:
    """origin.git (the upstream), fork.git, the stale local clone (its develop is D0 for good) and
    a worktree on BRANCH made from origin/develop (D4) with two commits of ours: exactly the
    machine the audit found (the local develop behind origin/develop, nothing fetching).
    bin/git logs every git argv a script runs, then runs git; stub/gh is GH_BIN (outside PATH)."""

    def __init__(self, root: Path, base_env: dict, *, published=False, upstream_ahead=0):
        self.root = root
        root.mkdir(parents=True)
        self.real_git = shutil.which("git")
        self.env = dict(base_env)
        self._wrapper()
        self._stub()
        self.origin, self.fork = root / "origin.git", root / "fork.git"
        self.g(root, "init", "-q", "--bare", "-b", "develop", str(self.origin))
        self.g(root, "init", "-q", "--bare", "-b", "develop", str(self.fork))
        seed = self.seed = root / "seed"
        self.g(root, "init", "-q", "-b", "develop", str(seed))
        self.d0 = self.commit(seed, {"README.md": "Woodwork\n", "src/lib.rs": "pub fn lib() {}\n"},
                              "D0: the base")
        self.g(seed, "remote", "add", "origin", str(self.origin))
        self.g(seed, "push", "-q", "origin", "develop")
        self.local = root / "local"
        self.g(root, "clone", "-q", "-b", "develop", str(self.origin), str(self.local))
        self.g(self.local, "remote", "add", "fork", str(self.fork))
        for path, subject in zip(UPSTREAM_FILES, ("D1: the banner", "D2: the sample kitchen",
                                                  "D3: the claim bot", "D4: an upstream feature")):
            self.d4 = self.commit(seed, {path: subject + "\n"}, subject)
        self.g(seed, "push", "-q", "origin", "develop")
        self.g(self.local, "fetch", "-q", "origin")    # origin/develop = D4, develop stays D0
        self.wt = root / "wt"
        self.g(self.local, "worktree", "add", "-q", "-b", BRANCH, str(self.wt), "origin/develop")
        self.c1 = self.commit(self.wt, {"src/cutlist.rs": "pub fn boards() {}\n"}, SUBJECT1)
        self.c2 = self.commit(self.wt, {"tests/cutlist.rs": "#[test]\nfn t() {}\n"}, SUBJECT2)
        self.p = None
        if published:   # the first publication: C1+C2 as one commit on D4, then one fix on it
            self.p = self.g(self.wt, "commit-tree", self.rev("HEAD^{tree}"), "-p", self.d4,
                            "-m", SUBJECT1)
            self.g(self.wt, "update-ref", "HEAD", self.p, self.c2)
            self.g(self.wt, "push", "-q", "fork", f"{self.p}:refs/heads/{BRANCH}")
            self.fix = self.commit(self.wt, {"src/cutlist.rs": "pub fn boards() { /* fix */ }\n"},
                                   "Fix: the CodeRabbit finding")
        self.tip = self.d4
        for i in range(upstream_ahead):
            self.tip = self.commit(seed, {f"src/late{i}.rs": "late\n"}, f"D{5 + i}: upstream")
        if upstream_ahead:
            self.g(seed, "push", "-q", "origin", "develop")
        self.body_file = root / "body.md"
        self.body_file.write_text(BODY, encoding="utf-8")
        self.gh([])
        (root / "git-log").write_text("", encoding="utf-8")   # the fixture's own git is not logged

    def g(self, cwd, *args) -> str:
        p = subprocess.run([self.real_git, *map(str, args)], cwd=str(cwd), env=self.env,
                           capture_output=True, text=True, timeout=60)
        if p.returncode != 0:
            raise AssertionError(f"git {' '.join(map(str, args))}: {p.stderr}")
        return p.stdout.strip()

    def rev(self, spec, cwd=None) -> str:
        return self.g(cwd or self.wt, "rev-parse", "--verify", spec)

    def commit(self, repo, files: dict, subject: str) -> str:
        for rel, text in files.items():
            path = Path(repo) / rel
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text, encoding="utf-8")
        self.g(repo, "add", "-A")
        self.g(repo, "commit", "-q", "-m", subject)
        return self.g(repo, "rev-parse", "HEAD")

    def fork_head(self) -> str:
        out = self.g(self.root, "ls-remote", "--heads", str(self.fork), f"refs/heads/{BRANCH}")
        return out.split()[0] if out else ""

    def parents(self, sha) -> list[str]:
        return self.g(self.fork, "rev-list", "--parents", "-n", "1", sha).split()[1:]

    def tree(self, sha, repo=None) -> str:
        return self.g(repo or self.fork, "rev-parse", f"{sha}^{{tree}}")

    def _wrapper(self) -> None:
        bindir = self.root / "bin"
        bindir.mkdir()
        log = self.root / "git-log"
        (bindir / "git").write_text(
            "#!/bin/sh\n{ for a in \"$@\"; do printf '%s\\037' \"$a\"; done; printf '\\n'; } "
            f">> '{log}'\nexec '{self.real_git}' \"$@\"\n", encoding="utf-8")
        (bindir / "git").chmod(0o755)

    def _stub(self) -> None:
        stub = self.root / "stub"
        stub.mkdir()
        (stub / "gh").write_text(f"#!{sys.executable}\n" + GH_STUB, encoding="utf-8")
        (stub / "gh").chmod(0o755)
        (stub / "gh-log.jsonl").write_text("", encoding="utf-8")

    def gh(self, table: list) -> None:
        flat = []
        for rule in table:
            flat.extend(rule if isinstance(rule, list) else [rule])
        stub = self.root / "stub"
        (stub / "gh-table.json").write_text(json.dumps(flat), encoding="utf-8")
        counts = stub / "gh-counts.json"
        if counts.exists():
            counts.unlink()

    def clear_logs(self) -> None:
        (self.root / "git-log").write_text("", encoding="utf-8")
        (self.root / "stub" / "gh-log.jsonl").write_text("", encoding="utf-8")

    def gh_log(self) -> list[dict]:
        text = (self.root / "stub" / "gh-log.jsonl").read_text(encoding="utf-8")
        return [json.loads(line) for line in text.splitlines() if line.strip()]

    def gh_calls(self, *prefix) -> list[dict]:
        return [e for e in self.gh_log() if e["argv"][:len(prefix)] == list(prefix)]

    def git_calls(self, sub: str) -> list[list[str]]:
        text = (self.root / "git-log").read_text(encoding="utf-8")
        calls = [line.split("\x1f")[:-1] for line in text.splitlines() if line]
        return [a for a in calls if a[:1] == [sub]]

    def script_env(self, base: dict) -> dict:
        return dict(base, PATH=f"{self.root / 'bin'}{os.pathsep}{base['PATH']}",
                    GH_BIN=str(self.root / "stub" / "gh"))

    def create_args(self, *extra) -> tuple:
        return ("--worktree", self.wt, "--branch", BRANCH, "--title", TITLE,
                "--body-file", self.body_file, *extra)

    def update_args(self, *extra) -> tuple:
        # the v1 CLI needs --title; v2 ignores it with --update (N13). --fork-owner: v1's
        # hardcoded default (F07), spelled out so that both read the same owner
        return ("--update", "--worktree", self.wt, "--branch", BRANCH, "--title", TITLE,
                "--body-file", self.body_file, "--base", "develop", "--fork-owner", OWNER, *extra)


# --------------------------------------------------------------------------- the agent stub

AGENT_STUB = r'''
import json, subprocess, sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
with open(HERE / "calls.jsonl", "a", encoding="utf-8") as fh:
    fh.write(json.dumps(sys.argv[1:]) + "\n")
n = sum(1 for _ in open(HERE / "calls.jsonl", encoding="utf-8"))
replies = json.loads((HERE / "replies.json").read_text(encoding="utf-8"))
r = replies[min(n, len(replies)) - 1]
if r.get("commit"):   # the agent commits in its worktree (the cwd of every turn)
    Path(r["commit"]).write_text(f"turn {n}\n", encoding="utf-8")
    subprocess.run(["git", "commit", "-qam", f"Fix: turn {n}"], check=True)
sys.stdout.write(r.get("out", ""))
sys.exit(r.get("rc", 0))
'''


def text_ev(text: str, session: str | None = "ses_42") -> dict:
    """A text event as `opencode run --format json` writes it."""
    ev = {"type": "text", "part": {"type": "text", "text": text}}
    if session is not None:
        ev["sessionID"] = session
        ev["part"]["sessionID"] = session
    return ev


def error_ev(message: str, session: str = "") -> dict:
    """An error event; opencode writes `"sessionID": ""` when it came before any session."""
    return {"type": "error", "sessionID": session,
            "error": {"type": "provider.quota", "message": message}}


def stream(*events) -> str:
    return "".join(json.dumps(e) + "\n" for e in events)


# --------------------------------------------------------------------------- v2 world builders

NOW = float(calendar.timegm((2026, 12, 1, 19, 0, 0)))
NOW_ISO = iso(NOW)
FETCHED = iso(NOW - 300)      # five minutes old: fresh and recent
KNOWN = iso(NOW - 7 * 3600)   # the items were created and their PRs first seen then
SINCE = iso(NOW - 120)        # node_since two minutes ago: never stalled


def hexsha(c: str) -> str:
    return (c * 40)[:40]


def fast(tree: str, sha: str, verdict: str = "green", behind: int = 0) -> dict:
    """W:verdicts.fast as gate.py records it (§7.1 gate step 8)."""
    return {"sha": sha, "tree": tree, "verdict": verdict, "at": SINCE,
            "file": f"gates/x/{sha}/fast.json",
            "base": {"ref": "origin/develop", "sha": hexsha("b"), "fetched_at": SINCE},
            "merge_base": hexsha("b"), "behind": behind, "files": ["src/lib.rs"], "failed": [],
            "duration_s": 31}


def e2e(tree: str, sha: str, verdict: str = "green") -> dict:
    return {"sha": sha, "tree": tree, "verdict": verdict, "at": SINCE,
            "file": f"gates/x/{sha}/e2e.json", "duration_s": 600, "summary": "PASS",
            "dirty_after": []}


def outcome(visit: int, head: str, tree: str) -> dict:
    """W:results.fix, as the runner records a consumed result (§6.7)."""
    return {"lease": f"L20261201T180000-x-fix-{visit:04x}", "kind": "agent", "visit": visit,
            "status": "DONE", "exit": 0, "head": head, "tree": tree, "progress": True,
            "dirty": False, "at": SINCE, "file": "state/archive/results/L.json", "error": None}


def item(n: int, node: str, visit: int, *, head: str, tree: str, fork: str, fast_v=None,
         e2e_v=None, round_open: bool = True, results=None) -> dict:
    """A work record of an open PR of ours, measured, through the v2 library (work.new_record)."""
    rec = work.new_record(f"pr-{n}", created_by="adopt", now=KNOWN, pr=n, issue=300 + n,
                          issues=[300 + n], title=f"PR {n}", branch=f"fix/{300 + n}-x",
                          worktree=f"/nonexistent/wt-{n}", node=node)
    rec.update(visit=visit, node_since=SINCE, pr_known_since=KNOWN, head=head, head_tree=tree,
               dirty=False, on_branch=True, measured_at=SINCE, fork_head=fork,
               fork_head_at=SINCE, fork_expect=fork)
    if round_open:
        # the accepted fix (the orchestrator's ruling, signal 54): the runner's consume records
        # its head and tree as round.fix_head and round.fix_tree, and work.measure finds it in
        # the worktree
        rec["round"] = {"n": 1, "tasks": [f"cr-{n}-1"], "taken_at": SINCE, "from_head": fork,
                        "from_fork": fork, "outcomes": {f"cr-{n}-1": {"outcome": "fixed",
                                                                       "note": "", "by": "agent"}},
                        "replies": {}, "closed_at": None, "fix_head": head,
                        "fix_tree": tree}
        rec["fix_in_worktree"] = True
        rec["results"] = results if results is not None else {"fix": outcome(4, head, tree)}
    rec["verdicts"] = {"fast": fast_v, "e2e": e2e_v, "review": None}
    return rec


def snapshot_pr(n: int, sha: str, *, mergeable=True) -> dict:
    return {"number": n, "sha": sha, "draft": False, "mergeable": mergeable,
            "updated_at": KNOWN, "pushed_at": KNOWN, "author": OWNER, "head": f"fix/{300 + n}-x",
            "base": "develop", "title": f"PR {n}", "closing_issues": [300 + n],
            "created_at": KNOWN, "files": ["src/lib.rs"], "body": "", "body_sha256": "00" * 32}


def ready_to_update(n: int) -> dict:
    """An item at gate-e2e with both verdicts green for its tree: E27 takes it to publish-update."""
    head, tree, fork = hexsha("a"), hexsha("c"), hexsha("f")
    return item(n, "gate-e2e", 6, head=head, tree=tree, fork=fork, fast_v=fast(tree, head),
                e2e_v=e2e(tree, head))


class Longest:
    """The runner's jitter at its longest (a backoff of exactly min(cap, base·2^(n-1))): with a
    clock that does not move, a backoff is never shorter than a second, so it always holds."""

    @staticmethod
    def uniform(_low: float, high: float) -> float:
        return high


def snapshot_doc(fetched: str, prs=()) -> dict:
    return {"schema": 1, "fetched_at": fetched, "counts": {}, "prs": list(prs), "issues": [],
            "pr_comments": [], "pr_reviews": [], "issue_comments": [], "checks": []}


# --------------------------------------------------------------------------- the base class

class Regression(unittest.TestCase):
    maxDiff = None

    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory(prefix="ww-regress-")
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name).resolve()
        saved = {k: os.environ.get(k) for k in SCRUB}
        for key in SCRUB:
            os.environ.pop(key, None)
        self.addCleanup(self._restore, saved)
        self.orch = self.tmp / "orch"                 # the ORCH_DIR of the v2 half
        self.orch.mkdir()
        os.environ["ORCH_DIR"] = str(self.orch)
        self.assertEqual(state.root().resolve(), self.orch,
                         "ORCH_DIR is not the temp dir: refusing to run")
        self.home = self.tmp / "home"
        self.home.mkdir()
        self.gitconfig = self.tmp / "gitconfig"
        self.gitconfig.write_text("[user]\n\tname = Test\n\temail = test@example.invalid\n"
                                  "[init]\n\tdefaultBranch = develop\n", encoding="utf-8")

    @staticmethod
    def _restore(saved: dict) -> None:
        for key, value in saved.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value

    # -- the environment of every child -----------------------------------------------------
    def base_env(self) -> dict:
        env = {"PATH": os.environ.get("PATH") or "/usr/bin:/bin", "HOME": str(self.home),
               "LC_ALL": "C.UTF-8", "TZ": "UTC", "GIT_CONFIG_NOSYSTEM": "1",
               "GIT_CONFIG_GLOBAL": str(self.gitconfig), "GIT_ALLOW_PROTOCOL": "file",
               "GIT_TERMINAL_PROMPT": "0", "GIT_AUTHOR_NAME": "Test",
               "GIT_AUTHOR_EMAIL": "test@example.invalid", "GIT_COMMITTER_NAME": "Test",
               "GIT_COMMITTER_EMAIL": "test@example.invalid",
               "GH_BIN": str(self.tmp / "no-gh-here"), "UPSTREAM_REPO": UPSTREAM,
               "FORK_REPO": f"{OWNER}/solidcraft-woodwork", "UPSTREAM_REMOTE": "origin",
               "FORK_REMOTE": "fork", "BASE_BRANCH": "develop"}
        if os.environ.get("CRONTAB"):   # bin/test-all.sh's refusing stub, passed on
            env["CRONTAB"] = os.environ["CRONTAB"]
        return env

    def env(self, orch: Path, base: dict | None = None, **extra) -> dict:
        """The child's environment; its ORCH_DIR must be this test's temp dir (v1's state.py
        falls back to the real checkout without one)."""
        orch = Path(orch).resolve()
        self.assertTrue(orch == self.tmp or self.tmp in orch.parents,
                        f"ORCH_DIR {orch} is not under the test's temp dir: refusing to run")
        env = dict(base or self.base_env())
        env["ORCH_DIR"] = str(orch)
        env.update({k: str(v) for k, v in extra.items()})
        return env

    def py(self, script, *args, orch: Path, base: dict | None = None, timeout: float = 120,
           **extra) -> subprocess.CompletedProcess:
        """One script, isolated (-I: no PYTHONPATH, no user site, no cwd on sys.path; -B: no
        bytecode written next to it)."""
        return subprocess.run([sys.executable, "-I", "-B", str(script), *map(str, args)],
                              cwd=str(self.tmp), env=self.env(orch, base, **extra),
                              capture_output=True, text=True, encoding="utf-8", errors="replace",
                              timeout=timeout)

    def ok(self, p: subprocess.CompletedProcess) -> dict:
        self.assertEqual(p.returncode, 0, f"exit {p.returncode}\n{p.stdout}\n{p.stderr}")
        return json.loads(p.stdout)

    # -- v1 ------------------------------------------------------------------------------------
    def v1(self) -> Path:
        root = V1.ensure()
        if root is None:
            self.skipTest(f"the v1 half needs the v1 files of {V1_COMMIT}: {V1.why}")
        return root

    def v1_orch(self, name: str = "v1orch") -> Path:
        """An ORCH_DIR for the v1 scripts: v1's workflow.json, and bin/ (v1's --validate checks
        that the scripts of its implemented nodes and bin/crons.txt exist)."""
        v1 = self.v1()
        orch = self.tmp / name
        (orch / "state").mkdir(parents=True)
        (orch / "locks").mkdir()
        shutil.copy(v1 / "workflow.json", orch / "workflow.json")
        (orch / "bin").symlink_to(v1 / "bin", target_is_directory=True)
        return orch

    def v1_set(self, orch: Path, name: str, value) -> None:
        """A write through v1's own writer (`state.py set`): it rebuilds state.json and logs."""
        path = self.tmp / f"v1-set-{name.replace('/', '-')}.json"
        path.write_text(json.dumps(value), encoding="utf-8")
        p = self.py(self.v1() / "bin" / "state.py", "set", name, path, orch=orch)
        self.assertEqual(p.returncode, 0, f"v1 state.py set {name}: {p.stderr}")

    def v1_triaged_now(self, orch: Path) -> None:
        """The history line v1's triage writes when it changes the queue (`triage`), now."""
        with open(orch / "history.jsonl", "a", encoding="utf-8") as fh:
            fh.write(json.dumps({"ts": iso(time.time()), "action": "triage", "queued": 0,
                                 "added": 0}) + "\n")

    def v1_fresh_snapshot(self, orch: Path, age_s: float = 60) -> None:
        self.v1_set(orch, "snapshot", {"fetched_at": iso(time.time() - age_s), "prs": [],
                                       "issues": [], "pr_comments": {}, "pr_reviews": {},
                                       "issue_comments": {}})

    def v1_next(self, orch: Path) -> subprocess.CompletedProcess:
        return self.py(self.v1() / "bin" / "workflow.py", "--next", orch=orch)

    def v1_signals(self, orch: Path, *names: str) -> dict:
        """v1's evaluate() of each signal, in a child that imports the v1 workflow module."""
        code = ("import json, sys; sys.path.insert(0, sys.argv[1]); import workflow as w; "
                "print(json.dumps({s: w.evaluate(s)[0] for s in sys.argv[2:]}))")
        p = subprocess.run([sys.executable, "-I", "-B", "-c", code, str(self.v1() / "bin"),
                            *names], cwd=str(self.tmp), env=self.env(orch), capture_output=True,
                           text=True, timeout=60)
        self.assertEqual(p.returncode, 0, p.stderr)
        return json.loads(p.stdout)

    def history(self, orch: Path) -> list[dict]:
        path = orch / "history.jsonl"
        if not path.exists():
            return []
        return [json.loads(x) for x in path.read_text(encoding="utf-8").splitlines() if x.strip()]

    # -- v2 ------------------------------------------------------------------------------------
    def world(self, name: str, **kw) -> Repos:
        return Repos(self.tmp / name, self.base_env(), **kw)

    def assert_untouched(self, w: Repos, local_head: str, fork_head: str) -> None:
        self.assertEqual(w.rev("HEAD"), local_head, "the local branch moved")
        self.assertEqual(w.fork_head(), fork_head, "the fork moved")
        self.assertEqual(w.git_calls("push"), [], "a push was attempted")
        self.assertEqual(w.git_calls("commit-tree") + w.git_calls("update-ref")
                         + w.git_calls("reset") + w.git_calls("commit"), [],
                         "a squash was attempted")
        self.assertEqual(w.gh_calls("pr", "create"), [], "a pull request was opened")

    def put_v2(self, *recs, prs=None, fetched: str = FETCHED) -> None:
        """A fresh snapshot that lists the items' PRs, the items, and adopt and triage marked."""
        state.write("policy", rules.policy_from_env({}))
        if prs is None:
            prs = [snapshot_pr(r["pr"], r["fork_head"]) for r in recs]
        state.write("snapshot", snapshot_doc(fetched, prs))
        for rec in recs:
            state.write(f"work/{rec['key']}", rec, "test:seed")
        for node in ("adopt", "triage"):
            state.mark(node, **state.inputs(node))

    def install_graph(self, mutate=None) -> dict:
        """The real graph, mutated, as $ORCH_DIR/workflow.json; every file it names exists there
        (a stub: the engine only checks that it exists) and bin/crons.txt is the real one."""
        raw = json.loads((ROOT / "workflow.json").read_text(encoding="utf-8"))
        if mutate:
            mutate(raw)
        names = {n[k] for n in raw["nodos"] for k in ("script", "prompt") if n.get(k)}
        names |= {lane["script"] for lane in raw["carriles"].values() if lane.get("script")}
        for rel in names:
            path = self.orch / rel
            path.parent.mkdir(parents=True, exist_ok=True)
            if not path.exists():
                path.write_text("# a stub\n", encoding="utf-8")
        shutil.copy(BIN / "crons.txt", self.orch / "bin" / "crons.txt")
        tmp = self.orch / "workflow.json.tmp"
        tmp.write_text(json.dumps(raw, indent=1, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, self.orch / "workflow.json")   # a new inode: the engine's cache sees it
        return raw

    def decide(self, lane: str = "work", now: float = NOW) -> dict:
        return workflow.decide(workflow.View.load(now=now), lane)

    def next_json(self, lane: str, now_iso: str = NOW_ISO) -> dict:
        p = self.py(WORKFLOW, "--next", "--lane", lane, "--json", "--now", now_iso,
                    orch=self.orch)
        self.assertEqual(p.returncode, 0, p.stderr)
        return json.loads(p.stdout)

    @staticmethod
    def why(doc: dict, subject=None, node=None) -> list[str]:
        return [s["why"] for s in doc.get("skipped") or []
                if (subject is None or s.get("subject") == subject)
                and (node is None or s.get("node") == node)]

    @staticmethod
    def no_spawn(argv, env, log_path):
        raise AssertionError(f"no agent may be spawned here: {argv}")

    def fixed_in(self, worktree, fix_head, run=None, *, fix_tree=None, head_tree=None):
        """work.fix_in_worktree for the items of this test (their worktrees are not on this
        disk): what the record says - its head is the round's accepted fix, or its tree is the
        fix's tree (the ruling: a squash keeps the tree)."""
        for _name, (rec, _v) in state.read_many(prefixes=("work/",)).items():
            if isinstance(rec, dict) and rec.get("worktree") == worktree and fix_head:
                tree = head_tree or rec.get("head_tree")
                return rec.get("head") == fix_head or bool(fix_tree and tree == fix_tree) \
                    or None
        return None

    def measured(self, worktree, run=None, branch=None) -> dict:
        """work.git_measure for the items of this test: their worktrees are not on this disk, so
        a tick measures what the records say (a real measure would read nulls)."""
        for _name, (rec, _v) in state.read_many(prefixes=("work/",)).items():
            if isinstance(rec, dict) and rec.get("worktree") == worktree:
                return {"head": rec.get("head"), "head_tree": rec.get("head_tree"),
                        "dirty": False, "on_branch": True}
        return {"head": None, "head_tree": None, "dirty": None, "on_branch": None}


# =========================================================================== F01

class F01(Regression):
    def test_f01_v1_squashes_upstream_commits_as_ours(self):
        """[R] F01 - the git base was the LOCAL develop.

        v1: `--base develop` resolves to the local develop (D0), four upstream commits behind
        origin/develop, and nothing fetches: the plan squashes 6 commits (4 upstream + 2 ours)
        onto D0 and lists upstream's files as ours - the audit's `would_squash: 6`.
        v2: the git base is the FETCHED `origin/develop` (D4): 2 commits on D4, our files only,
        while `gh pr create --base` keeps the GitHub NAME `develop`; a failed fetch is 6 with
        nothing touched; create refuses a branch behind the fetched base (rebase first); --update
        accepts it and reports `behind` (D1)."""
        with self.subTest("v1 (c6ce49f): the stale local develop is the squash base"):
            v1 = self.v1()
            w = self.world("v1")
            w.gh([v1_pr_list([])])
            res = self.ok(self.py(v1 / "bin" / "publish.py",
                                  *w.create_args("--base", "develop", "--dry-run"),
                                  orch=self.tmp / "v1orch", base=w.script_env(self.base_env())))
            self.assertEqual(int(res["would_squash"]), 6, "4 upstream commits + 2 of ours")
            self.assertEqual(res["merge_base"], w.d0, "the squash base is the local develop")
            self.assertEqual(sorted(res["files"]), sorted(OURS + UPSTREAM_FILES),
                             "upstream's files are listed as ours")
            self.assertEqual(w.git_calls("fetch"), [], "v1 never fetches")

        with self.subTest("v2: the fetched origin/develop is the git base"):
            w = self.world("v2")
            w.gh([lookup([]), create(400), readback(400)])
            env = w.script_env(self.base_env())
            # a fetch that fails is 6, before GitHub is asked or anything moves
            w.g(w.local, "remote", "set-url", "origin", str(w.root / "gone.git"))
            local = w.rev("HEAD")
            p = self.py(PUBLISH, *w.create_args("--base", "develop"), orch=self.orch, base=env)
            self.assertEqual(p.returncode, 6, p.stderr)
            self.assertIn("fetch", p.stderr)
            self.assert_untouched(w, local, "")
            self.assertEqual(w.gh_log(), [], "GitHub is not asked while the base is unknown")
            w.g(w.local, "remote", "set-url", "origin", str(w.origin))
            w.clear_logs()
            plan = self.ok(self.py(PUBLISH, *w.create_args("--base", "develop", "--dry-run"),
                                   orch=self.orch, base=env))
            self.assertEqual((plan["base_ref"], plan["base_sha"], plan["merge_base"],
                              plan["behind"], plan["would_squash"]),
                             ("origin/develop", w.d4, w.d4, 0, 2))
            self.assertEqual(sorted(plan["files"]), OURS, "only our files")
            self.assertEqual(w.git_calls("fetch")[0],
                             ["fetch", "--quiet", "--no-tags", "origin",
                              "+refs/heads/develop:refs/remotes/origin/develop"])
            self.assertEqual(w.fork_head(), "", "the dry run moved nothing")
            res = self.ok(self.py(PUBLISH, *w.create_args("--base", "develop"), orch=self.orch,
                                  base=env))
            head = w.fork_head()
            self.assertEqual(res["number"], 400)
            self.assertEqual(w.parents(head), [w.d4], "one commit on origin/develop, not on D0")
            self.assertEqual(w.tree(head), w.tree(w.c2, w.wt), "the squash is our tree")
            argv = w.gh_calls("pr", "create")[-1]["argv"]
            self.assertEqual(argv[argv.index("--base") + 1], "develop",
                             "GitHub gets the base NAME")
            self.assertEqual(argv[argv.index("--head") + 1], f"{OWNER}:{BRANCH}")
            # upstream moves on: create mode fetches it and refuses a branch behind it
            tip = w.commit(w.seed, {"src/late.rs": "late\n"}, "D5: upstream moves on")
            w.g(w.seed, "push", "-q", "origin", "develop")
            w.clear_logs()
            local, fork = w.rev("HEAD"), w.fork_head()
            p = self.py(PUBLISH, *w.create_args("--base", "develop"), orch=self.orch, base=env)
            self.assertEqual(p.returncode, 1, p.stderr)
            self.assertIn("behind origin/develop", p.stderr)
            self.assertIn("rebase", p.stderr)
            self.assert_untouched(w, local, fork)
            self.assertEqual(w.rev("refs/remotes/origin/develop"), tip, "it fetched first")

        with self.subTest("v2: --update accepts a branch behind its base and reports it (D1)"):
            w = self.world("v2-update", published=True, upstream_ahead=2)
            w.gh([lookup([pr_row(sha=w.p)])])
            res = self.ok(self.py(PUBLISH, *w.update_args("--expect-remote", w.p),
                                  orch=self.orch, base=w.script_env(self.base_env())))
            self.assertTrue(res["updated"])
            self.assertEqual((res["behind"], res["base_sha"], res["merge_base"]),
                             (2, w.tip, w.d4))
            self.assertEqual(w.parents(w.fork_head()), [w.d4],
                             "a fix round squashes on its own merge-base, never on the new tip")


# =========================================================================== F03

class F03(Regression):
    def test_f03_v1_update_opens_a_pr(self):
        """[R] F03 - `--update` with no open PR fell through to the create path.

        v1: no open PR found (or, against the real GitHub, found by nobody: F02) → it squashes,
        force-pushes the fork and opens a pull request (the audit's sandbox: PR #99); with the PR
        open and `gh pr create` answering "already exists", it exits 1 AFTER the push, and the
        retry is 6 (the fork no longer is what --expect-remote names).
        v2: no open PR → 6 before any squash or push (the fork, the branch and GitHub untouched);
        with the PR open, the update lands under it and a retry converges without a second push."""
        with self.subTest("v1 (c6ce49f): no open PR → the create path"):
            v1 = self.v1()
            w = self.world("v1", published=True)
            w.gh([v1_pr_list([]), create(99), readback(99)])
            res = self.ok(self.py(v1 / "bin" / "publish.py", *w.update_args("--expect-remote", w.p),
                                  orch=self.tmp / "v1orch", base=w.script_env(self.base_env())))
            self.assertTrue(res.get("published"), res)
            self.assertEqual(res["number"], 99, "v1 opened a pull request")
            self.assertEqual(len(w.gh_calls("pr", "create")), 1)
            self.assertNotEqual(w.fork_head(), w.p, "and force-pushed the fork before it")

        with self.subTest("v1 (c6ce49f): the PR is open, its lookup misses it: 1 after the push"):
            v1 = self.v1()
            w = self.world("v1-dup", published=True)
            exists = reply("", rc=1, stderr=f'a pull request for branch "{BRANCH}" into branch '
                                            '"develop" already exists\n')
            w.gh([v1_pr_list([]), create(answer=exists)])
            args = w.update_args("--expect-remote", w.p)
            p = self.py(v1 / "bin" / "publish.py", *args, orch=self.tmp / "v1orch",
                        base=w.script_env(self.base_env()))
            self.assertEqual(p.returncode, 1, p.stderr)
            self.assertNotEqual(w.fork_head(), w.p, "the force-push happened before the failure")
            again = self.py(v1 / "bin" / "publish.py", *args, orch=self.tmp / "v1orch",
                            base=w.script_env(self.base_env()))
            self.assertEqual(again.returncode, 6, again.stderr)
            self.assertIn("another writer", again.stderr)

        with self.subTest("v2: no open PR → 6 before any squash or push"):
            w = self.world("v2", published=True)
            w.gh([lookup([]), v1_pr_list([]), create(99), readback(99)])
            args = w.update_args("--expect-remote", w.p)
            env = w.script_env(self.base_env())
            local, fork = w.rev("HEAD"), w.fork_head()
            p = self.py(PUBLISH, *args, orch=self.orch, base=env)
            self.assertEqual(p.returncode, 6, p.stderr)
            self.assertIn("no open pull request", p.stderr)
            self.assert_untouched(w, local, fork)

        with self.subTest("v2: the PR is open: updated under it; a retry pushes nothing twice"):
            w.gh([lookup([pr_row(sha=w.p)])])
            res = self.ok(self.py(PUBLISH, *args, orch=self.orch, base=env))
            self.assertEqual((res["updated"], res["number"]), (True, 340))
            pushed = w.fork_head()
            self.assertEqual(w.parents(pushed), [w.d4])
            pushes = len(w.git_calls("push"))
            again = self.ok(self.py(PUBLISH, *args, orch=self.orch, base=env))
            self.assertEqual(again["resumed"], "pushed", "the push happened: converged (F05)")
            self.assertEqual(len(w.git_calls("push")), pushes, "no second push")
            self.assertEqual(w.fork_head(), pushed)
            self.assertEqual(w.gh_calls("pr", "create"), [], "never a pull request")


# =========================================================================== F10

class F10(Regression):
    def test_f10_v1_unreadable_state_is_exit_1(self):
        """[R] F10 - `raise SystemExit(6) from exc` without `as exc`.

        v1: an unreadable state file (here state/queue.json) makes `workflow.py --next` die with
        a NameError: exit 1, a traceback - "a real failure" instead of "could not check".
        v2: `--next` and `--next --json` exit 6, name the file, and print no traceback."""
        with self.subTest("v1 (c6ce49f): NameError, exit 1"):
            orch = self.v1_orch()
            (orch / "state" / "queue.json").write_text("{not json\n", encoding="utf-8")
            p = self.v1_next(orch)
            self.assertEqual(p.returncode, 1, p.stdout + p.stderr)
            self.assertIn("NameError", p.stderr)
            self.assertIn("name 'exc' is not defined", p.stderr)

        with self.subTest("v2: exit 6, no traceback"):
            (self.orch / "state").mkdir()
            (self.orch / "state" / "queue.json").write_text("{not json\n", encoding="utf-8")
            for args in (("--next", "--json"), ("--next",), ("--next", "--lane", "work", "--json")):
                p = self.py(WORKFLOW, *args, orch=self.orch)
                self.assertEqual(p.returncode, 6, f"{args}: {p.stdout} {p.stderr}")
                self.assertNotIn("Traceback", p.stderr)
                self.assertIn("queue", p.stderr)


# =========================================================================== F11

GITFACTS = {"worktrees": [], "branches": {},
            "base": {"ref": "origin/develop", "sha": hexsha("d"), "fetched": False,
                     "fetched_at": None},
            "read_at": NOW_ISO, "errors": []}
DEPS = {"blocked_by": {}, "not_work": {}, "needs_design": {}, "maintainer": {}}


class F11(Regression):
    def test_f11_v1_adopt_never_due_after_a_snapshot(self):
        """[R] F11 - staleness by clock order against state.json's rebuilt_at.

        v1: the snapshot's own write rebuilds state.json, so `rebuilt_at` is always later than
        `fetched_at`: right after a snapshot `state_stale` is False and stays False after the
        next one too - adopt is never due (it only ever ran by hand).
        v2: watermarks (observedGeneration): adopt is due after a new snapshot, the real adopt.py
        records the versions it consumed (also when it changed nothing), it is then done, and a
        newer snapshot makes it due again."""
        with self.subTest("v1 (c6ce49f): state_stale is False right after every snapshot"):
            orch = self.v1_orch()
            for age in (60, 5):
                self.v1_fresh_snapshot(orch, age_s=age)
                got = self.v1_signals(orch, "state_stale", "snapshot_stale")
                self.assertEqual(got, {"state_stale": False, "snapshot_stale": False},
                                 f"a snapshot fetched {age} s ago")
                p = self.v1_next(orch)
                self.assertEqual(p.returncode, 0, p.stderr)
                self.assertFalse(p.stdout.startswith("adopt"), p.stdout)
            state_json = json.loads((orch / "state.json").read_text(encoding="utf-8"))
            self.assertGreater(state_json["rebuilt_at"], state_json["snapshot_at"],
                               "the snapshot's own write refreshed rebuilt_at")

        with self.subTest("v2: adopt is due after a snapshot, done after its mark, due again"):
            now = time.time()
            state.write("snapshot", snapshot_doc(iso(now - 60)))
            (self.orch / "deps.json").write_text(json.dumps(DEPS) + "\n", encoding="utf-8")
            facts = self.tmp / "gitfacts.json"
            facts.write_text(json.dumps(GITFACTS), encoding="utf-8")
            d = self.decide("observe", now)
            self.assertEqual((d["node"], d["accion"]), ("adopt", "run"), d["why"])
            args = ("--snapshot", self.orch / "state" / "snapshot.json", "--gitfacts", facts,
                    "--deps", self.orch / "deps.json")
            for run in (1, 2):   # the second run changes nothing and still records its mark
                p = self.py(ADOPT, *args, orch=self.orch)
                self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
                marks = [h for h in self.history(self.orch) if h["action"] == "mark:adopt"]
                self.assertEqual(len(marks), run)
                mark = state.read("marks")["adopt"]
                self.assertEqual({k: mark[k] for k in ("snapshot", "deps")}, state.inputs("adopt"))
                d = self.decide("observe", now)
                self.assertNotEqual(d["node"], "adopt")
                self.assertTrue(self.why(d, None, "adopt")[0].startswith("done"), d["skipped"])
            state.write("snapshot", snapshot_doc(iso(now - 30)))   # a newer read of GitHub
            d = self.decide("observe", now)
            self.assertEqual((d["node"], d["accion"]), ("adopt", "run"), d["why"])
            # inequality, never clock order: an OLDER snapshot than the one adopt consumed (a
            # restored file) is a different input too; so is an edited deps.json
            self.assertEqual(self.py(ADOPT, *args, orch=self.orch).returncode, 0)
            state.write("snapshot", snapshot_doc(iso(now - 600)))
            d = self.decide("observe", now)
            self.assertEqual((d["node"], d["accion"]), ("adopt", "run"), d["why"])
            self.assertEqual(self.py(ADOPT, *args, orch=self.orch).returncode, 0)
            self.assertNotEqual(self.decide("observe", now)["node"], "adopt")
            (self.orch / "deps.json").write_text(json.dumps({**DEPS, "not_work": {"301": "x"}})
                                                 + "\n", encoding="utf-8")
            d = self.decide("observe", now)
            self.assertEqual((d["node"], d["accion"]), ("adopt", "run"), d["why"])


# =========================================================================== F12

class F12(Regression):
    def test_f12_v1_triage_livelock(self):
        """[R] F12 - triage's staleness was a `triage` history line, written only on a change.

        v1: an unchanged queue writes no line, so `--next` is triage, again and again (the
        livelock); and a snapshot whose fetch began before a triage run and was written after it
        counts as triaged although triage never read it (the race).
        v2: the real triage.py records its mark on every successful run, also with an unchanged
        queue, so it is done; the mark is a version compared by equality, so a snapshot newer
        than the version triage captured makes it due again."""
        with self.subTest("v1 (c6ce49f): next=triage forever on an unchanged queue"):
            orch = self.v1_orch()
            self.v1_set(orch, "queue", [])
            self.v1_fresh_snapshot(orch)
            queue = (orch / "state" / "queue.json").read_bytes()
            v1 = self.v1()
            for _ in range(3):
                p = self.v1_next(orch)
                self.assertTrue(p.stdout.startswith("triage\t"), p.stdout + p.stderr)
                t = self.py(v1 / "bin" / "triage.py", orch=orch)
                self.assertEqual(t.returncode, 0, t.stderr)
            self.assertEqual((orch / "state" / "queue.json").read_bytes(), queue)
            self.assertEqual([h for h in self.history(orch) if h["action"] == "triage"], [],
                             "an unchanged queue logs no triage line")

        with self.subTest("v1 (c6ce49f): a snapshot written after the triage line is 'triaged'"):
            orch = self.v1_orch("v1orch-race")
            self.v1_triaged_now(orch)            # a triage run that just changed the queue
            self.v1_fresh_snapshot(orch, age_s=30)   # its fetch began 30 s before that line
            self.assertEqual(self.v1_signals(orch, "triage_stale"), {"triage_stale": False},
                             "v1 takes a snapshot triage never read as triaged")

        with self.subTest("v2: the mark is written on every run; inequality makes it due"):
            now = time.time()
            state.write("snapshot", snapshot_doc(iso(now - 60)))
            state.write("queue", [])
            queue = (self.orch / "state" / "queue.json").read_bytes()
            for run in (1, 2):
                p = self.py(TRIAGE, orch=self.orch)
                self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
                self.assertEqual((self.orch / "state" / "queue.json").read_bytes(), queue)
                marks = [h for h in self.history(self.orch) if h["action"] == "mark:triage"]
                self.assertEqual(len(marks), run, "a mark although the queue did not change")
                view = workflow.View.load(now=now)
                self.assertIs(workflow.evaluate(view, "triage_current")[0], True)
                self.assertFalse(workflow.consider(view, "triage").ok)
            seen = state.inputs("triage")        # what a run captured BEFORE reading (§1.5)
            state.write("snapshot", snapshot_doc(iso(now - 30)))   # landed during that run
            state.mark("triage", **seen)
            view = workflow.View.load(now=now)
            self.assertIs(workflow.evaluate(view, "triage_current")[0], False)
            c = workflow.consider(view, "triage")
            self.assertEqual((c.ok, c.accion), (True, "run"), c.why)


# =========================================================================== F13

class F13(Regression):
    def test_f13_v1_select_forever(self):
        """[R] F13 - select declared `writes: state/selection.json` and wrote nothing.

        v1: select.py prints its pick and writes nothing (and v1's state.py refuses the name
        `selection`), so `--next` is select forever.
        v2: the real `select.py --write` records the pick with the input versions it was
        computed from; select is then done (a second --write writes nothing), and due again only
        when the selection is consumed (work.py claim's consumed_*) or an input changed."""
        with self.subTest("v1 (c6ce49f): next=select forever, and the name is refused"):
            v1 = self.v1()
            orch = self.v1_orch()
            self.v1_fresh_snapshot(orch)
            self.v1_triaged_now(orch)
            graph = json.loads((v1 / "workflow.json").read_text(encoding="utf-8"))
            select = next(n for n in graph["nodos"] if n["id"] == "select")
            self.assertEqual(select["writes"], ["state/selection.json"])
            for _ in range(3):
                p = self.v1_next(orch)
                self.assertTrue(p.stdout.startswith("select\t"), p.stdout + p.stderr)
                s = self.py(v1 / "bin" / "select.py", orch=orch)
                self.assertIn(s.returncode, (0, 1), s.stderr)
            self.assertFalse((orch / "state" / "selection.json").exists())
            path = self.tmp / "selection.json"
            path.write_text(json.dumps({"pick": {"kind": "none"}}), encoding="utf-8")
            p = self.py(v1 / "bin" / "state.py", "set", "selection", path, orch=orch)
            self.assertNotEqual(p.returncode, 0)
            self.assertIn("not a concept", p.stdout + p.stderr)

        with self.subTest("v2: select writes the selection and its inputs"):
            now = time.time()
            state.write("policy", rules.policy_from_env({}))
            state.write("snapshot", snapshot_doc(iso(now - 60)))
            for node in ("adopt", "triage"):
                state.mark(node, **state.inputs(node))
            d = self.decide("observe", now)
            self.assertEqual((d["node"], d["accion"]), ("select", "run"), d["why"])
            p = self.py(SELECT, "--write", orch=self.orch)
            self.assertEqual(p.returncode, 0, p.stderr)
            sel = state.read("selection")
            self.assertEqual(sel["inputs"], state.inputs("select"))
            self.assertIsNone(sel["consumed_at"])
            d = self.decide("observe", now)
            self.assertIsNone(d["node"], d["why"])
            self.assertTrue(self.why(d, None, "select")[0].startswith("done"))
            path = self.orch / "state" / "selection.json"
            before = path.read_bytes()
            self.assertEqual(self.py(SELECT, "--write", orch=self.orch).returncode, 0)
            self.assertEqual(path.read_bytes(), before, "the same inputs write nothing")
            # the claim consumes it (work.py claim writes consumed_*): select is due again
            state.update("selection", lambda s: {**s, "consumed_at": iso(now),
                                                 "consumed_by": "humano"}, "test:claim")
            self.assertTrue(workflow.consider(workflow.View.load(now=now), "select").ok)
            self.assertEqual(self.py(SELECT, "--write", orch=self.orch).returncode, 0)
            self.assertIsNone(state.read("selection")["consumed_at"])
            self.assertFalse(workflow.consider(workflow.View.load(now=now), "select").ok)
            # an input changes (adopt saw a new issue): due again
            state.write("issues", {"380": {"number": 380, "verdict": "free"}})
            self.assertTrue(workflow.consider(workflow.View.load(now=now), "select").ok)


# =========================================================================== F14

class F14(Regression):
    def test_f14_v1_not_implemented_blocks_with_exit_1(self):
        """[R] F14 - an eligible `implemented: false` node was a hard stop.

        v1: gate-e2e (not implemented) is eligible: `--next` prints ELIGIBLE BUT NOT IMPLEMENTED
        and exits 1, and publish - whose three preconditions all hold - is never reached.
        v2: an unimplemented node is skipped and reported; `--next --json` exits 0 and decides
        the next item's step (publish-update); a manual node (rebase) is a `manual` decision, not
        a block."""
        with self.subTest("v1 (c6ce49f): exit 1, and publish is blocked"):
            orch = self.v1_orch()
            self.v1_fresh_snapshot(orch)
            self.v1_triaged_now(orch)
            self.v1_set(orch, "policy", {"SLOTS": 1})
            self.v1_set(orch, "slots/1", {"n": 1, "state": "working", "branch": BRANCH,
                                          "gate": "green", "e2e": "green",
                                          "tree_matches_review": True})
            p = self.v1_next(orch)
            self.assertEqual(p.returncode, 1, p.stdout + p.stderr)
            self.assertIn("ELIGIBLE BUT NOT IMPLEMENTED: gate-e2e", p.stdout)
            self.assertEqual(self.v1_signals(orch, "gate_green", "e2e_green",
                                             "tree_matches_review"),
                             {"gate_green": True, "e2e_green": True, "tree_matches_review": True},
                             "publish's preconditions all hold: it was blocked, not ineligible")

        with self.subTest("v2: skipped and reported, exit 0, the next step decided"):
            self.install_graph(lambda g: next(n for n in g["nodos"] if n["id"] == "gate")
                               .update(implemented=False))
            h1, t1, f1 = hexsha("1"), hexsha("2"), hexsha("3")
            at_fix = item(1, "fix", 4, head=h1, tree=t1, fork=f1)       # next: gate (E14)
            conflicted = item(4, "waiting", 1, head=hexsha("4"), tree=hexsha("5"),
                              fork=hexsha("4"), round_open=False)      # next: rebase (E6)
            self.put_v2(at_fix, ready_to_update(2), conflicted,
                        prs=[snapshot_pr(1, f1), snapshot_pr(2, hexsha("f")),
                             snapshot_pr(4, hexsha("4"), mergeable=False)])
            d = self.decide("work")
            self.assertEqual((d["node"], d["accion"], d["subject"]),
                             ("publish-update", "run", "pr-2"), d["why"])
            self.assertIn("not implemented", " ".join(self.why(d, "pr-1", "gate")))
            doc = self.next_json("work")
            self.assertEqual((doc["node"], doc["subject"]), ("publish-update", "pr-2"))
            self.assertIn("not implemented", " ".join(self.why(doc, "pr-1", "gate")))
            p = self.py(WORKFLOW, "--next", "--lane", "work", "--now", NOW_ISO, orch=self.orch)
            self.assertEqual(p.returncode, 0, p.stderr)
            self.assertIn("not implemented", p.stdout)
            m = workflow.decide_for(workflow.View.load(now=NOW), "work", "pr-4")
            self.assertEqual((m["node"], m["accion"]), ("rebase", "manual"), m["why"])
            task_id = rules.manual_task_id("rebase", "pr-4", hexsha("4"), 2)
            self.assertEqual(m["manual"]["task_id"], task_id)

        with self.subTest("v2: the runner goes on past it; a manual node is one task and a park"):
            calls = []

            def executor(argv, env, timeout_s, log_path, on_start):
                calls.append(list(argv))
                on_start(None)
                return 6            # GitHub could not be read: a backoff, never an attempt

            with mock.patch.object(work, "git_measure", self.measured), \
                    mock.patch.object(work, "fix_in_worktree", self.fixed_in):
                for _ in range(2):  # the second tick must not ask the human twice
                    runner.tick("work", executor=executor, spawner=self.no_spawn,
                                clock=lambda: NOW, rng=Longest(), max_steps=5)
            self.assertEqual([c[c.index("--item") + 1] for c in calls], ["pr-2"],
                             "pr-2's publication ran once (then it backs off)")
            tasks = [t for t in state.read("queue") if t.get("kind") == "manual"]
            self.assertEqual([(t["id"], t["status"], t["node"], t["subject"]) for t in tasks],
                             [(task_id, "new", "rebase", "pr-4")])
            rec = state.read("work/pr-4")
            self.assertEqual({k: rec["parked"][k] for k in ("reason", "node", "wake_on", "task")},
                             {"reason": "manual:rebase", "node": "rebase", "wake_on": "result",
                              "task": task_id}, "parked until its result is recorded")
            self.assertEqual((rec["next"]["node"], rec["next"]["run_visit"]), ("rebase", 2))
            self.assertEqual(rec["manual"]["rebase"]["sha"], hexsha("4"))
            self.assertEqual(state.read("work/pr-1")["visit"], 4,
                             "the item whose next node is not implemented is left where it is")


# =========================================================================== F15

class F15(Regression):
    def test_f15_v1_next_ignores_the_pause_marker(self):
        """[R] F15 - no node read `paused`.

        v1: with locks/loop-paused present `--next` proposes publish (it opens pull requests):
        the pause held only because the crontab block was removed.
        v2: while the marker exists only `efecto: observa` nodes are proposed - the work lane
        decides nothing (the item's skip names the pause), the observe lane still reads GitHub -
        and the real runner tick runs no node; without the marker the same state runs
        publish-update."""
        with self.subTest("v1 (c6ce49f): publish is proposed while paused"):
            orch = self.v1_orch()
            self.v1_fresh_snapshot(orch)
            self.v1_triaged_now(orch)
            self.v1_set(orch, "policy", {"SLOTS": 1, "E2E_GATE": "never"})
            self.v1_set(orch, "slots/1", {"n": 1, "state": "working", "branch": BRANCH,
                                          "gate": "green", "e2e": "green",
                                          "tree_matches_review": True})
            (orch / "locks" / "loop-paused").write_text(
                json.dumps({"paused_at": iso(time.time()), "mode": "soft", "by": "test"}),
                encoding="utf-8")
            p = self.v1_next(orch)
            self.assertEqual(p.returncode, 0, p.stderr)
            self.assertTrue(p.stdout.startswith("publish\t"), p.stdout)
            self.assertEqual(self.v1_signals(orch, "paused"), {"paused": True},
                             "v1 knew it was paused")
            graph = json.loads((self.v1() / "workflow.json").read_text(encoding="utf-8"))
            self.assertEqual([n["id"] for n in graph["nodos"]
                              if "paused" in (n.get("precondiciones") or [])], [],
                             "and no node read it")

        with self.subTest("v2: paused, only observa nodes; the tick runs nothing"):
            conflicted = item(4, "waiting", 1, head=hexsha("4"), tree=hexsha("5"),
                              fork=hexsha("4"), round_open=False)      # next: rebase, manual
            self.put_v2(ready_to_update(2), conflicted,
                        prs=[snapshot_pr(2, hexsha("f")),
                             snapshot_pr(4, hexsha("4"), mergeable=False)])
            free = self.next_json("work")
            self.assertEqual((free["node"], free["accion"], free["subject"]),
                             ("publish-update", "run", "pr-2"))
            marker = self.orch / "locks" / "loop-paused"
            marker.parent.mkdir(exist_ok=True)
            marker.write_text(json.dumps({"paused_at": SINCE, "mode": "soft", "by": "test"}),
                              encoding="utf-8")
            paused = self.next_json("work")
            self.assertIsNone(paused["node"], paused["why"])
            self.assertIn("paused", " ".join(self.why(paused, "pr-2")))
            later = self.next_json("observe", iso(NOW + 3600))   # the snapshot is stale by then
            self.assertEqual((later["node"], later["efecto"]), ("snapshot", "observa"))
            calls = []

            def executor(argv, env, timeout_s, log_path, on_start):
                calls.append(list(argv))
                on_start(None)
                return 6

            def manual_tasks():
                return [t["id"] for t in state.read("queue", []) or [] if t.get("kind") == "manual"]

            with mock.patch.object(work, "git_measure", self.measured), \
                    mock.patch.object(work, "fix_in_worktree", self.fixed_in):
                out = runner.tick("work", executor=executor, spawner=self.no_spawn,
                                  clock=lambda: NOW, rng=Longest(), max_steps=3)
                self.assertEqual(calls, [], "a paused work lane runs nothing")
                self.assertEqual(out["stopped"], "nothing-eligible")
                self.assertEqual(manual_tasks(), [], "and asks no human for new work (D-f)")
                self.assertIsNone(state.read("work/pr-4")["parked"])
                marker.unlink()
                out = runner.tick("work", executor=executor, spawner=self.no_spawn,
                                  clock=lambda: NOW, rng=Longest(), max_steps=3)
            self.assertEqual(len(calls), 1, out)
            self.assertIn("--update", calls[0])
            self.assertEqual(calls[0][calls[0].index("--item") + 1], "pr-2")
            self.assertEqual(manual_tasks(), [rules.manual_task_id("rebase", "pr-4", hexsha("4"),
                                                                   2)])


# =========================================================================== F17

V1_SLOT_FIELDS = {"n", "state", "issue", "branch", "worktree", "target_dir", "sha_pushed", "pid",
                  "node", "turns", "started_at", "heartbeat"}
UNWRITTEN = ("gate", "review", "e2e", "pushed", "briefed", "claim", "behind", "tree_matches_review")
V1_SLOT_SIGNALS = ("behind_develop", "review_red", "review_green", "gate_red", "gate_green",
                   "gate_unknown", "e2e_green", "claim_ours", "issue_briefed", "branch_pushed",
                   "tree_matches_review")


class F17(Regression):
    def test_f17_v1_signals_read_unwritten_slot_fields(self):
        """[R] F17 - eight signals read slot fields nobody writes.

        v1: adopt, run on the real fixtures of 2026-12-01, writes the slot files with their only
        twelve fields; none of gate, review, e2e, pushed, briefed, claim, behind,
        tree_matches_review exists, so every signal on them is False - `behind_develop` is False
        while prs.json says all 9 of our PRs are 6-14 commits behind.
        v2: `--validate` proves every signal reads a field one of its declared writers writes
        (check 7: the real graph passes, 21 nodes, 41 edges, 54 signals), a signal pointed at
        any of v1's eight slot fields is refused, and the signal that replaced behind_develop
        (behind_base) reads the fast verdict gate writes, per item and per tree."""
        with self.subTest("v1 (c6ce49f): False from fields nobody writes"):
            v1 = self.v1()
            orch = self.v1_orch()
            fx = v1 / "tests" / "fixtures" / "adopt"
            p = self.py(v1 / "bin" / "adopt.py", "--snapshot", fx / "snapshot-real-2026-12-01.json",
                        "--gitfacts", fx / "gitfacts-real-2026-12-01.json",
                        "--deps", v1 / "deps.json", orch=orch)
            self.assertEqual(p.returncode, 0, p.stderr)
            prs = json.loads((orch / "state" / "prs.json").read_text(encoding="utf-8"))
            ours = [pr for pr in prs.values() if pr.get("ours")]
            self.assertEqual(len(ours), 9)
            behind = sorted(pr["behind"] for pr in ours)
            self.assertTrue(all(b > 0 for b in behind), behind)
            self.assertEqual((behind[0], behind[-1]), (6, 14))
            slots = sorted((orch / "state" / "slots").glob("*.json"))
            self.assertTrue(slots)
            for path in slots:
                fields = set(json.loads(path.read_text(encoding="utf-8")))
                self.assertLessEqual(fields, V1_SLOT_FIELDS, path.name)
                self.assertFalse(fields & set(UNWRITTEN), path.name)
            got = self.v1_signals(orch, *V1_SLOT_SIGNALS)
            self.assertEqual(got, {s: False for s in V1_SLOT_SIGNALS},
                             "behind_develop is False while 9/9 of our PRs are behind")

        with self.subTest("v2: every signal reads a field its writer writes"):
            p = self.py(WORKFLOW, "--validate", orch=self.orch)
            self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
            self.assertRegex(p.stdout, r"OK 21 nodes, 41 edges, 54 signals")   # + signal 54
            for field in UNWRITTEN:
                graph = workflow.load_graph(ROOT / "workflow.json")
                sig = next(s for s in graph["senales"] if s["id"] == "behind_base")
                sig["lee"] = [f"state/slots/<n>.json:{field}"]
                errors = workflow.validate(graph, ROOT)
                self.assertTrue([e for e in errors if e.startswith("check 7:")
                                 and "behind_base" in e and f"slots/<n>.json:{field}" in e],
                                f"{field}: {errors}")
            h, t, f = hexsha("6"), hexsha("7"), hexsha("8")
            at_gate = item(5, "gate", 5, head=h, tree=t, fork=f, fast_v=fast(t, h, behind=6))
            stale = item(6, "gate", 5, head=h, tree=t, fork=f, fast_v=fast(hexsha("9"), h,
                                                                            behind=6))
            self.put_v2(at_gate, stale)
            view = workflow.View.load(now=NOW)
            value, why = workflow.evaluate(view, "behind_base", "pr-5")
            self.assertIs(value, True, why)
            self.assertIn("6 commit(s) behind", why)
            self.assertIsNone(workflow.evaluate(view, "behind_base", "pr-6")[0],
                              "a verdict of another tree says nothing about this one")


# =========================================================================== F18

class F18(Regression):
    def test_f18_v1_publish_eligible_from_three_slots(self):
        """[R] F18 - "any slot" aggregates and no subject.

        v1: one slot gate-green, another e2e-green, a third tree_matches_review: publish is
        eligible, and `--next` names no PR, no slot and no sha.
        v2: every precondition is evaluated for one item and one tree: three items that each hold
        one of those facts get no publication (each goes its own way); the item that holds all of
        them for its own tree gets publish-update, and the decision names its key and sha and
        reads every item signal of that one subject."""
        with self.subTest("v1 (c6ce49f): publish from three different slots"):
            orch = self.v1_orch()
            self.v1_fresh_snapshot(orch)
            self.v1_triaged_now(orch)
            self.v1_set(orch, "policy", {"SLOTS": 1, "E2E_GATE": "never"})
            for n, facts in ((1, {"state": "working", "gate": "green"}),
                             (2, {"state": "idle", "e2e": "green"}),
                             (3, {"state": "idle", "tree_matches_review": True})):
                self.v1_set(orch, f"slots/{n}", {"n": n, "branch": f"fix/{n}-x", **facts})
            p = self.v1_next(orch)
            self.assertEqual(p.returncode, 0, p.stderr)
            fields = p.stdout.splitlines()[0].split("\t")
            self.assertEqual(fields[:2], ["publish", "bin/publish.py"])
            self.assertFalse(re.search(r"fix/\d|slot|[0-9a-f]{7}", p.stdout),
                             f"v1 names no subject: {p.stdout!r}")

        with self.subTest("v2: one subject, one tree"):
            h1, t1, f1 = hexsha("1"), hexsha("2"), hexsha("3")
            h3, t3, f3 = hexsha("4"), hexsha("5"), hexsha("6")
            h4, t4, f4 = hexsha("7"), hexsha("8"), hexsha("9")
            gate_green = item(1, "gate", 5, head=h1, tree=t1, fork=f1, fast_v=fast(t1, h1))
            e2e_only = item(3, "gate-e2e", 6, head=h3, tree=t3, fork=f3,
                            fast_v=fast(hexsha("e"), h3), e2e_v=e2e(t3, h3))
            red = item(4, "gate", 5, head=h4, tree=t4, fork=f4, fast_v=fast(t4, h4, "red"))
            self.put_v2(gate_green, e2e_only, red)
            view = workflow.View.load(now=NOW)
            for key in ("pr-1", "pr-3", "pr-4"):
                d = workflow.decide_for(view, "work", key)
                self.assertNotIn(d["node"], ("publish", "publish-update"), (key, d["why"]))
            self.assertIs(workflow.evaluate(view, "e2e_green", "pr-1")[0], False)
            self.assertIs(workflow.evaluate(view, "fast_green", "pr-3")[0], False)
            self.assertIs(workflow.evaluate(view, "fast_green", "pr-4")[0], False)
            self.assertNotIn(self.decide()["node"], ("publish", "publish-update"))
            state.update("work/pr-1", lambda r: {**r, "node": "gate-e2e", "visit": 6,
                                                 "verdicts": {**r["verdicts"],
                                                              "e2e": e2e(t1, h1)}}, "test:edit")
            d = self.decide()
            self.assertEqual((d["node"], d["accion"], d["subject"], d["sha"], d["tree"]),
                             ("publish-update", "run", "pr-1", h1, t1), d["why"])
            args = d["args"]
            self.assertEqual(args[args.index("--item") + 1], "pr-1")
            self.assertEqual(args[args.index("--gated-sha") + 1], h1)
            self.assertEqual(args[args.index("--expect-remote") + 1], f1, "round.from_fork")
            self.assertEqual({t["subject"] for t in d["trace"]} - {None}, {"pr-1"},
                             "every item signal of the decision is pr-1's")


# ===================================================================== dispatch: F23, F30, F32

class AgentCase(Regression):
    def setUp(self) -> None:
        super().setUp()
        self.agent_dir = self.tmp / "agent"
        self.agent_dir.mkdir()
        self.agent = self.agent_dir / "opencode"
        self.agent.write_text(f"#!{sys.executable}\n" + AGENT_STUB, encoding="utf-8")
        self.agent.chmod(0o755)
        self.wt = self.tmp / "wt"
        self.wt.mkdir()
        self.brief = self.tmp / "brief.md"
        self.prompt = self.tmp / "prompt.md"
        self.brief.write_text("the brief\n", encoding="utf-8")
        self.prompt.write_text("the prompt\n", encoding="utf-8")

    def replies(self, *replies: dict) -> None:
        (self.agent_dir / "replies.json").write_text(json.dumps(list(replies)), encoding="utf-8")
        calls = self.agent_dir / "calls.jsonl"
        if calls.exists():
            calls.unlink()

    def calls(self) -> list[list[str]]:
        path = self.agent_dir / "calls.jsonl"
        if not path.exists():
            return []
        return [json.loads(x) for x in path.read_text(encoding="utf-8").splitlines() if x]

    def dispatch(self, script: Path, *extra, orch: Path) -> tuple[int, dict, str]:
        p = self.py(script, "--slot", 1, "--issue", 299, "--worktree", self.wt,
                    "--brief", self.brief, "--prompt", self.prompt, *extra, orch=orch,
                    AGENT_BIN=self.agent, MAX_TURNS=2)
        out = p.stdout.strip().splitlines()
        return p.returncode, (json.loads(out[-1]) if out else {}), p.stderr


class F23(AgentCase):
    def test_f23_v1_cold_nudge_and_a_second_paid_call(self):
        """[R] F23 - a turn without a session was nudged cold, a provider error too.

        v1: turn 1 is a provider error before any session (a 429): v1 pays a second call - a NEW
        session (no --session), whose only message is "finish the work", with no brief; a turn
        that wrote no JSON at all (a crash before a session) is nudged the same way.
        v2: a provider error is 6 after ONE call (error_kind provider); no verdict and no session
        id is 6 after one call (no-verdict): nothing warm to nudge, no cold nudge."""
        quota = {"out": stream(error_ev("429 Too Many Requests: quota exceeded"))}
        crash = {"out": "panic: the agent died before it opened a session\n"}
        with self.subTest("v1 (c6ce49f): a second, cold, briefless call"):
            v1 = self.v1()
            for first in (quota, crash):
                self.replies(first)
                rc, _out, _err = self.dispatch(v1 / "bin" / "dispatch.py", orch=self.tmp / "v1o")
                self.assertEqual(rc, 6)
                calls = self.calls()
                self.assertEqual(len(calls), 2, f"{first}: a second paid call")
                nudge = calls[1]
                self.assertNotIn("--session", nudge, "a new, cold session")
                self.assertNotIn(str(self.brief), nudge[-1], "whose message carries no brief")
                self.assertIn("finish the work", nudge[-1])
        with self.subTest("v2: one call, then 6"):
            for first, kind in ((quota, "provider"), (crash, "no-verdict")):
                self.replies(first)
                rc, out, _err = self.dispatch(DISPATCH, orch=self.orch)
                self.assertEqual(rc, 6)
                self.assertEqual((out["error_kind"], out["turns"]), (kind, 1))
                self.assertEqual(len(self.calls()), 1, f"{kind}: no second paid call")


class F30(AgentCase):
    def test_f30_v1_task_id_read_as_sha(self):
        """[R] F30 - the sha was the first hex-looking token of the agent's text.

        v1: `task cr-340-4756532939: fixed` yields the "sha" 4756532939 (a CodeRabbit comment id).
        v2: dispatch claims no sha from an id (a real short sha in the text is still read, as a
        cross-check only), and agent_run.py records the head it MEASURED with git after the
        agent's commit - never a token of the text."""
        said = "I fixed the cut list.\ntask cr-340-4756532939: fixed\nstatus: DONE"
        with self.subTest("v1 (c6ce49f): the task id becomes the sha"):
            v1 = self.v1()
            self.replies({"out": stream(text_ev(said))})
            rc, out, err = self.dispatch(v1 / "bin" / "dispatch.py", orch=self.tmp / "v1o")
            self.assertEqual(rc, 0, err)
            self.assertEqual(out["sha"], "4756532939")
        with self.subTest("v2: no sha from an id; the measured head"):
            self.replies({"out": stream(text_ev(said))})
            rc, out, err = self.dispatch(DISPATCH, orch=self.orch)
            self.assertEqual(rc, 0, err)
            self.assertEqual((out["sha"], out["sha_claimed"]), (None, None))
            self.replies({"out": stream(text_ev("Fixed in 9d2f1aa.\nstatus: DONE"))})
            self.assertEqual(self.dispatch(DISPATCH, orch=self.orch)[1]["sha_claimed"], "9d2f1aa")
            # the wrapper: a lease, a worktree on the branch, an agent that commits and says
            # the task id; the result's head is git's, the text claims nothing
            env = self.base_env()
            wt, fork = self.tmp / "agent-wt", self.tmp / "agent-fork.git"

            def git(*argv):
                return subprocess.run(["git", *map(str, argv)], env=env, check=True,
                                      capture_output=True, text=True).stdout.strip()

            git("init", "-q", "--bare", "-b", "develop", fork)
            git("init", "-q", "-b", BRANCH, wt)
            (wt / "a.txt").write_text("before\n", encoding="utf-8")
            git("-C", wt, "add", "-A")
            git("-C", wt, "commit", "-qm", "base")
            git("-C", wt, "remote", "add", "fork", fork)
            git("-C", wt, "push", "-q", "fork", BRANCH)
            pushed = git("-C", wt, "rev-parse", "HEAD")
            held = lease.acquire("pr-340", "fix", 1, 3600, visit=4)
            self.replies({"out": stream(text_ev(said)), "commit": "a.txt"})
            p = self.py(AGENT_RUN, "--lease", held["lease"], "--item", "pr-340", "--node", "fix",
                        "--visit", 4, "--worktree", wt, "--branch", BRANCH, "--brief", self.brief,
                        "--prompt", self.prompt, "--nudges", 0, orch=self.orch,
                        AGENT_BIN=self.agent)
            self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
            head = git("-C", wt, "rev-parse", "HEAD")
            result = state.read(f"results/{held['lease']}")
            self.assertEqual(result["head"], head, "the head git measured")
            self.assertEqual(result["head_before"], pushed)
            self.assertEqual((result["fork_head"], result["fork_read"]), (pushed, True),
                             "the fork's head is measured with ls-remote, not read from the text")
            self.assertEqual((result["sha_claimed"], result["sha_mismatch"], result["progress"]),
                             (None, False, True))
            self.assertEqual(result["tasks"], {"cr-340-4756532939": {"outcome": "fixed",
                                                                     "note": ""}})


class F32(AgentCase):
    def test_f32_v1_nudge_leaves_the_title_value(self):
        """[R] F32 - the nudge filtered `--title` out of argv and kept its value.

        v1: the second turn's argv carries `issue-299` as a stray positional (and moves
        --archived, F77). v2: the nudge argv is built from parts: --session, never --title, no
        stray value, one --archived."""
        replies = ({"out": stream(text_ev("I will now look at the cut list."))},
                   {"out": stream(text_ev("status: DONE"))})
        with self.subTest("v1 (c6ce49f): a stray positional"):
            v1 = self.v1()
            self.replies(*replies)
            rc, _out, err = self.dispatch(v1 / "bin" / "dispatch.py", "--model", "prov/m1",
                                          orch=self.tmp / "v1o")
            self.assertEqual(rc, 0, err)
            nudge = self.calls()[1][:-1]           # the message is the last element
            self.assertIn("issue-299", nudge)
            self.assertNotIn("--title", nudge)
            self.assertIn("--session", nudge)
        with self.subTest("v2: rebuilt from parts"):
            self.replies(*replies)
            rc, out, err = self.dispatch(DISPATCH, "--model", "prov/m1", orch=self.orch)
            self.assertEqual((rc, out["turns"]), (0, 2), err)
            first, nudge = (c[:-1] for c in self.calls())
            base = ["run", "--standalone", "--auto", "--format", "json", "--archived"]
            self.assertEqual(first, base + ["--title", "issue-299", "-m", "prov/m1"])
            self.assertEqual(nudge, base + ["--session", "ses_42", "-m", "prov/m1"])


if __name__ == "__main__":
    unittest.main()
