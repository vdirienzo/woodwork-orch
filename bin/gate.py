#!/usr/bin/env python3
"""gate.py - the fast gate of one worktree, in one call.

WHY: the upstream's CI cannot gate us (pull-only permission: a fork PR sits in `action_required`
until the maintainer approves it), so the truth has to be local. The full `python3 build.py` is
the second gate and it is serialized; this one is what runs on every push and answers in seconds.

WHAT IT CHECKS
  1. the tree is clean (a verdict on a dirty tree is not the verdict of a commit)
  2. `cargo fmt --check`
  3. `cargo clippy --all-targets -- -D warnings`
  4. `cargo test`
  5. the packed manifest: bytes now, the delta against the base, and the cap
  6. `examples/` is untouched by a change that is not about the examples
  7. generated files are not hand-edited (`solidcraft-workshop.json` only with a version bump)
  8. every `x-solidcraft-help` link resolves to a heading that exists
  9. a warning (not a failure) when `src/` changed and `docs/usage.md` did not

The verdict is per sha in `bin/publish.py`: a fast gate that ran on another commit is `unknown`.

USAGE
  python3 bin/gate.py --worktree .worktrees/fix-299 --base origin/develop
  python3 bin/gate.py --worktree . --json --out gates/slot-1/fast.json

EXIT CODES
  0 green   1 red   6 unknown (something could not be checked - never a red, never a green)
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import budget  # noqa: E402

GENERATED = ("examples/kitchen.sc", "examples/kitchen-cutlist.csv", "docs/banner.png",
             "solidcraft-workshop.json")
CARGO_ENV = {"CARGO_INCREMENTAL": "0"}


@dataclass
class Result:
    name: str
    status: str            # ok | warn | red | unknown | skip
    detail: str = ""
    excerpt: list[str] = field(default_factory=list)

    def as_dict(self) -> dict:
        return {"check": self.name, "status": self.status, "detail": self.detail,
                "excerpt": self.excerpt}


class Runner:
    """A process, plus the honesty rule: 'could not run' is not 'failed'."""

    def __init__(self, timeout: int = 2400):
        self.timeout = timeout

    def __call__(self, argv: list[str], cwd: Path, env: dict | None = None) -> tuple[int, str]:
        e = dict(os.environ, **CARGO_ENV)
        e["PATH"] = os.pathsep.join([str(Path.home() / ".cargo" / "bin"), e.get("PATH", "")])
        if env:
            e.update(env)
        try:
            p = subprocess.run(argv, cwd=str(cwd), capture_output=True, text=True,
                               timeout=self.timeout, env=e)
            return p.returncode, (p.stdout or "") + (p.stderr or "")
        except FileNotFoundError:
            return 127, f"{argv[0]}: not found"
        except subprocess.TimeoutExpired:
            return 124, f"{argv[0]}: timed out after {self.timeout}s"


def _tail(text: str, lines: int = 25) -> list[str]:
    return text.strip().splitlines()[-lines:]


def _status(rc: int) -> str:
    if rc == 0:
        return "ok"
    if rc in (124, 126, 127):
        return "unknown"
    return "red"


# --- the checks -------------------------------------------------------------------------------

def check_clean(run, wt: Path, base: str) -> Result:
    rc, out = run(["git", "status", "--porcelain"], wt)
    if rc != 0:
        return Result("clean tree", "unknown", out.strip()[:200])
    if out.strip():
        return Result("clean tree", "red", "uncommitted changes: the verdict would be on a tree "
                                           "that is not the commit", _tail(out))
    return Result("clean tree", "ok", "no uncommitted change")


def check_cargo(name: str, argv: list[str], run, wt: Path) -> Result:
    rc, out = run(argv, wt)
    st = _status(rc)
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


def check_budget(run, wt: Path, base: str, cap: int) -> Result:
    res = budget.report(wt, cap, base, run)
    if "packed" not in res:
        return Result("manifest budget", "unknown", res.get("reason", "no measurement"))
    detail = f"packed {res['packed']} / {res['cap']} ({res['room']} free)"
    if "delta" in res:
        detail += f", {res['delta']:+d} vs {res['base']}"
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


def check_base(run, wt: Path, diff_base: str, base: str) -> Result:
    """How far behind the base this branch is. A warning: it needs a rebase, not a fix."""
    rc, out = run(["git", "rev-list", "--count", f"{diff_base}..{base}"], wt)
    if rc != 0 or not out.strip().isdigit():
        return Result("base", "skip", "the distance to the base could not be read")
    behind = int(out.strip())
    if behind == 0:
        return Result("base", "ok", f"up to date with {base}")
    return Result("base", "warn", f"{behind} commit(s) behind {base}: rebase before publishing")


def check_examples(run, wt: Path, base: str) -> Result:
    rc, out = run(["git", "diff", "--name-only", base, "--", "examples/"], wt)
    if rc != 0:
        return Result("examples untouched", "unknown", out.strip()[:200])
    changed = [l for l in out.splitlines() if l.strip()]
    if changed:
        return Result("examples untouched", "red",
                      "the sample kitchen changed: it is the canary for 'the default did not move'",
                      changed)
    return Result("examples untouched", "ok", "")


def check_generated(run, wt: Path, base: str) -> Result:
    rc, out = run(["git", "diff", "--name-only", base], wt)
    if rc != 0:
        return Result("generated files", "unknown", out.strip()[:200])
    changed = [l for l in out.splitlines() if l.strip()]
    hits = [c for c in changed if c in GENERATED and not c.startswith("examples/")]
    if not hits:
        return Result("generated files", "ok", "")
    # solidcraft-workshop.json is rewritten by build.py when the version changes: that is legal.
    version_moved = False
    if "solidcraft-workshop.json" in hits:
        rc1, now = run(["git", "show", "HEAD:plugin.json"], wt)
        rc2, old = run(["git", "show", f"{base}:plugin.json"], wt)
        if rc1 == 0 and rc2 == 0:
            try:
                version_moved = json.loads(now)["version"] != json.loads(old)["version"]
            except (json.JSONDecodeError, KeyError):
                version_moved = False
    bad = [h for h in hits if not (h == "solidcraft-workshop.json" and version_moved)]
    if bad:
        return Result("generated files", "red",
                      "hand-edited generated file(s): build.py owns them", bad)
    return Result("generated files", "ok", "solidcraft-workshop.json follows a version bump")


def check_docs(run, wt: Path, base: str) -> Result:
    rc, out = run(["git", "diff", "--name-only", base], wt)
    if rc != 0:
        return Result("docs updated", "unknown", out.strip()[:200])
    changed = [l for l in out.splitlines() if l.strip()]
    visible = [c for c in changed if c.startswith("src/") or c == "plugin.json"]
    if not visible:
        return Result("docs updated", "skip", "nothing a user can see changed")
    if any(c.startswith("docs/usage.md") for c in changed):
        return Result("docs updated", "ok", "docs/usage.md changed")
    return Result("docs updated", "warn",
                  "src/ or plugin.json changed without docs/usage.md: the reviewer decides")


# --- the gate ---------------------------------------------------------------------------------

def run_gate(worktree: Path, base: str = "origin/develop", run=None, cap: int | None = None,
             only: list[str] | None = None) -> dict:
    run = run or Runner()
    cap = cap or int(os.environ.get("MANIFEST_CAP", budget.CAP))
    wt = Path(worktree).resolve()
    # The change is what THIS branch changed. Diffing against a base that moved shows the base's
    # own commits as if they were ours: measured 2026-12-01, a branch 14 commits behind read
    # `examples/` and `docs/banner.png` as changed. The merge-base is the truthful base; being
    # behind is reported as its own check, never as a red.
    mb_rc, mb_out = run(["git", "merge-base", base, "HEAD"], wt)
    diff_base = mb_out.strip() if mb_rc == 0 and mb_out.strip() else base
    checks = [
        ("clean", lambda: check_clean(run, wt, base)),
        ("fmt", lambda: check_cargo("cargo fmt", ["cargo", "fmt", "--check"], run, wt)),
        ("clippy", lambda: check_cargo("cargo clippy",
                                       ["cargo", "clippy", "--all-targets", "--", "-D", "warnings"],
                                       run, wt)),
        ("test", lambda: check_cargo("cargo test", ["cargo", "test", "--quiet"], run, wt)),
        ("budget", lambda: check_budget(run, wt, base, cap)),
        ("base", lambda: check_base(run, wt, diff_base, base)),
        ("examples", lambda: check_examples(run, wt, diff_base)),
        ("generated", lambda: check_generated(run, wt, diff_base)),
        ("links", lambda: check_links(run, wt)),
        ("docs", lambda: check_docs(run, wt, diff_base)),
    ]
    results = []
    for name, fn in checks:
        if only and name not in only:
            continue
        try:
            results.append(fn())
        except Exception as exc:  # a check that raises could not check: unknown, never red
            results.append(Result(name, "unknown", f"the check raised: {exc}"))
    statuses = {r.status for r in results}
    if "red" in statuses:
        verdict = "red"
    elif "unknown" in statuses:
        verdict = "unknown"
    else:
        verdict = "green"
    sha = run(["git", "rev-parse", "HEAD"], wt)[1].strip()[:40]
    out = {"verdict": verdict, "sha": sha, "base": base, "worktree": str(wt),
           "cap": cap, "checks": [r.as_dict() for r in results]}
    _record_budget(out)
    return out


def _record_budget(res: dict) -> None:
    """Hand the measured budget to the selector. Only when ORCH_DIR is set: a test that runs the
    gate in process must not write the real state."""
    orch = os.environ.get("ORCH_DIR")
    if not orch:
        return
    for c in res["checks"]:
        if c["check"] != "manifest budget" or c["status"] != "ok":
            continue
        m = re.search(r"packed (\d+) / (\d+)", c["detail"])
        if not m:
            return
        target = Path(orch) / "state" / "budget.json"
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(json.dumps({"packed": int(m.group(1)), "cap": int(m.group(2)),
                                      "sha": res["sha"], "base": res["base"],
                                      "measured_at": __import__("time").strftime(
                                          "%Y-%m-%dT%H:%M:%SZ", __import__("time").gmtime())},
                                     indent=2) + "\n", encoding="utf-8")


def print_report(res: dict) -> None:
    print(f"gate {res['verdict'].upper()}  {res['sha'][:12]}  base {res['base']}")
    for c in res["checks"]:
        print(f"  {c['status']:<8} {c['check']:<20} {c['detail']}")
        for line in c["excerpt"][:6]:
            print(f"           | {line}")


def main(argv: list[str]) -> int:
    import argparse
    ap = argparse.ArgumentParser()
    ap.add_argument("--worktree", required=True)
    ap.add_argument("--base", default="origin/develop")
    ap.add_argument("--cap", type=int, default=None)
    ap.add_argument("--only", default=None, help="comma separated check names")
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--out", default=None)
    a = ap.parse_args(argv)
    res = run_gate(Path(a.worktree), a.base, cap=a.cap,
                   only=a.only.split(",") if a.only else None)
    if a.out:
        out = Path(a.out)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(json.dumps(res, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    if a.json:
        print(json.dumps(res, ensure_ascii=False, indent=2))
    else:
        print_report(res)
    return {"green": 0, "red": 1, "unknown": 6}[res["verdict"]]


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
