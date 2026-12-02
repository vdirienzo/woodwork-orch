#!/usr/bin/env python3
"""Integration: one fix round, end to end, through the real scripts (docs/loop-v2.md §10.4).

WHY: every unit suite proves one module; this one proves that the modules, run by the REAL runner
(bin/runner.py's tick, its default executor and spawner) deciding with the REAL engine
(bin/workflow.py on the repo's workflow.json), carry one CodeRabbit finding from the snapshot to
an updated pull request and an answered thread: snapshot -> adopt -> triage -> take -> brief ->
fix -> gate -> gate-e2e -> publish-update -> reply -> done -> waiting (F20, D-h, Q1).

WHAT (the world; nothing of it is real)
  origin.git   a bare upstream whose develop is the base (UPSTREAM_REMOTE=origin)
  fork.git     a bare fork (FORK_REMOTE=fork); its `update` hook logs every ref update, so a
               test can prove what was pushed and that nothing was overwritten
  woodwork/    the clone WOODWORK_REPO, with the linked worktree .worktrees/fix-334-cutlist-scope
               on fix/334-cutlist-scope: our open PR #340, one commit on develop, pushed
  ghstub/gh    a gh stub OUTSIDE the PATH (GH_BIN): it answers the REST reads of snapshot.py,
               publish.py and reply.py from a JSON world (the PR's head is the fork's branch, read
               live from fork.git), logs every argv and every --input body, and appends the
               comments POSTed to it, so the next snapshot sees our reply
  stubbin/     a `cargo` that passes (the fast gate's fmt, clippy, test); HOME is a temp dir, so
               gate.py's ~/.cargo/bin never shadows it
  build.py     in the repo: the e2e stub (it prints PASS and leaves the tree clean)
  agent        AGENT_BIN for the automatic variant: it commits a fix in the worktree and answers
               with the task's outcome and `status: DONE`
Every test has its own ORCH_DIR (a TemporaryDirectory, asserted in setUp), its own HOME, git
configuration and environment (restored at the end); GIT_ALLOW_PROTOCOL=file refuses any
transport but a local path. No network, no real gh, no real agent, no real state, no crontab; the
only process signalled is the agent wrapper this test's own tick spawned, and only while it is
still that process (its recorded start time).

The tests (`FixRound`):
  test_a_finding_goes_from_take_to_done_and_the_pr_is_updated   the manual fix (MODEL_FIX unset):
      a work tick runs between the human's commit and `work.py record` (B2): the record is still
      accepted, because progress is measured from round.from_head, not from the re-measured
      W:head; then the gates, the publication with --expect-remote = round.from_fork (B3), the
      reply in the finding's thread, the round closed - and the next snapshot (which carries the
      reply) does not queue the finding again (F45). One `decide` line per action (F74).
  test_an_external_push_mid_round_stops_publication   another writer pushes to the fork during
      the round: the gates still run, publish-update exits 6 (another writer), the fork keeps
      the external commit, nothing is published, and the item backs off and then escalates
      (si_6.escalar_tras) instead of overwriting it (B3).
  test_the_same_round_runs_automatically_when_model_fix_is_set   MODEL_FIX set: the runner
      spawns the real bin/agent_run.py detached (setsid, a lease), the stub agent commits, the
      wrapper writes its result and releases the lease, the next work tick consumes it and the
      round goes on to the same end.
  test_a_snapshot_read_again_within_its_second_is_triaged_again   QA-I-60 (fixed in spec v2.3):
      a snapshot read twice within one second is a new version (fetched_at plus a content hash),
      so the finding the second read carries is triaged at once.
Every variant also checks the argv the runner rendered (C5-C9, C23: --expect-remote is
round.from_fork; the lanes' and the slot's target dirs, F39) and that every action of every
tick has its own `decide` history line (F74).
"""
from __future__ import annotations

import contextlib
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

ROOT = Path(__file__).resolve().parents[1]
BIN = ROOT / "bin"
if str(BIN) not in sys.path:
    sys.path.insert(0, str(BIN))
import rules  # noqa: E402
import runner  # noqa: E402  the real tick (its default executor and spawner)
import state  # noqa: E402

UPSTREAM = "up/woodwork"
OWNER = "me"
FORK_REPO = f"{OWNER}/woodwork"
BRANCH = "fix/334-cutlist-scope"
KEY = "pr-340"
PR = 340
ISSUE = 334
FINDING_ID = 4756532939
TASK = f"cr-{PR}-{FINDING_ID}"
CODERABBIT = "coderabbitai[bot]"
TITLE = "Cut list: only Woodwork's own parts are listed as boards"
PR_BODY = f"Closes #{ISSUE}\n\nThe cut list lists the boards Woodwork made, once each.\n"
FINDING_BODY = ("_⚠️ Potential issue_\n\n**`boards()` counts the panel twice.**\n\n"
                "The loop adds the side panel again after the carcass already did.\n\n"
                "<!-- This is an auto-generated comment by CodeRabbit -->")
REPLY_MARKER = re.compile(r"<!--\s*woodwork-orch reply task=(\S+) sha=(\S+)\s*-->")
# the model of the automatic variant: any non-empty value that is not the literal `manual` (D2)
MODEL = "qa/stub-model"

# Every knob the scripts read: popped first, so the machine's environment never leaks in.
KNOBS = tuple(k for k, _kind, _d in rules.POLICY_KEYS) + (
    "ORCH_DIR", "GH_BIN", "AGENT_BIN", "UPSTREAM_REPO", "FORK_REPO", "UPSTREAM_REMOTE",
    "FORK_REMOTE", "BASE_BRANCH", "WOODWORK_REPO", "WT_DIR", "CARGO_TARGET_DIR",
    "LANE_BUDGET_OBSERVE_S", "LANE_BUDGET_WORK_S", "LANE_BUDGET_HEAVY_S", "LANE_MAX_STEPS_OBSERVE",
    "LANE_MAX_STEPS_WORK", "LANE_MAX_STEPS_HEAVY", "REAP_GRACE_S", "BACKOFF_CAP_S",
    "RETRY_DELAY_S", "ORCH_JITTER_SEED", "LEASE_TTL_S", "LEASE_BIND_S", "LEASE_HEARTBEAT_S",
    "ORCH_LOCK_GUARD", "FETCH_TIMEOUT_S", "AGENT_KILL_GRACE_S", "HISTORY_ROTATE_MB",
    "QA_TASK_ID", "QA_AGENT_LOG", "QA_BUILD_LOG", "MANIFEST_CAP")

MANIFEST = {"version": "0.6.0",
            "runtime": {"entries": [{"name": "settings-general",
                                     "input_schema": {"properties": {
                                         "about": {"oneOf": [{"title": "Woodwork"}]}}}}]}}
BUILD_PY = '''#!/usr/bin/env python3
"""The e2e stub of the integration tests: every case passes, nothing is written in the tree."""
import json, os
if os.environ.get("QA_BUILD_LOG"):
    with open(os.environ["QA_BUILD_LOG"], "a", encoding="utf-8") as fh:
        fh.write(json.dumps({k: os.environ.get(k) for k in ("CARGO_TARGET_DIR",
                                                           "WOODWORK_TEST_JOBS")}) + "\\n")
print("examples/kitchen.sc: ok")
print("PASS")
'''

