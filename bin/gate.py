#!/usr/bin/env python3
"""gate.py - the fast gate of one worktree, for ONE commit, in one call.

WHY: the upstream's CI cannot gate us (pull-only permission: a fork PR sits in `action_required`
until the maintainer approves it), so the truth has to be local. The full `python3 build.py` is the
second gate and it is serialized (bin/gate_e2e.py); this one runs on every round and answers in
minutes. A verdict is a claim about one commit, so (ids: reports/loop-graph-audit.md):
  * the base is fetched first and resolved ONCE to a sha (F38): every later check uses the sha, so
    a concurrent fetch cannot move it mid-gate, and `behind` is as fresh as this fetch;
  * the change is what THIS branch changed: the diff and the manifest delta are measured against
    the merge-base with that sha (N5: a branch behind its base showed upstream's files and bytes
    as its own), and the base tip is measured on its own (F71);
  * HEAD, its tree and the cleanliness of the worktree are read before AND after the checks (F35):
    a second writer during a gate of minutes used to get the verdict of another commit. A dirty
    tree (rules.DIRTY_ARGV, M13) or a worktree on another branch than the item's (M11) is UNKNOWN:
    a verdict on it would not be the commit's, so it is never a red and never a green;
  * every cargo call gets the lane's CARGO_TARGET_DIR (--target-dir, F39): two gates never share,
    and never fight over, one target dir.

WHAT
  1. fetch the base (rules.fetch_argv, under rules.FETCH_LOCK); base_sha = <remote>/<branch>
  2. sha0, tree0 = HEAD; --expect-sha must name it; the branch (--branch, or the --item's); clean
  3. M = merge-base(base_sha, sha0); files = M..sha0; behind = sha0..base_sha
  4. the checks: cargo fmt --check | cargo clippy --all-targets -- -D warnings | cargo test |
     the packed manifest (bytes now, the delta against M, the base tip, the cap) | how far behind
     (a warning) | examples/ untouched | generated files not hand-edited | every help link
     resolves | a warning when src/ changed and docs/usage.md did not
  5. sha1, tree1 and the tree again after the checks: a worktree that moved is unknown
  6. failed = the ids of the red checks
  7. the verdict file: --out, else with --item gates/<item>/<sha0>/fast.json (temp + rename)
  8. ONE state.py transaction (F36, F37), of facts measured before it opened (M15: nothing runs
     under the state lock): with --item, W:verdicts.fast for tree0 (unknown verdicts too, but
     never one without a commit); the budget concept - base_tip, items[<item>], the v1 keys -
     when the budget was measured on a gate that did not move. Not recorded → exit 6.

USAGE
  python3 bin/gate.py --worktree W --item pr-340 --expect-sha <sha> --target-dir D --json
  python3 bin/gate.py --worktree .worktrees/fix-299 [--base origin/develop] [--no-fetch]
  python3 bin/gate.py --worktree W --only budget,links       # a partial gate: never an item's
  In process: run_gate(worktree, base, run=...) with run(argv, cwd, env=None, timeout=None) ->
  (rc, stdout+stderr).

EXIT CODES
  0 green   1 red   2 usage   6 unknown (something could not be checked - never a red, never a green)
"""
from __future__ import annotations

import fcntl
import json
import os
import re
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass, field
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import budget  # noqa: E402
import rules  # noqa: E402

GENERATED = ("examples/kitchen.sc", "examples/kitchen-cutlist.csv", "docs/banner.png",
             "solidcraft-workshop.json")
CARGO_ENV = {"CARGO_INCREMENTAL": "0"}
CHECKS = ("clean", "fmt", "clippy", "test", "budget", "base", "examples", "generated", "links",
          "docs")
HEX40 = re.compile(r"^[0-9a-f]{40}$")
SHA_ARG = re.compile(r"^[0-9a-f]{7,40}$")


@dataclass
class Result:
    name: str
    status: str            # ok | warn | red | unknown | skip
    detail: str = ""
    excerpt: list[str] = field(default_factory=list)
    id: str = ""           # the --only name of the check

    def as_dict(self) -> dict:
        return {"id": self.id, "check": self.name, "status": self.status, "detail": self.detail,
                "excerpt": self.excerpt}


