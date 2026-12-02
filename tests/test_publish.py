#!/usr/bin/env python3
"""Tests for the publisher (bin/publish.py), v2: docs/loop-v2.md §7.1 S1-S13 (F01-F07, D1, N12, N15).

Publishing is irreversible, so the publisher is tested against REAL git on synthetic repos, never
against a real remote and never with the real gh:

  origin.git  a bare upstream whose develop (D4) is ahead of the local clone's develop (D0): the
              F01 trap, exactly as on this machine (the local develop 14 commits behind)
  fork.git    a bare fork; its `update` hook logs every ref update a push made, and its
              `pre-receive` hook refuses pushes while a flag file exists (a push that fails)
  wt/         a linked worktree on fix/334-cutlist-scope, created from origin/develop (D4)
  bin/git     a wrapper on the PATH of the publisher that logs every git argv, then runs git
  stub/gh     a gh stub OUTSIDE the PATH (GH_BIN) that logs its argv (and the files passed with
              --body-file / --input) and answers from a JSON table

GIT_ALLOW_PROTOCOL=file makes any non-local transport a hard error, GIT_CONFIG_GLOBAL/NOSYSTEM keep
the machine's git configuration out, and HOME and ORCH_DIR are temp dirs.

The publisher runs as a subprocess (`python3 bin/publish.py ...`), so the [R] scenarios (F01, F03)
can be pointed at the v1 file of c6ce49f unchanged: the stub table also answers v1's shapes
(`gh pr list`, `--jq .body`) so that v1 reaches its defect instead of stopping early.
"""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
PUBLISH = HERE.parent / "bin" / "publish.py"
sys.path.insert(0, str(HERE.parent / "bin"))
import publish  # noqa: E402

UPSTREAM = "TomasDJo/solidcraft-woodwork"
OWNER = "vdirienzo"
BRANCH = "fix/334-cutlist-scope"
TITLE = "Cut list: only Woodwork's own parts are listed as boards"
SUBJECT1 = "Cut list: only Woodwork's own parts are listed as boards (#334)"
SUBJECT2 = "Cut list: the test for a body the user made"
BODY = "Closes #334\n\nNo picture: the cut list is unchanged.\n"
OURS = ["src/cutlist.rs", "tests/cutlist.rs"]