# ---------------------------------------------------------------------------------- the gh stub

GH_STUB = r'''
"""A gh stub for the integration tests: `gh api` over a JSON world, every call logged."""
import fcntl, json, os, subprocess, sys, time
from pathlib import Path

HERE = Path(__file__).resolve().parent
WORLD, LOG, LOCK = HERE / "world.json", HERE / "gh-log.jsonl", HERE / "world.lock"


def iso(t):
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(t))


def fail(status, message):
    sys.stderr.write("gh: %s (HTTP %d)\n" % (message, status))
    sys.exit(1)


def git(gitdir, *args):
    p = subprocess.run(["git", "--git-dir", gitdir, *args], capture_output=True, text=True)
    return p.stdout.strip() if p.returncode == 0 else None


def head_sha(world, pr):
    """GitHub's PR head is the fork's branch: read live, as GitHub would show it."""
    return git(world["fork_git"], "rev-parse", "--verify", "--quiet",
               "refs/heads/" + pr["head_ref"]) or pr.get("head_sha")


def pr_row(world, pr):
    owner = pr["head_owner"]
    return {"number": pr["number"], "state": pr["state"], "draft": pr["draft"],
            "title": pr["title"], "body": pr["body"], "user": {"login": pr["author"]},
            "html_url": "https://github.com/%s/pull/%d" % (world["repo"], pr["number"]),
            "created_at": pr["created_at"], "updated_at": pr["updated_at"],
            "head": {"ref": pr["head_ref"], "sha": head_sha(world, pr),
                     "repo": {"full_name": "%s/%s" % (owner, world["repo"].split("/")[1]),
                              "owner": {"login": owner}}},
            "base": {"ref": pr["base"]}}


def now(world):
    """A comment made now is later than every comment already there (one-second stamps)."""
    t = max(time.time(), world.get("clock", 0) + 1)
    world["clock"] = t
    return iso(t)


def new_comment(world, body, **extra):
    world["next_id"] += 1
    cid = world["next_id"]
    at = now(world)
    c = {"id": cid, "user": {"login": world["owner"]}, "body": body, "created_at": at,
         "updated_at": at, "in_reply_to_id": None}
    c.update(extra)
    return c


def route(world, method, path, query, fields, body):
    repo = world["repo"]
    if path == "search/issues":
        kind = "pr" if "is:pr" in query else "issue"
        n = len(world["issues"]) if kind == "issue" else \
            len([p for p in world["pulls"] if p["state"] == "open"])
        return {"total_count": n, "incomplete_results": False, "items": []}
    pre = "repos/%s/" % repo
    if not path.startswith(pre):
        fail(404, "Not Found: " + path)
    rest = path[len(pre):].split("/")
    pulls = {str(p["number"]): p for p in world["pulls"]}
    if rest == ["issues"] and method == "GET":
        return world["issues"]
    if rest == ["pulls"] and method == "GET":
        rows = [pr_row(world, p) for p in world["pulls"] if p["state"] == "open"]
        head = fields.get("head")
        if head:
            rows = [r for r in rows if "%s:%s" % (r["head"]["repo"]["owner"]["login"],
                                                   r["head"]["ref"]) == head]
        return rows
    if len(rest) == 2 and rest[0] == "pulls" and method == "GET":
        pr = pulls.get(rest[1]) or fail(404, "Not Found: PR " + rest[1])
        return dict(pr_row(world, pr), mergeable=pr["mergeable"])
    if len(rest) == 3 and rest[0] == "pulls" and rest[2] == "files" and method == "GET":
        pr = pulls.get(rest[1]) or fail(404, "Not Found: PR " + rest[1])
        return [{"filename": f} for f in pr["files"]]
    if len(rest) == 3 and rest[0] == "pulls" and rest[2] in ("comments", "reviews") \
            and method == "GET":
        return world["pr_" + rest[2]].get(rest[1], [])
    if len(rest) == 5 and rest[0] == "pulls" and rest[2] == "comments" \
            and rest[4] == "replies" and method == "POST":
        thread = world["pr_comments"].get(rest[1], [])
        root = next((c for c in thread if str(c["id"]) == rest[3]), None)
        if root is None:
            fail(404, "Not Found: comment " + rest[3])
        if root.get("in_reply_to_id"):
            fail(422, "Validation Failed: a reply to a reply")
        c = new_comment(world, body["body"], in_reply_to_id=root["id"], path=root.get("path"),
                        line=root.get("line"), original_line=root.get("original_line"),
                        pull_request_review_id=None)
        c["html_url"] = "https://github.com/%s/pull/%s#discussion_r%d" % (repo, rest[1], c["id"])
        thread.append(c)
        world["pr_comments"][rest[1]] = thread
        return c
    if len(rest) == 3 and rest[0] == "issues" and rest[2] == "comments":
        if method == "GET":
            return world["issue_comments"].get(rest[1], [])
        if method == "POST":
            c = new_comment(world, body["body"])
            c["html_url"] = "https://github.com/%s/pull/%s#issuecomment-%d" % (repo, rest[1],
                                                                                c["id"])
            world["issue_comments"].setdefault(rest[1], []).append(c)
            return c
    if len(rest) == 2 and rest[0] == "commits" and method == "GET":
        stamp = git(world["fork_git"], "show", "-s", "--format=%ct", rest[1]) \
            or git(world["origin_git"], "show", "-s", "--format=%ct", rest[1])
        if not stamp:
            fail(404, "Not Found: commit " + rest[1])
        return {"sha": rest[1], "commit": {"committer": {"date": iso(int(stamp))}}}
    if len(rest) == 3 and rest[0] == "commits" and rest[2] == "check-runs" and method == "GET":
        return {"total_count": 0, "check_runs": []}
    fail(404, "Not Found: %s %s" % (method, path))


def main(argv):
    if argv[:1] != ["api"]:
        fail(400, "the stub only speaks `gh api`: " + json.dumps(argv))
    method, paginate, fields, infile, positional = "GET", False, {}, None, []
    args, i = argv[1:], 0
    while i < len(args):
        a = args[i]
        if a == "--paginate":
            paginate = True
        elif a == "-X":
            i += 1
            method = args[i]
        elif a in ("-f", "-F", "--raw-field", "--field"):
            i += 1
            k, _, v = args[i].partition("=")
            fields[k] = v
        elif a == "--input":
            i += 1
            infile = args[i]
        elif a.startswith("-"):
            fail(400, "the stub does not know the flag " + a)
        else:
            positional.append(a)
        i += 1
    body = json.loads(Path(infile).read_text(encoding="utf-8")) if infile else None
    path, _, query = (positional[0] if positional else "").partition("?")
    with open(LOCK, "a+") as lock:
        fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
        with open(LOG, "a", encoding="utf-8") as fh:
            fh.write(json.dumps({"argv": argv, "method": method, "path": path, "query": query,
                                 "fields": fields, "input": body}) + "\n")
        world = json.loads(WORLD.read_text(encoding="utf-8"))
        if world.get("down"):
            fail(502, "Bad Gateway")
        out = route(world, method, path, query, fields, body)
        WORLD.write_text(json.dumps(world, indent=1), encoding="utf-8")
    print(json.dumps(out))


main(sys.argv[1:])
'''