class Runner:
    """A process, plus the honesty rule: 'could not run' is not 'failed'."""

    def __init__(self, timeout: int = 2400):
        self.timeout = timeout

    def __call__(self, argv: list[str], cwd: Path, env: dict | None = None,
                 timeout: int | None = None) -> tuple[int, str]:
        e = dict(os.environ, **CARGO_ENV, GIT_TERMINAL_PROMPT="0")
        e["PATH"] = os.pathsep.join([str(Path.home() / ".cargo" / "bin"), e.get("PATH", "")])
        if env:
            e.update(env)
        limit = timeout or self.timeout
        try:
            p = subprocess.run(argv, cwd=str(cwd), stdin=subprocess.DEVNULL, capture_output=True,
                               encoding="utf-8", errors="replace", timeout=limit, env=e)
            return p.returncode, (p.stdout or "") + (p.stderr or "")
        except FileNotFoundError:
            return 127, f"{argv[0]}: not found"
        except OSError as exc:  # the cwd is a file, or cannot be entered (PG-4): could not check
            return 126, f"{argv[0]}: cannot run in {cwd}: {exc}"
        except subprocess.TimeoutExpired:
            return 124, f"{argv[0]}: timed out after {limit}s"


def _tail(text: str, lines: int = 25) -> list[str]:
    return text.strip().splitlines()[-lines:]


def _first_line(text: str) -> str:
    return (text or "").strip().split("\n", 1)[0].strip()


KILLED = re.compile(r"\(signal: 9, SIGKILL")  # how cargo reports a test binary killed by SIGKILL


def killed(rc: int, text: str = "") -> bool:
    """PG-3: the process (or the test binary cargo ran) was killed from outside - the OOM killer,
    a human's kill: never the commit's failure. A crash of its own (SIGSEGV, SIGABRT) is not this."""
    return rc < 0 or bool(KILLED.search(text or ""))


def _status(rc: int, out: str = "") -> str:
    if rc == 0:
        return "ok"
    if rc in (124, 126, 127) or killed(rc, out):
        return "unknown"
    return "red"


def _int_env(name: str, default: int) -> int:
    try:
        return int(os.environ.get(name) or default)
    except ValueError:
        return default


def orch_dir() -> Path:
    # The same rule as state.root(): ORCH_DIR, else the default checkout.
    return Path(os.environ.get("ORCH_DIR") or os.path.expanduser("~/Projects/woodwork-orch"))


def now_iso() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def default_base() -> str:
    return (f"{os.environ.get('UPSTREAM_REMOTE') or 'origin'}/"
            f"{os.environ.get('BASE_BRANCH') or 'develop'}")


def split_base(base: str) -> tuple[str, str]:
    """`origin/release/1.0` -> ("origin", "release/1.0"); names checked by rules.fetch_argv."""
    remote, sep, branch = (base or "").partition("/")
    if not sep or not remote or not branch:
        raise ValueError(f"--base must be <remote>/<branch> (the fetched upstream ref), not "
                         f"{base!r}")
    rules.fetch_argv(remote, branch)
    return remote, branch


def _rev(run, wt: Path, spec: str) -> str | None:
    rc, out = run(["git", "rev-parse", "--verify", "--quiet", spec], wt)
    sha = _first_line(out)
    return sha if rc == 0 and HEX40.match(sha) else None


def _dirty(run, wt: Path) -> tuple[bool | None, str]:
    """M13: rules.DIRTY_ARGV (untracked files count). None when it could not run."""
    rc, out = run(list(rules.DIRTY_ARGV), wt)
    if rc != 0:
        return None, out
    return bool(out.strip()), out


def _flock_wait(fd: int, wait_s: float) -> bool:
    """flock(LOCK_EX), waiting at most wait_s (flock(2) has no timeout of its own)."""
    deadline = time.monotonic() + max(0.0, wait_s)
    while True:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return True
        except BlockingIOError:
            if time.monotonic() >= deadline:
                return False
            time.sleep(0.2)