GH_STUB = r'''
import json, sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
argv = sys.argv[1:]
entry = {"argv": argv}
files = {}
for flag in ("--input", "--body-file"):
    if flag in argv and argv.index(flag) + 1 < len(argv):
        path = argv[argv.index(flag) + 1]
        try:
            files[path] = Path(path).read_text(encoding="utf-8")
        except OSError:
            files[path] = None
if files:
    entry["files"] = files
with open(HERE / "gh-log.jsonl", "a", encoding="utf-8") as fh:
    fh.write(json.dumps(entry) + "\n")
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


# --- the gh table ---------------------------------------------------------------------------

def reply(stdout="", rc=0, stderr=""):
    return {"stdout": stdout, "rc": rc, "stderr": stderr}


def pr_row(number=340, sha="0" * 40, draft=False, owner=OWNER, branch=BRANCH, base="develop",
           body=BODY):
    return {"number": number, "state": "open", "draft": draft, "body": body,
            "html_url": f"https://github.com/{UPSTREAM}/pull/{number}",
            "head": {"ref": branch, "sha": sha,
                     "repo": {"owner": {"login": owner},
                              "full_name": f"{owner}/solidcraft-woodwork"}},
            "base": {"ref": base}}


LOOKUP = ["api", "-X", "GET", f"repos/{UPSTREAM}/pulls", "-f", f"head={OWNER}:{BRANCH}",
          "-f", "state=open", "-f", "per_page=100"]


def lookup(*answers):
    """The REST lookup (F02). Each answer is a list of rows, or a reply dict."""
    return {"argv": LOOKUP[:4],
            "replies": [a if isinstance(a, dict) else reply(json.dumps(a)) for a in answers]}


def v1_lookup(rows):
    """v1's `gh pr list --head`: only there so that the v1 file reaches its defect."""
    return {"argv": ["pr", "list"],
            "replies": [reply(json.dumps([{"number": r["number"]} for r in rows]))]}


def create(number=400, *answers):
    return {"argv": ["pr", "create"],
            "replies": list(answers) or [reply(f"https://github.com/{UPSTREAM}/pull/{number}\n")]}


def readback(number, body=BODY, draft=False):
    """The body read back: v1's `--jq .body` shape first (more specific), then v2's JSON."""
    return [{"argv": ["api", f"repos/{UPSTREAM}/pulls/{number}", "--jq", ".body"],
             "replies": [reply(body)]},
            {"argv": ["api", f"repos/{UPSTREAM}/pulls/{number}"],
             "replies": [reply(json.dumps({"number": number, "body": body, "draft": draft}))]}]


def patch(number):
    return {"argv": ["api", "-X", "PATCH", f"repos/{UPSTREAM}/pulls/{number}"],
            "replies": [reply(json.dumps({"number": number}))]}


def ready(number):
    return {"argv": ["pr", "ready", str(number)], "replies": [reply("")]}


def flat(*rules):
    out = []
    for r in rules:
        out.extend(r if isinstance(r, list) else [r])
    return out


# --- the synthetic world ----------------------------------------------------------------------

class World:
    """origin.git (upstream), fork.git, a stale local clone and a worktree on BRANCH."""

    def __init__(self, root: Path, *, published=False, fixes=1, upstream_ahead=0):
        self.root = Path(root)
        self.real_git = shutil.which("git")
        assert self.real_git, "git is needed by these tests"
        (self.root / "home").mkdir()
        (self.root / "orch").mkdir()
        gitconfig = self.root / "gitconfig"
        gitconfig.write_text("[user]\n\tname = Test\n\temail = test@example.invalid\n"
                             "[init]\n\tdefaultBranch = develop\n", encoding="utf-8")
        base_env = {
            "PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HOME": str(self.root / "home"),
            "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": str(gitconfig),
            "GIT_ALLOW_PROTOCOL": "file", "GIT_TERMINAL_PROMPT": "0",
            "GIT_AUTHOR_NAME": "Test", "GIT_AUTHOR_EMAIL": "test@example.invalid",
            "GIT_COMMITTER_NAME": "Test", "GIT_COMMITTER_EMAIL": "test@example.invalid",
            "LC_ALL": "C", "TZ": "UTC",
        }
        self.fixture_env = dict(base_env)
        self._wrapper()
        self._stub()
        self.env = dict(base_env, PATH=f"{self.root / 'bin'}{os.pathsep}{base_env['PATH']}",
                        GH_BIN=str(self.root / "stub" / "gh"), ORCH_DIR=str(self.root / "orch"),
                        UPSTREAM_REPO=UPSTREAM, FORK_REPO=f"{OWNER}/solidcraft-woodwork",
                        UPSTREAM_REMOTE="origin", FORK_REMOTE="fork", BASE_BRANCH="develop")
        self.origin, self.fork = self.root / "origin.git", self.root / "fork.git"
        self.g(self.root, "init", "-q", "--bare", "-b", "develop", str(self.origin))
        self.g(self.root, "init", "-q", "--bare", "-b", "develop", str(self.fork))
        self._fork_hooks()
        seed = self.seed = self.root / "seed"
        self.g(self.root, "init", "-q", "-b", "develop", str(seed))
        self.d0 = self.commit(seed, {"README.md": "Woodwork\n", "src/lib.rs": "pub fn lib() {}\n"},
                              "D0: the base")
        self.g(seed, "remote", "add", "origin", str(self.origin))
        self.g(seed, "push", "-q", "origin", "develop")
        self.local = self.root / "local"
        # The clone is made at D0 and its develop is never updated again: the stale local develop.
        self.g(self.root, "clone", "-q", "-b", "develop", str(self.origin), str(self.local))
        self.g(self.local, "remote", "add", "fork", str(self.fork))
        for path, subject in (("examples/kitchen.sc", "D1: the sample kitchen"),
                              ("docs/banner.png", "D2: the banner"),
                              ("scripts/claim/claim.js", "D3: the claim bot"),
                              ("src/upstream.rs", "D4: an upstream feature")):
            self.d4 = self.commit(seed, {path: subject + "\n"}, subject)
        self.g(seed, "push", "-q", "origin", "develop")
        self.g(self.local, "fetch", "-q", "origin")  # origin/develop = D4, develop stays at D0
        self.wt = self.root / "wt"
        self.g(self.local, "worktree", "add", "-q", "-b", BRANCH, str(self.wt), "origin/develop")
        self.c1 = self.commit(self.wt, {"src/cutlist.rs": "pub fn boards() {}\n"}, SUBJECT1)
        self.c2 = self.commit(self.wt, {"tests/cutlist.rs": "#[test]\nfn t() {}\n"}, SUBJECT2)
        self.p = None
        self.fixes = []
        if published:
            # What the first publication left on the fork: C1+C2 as one commit on D4.
            self.p = self.g(self.wt, "commit-tree", self.rev("HEAD^{tree}"), "-p", self.d4,
                            "-m", SUBJECT1)
            self.g(self.wt, "update-ref", "HEAD", self.p, self.c2)
            self.g(self.wt, "push", "-q", "fork", f"{self.p}:refs/heads/{BRANCH}")
            (self.root / "fork-updates.log").write_text("", encoding="utf-8")
            for i in range(fixes):
                self.fixes.append(self.commit(
                    self.wt, {"src/cutlist.rs": f"pub fn boards() {{ /* fix {i} */ }}\n"},
                    f"Fix: CodeRabbit finding {i}"))
        self.tip = self.d4
        for i in range(upstream_ahead):
            self.tip = self.commit(seed, {f"src/late{i}.rs": "late\n"}, f"D{5 + i}: upstream moves on")
        if upstream_ahead:
            self.g(seed, "push", "-q", "origin", "develop")
        self.body_file = self.root / "body.md"
        self.body_file.write_text(BODY, encoding="utf-8")
        self.gh([])

    # git, for building and inspecting the world (never through the logging wrapper)
    def g(self, cwd, *args) -> str:
        p = subprocess.run([self.real_git, *map(str, args)], cwd=str(cwd), env=self.fixture_env,
                           capture_output=True, text=True, timeout=60)
        if p.returncode != 0:
            raise AssertionError(f"git {' '.join(map(str, args))}: {p.stderr}")
        return p.stdout.strip()

    def rev(self, spec, cwd=None) -> str:
        return self.g(cwd or self.wt, "rev-parse", "--verify", spec)

    def commit(self, repo, files, subject) -> str:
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

    def parents(self, sha, repo=None):
        return self.g(repo or self.fork, "rev-list", "--parents", "-n", "1", sha).split()[1:]

    def tree(self, sha, repo=None) -> str:
        return self.g(repo or self.fork, "rev-parse", f"{sha}^{{tree}}")

    def subject(self, sha, repo=None) -> str:
        return self.g(repo or self.fork, "log", "-1", "--format=%s", sha)

    # the stubs and their logs
    def _wrapper(self):
        bindir = self.root / "bin"
        bindir.mkdir()
        log = self.root / "git-log"
        log.write_text("", encoding="utf-8")
        path = bindir / "git"
        # RACE_FORK_TO=<sha>: a concurrent writer moves the fork's branch right before a push
        # (after the publisher read it at S8), which is exactly what a lease exists for.
        path.write_text("#!/bin/sh\n"
                        "{ for a in \"$@\"; do printf '%s\\037' \"$a\"; done; printf '\\n'; } "
                        f">> '{log}'\n"
                        "if [ \"$1\" = push ] && [ -n \"$RACE_FORK_TO\" ]; then "
                        f"'{self.real_git}' --git-dir='{self.root / 'fork.git'}' update-ref "
                        f"'refs/heads/{BRANCH}' \"$RACE_FORK_TO\"; fi\n"
                        # FAIL_LS_REMOTE_AFTER_PUSH: the push lands, then the fork cannot be read
                        # (QA-I-40); RACE_AFTER_PUSH_TO: another writer moves it right after ours
                        "if [ -n \"$FAIL_LS_REMOTE_AFTER_PUSH\" ] && [ \"$1\" = ls-remote ] && "
                        f"[ -e '{self.root / 'pushed.flag'}' ]; then "
                        "echo 'fatal: the fork cannot be read right now' >&2; exit 128; fi\n"
                        "if [ \"$1\" = push ] && { [ -n \"$FAIL_LS_REMOTE_AFTER_PUSH\" ] || "
                        "[ -n \"$RACE_AFTER_PUSH_TO\" ]; }; then "
                        f"'{self.real_git}' \"$@\"; rc=$?; "
                        f"if [ $rc -eq 0 ]; then : > '{self.root / 'pushed.flag'}'; "
                        "[ -n \"$RACE_AFTER_PUSH_TO\" ] && "
                        f"'{self.real_git}' --git-dir='{self.root / 'fork.git'}' update-ref "
                        f"'refs/heads/{BRANCH}' \"$RACE_AFTER_PUSH_TO\"; fi; exit $rc; fi\n"
                        f"exec '{self.real_git}' \"$@\"\n", encoding="utf-8")
        path.chmod(0o755)

    def _stub(self):
        stub = self.root / "stub"
        stub.mkdir()
        (stub / "gh").write_text(f"#!{sys.executable}\n" + GH_STUB, encoding="utf-8")
        (stub / "gh").chmod(0o755)
        (stub / "gh-log.jsonl").write_text("", encoding="utf-8")

    def _fork_hooks(self):
        hooks = self.fork / "hooks"
        upd = hooks / "update"
        upd.write_text("#!/bin/sh\n"
                       f"printf '%s %s %s\\n' \"$1\" \"$2\" \"$3\" >> '{self.root / 'fork-updates.log'}'\n"
                       "exit 0\n", encoding="utf-8")
        pre = hooks / "pre-receive"
        pre.write_text("#!/bin/sh\n"
                       f"if [ -e '{self.root / 'refuse-pushes'}' ]; then\n"
                       "  echo 'test: this fork refuses pushes right now' >&2; exit 1\nfi\nexit 0\n",
                       encoding="utf-8")
        upd.chmod(0o755)
        pre.chmod(0o755)

    def refuse_pushes(self, on=True):
        flag = self.root / "refuse-pushes"
        if on:
            flag.write_text("", encoding="utf-8")
        elif flag.exists():
            flag.unlink()

    def gh(self, rules):
        stub = self.root / "stub"
        (stub / "gh-table.json").write_text(json.dumps(flat(*rules) if rules else []),
                                            encoding="utf-8")
        counts = stub / "gh-counts.json"
        if counts.exists():
            counts.unlink()

    def gh_log(self):
        text = (self.root / "stub" / "gh-log.jsonl").read_text(encoding="utf-8")
        return [json.loads(line) for line in text.splitlines() if line.strip()]

    def gh_calls(self, *prefix):
        return [e for e in self.gh_log() if e["argv"][:len(prefix)] == list(prefix)]

    def git_log(self):
        text = (self.root / "git-log").read_text(encoding="utf-8")
        return [line.split("\x1f")[:-1] for line in text.splitlines() if line]

    def git_calls(self, sub):
        return [a for a in self.git_log() if a[:1] == [sub]]

    def fork_updates(self):
        p = self.root / "fork-updates.log"
        return [l for l in p.read_text(encoding="utf-8").splitlines() if l] if p.exists() else []

    def clear_logs(self):
        (self.root / "git-log").write_text("", encoding="utf-8")
        (self.root / "stub" / "gh-log.jsonl").write_text("", encoding="utf-8")
        (self.root / "fork-updates.log").write_text("", encoding="utf-8")

    def publish(self, *args, env=None, script=None, timeout=120):
        p = subprocess.run([sys.executable, str(script or PUBLISH), *map(str, args)],
                           cwd=str(self.root), env=dict(self.env, **(env or {})),
                           capture_output=True, text=True, timeout=timeout)
        return p.returncode, p.stdout, p.stderr

    def create_args(self, *extra):
        return ("--worktree", self.wt, "--branch", BRANCH, "--title", TITLE,
                "--body-file", self.body_file, *extra)

    # the work records of the temp ORCH_DIR (written as state.py writes them: canonical JSON)
    def write_item(self, key="pr-340", **fields):
        rec = {"schema": 1, "key": key, "kind": key.split("-")[0], "pr": 340, "issue": 334,
               "issues": [334], "title": TITLE, "branch": BRANCH, "worktree": str(self.wt),
               "created_at": "2026-12-01T15:00:00Z", "created_by": "migrate",
               "pr_known_since": "2026-12-01T15:00:00Z",
               "fork_head": self.p, "fork_head_at": "2026-12-01T15:00:00Z", "fork_expect": self.p,
               "head": self.rev("HEAD"), "head_tree": self.rev("HEAD^{tree}"), "dirty": False,
               "on_branch": True, "measured_at": "2026-12-01T15:00:00Z",
               "node": "publish-update", "visit": 7, "verdicts": {}, "published": None,
               "parked": None, "closed": None}
        rec.update(fields)
        path = self.root / "orch" / "state" / "work" / f"{key}.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(rec, indent=2, sort_keys=True, ensure_ascii=False) + "\n",
                        encoding="utf-8")
        return rec

    def read_item(self, key="pr-340"):
        path = self.root / "orch" / "state" / "work" / f"{key}.json"
        return json.loads(path.read_text(encoding="utf-8")) if path.exists() else None

    def history(self):
        path = self.root / "orch" / "history.jsonl"
        if not path.exists():
            return []
        return [json.loads(l) for l in path.read_text(encoding="utf-8").splitlines() if l.strip()]

    def update_args(self, *extra):
        return ("--update", "--worktree", self.wt, "--branch", BRANCH, *extra)


class PublishTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="ww-publish-")
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)

    def world(self, **kw) -> World:
        return World(self.tmp, **kw)

    def ok(self, result):
        rc, out, err = result
        self.assertEqual(rc, 0, f"exit {rc}\nstdout: {out}\nstderr: {err}")
        return json.loads(out)

    def code(self, result, expected):
        rc, out, err = result
        self.assertEqual(rc, expected, f"exit {rc}\nstdout: {out}\nstderr: {err}")
        return err

    def assert_untouched(self, w, local_head, fork_head):
        self.assertEqual(w.rev("HEAD"), local_head, "the local branch moved")
        self.assertEqual(w.fork_head(), fork_head, "the fork moved")
        self.assertEqual(w.git_calls("push"), [], "a push was attempted")
        self.assertEqual(w.git_calls("commit-tree") + w.git_calls("reset")
                         + w.git_calls("commit"), [], "a squash was attempted")
        self.assertEqual(w.gh_calls("pr", "create") + w.gh_calls("pr", "ready")
                         + w.gh_calls("api", "-X", "PATCH"), [], "GitHub was written")


# --- F01, D1: the git base is the fetched upstream ref ------------------------------------------

class BaseRef(PublishTest):
    def test_the_git_base_is_the_fetched_upstream_ref(self):
        """[R] F01: with a stale local develop the squash base is origin/develop's merge-base."""
        w = self.world()
        w.gh([lookup([]), v1_lookup([]), create(400), readback(400)])
        res = self.ok(w.publish(*w.create_args("--reviewed-sha", w.c2, "--base", "develop",
                                               "--fork-owner", OWNER)))
        head = w.fork_head()
        self.assertEqual(w.parents(head), [w.d4],
                         "the squash must sit on the merge-base with origin/develop (D4), "
                         "never on the local develop (D0)")
        self.assertEqual(w.tree(head), w.tree(w.c2, w.wt), "the squash is the gated tree")
        self.assertEqual(sorted(res["files"]), OURS, "upstream's files are not ours")
        self.assertEqual(res["base_ref"], "origin/develop")
        self.assertEqual(res["base_sha"], w.d4)
        self.assertEqual(res["merge_base"], w.d4)
        self.assertEqual(res["behind"], 0)
        fetches = w.git_calls("fetch")
        self.assertEqual(fetches, [["fetch", "--quiet", "--no-tags", "origin",
                                    "+refs/heads/develop:refs/remotes/origin/develop"]])
        first_lookup = next(i for i, a in enumerate(w.git_log()) if a[:1] == ["fetch"])
        self.assertEqual(first_lookup, 0, "the fetch is the first git command (S1)")

    def test_create_refuses_a_branch_behind_the_fetched_base(self):
        w = self.world(upstream_ahead=2)
        w.gh([lookup([]), v1_lookup([]), create(400), readback(400)])
        local, fork = w.rev("HEAD"), w.fork_head()
        err = self.code(w.publish(*w.create_args()), 1)
        self.assertIn("behind origin/develop", err)
        self.assertIn("rebase", err)
        self.assert_untouched(w, local, fork)
        self.assertEqual(w.rev("refs/remotes/origin/develop"), w.tip, "the base was fetched")

    def test_update_accepts_behind_and_reports_it(self):
        """D1: a fix round squashes on the branch's OWN merge-base, never on the new tip."""
        w = self.world(published=True, upstream_ahead=3)
        w.gh([lookup([pr_row(sha=w.p)])])
        res = self.ok(w.publish(*w.update_args("--expect-remote", w.p)))
        self.assertTrue(res["updated"])
        self.assertEqual(res["behind"], 3)
        self.assertEqual(res["base_sha"], w.tip)
        self.assertEqual(res["merge_base"], w.d4)
        head = w.fork_head()
        self.assertEqual(w.parents(head), [w.d4], "the squash stays on the merge-base")
        self.assertEqual(w.tree(head), w.tree(w.fixes[-1], w.wt))

    def test_a_failed_fetch_is_6(self):
        w = self.world()
        w.g(w.local, "remote", "set-url", "origin", str(self.tmp / "gone.git"))
        w.gh([lookup([]), create(400), readback(400)])
        local, fork = w.rev("HEAD"), w.fork_head()
        err = self.code(w.publish(*w.create_args()), 6)
        self.assertIn("fetch", err)
        self.assert_untouched(w, local, fork)
        self.assertEqual(w.gh_log(), [], "nothing is asked of GitHub when the base is unknown")

    def test_no_fetch_uses_the_last_fetched_ref(self):
        w = self.world(upstream_ahead=1)  # origin moved, the remote-tracking ref did not
        w.gh([lookup([]), create(400), readback(400)])
        res = self.ok(w.publish(*w.create_args("--no-fetch")))
        self.assertEqual(w.git_calls("fetch"), [])
        self.assertEqual(res["base_sha"], w.d4)
        self.assertEqual(res["behind"], 0)


# --- F02: the REST lookup by head.ref and head.repo.owner.login --------------------------------

class Lookup(PublishTest):
    def test_the_open_pr_is_found_by_rest_owner_and_branch(self):
        w = self.world(published=True)
        w.gh([lookup([pr_row(number=340, sha=w.p)])])
        res = self.ok(w.publish(*w.update_args("--expect-remote", w.p)))
        self.assertEqual(res["number"], 340)
        calls = [e["argv"] for e in w.gh_log()]
        self.assertEqual(calls, [LOOKUP], "one REST lookup, and nothing else on GitHub")

    def test_a_row_of_another_owner_is_ignored(self):
        w = self.world(published=True)
        w.gh([lookup([pr_row(number=12, owner="someone-else"),
                      pr_row(number=13, branch="fix/334-cutlist-scope-2")])])
        local, fork = w.rev("HEAD"), w.fork_head()
        err = self.code(w.publish(*w.update_args("--expect-remote", w.p)), 6)
        self.assertIn("no open pull request", err)
        self.assert_untouched(w, local, fork)

    def test_the_owner_login_is_compared_without_case(self):
        w = self.world(published=True)
        w.gh([lookup([pr_row(number=340, sha=w.p, owner="VDiRienzo")])])
        res = self.ok(w.publish(*w.update_args("--expect-remote", w.p)))
        self.assertEqual(res["number"], 340)

    def test_two_matching_prs_is_6(self):
        w = self.world(published=True)
        w.gh([lookup([pr_row(number=340), pr_row(number=341)])])
        local, fork = w.rev("HEAD"), w.fork_head()
        err = self.code(w.publish(*w.update_args("--expect-remote", w.p)), 6)
        self.assertIn("#340", err)
        self.assertIn("#341", err)
        self.assert_untouched(w, local, fork)

    def test_first_refuses_our_draft_into_another_base(self):
        """PG-2 m-base-first: the graph's path, not only --update: nothing is pushed, PATCHed or
        readied for a PR into main when --base is develop."""
        w = self.world(published=True)
        w.gh([lookup([pr_row(number=377, sha=w.p, draft=True, body="Claimed: Closes #334\n",
                             base="main")]), patch(377), readback(377), ready(377)])
        local, fork = w.rev("HEAD"), w.fork_head()
        err = self.code(w.publish("--first", *w.create_args("--expect-remote", w.p)), 6)
        self.assertIn("main", err)
        self.assert_untouched(w, local, fork)

    def test_a_lookup_that_fails_or_is_not_json_is_6(self):
        for answer in (reply("", rc=1, stderr="HTTP 502"), reply("<html>")):
            with self.subTest(answer=answer):
                w = World(Path(tempfile.mkdtemp(dir=self.tmp)), published=True)
                w.gh([lookup(answer)])
                local, fork = w.rev("HEAD"), w.fork_head()
                self.code(w.publish(*w.update_args("--expect-remote", w.p)), 6)
                self.assert_untouched(w, local, fork)

    def test_our_head_on_another_base_is_6(self):
        w = self.world(published=True)
        w.gh([lookup([pr_row(number=340, sha=w.p, base="main")])])
        local, fork = w.rev("HEAD"), w.fork_head()
        err = self.code(w.publish(*w.update_args("--expect-remote", w.p)), 6)
        self.assertIn("main", err)
        self.assert_untouched(w, local, fork)


# --- F03, F06: --update --------------------------------------------------------------------------

class Update(PublishTest):
    def test_update_without_an_open_pr_is_6_before_any_mutation(self):
        """[R] F03: v1 fell through to the create path (the audit's sandbox opened PR #99)."""
        w = self.world(published=True)
        w.gh([lookup([]), v1_lookup([]), create(99), readback(99)])
        local, fork = w.rev("HEAD"), w.fork_head()
        err = self.code(w.publish(*w.update_args("--title", TITLE, "--body-file", w.body_file,
                                                 "--expect-remote", w.p, "--base", "develop",
                                                 "--fork-owner", OWNER)), 6)
        self.assertEqual(w.git_calls("push"), [], "no git push")
        self.assertEqual(w.gh_calls("pr", "create"), [], "no pr create")
        self.assertIn("no open pull request", err)
        self.assert_untouched(w, local, fork)

    def test_update_refuses_a_tree_that_is_not_the_gated_tree(self):
        """F06: the gated sha is the round's fix; a commit landed after the gate."""
        w = self.world(published=True)
        gated = w.fixes[-1]
        w.commit(w.wt, {"src/cutlist.rs": "pub fn boards() { /* after the gate */ }\n"},
                 "Fix: one more, never gated")
        w.gh([lookup([pr_row(sha=w.p)])])
        local, fork = w.rev("HEAD"), w.fork_head()
        err = self.code(w.publish(*w.update_args("--gated-sha", gated, "--expect-remote", w.p)), 1)
        self.assertIn("not the gated tree", err)
        self.assert_untouched(w, local, fork)

    def test_a_fix_round_squashes_on_the_merge_base_and_pushes_with_the_lease(self):
        w = self.world(published=True, fixes=2)
        gated = w.rev("HEAD")
        w.gh([lookup([pr_row(sha=w.p)])])
        res = self.ok(w.publish(*w.update_args("--gated-sha", gated, "--expect-remote", w.p)))
        head = w.fork_head()
        self.assertEqual(res["head"], head)
        self.assertEqual(w.rev("HEAD"), head, "the worktree carries the published commit")
        self.assertEqual(w.parents(head), [w.d4])
        self.assertEqual(w.tree(head), w.tree(gated, w.wt))
        self.assertEqual(w.git_calls("push"),
                         [["push", f"--force-with-lease={BRANCH}:{w.p}", "fork",
                           f"{head}:refs/heads/{BRANCH}"]])
        self.assertEqual(len(w.fork_updates()), 1)
        self.assertEqual(res["mode"], "update")
        self.assertIsNone(res["resumed"])
        self.assertEqual(w.rev("ORIG_HEAD"), gated, "ORIG_HEAD names the pre-squash head")
        self.assertEqual(w.g(w.wt, "status", "--porcelain"), "")

    def test_a_plain_update_needs_no_title_and_no_body(self):
        """N15: --title and --body-file are ignored by a plain --update."""
        w = self.world(published=True)
        w.gh([lookup([pr_row(sha=w.p)])])
        self.ok(w.publish(*w.update_args("--expect-remote", w.p)))

    def test_update_on_a_draft_does_not_ready_it(self):
        w = self.world(published=True)
        w.gh([lookup([pr_row(sha=w.p, draft=True)])])
        res = self.ok(w.publish(*w.update_args("--expect-remote", w.p)))
        self.assertTrue(res["updated"])
        self.assertEqual(w.gh_calls("pr", "ready") + w.gh_calls("api", "-X", "PATCH"), [])


# --- F04 and the body rules -------------------------------------------------------------------

class Body(PublishTest):
    def test_the_body_is_validated_before_the_squash_and_the_push(self):
        w = self.world()
        w.body_file.write_text("No link at all\n", encoding="utf-8")
        w.gh([lookup([]), create(400), readback(400)])
        local, fork = w.rev("HEAD"), w.fork_head()
        err = self.code(w.publish(*w.create_args()), 1)
        self.assertIn("Closes #N", err)
        self.assert_untouched(w, local, fork)
        self.assertEqual(w.gh_log(), [], "the body is refused before GitHub is asked anything")

    def test_the_body_is_validated_before_anything_on_the_graphs_paths(self):
        """PG-2 m-body: F04 on --first and on --update --ready, not only in create mode."""
        for mode in (("--first",), ("--update", "--ready")):
            with self.subTest(mode=mode):
                w = World(Path(tempfile.mkdtemp(dir=self.tmp)), published=True)
                w.body_file.write_text("No link at all\n", encoding="utf-8")
                w.gh([lookup([pr_row(number=377, sha=w.p, draft=True, body="Claimed\n")]),
                      patch(377), readback(377), ready(377)])
                local, fork = w.rev("HEAD"), w.fork_head()
                err = self.code(w.publish(*mode, *w.create_args("--expect-remote", w.p)), 1)
                self.assertIn("Closes #N", err)
                self.assert_untouched(w, local, fork)
                self.assertEqual(w.gh_log(), [], "refused before GitHub is asked anything")

    def test_src_changed_without_a_picture_line_is_refused(self):
        w = self.world()
        w.body_file.write_text("Closes #334\n", encoding="utf-8")
        w.gh([lookup([]), create(400), readback(400)])
        local, fork = w.rev("HEAD"), w.fork_head()
        err = self.code(w.publish(*w.create_args()), 1)
        self.assertIn("No picture", err)
        self.assert_untouched(w, local, fork)

    def test_the_create_argv_is_exact_and_the_body_goes_in_a_file(self):
        w = self.world()
        w.gh([lookup([]), create(400), readback(400)])
        res = self.ok(w.publish(*w.create_args()))
        self.assertTrue(res["published"])
        self.assertEqual(res["number"], 400)
        self.assertEqual(res["url"], f"https://github.com/{UPSTREAM}/pull/400")
        (call,) = w.gh_calls("pr", "create")
        argv = call["argv"]
        path = argv[argv.index("--body-file") + 1]
        self.assertEqual(argv, ["pr", "create", "--repo", UPSTREAM, "--base", "develop",
                                "--head", f"{OWNER}:{BRANCH}", "--title", TITLE,
                                "--body-file", path])
        self.assertEqual(call["files"][path], BODY)
        self.assertFalse(Path(path).exists(), "the temporary body file is removed")
        self.assertEqual([e["argv"] for e in w.gh_log()],
                         [LOOKUP, argv, ["api", f"repos/{UPSTREAM}/pulls/400"]])

    def test_the_body_is_read_back_and_must_match(self):
        w = self.world()
        w.gh([lookup([]), create(400), readback(400, body="Closes #334\n")])
        err = self.code(w.publish(*w.create_args()), 1)
        self.assertIn("read back", err)

    def test_a_draft_claim_is_created_as_a_draft(self):
        w = self.world()
        w.gh([lookup([]), create(400), readback(400, draft=True)])
        self.ok(w.publish(*w.create_args("--draft")))
        (call,) = w.gh_calls("pr", "create")
        self.assertEqual(call["argv"][-1], "--draft")

    def test_a_normal_pull_request_is_not_a_draft(self):
        w = self.world()
        w.gh([lookup([]), create(400), readback(400)])
        self.ok(w.publish(*w.create_args()))
        (call,) = w.gh_calls("pr", "create")
        self.assertNotIn("--draft", call["argv"])

    def test_docs_only_needs_no_picture(self):
        self.assertIsNone(publish.validate_body("Closes #1\n", ["docs/usage.md"]))

    def test_a_picture_is_enough(self):
        self.assertIsNone(publish.validate_body("Closes #1\n\n![shot](docs/images/x.png)\n",
                                                ["src/lib.rs"]))

    def test_an_html_image_is_enough(self):
        self.assertIsNone(publish.validate_body("Closes #1\n<img src='x.png'>\n",
                                                ["plugin.json"]))

    def test_no_issue_line_is_accepted(self):
        self.assertIsNone(publish.validate_body("No issue: housekeeping\nNo picture: x\n",
                                                ["src/lib.rs"]))

    def test_part_of_and_refs_are_accepted(self):
        for line in ("Part of #261", "Refs #332", "Fixes #306"):
            self.assertIsNone(publish.validate_body(line + "\nNo picture: x\n", ["src/lib.rs"]))


# --- F05: crash windows converge ---------------------------------------------------------------

class Converge(PublishTest):
    def test_rerun_after_the_squash_resumes(self):
        """The push failed after the squash: the re-run pushes the squash it finds, once."""
        w = self.world(published=True, fixes=2)
        gated = w.rev("HEAD")
        w.gh([lookup([pr_row(sha=w.p)])])
        w.refuse_pushes()
        self.code(w.publish(*w.update_args("--gated-sha", gated, "--expect-remote", w.p)), 1)
        squashed = w.rev("HEAD")
        self.assertEqual(w.parents(squashed, w.wt), [w.d4], "the first run squashed")
        self.assertEqual(w.fork_head(), w.p, "and did not push")
        w.refuse_pushes(False)
        w.clear_logs()
        res = self.ok(w.publish(*w.update_args("--gated-sha", gated, "--expect-remote", w.p)))
        self.assertEqual(res["resumed"], "squashed")
        self.assertEqual(w.fork_head(), squashed, "the squash found is the one pushed")
        self.assertEqual(w.git_calls("commit-tree"), [], "no second squash")
        self.assertEqual(len(w.fork_updates()), 1)

    def test_a_kill_after_the_squash_resumes_squashed(self):
        """M12: killed right after the compare-and-swap, before the push."""
        w = self.world(published=True, fixes=2)
        gated = w.rev("HEAD")
        # What S11 does, and nothing after it: the process dies before S12.
        s1 = w.g(w.wt, "commit-tree", w.rev("HEAD^{tree}"), "-p", w.d4, "-m", SUBJECT1)
        w.g(w.wt, "update-ref", f"refs/heads/{BRANCH}", s1, gated)
        w.gh([lookup([pr_row(sha=w.p)])])
        res = self.ok(w.publish(*w.update_args("--gated-sha", gated, "--expect-remote", w.p)))
        self.assertEqual(res["resumed"], "squashed")
        self.assertEqual(w.fork_head(), s1)
        self.assertEqual(w.git_calls("commit-tree"), [])

    def test_a_kill_between_commit_tree_and_update_ref_squashes_once_more(self):
        """M12: the dangling commit changes nothing; the branch was never half moved."""
        w = self.world(published=True, fixes=2)
        gated = w.rev("HEAD")
        w.g(w.wt, "commit-tree", w.rev("HEAD^{tree}"), "-p", w.d4, "-m", SUBJECT1)  # then killed
        self.assertEqual(w.rev("HEAD"), gated)
        self.assertEqual(w.g(w.wt, "status", "--porcelain", "--untracked-files=normal"), "")
        w.gh([lookup([pr_row(sha=w.p)])])
        res = self.ok(w.publish(*w.update_args("--gated-sha", gated, "--expect-remote", w.p)))
        head = w.fork_head()
        self.assertEqual(w.parents(head), [w.d4])
        self.assertEqual(w.tree(head), w.tree(gated, w.wt))
        self.assertEqual(res["head"], head)

    def test_the_squash_is_a_compare_and_swap_without_reset_or_add(self):
        """M12: commit-tree + update-ref; an untracked file can never enter the commit."""
        w = self.world(published=True, fixes=2)
        gated = w.rev("HEAD")
        w.gh([lookup([pr_row(sha=w.p)])])
        self.ok(w.publish(*w.update_args("--gated-sha", gated, "--expect-remote", w.p)))
        head = w.rev("HEAD")
        self.assertEqual(w.git_calls("reset") + w.git_calls("add") + w.git_calls("commit"), [])
        (swap,) = [a for a in w.git_calls("update-ref") if f"refs/heads/{BRANCH}" in a]
        self.assertEqual(swap[-3:], [f"refs/heads/{BRANCH}", head, gated])
        self.assertEqual(w.g(w.wt, "status", "--porcelain", "--untracked-files=normal"), "")

    def test_rerun_after_the_push_goes_to_the_pr_step(self):
        """create mode: the push landed, `gh pr create` failed; the re-run creates, no 2nd push."""
        w = self.world()
        w.gh([lookup([]), create(400, reply("", rc=1, stderr="HTTP 502: try again")),
              readback(400)])
        self.code(w.publish(*w.create_args("--gated-sha", w.c2)), 1)
        pushed = w.fork_head()
        self.assertEqual(w.parents(pushed), [w.d4])
        w.gh([lookup([]), create(400), readback(400)])
        w.clear_logs()
        res = self.ok(w.publish(*w.create_args("--gated-sha", w.c2)))
        self.assertEqual(res["resumed"], "pushed")
        self.assertEqual(res["number"], 400)
        self.assertEqual(w.fork_head(), pushed)
        self.assertEqual(w.git_calls("push"), [], "no second push")
        self.assertEqual(len(w.gh_calls("pr", "create")), 1)

    def test_rerun_after_the_push_in_update_mode_is_done_without_a_push(self):
        """--expect-remote still names the round's start: the fork's new head is ours (S10)."""
        w = self.world(published=True)
        gated = w.rev("HEAD")
        w.gh([lookup([pr_row(sha=w.p)])])
        self.ok(w.publish(*w.update_args("--gated-sha", gated, "--expect-remote", w.p)))
        pushed = w.fork_head()
        w.clear_logs()
        res = self.ok(w.publish(*w.update_args("--gated-sha", gated, "--expect-remote", w.p)))
        self.assertEqual(res["resumed"], "pushed")
        self.assertEqual(res["head"], pushed)
        self.assertEqual(w.git_calls("push"), [])
        self.assertEqual(w.fork_updates(), [])

    def test_already_exists_is_looked_up_and_is_0(self):
        w = self.world()
        w.gh([lookup([], [pr_row(number=401)]),
              create(400, reply("", rc=1, stderr=f'a pull request for branch "{OWNER}:{BRANCH}" '
                                                 'into branch "develop" already exists:\n'
                                                 f'https://github.com/{UPSTREAM}/pull/401\n')),
              readback(401)])
        res = self.ok(w.publish(*w.create_args()))
        self.assertEqual(res["number"], 401)
        self.assertEqual(res["resumed"], "created")
        self.assertEqual(len(w.gh_calls(*LOOKUP[:4])), 2, "looked up again after the create")

    def test_an_abbreviated_expect_remote_matches_the_full_sha(self):
        """N15: v1 compared an abbreviated --expect-remote with ls-remote's 40 hex: never equal.
        The prefix matches, and the lease names the full sha (git cannot parse a short one)."""
        w = self.world(published=True)
        w.gh([lookup([pr_row(sha=w.p)])])
        self.ok(w.publish(*w.update_args("--expect-remote", w.p[:7])))
        (push,) = w.git_calls("push")
        self.assertEqual(push[1], f"--force-with-lease={BRANCH}:{w.p}")

    def test_a_push_by_another_writer_after_the_round_started_is_6(self):
        """B3: the fork carries H; --expect-remote names the round's starting sha."""
        w = self.world(published=True)
        h = w.g(w.wt, "commit-tree", w.rev("HEAD^{tree}"), "-p", w.p, "-m", "another writer")
        w.g(w.wt, "push", "-q", "fork", f"{h}:refs/heads/{BRANCH}")
        w.gh([lookup([pr_row(sha=h)])])
        w.clear_logs()
        local = w.rev("HEAD")
        err = self.code(w.publish(*w.update_args("--expect-remote", w.p)), 6)
        self.assertIn("another writer", err)
        self.assertEqual(w.git_calls("push"), [], "no push")
        self.assert_untouched(w, local, h)

    def test_a_lease_the_fork_no_longer_holds_is_6(self):
        """The fork moves between the read (S8) and the push (S12): the lease refuses it."""
        w = self.world(published=True)
        gated = w.rev("HEAD")
        w.gh([lookup([pr_row(sha=w.p)])])
        err = self.code(w.publish(*w.update_args("--gated-sha", gated, "--expect-remote", w.p),
                                  env={"RACE_FORK_TO": w.d4}), 6)
        self.assertIn("lease", err)
        self.assertEqual(w.fork_head(), w.d4, "the other writer's push stands")
        self.assertEqual(w.fork_updates(), [])

    def test_create_without_an_expected_head_never_overwrites_a_commit_it_never_had(self):
        """Safer than a lease on a freshly read value: the fork's head must be accounted for."""
        w = self.world()
        foreign = w.commit(w.seed, {"src/foreign.rs": "x\n"}, "foreign")
        w.g(w.seed, "push", "-q", "--force", str(w.fork), f"{foreign}:refs/heads/{BRANCH}")
        w.gh([lookup([]), create(400), readback(400)])
        w.clear_logs()
        local = w.rev("HEAD")
        err = self.code(w.publish("--first", *w.create_args()), 6)
        self.assertIn("--expect-remote", err)
        self.assert_untouched(w, local, foreign)

    def test_create_replaces_its_own_earlier_push(self):
        """The implementer pushed C1; publishing squashes C1+C2 over it (an ancestor of HEAD)."""
        w = self.world()
        w.g(w.wt, "push", "-q", "fork", f"{w.c1}:refs/heads/{BRANCH}")
        w.gh([lookup([]), create(400), readback(400)])
        self.ok(w.publish("--first", *w.create_args("--gated-sha", w.c2)))
        head = w.fork_head()
        self.assertEqual(w.parents(head), [w.d4])
        self.assertIn([f"--force-with-lease={BRANCH}:{w.c1}"],
                      [a[1:2] for a in w.git_calls("push")])

    def test_a_fork_at_an_ungated_head_is_not_a_push_that_happened(self):
        """PG-2 m-head: C3 was committed after the gate (C2) and pushed. F == HEAD proves nothing:
        the fork's tree is not the gated tree, so nothing is created on top of it."""
        w = self.world()
        c3 = w.commit(w.wt, {"src/cutlist.rs": "pub fn boards() { /* never gated */ }\n"},
                      "after the gate")
        w.g(w.wt, "push", "-q", "fork", f"{c3}:refs/heads/{BRANCH}")
        w.gh([lookup([]), create(400), readback(400)])
        w.clear_logs()
        err = self.code(w.publish("--first", *w.create_args("--gated-sha", w.c2)), 1)
        self.assertIn("not the gated tree", err)
        self.assert_untouched(w, c3, c3)

    def test_an_expect_remote_of_nothing_never_replaces_a_foreign_commit(self):
        """PG-2 m-empty: --expect-remote '' means "the branch must be absent"."""
        w = self.world()
        foreign = w.commit(w.seed, {"src/foreign.rs": "x\n"}, "someone else's work")
        w.g(w.seed, "push", "-q", "--force", str(w.fork), f"{foreign}:refs/heads/{BRANCH}")
        w.gh([lookup([]), create(400), readback(400)])
        w.clear_logs()
        local = w.rev("HEAD")
        err = self.code(w.publish("--first", *w.create_args("--gated-sha", w.c2,
                                                            "--expect-remote", "")), 6)
        self.assertIn("another writer", err)
        self.assert_untouched(w, local, foreign)

    def test_a_first_rerun_after_a_refused_push_replaces_the_implementers_push(self):
        """PG-2 m-orig: run 1 squashed (ORIG_HEAD = C2) and the fork refused the push; the fork
        still holds the implementer's C1, an ancestor of ORIG_HEAD only. The re-run leases C1."""
        w = self.world()
        w.g(w.wt, "push", "-q", "fork", f"{w.c1}:refs/heads/{BRANCH}")
        w.gh([lookup([]), create(400), readback(400)])
        w.refuse_pushes()
        self.code(w.publish("--first", *w.create_args("--gated-sha", w.c2)), 1)
        self.assertEqual((w.rev("ORIG_HEAD"), w.fork_head()), (w.c2, w.c1))
        w.refuse_pushes(False)
        w.gh([lookup([]), create(400), readback(400)])
        w.clear_logs()
        res = self.ok(w.publish("--first", *w.create_args("--gated-sha", w.c2)))
        self.assertEqual(res["resumed"], "squashed")
        self.assertEqual([a[1] for a in w.git_calls("push")],
                         [f"--force-with-lease={BRANCH}:{w.c1}"])
        self.assertEqual(w.parents(w.fork_head()), [w.d4])

    def test_the_push_failures_are_classified(self):
        self.assertEqual(publish.classify_push(1, "", " ! [rejected]  x -> fix (stale info)\n"), 6)
        self.assertEqual(publish.classify_push(1, "", " ! [remote rejected] x -> y (hook)\n"), 1)
        self.assertEqual(publish.classify_push(124, "", "timed out"), 6)
        self.assertEqual(publish.classify_push(128, "", "fatal: unable to access"), 1)


class Safety(PublishTest):
    def test_a_worktree_on_another_branch_is_refused(self):
        """M11: S2 checks `git symbolic-ref --short HEAD` == --branch before any mutation."""
        w = self.world()
        w.g(w.wt, "checkout", "-q", "-b", "fix/999-something-else")
        w.gh([lookup([]), create(400), readback(400)])
        local, fork = w.rev("HEAD"), w.fork_head()
        err = self.code(w.publish(*w.create_args()), 1)
        self.assertIn("fix/999-something-else", err)
        self.assert_untouched(w, local, fork)
        self.assertEqual(w.gh_log(), [])

    def test_a_detached_worktree_is_refused(self):
        w = self.world()
        w.g(w.wt, "checkout", "-q", "--detach")
        local, fork = w.rev("HEAD"), w.fork_head()
        err = self.code(w.publish(*w.create_args()), 1)
        self.assertIn(BRANCH, err)
        self.assert_untouched(w, local, fork)

    def test_a_fork_branch_whose_name_ends_like_ours_is_not_our_head(self):
        """`git ls-remote fork <branch>` also matches refs/heads/a/<branch> (and v1 took the
        first line): the full ref is asked and matched exactly."""
        w = self.world(published=True)
        w.g(w.wt, "push", "-q", "fork", f"{w.d4}:refs/heads/a/{BRANCH}")
        w.gh([lookup([pr_row(sha=w.p)])])
        res = self.ok(w.publish(*w.update_args("--expect-remote", w.p)))
        self.assertEqual(res["fork_head_before"], w.p)

    def test_the_push_sends_the_verified_sha_not_whatever_head_is(self):
        w = self.world()
        w.gh([lookup([]), create(400), readback(400)])
        self.ok(w.publish(*w.create_args()))
        (push,) = w.git_calls("push")
        self.assertRegex(push[-1], r"^[0-9a-f]{40}:refs/heads/" + BRANCH + "$")


# --- F07: the fork owner -----------------------------------------------------------------------

class Defaults(PublishTest):
    def test_fork_owner_comes_from_fork_repo(self):
        w = self.world()
        w.gh([{"argv": ["api", "-X", "GET", f"repos/{UPSTREAM}/pulls", "-f",
                        f"head=someone:{BRANCH}"], "replies": [reply("[]")]},
              create(400), readback(400)])
        self.ok(w.publish(*w.create_args(), env={"FORK_REPO": "someone/solidcraft-woodwork"}))
        (lk,) = w.gh_calls("api", "-X", "GET")
        self.assertIn(f"head=someone:{BRANCH}", lk["argv"])
        (call,) = w.gh_calls("pr", "create")
        self.assertEqual(call["argv"][call["argv"].index("--head") + 1], f"someone:{BRANCH}")

    def test_the_fork_owner_flag_wins(self):
        w = self.world()
        w.gh([lookup([]), create(400), readback(400)])
        self.ok(w.publish(*w.create_args("--fork-owner", OWNER),
                          env={"FORK_REPO": "someone/solidcraft-woodwork"}))
        self.assertEqual(len(w.gh_calls(*LOOKUP)), 1)


# --- N12 and the squash ------------------------------------------------------------------------

class Squash(PublishTest):
    def test_the_message_is_the_oldest_commit_subject(self):
        """N12: a fix round must not rename the PR's commit after its last fix."""
        w = self.world(published=True, fixes=2)
        w.gh([lookup([pr_row(sha=w.p)])])
        self.ok(w.publish(*w.update_args("--expect-remote", w.p)))
        self.assertEqual(w.subject(w.fork_head()), SUBJECT1)

    def test_the_message_flag_wins(self):
        w = self.world()
        w.gh([lookup([]), create(400), readback(400)])
        self.ok(w.publish(*w.create_args("--message", "Cut list: a better subject (#334)")))
        self.assertEqual(w.subject(w.fork_head()), "Cut list: a better subject (#334)")

    def test_a_single_commit_on_the_merge_base_is_not_squashed(self):
        w = self.world()
        one = w.g(w.wt, "commit-tree", w.rev("HEAD^{tree}"), "-p", w.d4, "-m", SUBJECT1)
        w.g(w.wt, "update-ref", f"refs/heads/{BRANCH}", one, w.c2)
        w.gh([lookup([]), create(400), readback(400)])
        res = self.ok(w.publish(*w.create_args()))
        self.assertEqual(w.git_calls("commit-tree"), [])
        self.assertEqual(w.fork_head(), one)
        self.assertEqual(res["head"], one)
        self.assertIsNone(res["resumed"], "nothing was resumed: the branch was one commit")
        self.assertEqual(w.git_calls("push"),
                         [["push", f"--force-with-lease={BRANCH}:", "fork",
                           f"{one}:refs/heads/{BRANCH}"]])

    def test_two_commits_become_one_with_the_gated_tree(self):
        w = self.world()
        w.gh([lookup([]), create(400), readback(400)])
        self.ok(w.publish(*w.create_args("--gated-sha", w.c2)))
        head = w.fork_head()
        self.assertEqual(w.parents(head), [w.d4])
        self.assertEqual(w.tree(head), w.tree(w.c2, w.wt))
        self.assertEqual(w.subject(head), SUBJECT1)
        self.assertEqual(w.git_calls("push"),
                         [["push", f"--force-with-lease={BRANCH}:", "fork",
                           f"{head}:refs/heads/{BRANCH}"]])


# --- --first and --update --ready ---------------------------------------------------------------

class Modes(PublishTest):
    def test_first_without_a_pr_creates_a_ready_pr(self):
        w = self.world()
        w.gh([lookup([]), create(400), readback(400)])
        res = self.ok(w.publish("--first", *w.create_args("--gated-sha", w.c2)))
        self.assertEqual(res["mode"], "create")
        self.assertTrue(res["published"])
        (call,) = w.gh_calls("pr", "create")
        self.assertNotIn("--draft", call["argv"])

    def test_first_with_a_draft_patches_the_body_and_readies_it(self):
        w = self.world(published=True)
        w.gh([lookup([pr_row(number=377, sha=w.p, draft=True, body="Claimed: Closes #334\n")]),
              patch(377), readback(377), ready(377)])
        res = self.ok(w.publish("--first", *w.create_args("--expect-remote", w.p)))
        self.assertEqual(res["mode"], "ready")
        self.assertEqual(res["number"], 377)
        (pt,) = w.gh_calls("api", "-X", "PATCH")
        path = pt["argv"][-1]
        self.assertEqual(pt["argv"], ["api", "-X", "PATCH", f"repos/{UPSTREAM}/pulls/377",
                                      "--input", path])
        self.assertEqual(json.loads(pt["files"][path]), {"body": BODY})
        self.assertEqual([e["argv"] for e in w.gh_calls("pr", "ready")],
                         [["pr", "ready", "377", "--repo", UPSTREAM]])
        order = [e["argv"][:3] for e in w.gh_log()]
        self.assertEqual(order, [LOOKUP[:3], ["api", "-X", "PATCH"],
                                 ["api", f"repos/{UPSTREAM}/pulls/377"], ["pr", "ready", "377"]])
        self.assertEqual(w.gh_calls("pr", "create"), [])
        self.assertEqual(w.parents(w.fork_head()), [w.d4])

    def test_first_with_a_ready_pr_converges_as_an_update(self):
        """A crash after `gh pr create`: the re-run finds the ready PR and creates nothing."""
        w = self.world()
        w.gh([lookup([]), create(400), readback(400)])
        self.ok(w.publish("--first", *w.create_args("--gated-sha", w.c2)))
        pushed = w.fork_head()
        w.gh([lookup([pr_row(number=400, sha=pushed)])])
        w.clear_logs()
        res = self.ok(w.publish("--first", *w.create_args("--gated-sha", w.c2)))
        self.assertEqual(res["number"], 400)
        self.assertEqual(res["mode"], "ready", "Minor 8: converged onto our ready PR")
        self.assertEqual(res["resumed"], "readied")
        self.assertEqual(w.gh_calls("pr", "create") + w.gh_calls("api", "-X", "PATCH"), [])
        self.assertEqual(w.git_calls("push"), [])

    def test_first_refuses_a_branch_behind_its_base(self):
        w = self.world(upstream_ahead=1)
        w.gh([lookup([]), create(400), readback(400)])
        local, fork = w.rev("HEAD"), w.fork_head()
        err = self.code(w.publish("--first", *w.create_args()), 1)
        self.assertIn("behind", err)
        self.assert_untouched(w, local, fork)

    def test_first_converges_on_a_published_pr_even_when_the_base_moved(self):
        """The create happened (then a crash); upstream moved before the re-run. Refusing it as
        'behind' would strand a publication that already exists: it converges instead."""
        w = self.world()
        w.gh([lookup([]), create(400), readback(400)])
        self.ok(w.publish("--first", *w.create_args("--gated-sha", w.c2)))
        pushed = w.fork_head()
        w.commit(w.seed, {"src/late.rs": "late\n"}, "D5: upstream moves on")
        w.g(w.seed, "push", "-q", "origin", "develop")
        w.gh([lookup([pr_row(number=400, sha=pushed)])])
        w.clear_logs()
        res = self.ok(w.publish("--first", *w.create_args("--gated-sha", w.c2)))
        self.assertEqual(res["behind"], 1)
        self.assertEqual(res["resumed"], "readied")
        self.assertEqual(w.git_calls("push") + [e["argv"] for e in w.gh_calls("pr")], [])

    def test_first_refuses_to_ready_a_draft_behind_its_base(self):
        w = self.world(published=True, upstream_ahead=1)
        w.gh([lookup([pr_row(number=377, sha=w.p, draft=True, body="Claimed\n")]),
              patch(377), readback(377), ready(377)])
        local, fork = w.rev("HEAD"), w.fork_head()
        err = self.code(w.publish("--first", *w.create_args("--expect-remote", w.p)), 1)
        self.assertIn("behind", err)
        self.assert_untouched(w, local, fork)

    def test_a_body_that_does_not_read_back_stops_before_ready(self):
        """PG-2 m-readback: the PATCH "succeeded" but GitHub still has the claim's body: the PR
        is not marked ready (a visible PR with the wrong body is permanent for the maintainer)."""
        w = self.world(published=True)
        claim = "Claimed: Closes #334\n"
        w.gh([lookup([pr_row(number=377, sha=w.p, draft=True, body=claim)]), patch(377),
              readback(377, body=claim, draft=True), ready(377)])
        err = self.code(w.publish("--first", *w.create_args("--expect-remote", w.p)), 1)
        self.assertIn("read back", err)
        self.assertEqual(len(w.gh_calls("api", "-X", "PATCH")), 1)
        self.assertEqual(w.gh_calls("pr", "ready"), [], "never readied with the wrong body")

    def test_first_on_a_ready_pr_with_another_body_is_1_without_a_patch(self):
        """Round-2 note 8 (the coordinator's ruling): a visible PR's body is never edited by the
        loop. Our ready PR with another body than the reviewed one is a human's call: exit 1
        before anything moves, no PATCH, and only what is true is recorded (not `published`:
        the runner must not advance)."""
        claim = "Claimed: Closes #334\n"
        for mode in (("--first",), ("--update", "--ready")):
            with self.subTest(mode=mode):
                w = World(Path(tempfile.mkdtemp(dir=self.tmp)), published=True)
                w.write_item(pr=None, pr_known_since=None)
                w.gh([lookup([pr_row(number=340, sha=w.p, body=claim)]), patch(340),
                      readback(340, body=claim), ready(340)])
                local, fork = w.rev("HEAD"), w.fork_head()
                err = self.code(w.publish(*mode, *w.create_args(
                    "--item", "pr-340", "--gated-sha", local, "--expect-remote", w.p)), 1)
                self.assertIn("the open PR's body is not the reviewed body", err)
                self.assert_untouched(w, local, fork)
                rec = w.read_item()
                self.assertIsNone(rec["published"])
                self.assertEqual((rec["pr"], rec["fork_expect"]), (340, w.p))

    def test_a_converged_ready_pr_with_another_body_records_the_forks_commit(self):
        """The crash-after-create case, then a human edited the body: the fork already carries
        our publication (P = F is recorded), the body is still a human's call (exit 1)."""
        w = self.world()
        w.gh([lookup([]), create(400), readback(400)])
        self.ok(w.publish("--first", *w.create_args("--gated-sha", w.c2)))
        pushed = w.fork_head()
        w.write_item("issue-334", kind="issue", pr=None, pr_known_since=None, fork_head=None,
                     fork_head_at=None, fork_expect=None, node="publish")
        w.gh([lookup([pr_row(number=400, sha=pushed, body="Closes #334\nEdited by hand.\n")])])
        w.clear_logs()
        self.code(w.publish("--first", *w.create_args("--item", "issue-334", "--gated-sha",
                                                      w.c2)), 1)
        rec = w.read_item("issue-334")
        self.assertEqual((rec["pr"], rec["fork_expect"], rec["published"]), (400, pushed, None))
        self.assertEqual(w.git_calls("push") + w.gh_calls("api", "-X", "PATCH"), [])

    def test_update_ready_takes_the_draft_path(self):
        w = self.world(published=True)
        w.gh([lookup([pr_row(number=377, sha=w.p, draft=True, body="Claimed\n")]),
              patch(377), readback(377), ready(377)])
        res = self.ok(w.publish(*w.update_args("--ready", "--title", TITLE, "--body-file",
                                               w.body_file, "--expect-remote", w.p)))
        self.assertEqual(res["mode"], "ready")
        self.assertEqual(len(w.gh_calls("pr", "ready")), 1)

    def test_update_ready_without_a_pr_is_6(self):
        w = self.world(published=True)
        w.gh([lookup([])])
        local, fork = w.rev("HEAD"), w.fork_head()
        self.code(w.publish(*w.update_args("--ready", "--title", TITLE, "--body-file",
                                           w.body_file, "--expect-remote", w.p)), 6)
        self.assert_untouched(w, local, fork)

    def test_a_ready_that_fails_is_6_after_the_body(self):
        w = self.world(published=True)
        w.gh([lookup([pr_row(number=377, sha=w.p, draft=True, body="Claimed\n")]),
              patch(377), readback(377),
              {"argv": ["pr", "ready"], "replies": [reply("", rc=1, stderr="GraphQL: boom")]}])
        self.code(w.publish("--first", *w.create_args("--expect-remote", w.p)), 6)


# --- the v1 preconditions, still true ----------------------------------------------------------

class Preconditions(PublishTest):
    def test_a_dirty_tree_stops_before_anything(self):
        w = self.world()
        (w.wt / "src" / "cutlist.rs").write_text("dirty\n", encoding="utf-8")
        local, fork = w.rev("HEAD"), w.fork_head()
        err = self.code(w.publish(*w.create_args()), 1)
        self.assertIn("uncommitted", err)
        self.assert_untouched(w, local, fork)

    def test_an_untracked_file_is_dirty_too(self):
        w = self.world()
        (w.wt / "notes.txt").write_text("x\n", encoding="utf-8")
        self.code(w.publish(*w.create_args()), 1)

    def test_a_branch_that_changes_nothing_is_refused(self):
        w = self.world()
        w.g(w.wt, "reset", "-q", "--hard", w.d4)
        err = self.code(w.publish(*w.create_args()), 1)
        self.assertIn("changes nothing", err)

    def test_an_existing_pr_is_reported_and_never_duplicated(self):
        w = self.world(published=True, fixes=0)
        w.gh([lookup([pr_row(number=377, sha=w.p)])])
        res = self.ok(w.publish(*w.create_args()))
        self.assertFalse(res["published"])
        self.assertTrue(res["existing"])
        self.assertEqual(res["number"], 377)
        self.assertTrue(res["body_matches"])
        self.assertEqual(w.gh_calls("pr", "create"), [])
        self.assertEqual(w.git_calls("push"), [])

    def test_a_gated_sha_that_does_not_exist_is_6(self):
        w = self.world()
        self.code(w.publish(*w.create_args("--gated-sha", "1234567")), 6)

    def test_an_unreadable_worktree_is_6_not_a_traceback(self):
        """PG-4's class in the publisher: a git that cannot even start is 'could not check'."""
        w = self.world()
        w.wt.chmod(0o000)
        self.addCleanup(w.wt.chmod, 0o755)
        rc, out, err = w.publish(*w.create_args())
        self.assertEqual(rc, 6, err)
        self.assertNotIn("Traceback", err)

    def test_a_fetch_lock_held_by_another_process_is_6_after_the_bounded_wait(self):
        """PG-6 (Minor 22): another fetch holds rules.FETCH_LOCK; the wait is bounded by
        FETCH_TIMEOUT_S, then 6 - nothing fetched, nothing asked of GitHub, nothing moved."""
        import fcntl
        w = self.world()
        lock = self.tmp / "orch" / "locks" / "git-fetch.lock"
        lock.parent.mkdir(parents=True, exist_ok=True)
        local, fork = w.rev("HEAD"), w.fork_head()
        with open(lock, "a+") as fh:
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
            start = time.monotonic()
            rc, out, err = w.publish(*w.create_args(), env={"FETCH_TIMEOUT_S": "1"}, timeout=30)
            waited = time.monotonic() - start
        self.assertEqual(rc, 6, err)
        self.assertIn("another fetch", err)
        self.assertGreaterEqual(waited, 0.9, "it waited for the lock")
        self.assertEqual((w.git_calls("fetch"), w.gh_log()), ([], []))
        self.assert_untouched(w, local, fork)

    def test_a_failed_push_is_a_real_failure(self):
        w = self.world()
        w.gh([lookup([]), create(400), readback(400)])
        w.refuse_pushes()
        self.code(w.publish(*w.create_args()), 1)
        self.assertEqual(w.gh_calls("pr", "create"), [], "no PR for a push that failed")

    def test_a_create_without_a_number_is_6(self):
        w = self.world()
        w.gh([lookup([]), create(400, reply("something odd\n")), readback(400)])
        self.code(w.publish(*w.create_args()), 6)


class Record(PublishTest):
    """S14: with --item, one update of work/<K> through state.py, measured before it opens."""

    ISO = r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ$"

    def test_an_update_records_the_publication(self):
        w = self.world(published=True, fixes=2)
        w.write_item()
        gated = w.rev("HEAD")
        w.gh([lookup([pr_row(sha=w.p)])])
        res = self.ok(w.publish(*w.update_args("--item", "pr-340", "--gated-sha", gated,
                                               "--expect-remote", w.p)))
        s1 = w.fork_head()
        rec = w.read_item()
        pub = rec["published"]
        self.assertRegex(pub.pop("at"), self.ISO)
        self.assertEqual(pub, {"sha": s1, "tree": w.tree(gated, w.wt), "pr": 340, "mode": "update",
                               "base_sha": w.d4, "behind": 0, "resumed": None})
        self.assertEqual((rec["fork_head"], rec["fork_expect"]), (s1, s1), "B3: fork_expect = P")
        self.assertRegex(rec["fork_head_at"], self.ISO)
        self.assertEqual((rec["head"], rec["head_tree"], rec["dirty"], rec["on_branch"]),
                         (s1, w.tree(gated, w.wt), False, True))
        self.assertGreater(rec["measured_at"], "2026-12-01T15:00:00Z")
        self.assertEqual((rec["pr"], rec["pr_known_since"]), (340, "2026-12-01T15:00:00Z"))
        self.assertEqual(rec["node"], "publish-update", "publish never moves the item")
        lines = [h for h in w.history() if h.get("item") == "pr-340"]
        self.assertEqual([h["action"] for h in lines], ["publish:update"])
        self.assertEqual(res["head"], s1)
        self.assertEqual(res["local_head"], s1)

    def test_first_records_the_pr_it_created(self):
        w = self.world()
        w.write_item("issue-334", kind="issue", pr=None, pr_known_since=None, fork_head=None,
                     fork_head_at=None, fork_expect=None, node="publish")
        w.gh([lookup([]), create(400), readback(400)])
        self.ok(w.publish("--first", *w.create_args("--item", "issue-334", "--gated-sha", w.c2)))
        rec = w.read_item("issue-334")
        self.assertEqual(rec["published"]["mode"], "create")
        self.assertEqual(rec["published"]["pr"], 400)
        self.assertEqual(rec["pr"], 400, "write-once: set because it was null")
        self.assertRegex(rec["pr_known_since"], self.ISO)
        self.assertEqual(rec["fork_expect"], w.fork_head())
        self.assertEqual(rec["key"], "issue-334", "a key never changes")

    def test_first_with_a_ready_pr_records_mode_ready(self):
        """Minor 8: the PR exists and is ready (a crash after the create): mode 'ready'."""
        w = self.world()
        w.gh([lookup([]), create(400), readback(400)])
        self.ok(w.publish("--first", *w.create_args("--gated-sha", w.c2)))
        pushed = w.fork_head()
        w.write_item("issue-334", kind="issue", pr=None, pr_known_since=None, fork_head=None,
                     fork_head_at=None, fork_expect=None, node="publish")
        w.gh([lookup([pr_row(number=400, sha=pushed)])])
        self.ok(w.publish("--first", *w.create_args("--item", "issue-334", "--gated-sha", w.c2)))
        rec = w.read_item("issue-334")
        self.assertEqual((rec["published"]["mode"], rec["published"]["resumed"]),
                         ("ready", "readied"))
        self.assertEqual((rec["pr"], rec["published"]["sha"]), (400, pushed))

    def test_a_converged_publication_records_the_forks_commit(self):
        """P is the fork's commit: here an earlier push of the same tree from another checkout,
        while the worktree still holds the unsquashed head (head_in_sync becomes False)."""
        w = self.world(published=True, fixes=2)
        gated = w.rev("HEAD")
        elsewhere = w.g(w.wt, "commit-tree", w.rev("HEAD^{tree}"), "-p", w.d4, "-m", "elsewhere")
        w.g(w.wt, "push", "-q", "--force", "fork", f"{elsewhere}:refs/heads/{BRANCH}")
        w.write_item()
        w.gh([lookup([pr_row(sha=elsewhere)])])
        w.clear_logs()
        res = self.ok(w.publish(*w.update_args("--item", "pr-340", "--gated-sha", gated,
                                               "--expect-remote", w.p)))
        self.assertEqual(res["resumed"], "pushed")
        self.assertEqual((res["head"], res["local_head"]), (elsewhere, gated))
        rec = w.read_item()
        self.assertEqual((rec["published"]["sha"], rec["fork_head"], rec["fork_expect"]),
                         (elsewhere, elsewhere, elsewhere))
        self.assertEqual((rec["head"], rec["head_tree"]), (gated, w.tree(gated, w.wt)))
        self.assertEqual(w.git_calls("push"), [])

    def test_a_failure_after_the_push_still_records_what_is_true(self):
        """The push landed, the create failed: the fork's new head is the loop's own (B3)."""
        w = self.world()
        w.write_item("issue-334", kind="issue", pr=None, pr_known_since=None, fork_head=None,
                     fork_head_at=None, fork_expect=None, node="publish")
        w.gh([lookup([]), create(400, reply("", rc=1, stderr="HTTP 502")), readback(400)])
        self.code(w.publish("--first", *w.create_args("--item", "issue-334", "--gated-sha",
                                                      w.c2)), 1)
        rec = w.read_item("issue-334")
        pushed = w.fork_head()
        self.assertEqual((rec["fork_head"], rec["fork_expect"], rec["head"]),
                         (pushed, pushed, pushed))
        self.assertIsNone(rec["published"], "a publication that failed is not recorded as one")
        self.assertIsNone(rec["pr"])

    def test_a_push_whose_read_back_fails_records_the_pushed_sha_as_fork_expect(self):
        """QA-I-40: git accepted the push under the lease, then the fork could not be read back.
        The accepted push is a fact the loop vouches for: fork_expect = the pushed sha (and
        fork_head, noted fork_read: false), exit 6 for the read-back, never `published`."""
        w = self.world(published=True)
        w.write_item()
        gated = w.rev("HEAD")
        w.gh([lookup([pr_row(sha=w.p)])])
        err = self.code(w.publish(*w.update_args("--item", "pr-340", "--gated-sha", gated,
                                                 "--expect-remote", w.p),
                                  env={"FAIL_LS_REMOTE_AFTER_PUSH": "1"}), 6)
        self.assertIn("could not be read", err)
        pushed = w.fork_head()
        self.assertNotEqual(pushed, w.p, "the push landed")
        rec = w.read_item()
        self.assertIsNone(rec["published"], "a publication that failed is not recorded as one")
        self.assertEqual((rec["fork_expect"], rec["fork_head"], rec["fork_read"]),
                         (pushed, pushed, False))
        self.assertEqual(rec["head"], pushed, "the local squash is measured too")

    def test_the_retry_after_a_failed_read_back_converges_and_reads_the_fork(self):
        w = self.world(published=True)
        w.write_item()
        gated = w.rev("HEAD")
        w.gh([lookup([pr_row(sha=w.p)])])
        args = w.update_args("--item", "pr-340", "--gated-sha", gated, "--expect-remote", w.p)
        self.code(w.publish(*args, env={"FAIL_LS_REMOTE_AFTER_PUSH": "1"}), 6)
        pushed = w.fork_head()
        w.clear_logs()
        res = self.ok(w.publish(*args))
        self.assertEqual(res["resumed"], "pushed")
        self.assertEqual(w.git_calls("push"), [], "no second push")
        rec = w.read_item()
        self.assertEqual((rec["published"]["sha"], rec["fork_expect"], rec["fork_head"],
                          rec["fork_read"]), (pushed, pushed, pushed, True))

    def test_a_read_back_that_shows_another_sha_records_what_was_seen(self):
        """The push was accepted, then another writer moved the fork: the loop vouches for its
        own push (fork_expect) and records the observation (fork_head) - the next run is 6."""
        w = self.world(published=True)
        w.write_item()
        gated = w.rev("HEAD")
        w.gh([lookup([pr_row(sha=w.p)])])
        err = self.code(w.publish(*w.update_args("--item", "pr-340", "--gated-sha", gated,
                                                 "--expect-remote", w.p),
                                  env={"RACE_AFTER_PUSH_TO": w.d4}), 1)
        self.assertIn("does not carry", err)
        rec = w.read_item()
        self.assertIsNone(rec["published"])
        self.assertEqual((rec["fork_head"], rec["fork_read"]), (w.d4, True))
        self.assertEqual(rec["fork_expect"], w.rev("HEAD"), "the sha this run pushed")

    def test_a_pr_created_whose_body_reads_back_wrong_is_known_to_the_record(self):
        w = self.world()
        w.write_item("issue-334", kind="issue", pr=None, pr_known_since=None, fork_head=None,
                     fork_head_at=None, fork_expect=None, node="publish")
        w.gh([lookup([]), create(400), readback(400, body="something else\n")])
        self.code(w.publish("--first", *w.create_args("--item", "issue-334")), 1)
        rec = w.read_item("issue-334")
        self.assertEqual(rec["pr"], 400, "the PR exists: the loop must know it")
        self.assertIsNone(rec["published"])

    def test_a_missing_work_record_stops_before_anything(self):
        w = self.world(published=True)
        w.gh([lookup([pr_row(sha=w.p)])])
        local, fork = w.rev("HEAD"), w.fork_head()
        err = self.code(w.publish(*w.update_args("--item", "pr-999", "--expect-remote", w.p)), 6)
        self.assertIn("pr-999", err)
        self.assert_untouched(w, local, fork)
        self.assertEqual(w.gh_log(), [])

    def test_a_closed_item_is_not_published(self):
        w = self.world(published=True)
        w.write_item(closed={"at": "2026-12-01T16:00:00Z", "outcome": "merged", "by": "close",
                             "note": ""})
        w.gh([lookup([pr_row(sha=w.p)])])
        local, fork = w.rev("HEAD"), w.fork_head()
        err = self.code(w.publish(*w.update_args("--item", "pr-340", "--expect-remote", w.p)), 1)
        self.assertIn("closed", err)
        self.assert_untouched(w, local, fork)

    def test_the_items_branch_and_worktree_must_be_the_ones_published(self):
        w = self.world(published=True)
        w.gh([lookup([pr_row(sha=w.p)])])
        local, fork = w.rev("HEAD"), w.fork_head()
        w.write_item(branch="fix/999-something-else")
        err = self.code(w.publish(*w.update_args("--item", "pr-340", "--expect-remote", w.p)), 1)
        self.assertIn("fix/999-something-else", err)
        w.write_item(worktree=str(self.tmp / "elsewhere"))
        err = self.code(w.publish(*w.update_args("--item", "pr-340", "--expect-remote", w.p)), 1)
        self.assertIn("elsewhere", err)
        self.assert_untouched(w, local, fork)

    def test_the_items_pr_must_be_the_pr_found(self):
        w = self.world(published=True)
        w.write_item(pr=341)
        w.gh([lookup([pr_row(number=340, sha=w.p)])])
        local, fork = w.rev("HEAD"), w.fork_head()
        err = self.code(w.publish(*w.update_args("--item", "pr-340", "--expect-remote", w.p)), 6)
        self.assertIn("#341", err)
        self.assert_untouched(w, local, fork)

    def test_a_newer_measurement_is_never_replaced(self):
        """§1.4: head..measured_at are monotonic; the publication is recorded regardless."""
        w = self.world(published=True)
        w.write_item(measured_at="2999-01-01T00:00:00Z", head="f" * 40)
        w.gh([lookup([pr_row(sha=w.p)])])
        self.ok(w.publish(*w.update_args("--item", "pr-340", "--expect-remote", w.p)))
        rec = w.read_item()
        self.assertEqual((rec["head"], rec["measured_at"]), ("f" * 40, "2999-01-01T00:00:00Z"))
        self.assertEqual(rec["published"]["sha"], w.fork_head())

    def test_without_item_nothing_is_recorded(self):
        w = self.world(published=True)
        w.gh([lookup([pr_row(sha=w.p)])])
        self.ok(w.publish(*w.update_args("--expect-remote", w.p)))
        self.assertFalse((self.tmp / "orch" / "state").exists())
        self.assertEqual(w.history(), [])

    def test_a_dry_run_and_an_existing_report_record_nothing(self):
        w = self.world(published=True, fixes=0)
        before = w.write_item()
        w.gh([lookup([pr_row(sha=w.p)])])
        self.ok(w.publish(*w.update_args("--item", "pr-340", "--expect-remote", w.p,
                                         "--dry-run")))
        self.ok(w.publish(*w.create_args("--item", "pr-340")))
        self.assertEqual(w.read_item(), before)
        self.assertEqual(w.history(), [])


class DryRun(PublishTest):
    def test_the_plan_is_printed_and_nothing_changes(self):
        w = self.world(published=True, fixes=2, upstream_ahead=1)
        w.gh([lookup([pr_row(sha=w.p)])])
        local, fork = w.rev("HEAD"), w.fork_head()
        res = self.ok(w.publish(*w.update_args("--expect-remote", w.p, "--dry-run")))
        self.assertTrue(res["dry_run"])
        self.assertEqual(res["would_squash"], 3)
        self.assertEqual(res["merge_base"], w.d4)
        self.assertEqual(res["behind"], 1)
        self.assertEqual(res["message"], SUBJECT1)
        self.assert_untouched(w, local, fork)


class Usage(unittest.TestCase):
    """Usage errors exit 2 before anything runs (no git, no gh: the paths do not even exist)."""

    def run_cli(self, *args):
        with tempfile.TemporaryDirectory(prefix="ww-publish-usage-") as orch:
            p = subprocess.run([sys.executable, str(PUBLISH), *args], capture_output=True,
                               text=True, timeout=60,
                               env=dict(os.environ, GH_BIN="/nonexistent/gh", ORCH_DIR=orch))
        return p.returncode, p.stderr

    def usage(self, why, *args):
        rc, err = self.run_cli(*args)
        self.assertEqual(rc, 2, err)
        self.assertIn(why, err)

    UPDATE = ("--update", "--worktree", "/nonexistent", "--branch", "b", "--expect-remote",
              "a" * 40)

    def test_help_exits_0(self):
        self.assertEqual(self.run_cli("--help")[0], 0)

    def test_create_needs_a_title_and_a_body_file(self):
        self.usage("--body-file", "--worktree", "/nonexistent", "--branch", "b", "--title", "t")
        self.usage("--title", "--worktree", "/nonexistent", "--branch", "b",
                   "--body-file", "/nonexistent")

    def test_update_needs_expect_remote(self):
        """B3: the lease of a fix round is on the fork head the loop vouches for."""
        self.usage("--expect-remote", "--update", "--worktree", "/nonexistent", "--branch", "b")

    def test_first_and_update_are_exclusive(self):
        self.assertEqual(self.run_cli("--first", *self.UPDATE)[0], 2)

    def test_ready_needs_update(self):
        self.usage("--ready", "--ready", "--worktree", "/nonexistent", "--branch", "b",
                   "--title", "t", "--body-file", "/nonexistent")

    def test_a_bad_item_key_is_2(self):
        self.usage("--item", *self.UPDATE, "--item", "../etc")

    def test_two_different_gated_shas_are_2(self):
        self.usage("--reviewed-sha", *self.UPDATE, "--gated-sha", "aaaaaaa",
                   "--reviewed-sha", "bbbbbbb")

    def test_an_expect_remote_that_is_not_a_sha_is_2(self):
        self.usage("--expect-remote", "--update", "--worktree", "/nonexistent", "--branch", "b",
                   "--expect-remote", "HEAD")

    def test_an_unsafe_branch_name_is_2(self):
        self.usage("unsafe", "--update", "--worktree", "/nonexistent", "--branch=-x",
                   "--expect-remote", "a" * 40)
        self.usage("unsafe", *self.UPDATE, "--base-remote", "up/stream")

    def test_draft_is_for_create_only(self):
        self.usage("--draft", *self.UPDATE, "--draft")


class Rules(unittest.TestCase):
    """The pure parts, in process."""

    def test_rows_are_kept_by_ref_and_owner(self):
        rows = [pr_row(number=1), pr_row(number=2, owner="other"),
                pr_row(number=3, branch=BRANCH + "-x"), {"number": 4, "head": None}, "junk"]
        self.assertEqual([r["number"] for r in publish.rows_for(rows, BRANCH, OWNER)], [1])

    def test_a_row_whose_fork_was_deleted_is_not_ours(self):
        row = pr_row(number=1)
        row["head"]["repo"] = None
        self.assertEqual(publish.rows_for([row], BRANCH, OWNER), [])

    def test_the_path_of_each_mode(self):
        draft, live = {"draft": True}, {"draft": False}
        self.assertEqual(publish.choose_path("create", None), ("create", None))
        self.assertEqual(publish.choose_path("create", live), ("existing", None))
        self.assertEqual(publish.choose_path("first", None), ("create", None))
        self.assertEqual(publish.choose_path("first", draft), ("ready", None))
        self.assertEqual(publish.choose_path("first", live), ("ready", "readied"))
        self.assertEqual(publish.choose_path("update", live), ("update", None))
        self.assertEqual(publish.choose_path("update", draft), ("update", None))
        self.assertEqual(publish.choose_path("ready", draft), ("ready", None))
        self.assertEqual(publish.choose_path("ready", live), ("ready", "readied"))
        for mode in ("update", "ready"):
            with self.assertRaises(publish.Stop) as e:
                publish.choose_path(mode, None)
            self.assertEqual(e.exception.code, 6)


if __name__ == "__main__":
    unittest.main(verbosity=2)