# The automatic variant's agent CLI (AGENT_BIN): dispatch runs it in the worktree. It commits a
# fix, writes the report the brief names, and ends with the task's outcome and its status line.
AGENT_STUB = r'''
import json, os, subprocess, sys
task = os.environ["QA_TASK_ID"]
with open(os.environ["QA_AGENT_LOG"], "a", encoding="utf-8") as fh:
    fh.write(json.dumps({"argv": sys.argv[1:-1], "cwd": os.getcwd()}) + "\n")
with open(os.path.join("src", "lib.rs"), "a", encoding="utf-8") as fh:
    fh.write("// the side panel is counted once (the agent's fix)\n")
subprocess.run(["git", "add", "-A"], check=True)
subprocess.run(["git", "commit", "-qm", "Fix: the side panel is counted once"], check=True)
report = os.path.join(os.environ["ORCH_DIR"], "reports", "work", "pr-340", "r1-fix.md")
os.makedirs(os.path.dirname(report), exist_ok=True)
with open(report, "w", encoding="utf-8") as fh:
    fh.write("# r1 fix\n\nThe side panel is counted once.\n")
text = "Fixed the finding.\ntask %s: fixed\nstatus: DONE" % task
print(json.dumps({"type": "text", "sessionID": "ses_qa",
                  "part": {"type": "text", "text": text}}), flush=True)
'''


def iso(t: float) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(t))


def start_time(pid: int) -> int | None:
    try:
        return int(Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[19])
    except (OSError, IndexError, ValueError):
        return None


def running(pid: int) -> bool:
    """The process exists and is not a zombie (a zombie can act no more)."""
    try:
        return Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[0] \
            not in ("Z", "X")
    except (OSError, IndexError):
        return False


# ---------------------------------------------------------------------------------- the world

class World:
    """The repos, the stubs, the gh world. Built with the environment the test set."""

    def __init__(self, tmp: Path):
        self.tmp = tmp
        self.orch = tmp / "orch"
        self.origin = tmp / "origin.git"
        self.fork = tmp / "fork.git"
        self.repo = tmp / "woodwork"
        self.wt = self.repo / ".worktrees" / "fix-334-cutlist-scope"
        self.ghdir = tmp / "ghstub"
        self.fork_log = tmp / "fork-updates.log"

    # git, for building and inspecting the world (the scripts run their own git)
    def git(self, cwd, *args) -> str:
        p = subprocess.run(["git", *map(str, args)], cwd=str(cwd), capture_output=True,
                           text=True, timeout=60)
        if p.returncode != 0:
            raise AssertionError(f"git {' '.join(map(str, args))} in {cwd}: {p.stderr}")
        return p.stdout.strip()

    def commit(self, repo: Path, files: dict, subject: str) -> str:
        for rel, text in files.items():
            path = repo / rel
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text, encoding="utf-8")
        self.git(repo, "add", "-A")
        self.git(repo, "commit", "-q", "-m", subject)
        return self.git(repo, "rev-parse", "HEAD")

    def build(self) -> None:
        self.git(self.tmp, "init", "-q", "--bare", "-b", "develop", str(self.origin))
        self.git(self.tmp, "init", "-q", "--bare", "-b", "develop", str(self.fork))
        hook = self.fork / "hooks" / "update"
        hook.write_text("#!/bin/sh\n"
                        f"printf '%s %s %s\\n' \"$1\" \"$2\" \"$3\" >> '{self.fork_log}'\n"
                        "exit 0\n", encoding="utf-8")
        hook.chmod(0o755)
        seed = self.tmp / "seed"
        self.git(self.tmp, "init", "-q", "-b", "develop", str(seed))
        self.d0 = self.commit(seed, {
            "README.md": "Woodwork\n", "plugin.json": json.dumps(MANIFEST, indent=2) + "\n",
            "docs/usage.md": "# Usage\n\n## Edit a cabinet\n", "build.py": BUILD_PY,
            "src/lib.rs": "pub fn boards() -> usize {\n    0\n}\n"}, "D0: the base")
        self.git(seed, "remote", "add", "origin", str(self.origin))
        self.git(seed, "push", "-q", "origin", "develop")
        self.git(self.tmp, "clone", "-q", "-b", "develop", str(self.origin), str(self.repo))
        self.git(self.repo, "remote", "add", "fork", str(self.fork))
        self.git(self.repo, "worktree", "add", "-q", "-b", BRANCH, str(self.wt), "origin/develop")
        self.h0 = self.commit(self.wt, {"src/lib.rs": "pub fn boards() -> usize {\n    2\n}\n"},
                              f"{TITLE} (#{ISSUE})")
        self.git(self.wt, "push", "-q", "fork", BRANCH)
        self.updates_at_start = self.fork_updates()
        self._stubs()

    def _stubs(self) -> None:
        (self.tmp / "stubbin").mkdir()
        cargo = self.tmp / "stubbin" / "cargo"
        cargo.write_text("#!/bin/sh\n"
                         f"echo \"$CARGO_TARGET_DIR|$*\" >> '{self.tmp / 'cargo.log'}'\n"
                         "if [ \"$1\" = test ]; then\n"
                         "  echo 'test result: ok. 3 passed; 0 failed'\nfi\n"
                         "exit 0\n", encoding="utf-8")
        cargo.chmod(0o755)
        self.ghdir.mkdir()
        gh = self.ghdir / "gh"
        gh.write_text(f"#!{sys.executable}\n" + GH_STUB, encoding="utf-8")
        gh.chmod(0o755)
        (self.ghdir / "gh-log.jsonl").write_text("", encoding="utf-8")
        agent = self.tmp / "agent"
        agent.write_text(f"#!{sys.executable}\n" + AGENT_STUB, encoding="utf-8")
        agent.chmod(0o755)
        self.agent = agent
        t = time.time()
        self.save_world({
            "repo": UPSTREAM, "owner": OWNER, "fork_git": str(self.fork),
            "origin_git": str(self.origin), "clock": 0, "next_id": 4758959000,
            "issues": [{"number": ISSUE, "title": "Cut list: only Woodwork's own parts",
                        "body": "The cut list lists every body of the design.\n",
                        "labels": [{"name": "bug"}], "comments": 0,
                        "created_at": iso(t - 10 * 86400), "updated_at": iso(t - 10 * 86400)}],
            "pulls": [{"number": PR, "state": "open", "draft": False, "title": TITLE,
                       "body": PR_BODY, "author": OWNER, "head_owner": OWNER,
                       "head_ref": BRANCH, "base": "develop", "mergeable": True,
                       "files": ["src/lib.rs"], "created_at": iso(t - 86400),
                       "updated_at": iso(t - 3600)}],
            "pr_comments": {str(PR): []}, "pr_reviews": {str(PR): []},
            "issue_comments": {str(ISSUE): [], str(PR): []}})

    # the gh world
    def load_world(self) -> dict:
        return json.loads((self.ghdir / "world.json").read_text(encoding="utf-8"))

    def save_world(self, world: dict) -> None:
        (self.ghdir / "world.json").write_text(json.dumps(world, indent=1), encoding="utf-8")

    def gh_log(self) -> list[dict]:
        text = (self.ghdir / "gh-log.jsonl").read_text(encoding="utf-8")
        return [json.loads(line) for line in text.splitlines() if line.strip()]

    def post_finding(self, created_at: float) -> None:
        """CodeRabbit posts one inline finding on PR #340 (a thread's first comment)."""
        world = self.load_world()
        world["pr_comments"][str(PR)].append({
            "id": FINDING_ID, "user": {"login": CODERABBIT}, "body": FINDING_BODY,
            "created_at": iso(created_at), "updated_at": iso(created_at), "path": "src/lib.rs",
            "line": 2, "original_line": 2, "in_reply_to_id": None, "pull_request_review_id": 1,
            "html_url": f"https://github.com/{UPSTREAM}/pull/{PR}#discussion_r{FINDING_ID}"})
        world["clock"] = max(world.get("clock", 0), created_at)
        self.save_world(world)

    # the fork and the worktree
    def fork_head(self) -> str:
        out = self.git(self.tmp, "ls-remote", "--heads", str(self.fork), f"refs/heads/{BRANCH}")
        return out.split()[0] if out else ""

    def fork_updates(self) -> list[str]:
        if not self.fork_log.exists():
            return []
        return [ln for ln in self.fork_log.read_text(encoding="utf-8").splitlines() if ln]

    def parents(self, sha: str) -> list[str]:
        return self.git(self.fork, "rev-list", "--parents", "-n", "1", sha).split()[1:]

    def tree(self, sha: str, repo: Path | None = None) -> str:
        return self.git(repo or self.fork, "rev-parse", f"{sha}^{{tree}}")

    def commit_fix(self) -> str:
        """The human's fix, committed in the worktree (no push: the publisher pushes)."""
        return self.commit(self.wt, {"src/lib.rs": "pub fn boards() -> usize {\n    2\n}\n"
                                                   "// the side panel is counted once\n"},
                           "Fix: the side panel is counted once")

    def external_push(self) -> str:
        """Another writer pushes a commit of its own onto the fork's branch."""
        other = self.tmp / "other"
        self.git(self.tmp, "clone", "-q", "-b", BRANCH, str(self.fork), str(other))
        sha = self.commit(other, {"NOTES.md": "pushed by someone else\n"},
                          "Someone else's commit on our branch")
        self.git(other, "push", "-q", "origin", BRANCH)
        return sha