def fetch_base(run, wt: Path, remote: str, branch: str, timeout: int) -> str | None:
    """Step 1 (F38): the one fetch of the base, under rules.FETCH_LOCK (adopt, the gate and the
    publisher never fetch into the shared ref store at once). None when done, else the reason."""
    argv = rules.fetch_argv(remote, branch)
    lock = orch_dir() / rules.FETCH_LOCK
    try:
        lock.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(str(lock), os.O_RDWR | os.O_CREAT, 0o660)
    except OSError as exc:
        return f"the fetch lock {lock} cannot be opened: {exc}"
    try:
        if not _flock_wait(fd, timeout):
            return f"another fetch held {lock} for {timeout}s"
        rc, out = run(argv, wt, {"GIT_TERMINAL_PROMPT": "0"}, timeout=timeout)
    finally:
        os.close(fd)  # closing the descriptor releases the flock
    if rc != 0:
        return (f"the base could not be fetched (`{' '.join(argv)}` exited {rc}): "
                + " | ".join(_tail(out, 3)))
    return None


# --- the checks -------------------------------------------------------------------------------

def check_cargo(name: str, argv: list[str], run, wt: Path, env: dict | None = None) -> Result:
    rc, out = run(argv, wt, env)
    st = _status(rc, out)
    if st == "ok":
        return Result(name, "ok", _summary(name, out))
    return Result(name, st, f"exit {rc}", _tail(out))


def _summary(name: str, out: str) -> str:
    if name == "cargo test":
        passed = failed = 0
        for line in out.splitlines():
            m = re.search(r"test result: (\w+)\. (\d+) passed; (\d+) failed", line)
            if m:
                passed += int(m.group(2))
                failed += int(m.group(3))
        return f"{passed} passed, {failed} failed"
    return "clean"


def check_budget(run, wt: Path, merge_base: str, base: str, base_sha: str, cap: int,
                 facts: dict) -> Result:
    """The packed manifest now, its delta against the MERGE-BASE (N5: never against the base tip,
    whose bytes are upstream's), and the base tip on its own (F71)."""
    res = budget.report(wt, cap, base_sha, run, merge_base=merge_base)
    if "packed" not in res:
        return Result("manifest budget", "unknown", res.get("reason", "no measurement"))
    facts.update(packed=res["packed"], cap=cap, room=res["room"],
                 merge_base_packed=res.get("merge_base_packed"), delta=res.get("delta"),
                 base_tip={"ref": base, "sha": base_sha, "packed": res.get("base_packed")})
    detail = f"packed {res['packed']} / {res['cap']} ({res['room']} free)"
    if "delta" in res:
        detail += f", {res['delta']:+d} vs the merge-base"
    if res.get("base_packed") is not None:
        detail += f"; the base tip is {res['base_packed']}"
    return Result("manifest budget", "ok" if res["ok"] else "red", detail)


def check_links(run, wt: Path) -> Result:
    manifest = budget.load_manifest(wt / "plugin.json")
    if manifest is None:
        return Result("help links", "unknown", "plugin.json missing or not JSON")
    broken = [l for l in budget.check_links(manifest, wt) if not l["ok"]]
    if not broken:
        return Result("help links", "ok", f"{len(budget.walk_links(manifest))} resolve")
    return Result("help links", "red", f"{len(broken)} broken",
                  [f"{l['pointer']}: {l['reason']}" for l in broken])


def check_base(behind: int, base: str) -> Result:
    """How far behind the base this branch is. A warning: it needs a rebase, not a fix."""
    if behind == 0:
        return Result("base", "ok", f"up to date with {base}")
    return Result("base", "warn", f"{behind} commit(s) behind {base}: rebase before a first "
                                  "publication")


def check_examples(files: list[str]) -> Result:
    changed = [f for f in files if f.startswith("examples/")]
    if changed:
        return Result("examples untouched", "red",
                      "the sample kitchen changed: it is the canary for 'the default did not move'",
                      changed)
    return Result("examples untouched", "ok", "")


def check_generated(run, wt: Path, files: list[str], sha: str, merge_base: str) -> Result:
    hits = [c for c in files if c in GENERATED and not c.startswith("examples/")]
    if not hits:
        return Result("generated files", "ok", "")
    # solidcraft-workshop.json is rewritten by build.py when the version changes: that is legal.
    version_moved = False
    if "solidcraft-workshop.json" in hits:
        rc1, now = run(["git", "show", f"{sha}:plugin.json"], wt)
        rc2, old = run(["git", "show", f"{merge_base}:plugin.json"], wt)
        if rc1 == 0 and rc2 == 0:
            try:
                version_moved = json.loads(now)["version"] != json.loads(old)["version"]
            except (json.JSONDecodeError, KeyError, TypeError):
                version_moved = False
    bad = [h for h in hits if not (h == "solidcraft-workshop.json" and version_moved)]
    if bad:
        return Result("generated files", "red",
                      "hand-edited generated file(s): build.py owns them", bad)
    return Result("generated files", "ok", "solidcraft-workshop.json follows a version bump")


def check_docs(files: list[str]) -> Result:
    visible = [c for c in files if c.startswith("src/") or c == "plugin.json"]
    if not visible:
        return Result("docs updated", "skip", "nothing a user can see changed")
    if any(c.startswith("docs/usage.md") for c in files):
        return Result("docs updated", "ok", "docs/usage.md changed")
    return Result("docs updated", "warn",
                  "src/ or plugin.json changed without docs/usage.md: the reviewer decides")


# --- the gate ---------------------------------------------------------------------------------

def run_gate(worktree: Path, base: str | None = None, run=None, cap: int | None = None,
             only: list[str] | None = None, *, expect_sha: str | None = None,
             target_dir: str | None = None, fetch: bool = True, item: str | None = None,
             branch: str | None = None, refuse: str | None = None,
             fetch_timeout: int | None = None) -> dict:
    run = run or Runner()
    cap = cap or _int_env("MANIFEST_CAP", budget.CAP)
    wt = Path(worktree).resolve()
    base = base or default_base()
    remote, base_branch = split_base(base)
    t0 = time.monotonic()
    res = {"verdict": "unknown", "reason": None, "sha": "", "tree": None, "base": base,
           "base_sha": None, "fetched_at": None, "merge_base": None, "behind": None, "files": [],
           "failed": [], "worktree": str(wt), "item": item, "branch": branch,
           "expect_sha": expect_sha, "target_dir": target_dir, "cap": cap,
           "partial": bool(only), "budget": None, "checks": [], "duration_s": 0, "at": None}

    def unknown(reason: str) -> dict:
        res.update(verdict="unknown", reason=reason, duration_s=int(time.monotonic() - t0),
                   at=now_iso())
        return res

    if refuse:
        return unknown(refuse)
    if not wt.is_dir() or not os.access(wt, os.R_OK | os.X_OK):
        return unknown(f"the worktree {wt} is not a directory this process can enter (PG-4)")
    # 1. the base, fetched, as ONE sha
    if fetch:
        started = now_iso()
        why = fetch_base(run, wt, remote, base_branch,
                         fetch_timeout or _int_env("FETCH_TIMEOUT_S", 120))
        if why:
            return unknown(why)
        res["fetched_at"] = started
    base_sha = _rev(run, wt, f"refs/remotes/{remote}/{base_branch}^{{commit}}")
    if not base_sha:
        return unknown(f"{base} does not resolve to a commit in {wt}")
    res["base_sha"] = base_sha
    # 2. the commit this verdict is about, on the right branch, clean
    sha0 = _rev(run, wt, "HEAD^{commit}")
    tree0 = _rev(run, wt, f"{sha0}^{{tree}}") if sha0 else None
    if not sha0 or not tree0:
        return unknown(f"HEAD of {wt} could not be read")
    res.update(sha=sha0, tree=tree0)
    if expect_sha and not sha0.startswith(expect_sha.lower()):
        return unknown(f"HEAD is {sha0}, expected {expect_sha}: no check ran (F35)")
    if branch:
        rc, out = run(["git", "symbolic-ref", "--short", "HEAD"], wt)
        current = _first_line(out) if rc == 0 else ""
        if current != branch:
            return unknown(f"the worktree has {current or 'a detached HEAD'} checked out, not "
                           f"{branch} (M11): no check ran")
    dirty, text = _dirty(run, wt)
    if dirty is None:
        return unknown(f"`{' '.join(rules.DIRTY_ARGV)}` failed: " + " | ".join(_tail(text, 3)))
    if dirty:
        return unknown("the tree is dirty, so a verdict would not be the commit's (M13): "
                       + "; ".join(l.strip() for l in _tail(text, 8)))
    # 3. what this branch changed, against the merge-base with that sha
    rc, out = run(["git", "merge-base", base_sha, sha0], wt)
    mb = _first_line(out)
    if rc != 0 or not HEX40.match(mb):
        return unknown(f"no merge-base between HEAD and {base} ({base_sha[:12]})")
    res["merge_base"] = mb
    rc, out = run(["git", "diff", "--name-only", "-z", "--no-renames", mb, sha0], wt)
    if rc != 0:
        return unknown("the files of the branch could not be listed: " + " | ".join(_tail(out, 3)))
    # NUL-terminated names: whatever follows the last NUL is not a name (stderr, if any).
    files = [f for f in out.split("\0")[:-1] if f]
    rc, out = run(["git", "rev-list", "--count", f"{sha0}..{base_sha}"], wt)
    count = _first_line(out)
    if rc != 0 or not count.isdigit():
        return unknown(f"how far {sha0[:12]} is behind {base} could not be read")
    behind = int(count)
    res.update(files=files, behind=behind)
    # 4. the checks
    cargo_env = {"CARGO_TARGET_DIR": str(target_dir)} if target_dir else None
    measured: dict = {}
    checks = [
        ("clean", lambda: Result("clean tree", "ok", "no uncommitted change, no untracked file")),
        ("fmt", lambda: check_cargo("cargo fmt", ["cargo", "fmt", "--check"], run, wt,
                                    cargo_env)),
        ("clippy", lambda: check_cargo("cargo clippy",
                                       ["cargo", "clippy", "--all-targets", "--", "-D",
                                        "warnings"], run, wt, cargo_env)),
        ("test", lambda: check_cargo("cargo test", ["cargo", "test", "--quiet"], run, wt,
                                     cargo_env)),
        ("budget", lambda: check_budget(run, wt, mb, base, base_sha, cap, measured)),
        ("base", lambda: check_base(behind, base)),
        ("examples", lambda: check_examples(files)),
        ("generated", lambda: check_generated(run, wt, files, sha0, mb)),
        ("links", lambda: check_links(run, wt)),
        ("docs", lambda: check_docs(files)),
    ]
    results = []
    for key, fn in checks:
        if only and key not in only:
            continue
        try:
            result = fn()
        except Exception as exc:  # a check that raises could not check: unknown, never red
            result = Result(key, "unknown", f"the check raised: {exc}")
        result.id = key
        results.append(result)
    statuses = {r.status for r in results}
    verdict = "red" if "red" in statuses else "unknown" if "unknown" in statuses else "green"
    res.update(checks=[r.as_dict() for r in results],
               failed=[r.id for r in results if r.status == "red"])
    # 5. the same commit, the same tree, still clean: else the checks saw something else
    sha1 = _rev(run, wt, "HEAD^{commit}")
    tree1 = _rev(run, wt, f"{sha1}^{{tree}}") if sha1 else None
    if (sha1, tree1) != (sha0, tree0):
        return unknown(f"the worktree moved during the gate: HEAD was {sha0}, is "
                       f"{sha1 or 'unreadable'} (F35)")
    dirty, text = _dirty(run, wt)
    if dirty is None or dirty:
        return unknown("the tree changed during the gate (M13): "
                       + "; ".join(l.strip() for l in _tail(text, 8)))
    # The budget belongs to sha0 only when nothing moved: it is kept (and recorded) only here.
    res.update(verdict=verdict, budget=measured or None, duration_s=int(time.monotonic() - t0),
               at=now_iso())
    return res