# ---------------------------------------------------------------------------------- the tests

class FixRound(unittest.TestCase):
    def setUp(self) -> None:
        saved = dict(os.environ)

        def restore():
            os.environ.clear()
            os.environ.update(saved)
        self.addCleanup(restore)
        self._tmp = tempfile.TemporaryDirectory(prefix="qa-fix-round-")
        self.addCleanup(self._tmp.cleanup)
        tmp = Path(self._tmp.name)
        for key in list(os.environ):
            if key in KNOBS or key.startswith("GIT_") or key.startswith("MODEL_"):
                os.environ.pop(key, None)
        (tmp / "orch").mkdir()
        (tmp / "home").mkdir()
        gitconfig = tmp / "gitconfig"
        gitconfig.write_text("[user]\n\tname = QA\n\temail = qa@example.invalid\n"
                             "[init]\n\tdefaultBranch = develop\n", encoding="utf-8")
        os.environ.update(
            ORCH_DIR=str(tmp / "orch"), HOME=str(tmp / "home"),
            PATH=f"{tmp / 'stubbin'}{os.pathsep}{saved.get('PATH', '/usr/bin:/bin')}",
            GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=str(gitconfig), GIT_ALLOW_PROTOCOL="file",
            GIT_TERMINAL_PROMPT="0", GIT_AUTHOR_NAME="QA", GIT_AUTHOR_EMAIL="qa@example.invalid",
            GIT_COMMITTER_NAME="QA", GIT_COMMITTER_EMAIL="qa@example.invalid", TZ="UTC",
            GH_BIN=str(tmp / "ghstub" / "gh"), UPSTREAM_REPO=UPSTREAM, FORK_REPO=FORK_REPO,
            UPSTREAM_REMOTE="origin", FORK_REMOTE="fork", BASE_BRANCH="develop",
            WOODWORK_REPO=str(tmp / "woodwork"), WT_DIR=str(tmp / "woodwork" / ".worktrees"),
            ORCH_JITTER_SEED="7", FETCH_TIMEOUT_S="30", LEASE_HEARTBEAT_S="0.2",
            AGENT_KILL_GRACE_S="1", QA_BUILD_LOG=str(tmp / "build.log"),
            # the ticks stand for the cron's: a lane wrapper started them, so the runner records
            # this environment as the policy (runner.py RN-8)
            ORCH_WRAPPER="pipeline.sh")
        # A test that writes the orchestrator's real state is worse than no test at all.
        self.assertEqual(Path(state.root()).resolve(), (tmp / "orch").resolve(),
                         "ORCH_DIR is not the temp dir: refusing to run")
        self.assertNotIn(str(Path.home() / "Projects"), os.environ["WOODWORK_REPO"])
        self.w = World(tmp)
        self.w.build()
        (tmp / "orch" / "deps.json").write_text("{}\n", encoding="utf-8")
        self.ticks: list[dict] = []
        self.argvs: list[list[str]] = []
        self.spawned: list[tuple[int, int | None]] = []
        self.addCleanup(self._kill_spawned)

    # -- the processes this test's tick spawned ---------------------------------------------
    def _kill_spawned(self) -> None:
        for pid, start in self.spawned:
            if start is not None and start_time(pid) == start and running(pid):
                with contextlib.suppress(ProcessLookupError, PermissionError):
                    os.killpg(pid, signal.SIGKILL)   # it leads its own session (setsid)
            with contextlib.suppress(ChildProcessError, OSError):
                os.waitpid(pid, os.WNOHANG)

    # -- the loop ------------------------------------------------------------------------------
    def tick(self, lane: str, **kw) -> dict:
        """One real tick: the default executor and spawner, recorded on the way (the argv a node
        ran, the pid and start time of every wrapper spawned, so cleanup ends only those)."""
        def executor(argv, env, timeout_s, log_path, on_start):
            self.argvs.append([str(a) for a in argv])
            return runner.run_subprocess(argv, env, timeout_s, log_path, on_start)

        def spawner(argv, env, log_path):
            with warnings.catch_warnings():   # detached by design: its Popen is dropped running
                warnings.simplefilter("ignore", ResourceWarning)
                pid = runner.spawn_detached(argv, env, log_path)
            self.spawned.append((pid, start_time(pid)))
            self.argvs.append([str(a) for a in argv])
            return pid
        kw.setdefault("executor", executor)
        kw.setdefault("spawner", spawner)
        out = runner.tick(lane, **kw)
        self.ticks.append(out)
        return out

    def ran(self, node: str) -> list[list[str]]:
        """The argv of every run of a node's script (bin/<script> and what follows it)."""
        script = {"publish-update": "publish.py", "gate": "gate.py", "gate-e2e": "gate_e2e.py",
                  "reply": "reply.py", "take": "task.py", "done": "task.py",
                  "brief": "brief.py", "fix": "agent_run.py"}[node]
        out = []
        for argv in self.argvs:
            names = [Path(a).name for a in argv[:2]]
            if script in names:
                rest = argv[names.index(script) + 1:]
                if node in ("take", "done") and rest[:1] != [node]:
                    continue
                out.append(rest)
        return out

    def age_snapshot(self, seconds: float = 1200.0) -> None:
        """Time passes for the snapshot only: its fetched_at moves back, so the next observe tick
        reads GitHub again (snapshot_fresh is false) - the real snapshot node, not the test."""
        def older(snap):
            snap = dict(snap)
            snap["fetched_at"] = iso(time.time() - seconds)
            return snap
        state.update("snapshot", older, "test:age-snapshot")

    def observe(self, *, age: bool = True) -> dict:
        if age:
            # QA-I-60: a re-read within the second of the last fetch would keep its version
            # (fetched:<fetched_at>, one-second resolution), and adopt and triage would take the
            # new snapshot as consumed. In production re-reads are >= 14 minutes apart.
            before = (state.read("snapshot") or {}).get("fetched_at") or ""
            while iso(time.time()) <= before:
                time.sleep(0.05)
            self.age_snapshot()
        out = self.tick("observe")
        ran = [(s["accion"], s["node"], s["outcome"]) for s in out["steps"]]
        want = [("run", n, "done") for n in ("snapshot", "adopt", "triage")]
        self.assertEqual(ran[:3], want,
                         f"the observe tick read GitHub, then adopt and triage: {ran}")
        self.assertIn(ran[3:], ([], [("run", "select", "done")]), ran)
        return out

    def drive(self, until, *, limit: int = 12, what: str = "") -> None:
        """Work and heavy ticks, the way the cron lines interleave them, until `until()`."""
        for _ in range(limit):
            if until():
                return
            self.tick("work")
            if until():
                return
            self.tick("heavy")
        if not until():
            self.fail(f"the round did not reach {what or 'its state'} in {limit} work+heavy "
                      f"ticks; the item: {json.dumps(self.rec(), indent=1)[:3000]}\n"
                      f"steps: {self.steps()[-12:]}")

    # -- reading the state ---------------------------------------------------------------------
    def rec(self) -> dict:
        return state.read(f"work/{KEY}") or {}

    def queue(self) -> list:
        return state.read("queue", []) or []

    def task(self, tid: str = TASK) -> dict | None:
        return next((t for t in self.queue() if t.get("id") == tid), None)

    def history(self) -> list[dict]:
        path = Path(os.environ["ORCH_DIR"]) / "history.jsonl"
        return [json.loads(x) for x in path.read_text(encoding="utf-8").splitlines() if x.strip()]

    def steps(self) -> list[tuple]:
        return [(s["accion"], s["node"], s["subject"], s["outcome"])
                for out in self.ticks for s in out["steps"]]

    # -- the shared prologue ------------------------------------------------------------------
    def round_until_fix(self) -> dict:
        """observe (the item, the legacy cutoff) -> CodeRabbit posts -> observe (the task) ->
        a work tick: take, brief, and fix (manual or spawned). Returns that work tick."""
        w = self.w
        self.observe(age=False)
        rec = self.rec()
        self.assertEqual((rec.get("node"), rec.get("pr"), rec.get("branch")),
                         ("waiting", PR, BRANCH), "adopt made the item of our open PR")
        self.assertEqual((rec.get("head"), rec.get("fork_head"), rec.get("fork_expect")),
                         (w.h0, w.h0, w.h0), "adopt measured the worktree and read the fork")
        self.assertEqual(Path(rec["worktree"]).resolve(), w.wt.resolve())
        cutoff = (state.read("marks", {}) or {}).get("triage", {}).get("legacy_before")
        self.assertTrue(cutoff, "the first v2 triage set the legacy cutoff (B6)")
        # the finding comes after the cutoff and after the PR's last push: new, not legacy
        w.post_finding(created_at=time.time() + 1)
        self.observe()
        task = self.task()
        self.assertIsNotNone(task, f"triage queued the finding: {self.queue()}")
        self.assertEqual((task["status"], task["kind"], task["source"], task["pr"],
                          task["legacy"], task["stale"]),
                         ("new", "coderabbit", "inline", PR, False, False))
        out = self.tick("work")
        ran = [(s["accion"], s["node"], s["outcome"]) for s in out["steps"]]
        self.assertEqual(ran[:2], [("run", "take", "advanced"), ("run", "brief", "advanced")],
                         f"the work tick: {ran}")
        rec = self.rec()
        self.assertEqual(rec["round"]["tasks"], [TASK])
        self.assertEqual((rec["round"]["from_head"], rec["round"]["from_fork"]), (w.h0, w.h0))
        self.assertEqual(self.task()["status"], "taken")
        self.assertTrue((Path(os.environ["ORCH_DIR"]) / rec["brief"]["path"]).is_file())
        return out

    def record_manual_fix(self) -> str:
        """The human's half of a manual fix, with a work tick in between (B2). Returns the fix."""
        w = self.w
        rec = self.rec()
        manual = rec["manual"]["fix"]
        self.assertEqual(manual["sha"], w.h0, "the manual task was created on the round's head")
        tid = manual["task"]
        self.assertEqual(self.task(tid)["status"], "new")
        self.assertEqual((rec["parked"]["reason"], rec["parked"]["wake_on"]),
                         ("manual:fix", "result"))
        h1 = w.commit_fix()
        out = self.tick("work")               # B2: the tick re-measures W:head onto the commit
        self.assertEqual(out["steps"], [], "a parked item waits for its result")
        rec = self.rec()
        self.assertEqual(rec["head"], h1, "the tick between the commit and the record "
                                          "re-measured W:head (the B2 trap)")
        self.assertEqual(rec["round"]["from_head"], w.h0)
        report = Path(os.environ["ORCH_DIR"]) / "reports" / "work" / KEY / "r1-fix.md"
        report.parent.mkdir(parents=True, exist_ok=True)
        report.write_text("# r1 fix\n\nThe side panel is counted once.\n", encoding="utf-8")
        p = subprocess.run([sys.executable, str(BIN / "work.py"), "record", KEY, "fix",
                            "--status", "DONE", "--task", f"{TASK}=fixed"],
                           capture_output=True, text=True, timeout=60)
        self.assertEqual(p.returncode, 0, f"work.py record was refused: {p.stdout}{p.stderr}")
        pending = state.read_many(prefixes=("results/",))
        self.assertEqual(len(pending), 1, pending)
        (name, (result, _v)), = pending.items()
        self.assertEqual((result["kind"], result["node"], result["status"], result["head"],
                          result["head_before"], result["progress"], result["task"]),
                         ("manual", "fix", "DONE", h1, w.h0, True, tid))
        self.assertEqual(result["report"], f"reports/work/{KEY}/r1-fix-v{result['visit']}.md")
        return h1

    # -- the assertions every variant shares -------------------------------------------------
    def assert_published_round(self, fix_head: str) -> str:
        """The fork carries ONE commit on the merge-base with the gated tree, the task is done
        with that sha, and the reply is in the finding's thread with its marker."""
        w = self.w
        rec = self.rec()
        fork = w.fork_head()
        mb = w.git(w.repo, "merge-base", fork, "origin/develop")
        fast, e2e = rec["verdicts"]["fast"], rec["verdicts"]["e2e"]
        self.assertEqual(mb, w.d0)
        self.assertEqual(w.parents(fork), [mb], "one commit on the merge-base (the squash)")
        self.assertEqual(w.tree(fork), fast["tree"], "the pushed tree is the gated tree")
        self.assertEqual(w.tree(fork), w.tree(fix_head, w.wt), "the squash kept the fix's tree")
        self.assertEqual((fast["verdict"], fast["sha"]), ("green", fix_head))
        self.assertEqual((e2e["verdict"], e2e["tree"]), ("green", fast["tree"]),
                         "before-publish gated the push the maintainer sees (Q1)")
        self.assertEqual((rec["published"]["mode"], rec["published"]["sha"],
                          rec["published"]["tree"]), ("update", fork, fast["tree"]))
        self.assertEqual((rec["fork_head"], rec["fork_expect"], rec["head"]), (fork, fork, fork))
        self.assertNotEqual(fork, w.h0)
        updates = w.fork_updates()[len(w.updates_at_start):]
        self.assertEqual(updates, [f"refs/heads/{BRANCH} {w.h0} {fork}"],
                         "one push, with the lease the round vouched for (B3)")
        task = self.task()
        self.assertEqual((task["status"], task["done_sha"]), ("done", fork))
        self.assertTrue(task["note"].startswith(f"fixed in {fork[:7]}"), task["note"])
        self.assertIsNotNone(rec["round"]["closed_at"])
        self.assertEqual(rec["round"]["outcomes"][TASK]["outcome"], "fixed")
        self.assertEqual(rec["node"], "waiting")
        # the reply: POSTed to the thread's root, carrying the marker with the published sha
        posts = [e for e in w.gh_log() if e["method"] == "POST"]
        self.assertEqual([e["path"] for e in posts],
                         [f"repos/{UPSTREAM}/pulls/{PR}/comments/{FINDING_ID}/replies"])
        marker = REPLY_MARKER.search(posts[0]["input"]["body"])
        self.assertIsNotNone(marker, posts[0]["input"])
        self.assertEqual(marker.groups(), (TASK, fork))
        self.assertTrue(posts[0]["input"]["body"].startswith(f"Fixed in {fork[:7]}"))
        thread = w.load_world()["pr_comments"][str(PR)]
        reply = thread[-1]
        self.assertEqual((reply["in_reply_to_id"], reply["user"]["login"]), (FINDING_ID, OWNER))
        self.assertEqual(rec["round"]["replies"][TASK]["comment_id"], reply["id"])
        # the one --update named the round's starting fork head and the gated sha (B3, C23)
        runs = self.ran("publish-update")
        self.assertEqual(len(runs), 1, runs)
        self.assert_update_argv(runs[0], fix_head)
        return fork

    def assert_gates(self, fix_head: str) -> None:
        """C7, F39: the gates ran on the item's head with the lane's own target dir, the e2e in a
        heavy tick (one build at a time, F44); cargo got that dir, the build its jobs."""
        orch = Path(os.environ["ORCH_DIR"])
        (gate,), (e2e,) = self.ran("gate"), self.ran("gate-e2e")
        for argv, lane in ((gate, "work"), (e2e, "heavy")):
            opt = {argv[i]: argv[i + 1] for i in range(len(argv) - 1)
                   if argv[i].startswith("--")}
            self.assertEqual((opt["--item"], opt["--expect-sha"], opt["--target-dir"],
                              Path(opt["--worktree"]).resolve()),
                             (KEY, fix_head, str(orch / "targets" / f"lane-{lane}"),
                              self.w.wt.resolve()), argv)
        self.assertIn("--json", gate)
        lanes = [out["lane"] for out in self.ticks for s in out["steps"]
                 if s["node"] == "gate-e2e"]
        self.assertEqual(lanes, ["heavy"])
        cargo = (self.w.tmp / "cargo.log").read_text(encoding="utf-8").splitlines()
        self.assertEqual(sorted(line.split("|")[1].split()[0] for line in cargo),
                         ["clippy", "fmt", "test"], cargo)
        self.assertEqual({line.split("|")[0] for line in cargo},
                         {str(orch / "targets" / "lane-work")}, "CARGO_TARGET_DIR (F39)")
        build = [json.loads(x) for x in (self.w.tmp / "build.log").read_text().splitlines()]
        self.assertEqual(build, [{"CARGO_TARGET_DIR": str(orch / "targets" / "lane-heavy"),
                                  "WOODWORK_TEST_JOBS": "2"}])

    def assert_update_argv(self, argv: list[str], gated: str) -> None:
        opt = {argv[i]: argv[i + 1] for i in range(len(argv) - 1) if argv[i].startswith("--")}
        self.assertIn("--update", argv)
        self.assertEqual((opt["--expect-remote"], opt["--gated-sha"], opt["--branch"],
                          opt["--item"], Path(opt["--worktree"]).resolve()),
                         (self.w.h0, gated, BRANCH, KEY, self.w.wt.resolve()),
                         "--expect-remote is round.from_fork, never the last observation")

    def assert_not_queued_again(self) -> None:
        """The next snapshot carries our reply: triage reads it as the answer of the finding's
        thread (F45, C19, C20) and queues nothing - and the item rests at waiting."""
        self.observe()
        snap = state.read("snapshot")
        self.assertIn(FINDING_ID,
                      [c.get("in_reply_to_id") for c in snap["pr_comments"][str(PR)]],
                      "the snapshot read the reply")
        marks = state.read("marks", {})
        self.assertEqual(marks["triage"]["snapshot"], state.version("snapshot"),
                         "triage consumed that snapshot")
        ours = [t for t in self.queue() if t.get("kind") == "coderabbit"]
        self.assertEqual([(t["id"], t["status"]) for t in ours], [(TASK, "done")])
        self.assertEqual(rules.tasks_ready_for(self.rec(), self.queue()), [])
        out = self.tick("work")
        self.assertEqual(out["steps"], [], "nothing to do: the item rests")
        self.assertEqual(self.rec()["node"], "waiting")

    def assert_one_decide_line_per_action(self) -> None:
        """F74: every step a tick took has its own `decide` line, in order; a tick logs at most
        one decision more - the one it stopped on (nothing eligible, or a run its budget left
        for the next tick)."""
        segments, current = [], []
        for h in self.history():
            if h.get("action") == "decide":
                current.append(h)
            elif h.get("action") == "tick":
                segments.append((h, current))
                current = []
        self.assertEqual(len(segments), len(self.ticks))
        for (line, decided), out in zip(segments, self.ticks):
            self.assertEqual(line["lane"], out["lane"])
            acted = [(s["accion"], s["node"], s["subject"]) for s in out["steps"]]
            logged = [(d.get("accion"), d.get("node"), d.get("subject")) for d in decided]
            self.assertEqual(logged[:len(acted)], acted, f"{out['lane']} tick: {logged}")
            extra = logged[len(acted):]
            self.assertLessEqual(len(extra), 1, f"{out['lane']} tick logged {extra}")
            if out["stopped"] == "nothing-eligible":
                self.assertEqual([e[1] for e in extra], [None])
            elif extra:
                self.assertIn(out["stopped"], ("budget",), extra)

    # -- the tests -----------------------------------------------------------------------------
    def test_a_finding_goes_from_take_to_done_and_the_pr_is_updated(self):
        out = self.round_until_fix()
        self.assertEqual([(s["accion"], s["node"], s["outcome"]) for s in out["steps"]][2:],
                         [("manual", "fix", "manual")],
                         "MODEL_FIX is not set: fix is a human task (D2)")
        fix_head = self.record_manual_fix()
        self.drive(lambda: self.rec().get("node") == "waiting", what="waiting")
        fork = self.assert_published_round(fix_head)
        self.assert_gates(fix_head)
        brief = (Path(os.environ["ORCH_DIR"]) / self.rec()["brief"]["path"]).read_text()
        self.assertIn(FINDING_BODY, brief, "the brief quotes the finding verbatim (F42)")
        self.assertIn(TASK, brief)
        manual = [t for t in self.queue() if t.get("kind") == "manual"]
        self.assertEqual([(t["node"], t["status"]) for t in manual], [("fix", "done")],
                         "the runner closed the manual task when it consumed the result")
        self.assertIsNone(self.rec()["parked"])
        # the round went through every node of the lane, once each (§4.4)
        nodes = [s[1] for s in self.steps() if s[0] in ("run", "manual", "advance", "spawn")
                 and s[2] == KEY]
        self.assertEqual(nodes, ["take", "brief", "fix", "gate", "gate-e2e", "publish-update",
                                 "reply", "done", "waiting"])
        self.assert_not_queued_again()
        self.assertEqual(self.w.fork_head(), fork, "nothing pushed after the round")
        self.assert_one_decide_line_per_action()

    def test_two_publications_in_one_round(self):
        """M-2 (v2.3): one round publishes twice. publish-update pushes P1 (S14: fork_expect =
        P1); before reply, the issue's body changes, so E4 sends the item to ask; the answer
        brings it back E35 -> brief -> fix (a second manual fix) -> gate -> gate-e2e ->
        publish-update, still inside the round. {fork_expect} is always W:fork_expect - the
        round's first push - so the second push names P1 and lands; reply then answers the
        finding once, citing the second publication, and done closes the round with it. (v2.2
        rendered round.from_fork, the head from before the round, and called the loop's own first
        push "another writer" forever: review 2a M-2, route a.)"""
        w = self.w
        self.round_until_fix()
        self.assertIn(str(ISSUE), self.rec().get("issue_bodies") or {},
                      "adopt recorded the body of the issue the PR closes")
        self.record_manual_fix()
        self.drive(lambda: self.rec().get("node") == "publish-update", what="the first push")
        rec = self.rec()
        first = rec["published"]["sha"]
        self.assertEqual((w.fork_head(), rec["fork_expect"], rec["round"]["replies"]),
                         (first, first, {}), "pushed and vouched for, nothing replied yet")
        world = w.load_world()                    # the issue's body moves after publication
        world["issues"][0]["body"] += "\nHidden bodies are not boards either.\n"
        w.save_world(world)
        self.observe()
        self.tick("work")                         # E4 *->ask, before reply
        asks = [t for t in self.queue() if t.get("kind") == "manual" and t.get("node") == "ask"
                and t.get("status") == "new"]
        self.assertEqual(len(asks), 1, f"E4 asked: {self.steps()[-4:]}")
        p = subprocess.run([sys.executable, str(BIN / "work.py"), "answer", KEY, "--text",
                            "the PR answers the new paragraph too, with one more fix"],
                           capture_output=True, text=True, timeout=60)
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.drive(lambda: (self.rec().get("parked") or {}).get("reason") == "manual:fix",
                   what="the second fix of the round")
        self.assertEqual(self.rec()["round"]["n"], 1, "still the same round")
        second_fix = w.commit(w.wt, {"src/lib.rs": "pub fn boards() -> usize {\n    2\n}\n"
                                                   "// the side panel is counted once\n"
                                                   "// hidden bodies are not boards\n"},
                              "Fix: hidden bodies are not boards")
        self.tick("work")                         # B2 again: re-measured before the record
        p = subprocess.run([sys.executable, str(BIN / "work.py"), "record", KEY, "fix",
                            "--status", "DONE", "--task", f"{TASK}=fixed"],
                           capture_output=True, text=True, timeout=60)
        self.assertEqual(p.returncode, 0, f"work.py record was refused: {p.stdout}{p.stderr}")
        self.drive(lambda: (self.rec().get("round") or {}).get("closed_at") is not None,
                   limit=16, what="done")
        rec = self.rec()
        second = rec["published"]["sha"]
        self.assertNotEqual(second, first)
        self.assertEqual((w.fork_head(), rec["fork_expect"]), (second, second))
        self.assertEqual(w.tree(second), w.tree(second_fix, w.wt), "the second gated tree")
        self.assertEqual(w.parents(second), [w.d0], "still one commit on the merge-base")
        expects = [a[a.index("--expect-remote") + 1] for a in self.ran("publish-update")]
        self.assertEqual(expects, [w.h0, first],
                         "each publication named the head the loop last vouched for")
        self.assertEqual(len(w.fork_updates()) - len(w.updates_at_start), 2, w.fork_updates())
        task = self.task()
        self.assertEqual((task["status"], task["done_sha"]), ("done", second))
        posts = [e for e in w.gh_log() if any(str(a).endswith("/replies") for a in e["argv"])]
        self.assertEqual(len(posts), 1, "one reply for the round's one finding")
        self.assertIn(f"sha={second}", json.dumps(posts[0]), "the reply cites the second push")

    def test_an_external_push_mid_round_stops_publication(self):
        self.round_until_fix()
        fix_head = self.record_manual_fix()
        w = self.w
        x = w.external_push()                      # another writer, mid-round
        self.assertEqual(w.fork_head(), x)
        self.observe()                             # adopt observes it; the round vouches for h0
        rec = self.rec()
        self.assertEqual((rec["fork_head"], rec["fork_expect"], rec["round"]["from_fork"]),
                         (x, w.h0, w.h0), "an observation never becomes what the loop vouches for")

        def tried():
            return any(s[1] == "publish-update" for s in self.steps())
        self.drive(tried, what="publish-update")
        step = next(s for out in self.ticks for s in out["steps"]
                    if s["node"] == "publish-update")
        self.assertEqual((step["rc"], step["outcome"]), (6, "backoff"),
                         "another writer is exit 6: a backoff, never an attempt (I6)")
        rec = self.rec()
        self.assertEqual(rec["verdicts"]["fast"]["sha"], fix_head, "the gates ran as usual")
        self.assertEqual(rec["verdicts"]["e2e"]["verdict"], "green")
        self.assertIsNone(rec["published"], "nothing was published")
        self.assertEqual(w.fork_head(), x, "the external commit is still the fork's head")
        self.assertEqual(rec["fork_expect"], w.h0, "no push: fork_expect did not move")
        self.assertNotIn(f"publish-update:{KEY}", state.read("attempts", {}) or {})
        self.assertEqual(state.read("backoff")[f"node:publish-update:{KEY}"]["failures"], 1)
        logs = sorted((Path(os.environ["ORCH_DIR"]) / "logs" / "nodes").rglob(
            f"publish-update-{KEY}-*.log"))
        self.assertTrue(logs)
        self.assertIn("another writer", logs[-1].read_text(encoding="utf-8"))
        self.assert_update_argv(self.ran("publish-update")[0], fix_head)
        lookups = [e for e in w.gh_log() if e["path"] == f"repos/{UPSTREAM}/pulls"]
        # time passes (the runner's clock only): every retry is refused the same way, and at
        # si_6.escalar_tras the item escalates to a human instead of overwriting the fork
        for k in range(1, 10):
            if (self.rec().get("parked") or {}).get("reason") == "escalated:publish-update":
                break
            self.tick("work", clock=lambda k=k: time.time() + 4000.0 * k)
        rec = self.rec()
        self.assertEqual((rec["parked"] or {}).get("reason"), "escalated:publish-update", rec)
        runs = [s for s in self.steps() if s[1] == "publish-update"]
        self.assertEqual(len(runs), 6, "si_6.escalar_tras of publish-update is 6")
        self.assertEqual([s[3] for s in runs], ["backoff"] * 5 + ["escalated"], runs)
        for argv in self.ran("publish-update"):   # every retry still vouches for h0 only
            self.assert_update_argv(argv, fix_head)
        questions = [t for t in self.queue() if t.get("kind") == "question"]
        self.assertEqual([(t["node"], t["subject"], t["status"]) for t in questions],
                         [("publish-update", KEY, "new")])
        self.assertTrue(state.read("backoff")[f"node:publish-update:{KEY}"]["escalated"])
        self.assertEqual(w.fork_head(), x, "the fork was never overwritten")
        self.assertEqual(w.fork_updates()[len(w.updates_at_start):],
                         [f"refs/heads/{BRANCH} {w.h0} {x}"],
                         "the only push is the other writer's")
        self.assertGreaterEqual(len([e for e in w.gh_log()
                                     if e["path"] == f"repos/{UPSTREAM}/pulls"]),
                                len(lookups) + 5)
        self.assertEqual([e for e in w.gh_log() if e["method"] == "POST"], [],
                         "no reply: nothing was published")
        self.assertIsNone(self.rec()["published"])
        self.assertEqual(self.task()["status"], "taken", "the finding stays with the round")
        self.assert_one_decide_line_per_action()

    # QA-I-60: snapshot.py stamps fetched_at to the second. Until spec v2.3 the version was
    # "fetched:<fetched_at>", so a snapshot read again within the second of the last read kept
    # the version adopt and triage had consumed, and its new finding waited for the next
    # snapshot. v2.3: the version is "fetched:<fetched_at>+<16 hex of the bytes' sha256>".
    def test_a_snapshot_read_again_within_its_second_is_triaged_again(self):
        self.observe(age=False)                    # snapshot A, adopt, triage (marks: its version)
        first = state.read("snapshot")
        self.assertEqual(state.read("marks", {})["triage"]["snapshot"], state.version("snapshot"))
        self.assertTrue(state.version("snapshot").startswith("fetched:" + first["fetched_at"] + "+"),
                        "v2.3 (QA-I-60): fetched_at plus a content hash")
        self.w.post_finding(created_at=time.time() + 1)
        p = subprocess.run([sys.executable, str(BIN / "snapshot.py"), "--refresh"],
                           capture_output=True, text=True, timeout=60)
        self.assertEqual(p.returncode, 0, p.stderr)

        def same_second(snap):                     # what a re-read inside second T writes
            return dict(snap, fetched_at=first["fetched_at"])
        state.update("snapshot", same_second, "test:same-second")
        snap = state.read("snapshot")
        self.assertIn(FINDING_ID, [c["id"] for c in snap["pr_comments"][str(PR)]],
                      "the second read carries the finding")
        self.assertNotEqual(snap, first, "the content changed")
        self.tick("observe")
        self.assertIsNotNone(self.task(), "triage read the snapshot that carries the finding")

    def test_the_same_round_runs_automatically_when_model_fix_is_set(self):
        w = self.w
        os.environ.update(MODEL_FIX=MODEL, AGENT_BIN=str(w.agent), QA_TASK_ID=TASK,
                          QA_AGENT_LOG=str(w.tmp / "agent-log.jsonl"))
        out = self.round_until_fix()
        spawn = next(s for s in out["steps"] if s["node"] == "fix")
        self.assertEqual((spawn["accion"], spawn["outcome"]), ("spawn", "spawned"), spawn)
        line = next(h for h in reversed(self.history()) if h.get("action") == "runner:spawn")
        pid, lid = int(line["pid"]), line["lease"]
        self.assertEqual([p for p, _s in self.spawned], [pid], "one wrapper, the one spawned")
        orch = Path(os.environ["ORCH_DIR"])

        def recorded():
            return (orch / "state" / "results" / f"{lid}.json").exists() \
                or (orch / "state" / "archive" / "results" / f"{lid}.json").exists()
        deadline = time.monotonic() + 30
        while not recorded() and time.monotonic() < deadline:
            time.sleep(0.05)
        self.assertTrue(recorded(), (orch / "logs" / "agents" / f"{lid}.log").read_text()
                        if (orch / "logs" / "agents" / f"{lid}.log").exists() else "no log")
        deadline = time.monotonic() + 15
        while running(pid) and time.monotonic() < deadline:
            time.sleep(0.05)
        self.assertFalse(running(pid), "the wrapper exited after its result")
        result = state.read(f"results/{lid}") or state.read(f"archive/results/{lid}")
        agent_head = w.git(w.wt, "rev-parse", "HEAD")
        self.assertEqual((result["kind"], result["status"], result["exit"], result["head"],
                          result["head_before"], result["progress"], result["dirty"],
                          result["model"]),
                         ("agent", "DONE", 0, agent_head, w.h0, True, False, MODEL))
        self.assertEqual(result["tasks"], {TASK: {"outcome": "fixed", "note": ""}})
        self.assertEqual(result["report"], f"reports/work/{KEY}/r1-fix-v{result['visit']}.md")
        self.assertEqual(state.read("slots/1")["state"], "free", "the wrapper released its lease")
        calls = [json.loads(x) for x in (w.tmp / "agent-log.jsonl").read_text().splitlines()]
        self.assertEqual(len(calls), 1, "DONE at the first turn: no nudge (F23)")
        self.assertEqual(Path(calls[0]["cwd"]).resolve(), w.wt.resolve())
        self.assertIn(MODEL, calls[0]["argv"])
        self.drive(lambda: self.rec().get("node") == "waiting", what="waiting")
        self.assert_published_round(agent_head)
        self.assert_gates(agent_head)
        (wrapper,) = self.ran("fix")             # C9: the wrapper's argv, as §6.6 renders it
        opt = {wrapper[i]: wrapper[i + 1] for i in range(len(wrapper) - 1)
               if wrapper[i].startswith("--")}
        orch = Path(os.environ["ORCH_DIR"])
        self.assertEqual((opt["--lease"], opt["--item"], opt["--node"], opt["--visit"],
                          opt["--branch"], opt["--model"], opt["--target-dir"],
                          Path(opt["--prompt"]).resolve()),
                         (lid, KEY, "fix", str(result["visit"]), BRANCH, MODEL,
                          str(orch / "targets" / "slot-1"),
                          (ROOT / "prompts" / "fix.md").resolve()))
        self.assertEqual(Path(opt["--brief"]).resolve(),
                         (orch / self.rec()["brief"]["path"]).resolve())
        rec = self.rec()
        self.assertEqual((rec["results"]["fix"]["kind"], rec["results"]["fix"]["lease"]),
                         ("agent", lid))
        self.assertEqual(rec["round"]["outcomes"][TASK]["by"], "agent")
        self.assertEqual([t for t in self.queue() if t.get("kind") == "manual"], [],
                         "an automatic fix makes no human task")
        self.assert_not_queued_again()
        self.assert_one_decide_line_per_action()


if __name__ == "__main__":
    unittest.main()