def _not_older(at, recorded) -> bool:
    """A newer measurement is never replaced by an older one."""
    return not (isinstance(recorded, str) and isinstance(at, str) and recorded > at)


def record_verdict(item: str | None, kind: str, entry: dict | None, *, budget_fn=None,
                   **fields) -> str | None:
    """Step 8: ONE transaction: W:verdicts.<kind> (with an item and a verdict) and the budget
    (with budget_fn). Everything in it was measured before it opened (M15). None when it was
    recorded, else why not (the caller exits 6: an outcome that is not on disk did not happen)."""
    try:
        import state
    except Exception as exc:  # an unloadable foundation is "could not record", never a verdict
        return f"state.py could not be loaded: {exc}"
    gone = []

    def put(rec):
        if not isinstance(rec, dict) or rec.get("closed"):
            gone.append(True)
            return state.UNCHANGED
        verdicts = rec.get("verdicts") if isinstance(rec.get("verdicts"), dict) else {}
        verdicts[kind] = entry
        rec["verdicts"] = verdicts
        return rec

    try:
        with state.transaction(f"gate:{kind}", item=item, **fields) as tx:
            if item and entry is not None:
                tx.update(f"work/{item}", put, f"gate:{kind}")
            if budget_fn is not None:
                tx.update("budget", budget_fn, "gate:budget", default={})
    except SystemExit as exc:  # StateError (6) / StateUsage (2), printed by state.py
        return f"the state could not be written (exit {exc.code})"
    if gone:
        return f"work/{item} is gone or closed: the verdict was not recorded"
    return None


def fast_record(res: dict) -> dict | None:
    """W:verdicts.fast (§1.3); None without a commit to attach it to (the last verdict stands)."""
    if not res.get("sha") or not res.get("tree"):
        return None
    return {"sha": res["sha"], "tree": res["tree"], "verdict": res["verdict"], "at": res["at"],
            "file": res.get("file"),
            "base": {"ref": res["base"], "sha": res["base_sha"], "fetched_at": res["fetched_at"]},
            "merge_base": res["merge_base"], "behind": res["behind"], "files": res["files"],
            "failed": res["failed"], "duration_s": res["duration_s"], "reason": res["reason"]}


def budget_writer(res: dict, item: str | None):
    """The budget concept (F36, F71; the v1 keys kept for v1 readers): the base tip, this item's
    delta against its merge-base, and nothing of the other items touched."""
    facts, at = res["budget"], res["at"]

    def fn(doc):
        doc = doc if isinstance(doc, dict) else {}
        doc["schema"], doc["cap"] = 2, facts["cap"]
        tip = facts.get("base_tip") or {}
        old = doc.get("base_tip") if isinstance(doc.get("base_tip"), dict) else {}
        if tip.get("packed") is not None and _not_older(at, old.get("measured_at")):
            doc["base_tip"] = {"ref": tip["ref"], "sha": tip["sha"], "packed": tip["packed"],
                               "measured_at": at}
        if item:
            items = doc.get("items") if isinstance(doc.get("items"), dict) else {}
            items[item] = {"sha": res["sha"], "tree": res["tree"], "packed": facts["packed"],
                           "merge_base_packed": facts.get("merge_base_packed"),
                           "delta": facts.get("delta"), "measured_at": at}
            doc["items"] = items
        doc.update(packed=facts["packed"], sha=res["sha"], base=res["base"], measured_at=at)
        return doc
    return fn


def item_branch(key: str) -> tuple[str | None, str | None]:
    """(the branch of work/<key>, None) or (None, why it cannot be known). Read-only, through
    state.py (imported here: a v1 human run without --item needs no state at all)."""
    try:
        import state  # noqa: WPS433
        record = state.read(f"work/{key}")
    except SystemExit as exc:  # StateError (6) or StateUsage (2): printed by state.py
        return None, f"the work record of {key} could not be read (exit {exc.code})"
    except Exception as exc:  # an unreadable foundation is "could not check", never a verdict
        return None, f"the work record of {key} could not be read: {exc}"
    if not isinstance(record, dict):
        return None, f"{key} has no work record (state/work/{key}.json): no check ran"
    if record.get("closed"):
        return None, f"{key} is closed: its verdicts are not recorded any more, no check ran"
    branch = record.get("branch")
    if not isinstance(branch, str) or not branch:
        return None, f"the work record of {key} names no branch: no check ran"
    return branch, None


def verdict_path(out: str | None, item: str | None, sha: str, kind: str = "fast") -> Path | None:
    """Step 7 (F37): --out, else one file per item and sha (fast.json, e2e.json)."""
    if out:
        return Path(out)
    if item and HEX40.match(sha or ""):
        return orch_dir() / "gates" / item / sha / f"{kind}.json"
    return None


def write_verdict(path: Path, res: dict) -> None:
    """Temp file in the same directory, fsync, rename, fsync the directory: a reader sees the old
    verdict or the new one, never half of one."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=path.name + ".", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(json.dumps(res, ensure_ascii=False, indent=2) + "\n")
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
        dfd = os.open(str(path.parent), os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
        try:
            os.fsync(dfd)
        finally:
            os.close(dfd)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


def shown(path: Path) -> str:
    """A path as a record names it: relative to ORCH_DIR when under it (gates/<K>/<sha>/…)."""
    try:
        return str(path.resolve().relative_to(orch_dir().resolve()))
    except ValueError:
        return str(path)


def print_report(res: dict) -> None:
    print(f"gate {res['verdict'].upper()}  {res['sha'][:12] or '?'}  base {res['base']} "
          f"{(res['base_sha'] or '?')[:12]}  merge-base {(res['merge_base'] or '?')[:12]}  "
          f"behind {res['behind'] if res['behind'] is not None else '?'}")
    if res.get("reason"):
        print(f"  unknown  {res['reason']}")
    for c in res["checks"]:
        print(f"  {c['status']:<8} {c['check']:<20} {c['detail']}")
        for line in c["excerpt"][:6]:
            print(f"           | {line}")


def main(argv: list[str], run=None) -> int:
    import argparse
    ap = argparse.ArgumentParser(
        prog="gate.py", description="The fast gate of one worktree, for one commit "
                                    "(docs/loop-v2.md §7.1).",
        epilog="exit: 0 green, 1 red, 2 usage, 6 unknown")
    ap.add_argument("--worktree", required=True)
    ap.add_argument("--base", default=None,
                    help="<remote>/<branch>, fetched (default $UPSTREAM_REMOTE/$BASE_BRANCH)")
    ap.add_argument("--item", help="the work item: its branch is checked, its verdict file written")
    ap.add_argument("--expect-sha", help="the commit the caller wants gated (else unknown)")
    ap.add_argument("--target-dir", help="CARGO_TARGET_DIR for every cargo call")
    ap.add_argument("--branch", help="the branch the worktree must be on (default: the item's)")
    ap.add_argument("--cap", type=int, default=None)
    ap.add_argument("--only", default=None, help="comma separated check ids: " + ",".join(CHECKS))
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--out", default=None)
    ap.add_argument("--no-fetch", action="store_true", help="use the last fetched base")
    a = ap.parse_args(argv)
    base = a.base or default_base()
    try:
        split_base(base)
    except ValueError as exc:
        ap.error(str(exc))
    if a.item is not None and not rules.valid_key(a.item):
        ap.error(f"--item {a.item!r} is not a work item key")
    if a.expect_sha is not None and not SHA_ARG.match(a.expect_sha.lower()):
        ap.error(f"--expect-sha must be a commit sha (7 to 40 hex digits), not {a.expect_sha!r}")
    if a.branch is not None:
        try:
            rules.fetch_argv("origin", a.branch)  # the one rule of a safe branch name
        except ValueError as exc:
            ap.error(str(exc))
    only = None
    if a.only is not None:
        only = [x.strip() for x in a.only.split(",") if x.strip()]
        bad = [x for x in only if x not in CHECKS]
        if not only or bad:
            ap.error(f"--only takes check ids among {','.join(CHECKS)}; unknown: {bad}")
        if a.item:
            ap.error("--only is a partial gate, and a partial gate is never an item's verdict")
    target = str(Path(a.target_dir).resolve()) if a.target_dir else None
    branch, refuse = a.branch, None
    if branch is None and a.item:
        branch, refuse = item_branch(a.item)
    res = run_gate(Path(a.worktree), base, run=run, cap=a.cap, only=only,
                   expect_sha=a.expect_sha, target_dir=target, fetch=not a.no_fetch,
                   item=a.item, branch=branch, refuse=refuse)
    path = verdict_path(a.out, a.item, res["sha"])                   # 7
    if path is not None:
        res["file"] = shown(path)
        try:
            write_verdict(path, res)
        except OSError as exc:
            res.update(verdict="unknown", file=None,
                       reason=f"the verdict file {path} could not be written: {exc}")
    verdict = fast_record(res) if a.item else None                  # 8
    budget_fn = budget_writer(res, a.item) if res.get("budget") else None
    res["recorded"] = None
    if verdict is not None or budget_fn is not None:
        why = record_verdict(a.item, "fast", verdict, budget_fn=budget_fn, sha=res["sha"],
                             verdict=res["verdict"])
        res["recorded"] = why is None
        if why:
            res["record_error"] = why
            print(f"gate: {why}", file=sys.stderr)
    if a.json:
        print(json.dumps(res, ensure_ascii=False, indent=2))
    else:
        print_report(res)
    if res["recorded"] is False:
        return 6
    return {"green": 0, "red": 1, "unknown": 6}[res["verdict"]]


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
