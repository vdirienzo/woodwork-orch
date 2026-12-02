#!/usr/bin/env python3
"""brief.py - the brief of one item: what its agent (or its human) has to do, assembled from the
state, verbatim, and the same bytes for the same inputs.

WHY: v1 had an agent write the brief (F42): a paid, unreproducible summary of text already on
disk, and nothing recorded which body it summarised, so a maintainer who rewrote an issue changed
nothing downstream (F41). The brief is a script now. The findings and the issue body are quoted
VERBATIM from the snapshot, and the item records `rules.brief_inputs` (the round, the digest of
the bodies, the red verdicts, the answers): the engine compares that record with a fresh
computation and briefs again when they differ.

WHAT (docs/loop-v2.md §7.2)
  inputs   one state.read_many: work/<K>, queue, snapshot, answers, prs
  lane     an open round → a fix brief, briefs/work/<K>/r<n>-fix.md; else the item's issue → an
           issue brief, briefs/work/<K>/implement.md; else exit 1
  content  the digest of the inputs; the pull request; every round task with its id, where it
           was posted, URL, path:line and its body VERBATIM, found by the task's `source` (M9:
           inline → pr_comments, review → pr_reviews, conversation → issue_comments); the issue
           verbatim (issue lane); the area docs; the last red verdicts with their failing checks;
           the answered questions; the commands; the rules (M11: no checkout or switch to another
           branch); the report path (the run files it under its visit afterwards, Minor 21); the
           final message; and, in both lanes, every issue of the item whose body changed since
           the item recorded it, verbatim, saying so (Minor 20). No clock and no unordered set in
           it: same inputs, same bytes (F42).
  Q2, B6   only CodeRabbit tasks reach an agent: a maintainer or legacy task found in a round is
           left out (and named as left out, for the human).
  held     only the round tasks the item still holds (taken by it) are briefed: one a human has
           dismissed or closed needs no body (AG-7). A held finding missing from a snapshot
           fetched after it was posted was deleted on GitHub: a placeholder says so; a snapshot
           older than the finding cannot tell, and that is exit 6.
  clock    the content reads no clock: the one clock read is _stamp(), for W:brief.at and the
           answers' consumed_at (AG-4).
  writes   the file first (temp + rename, only when its bytes change), then ONE transaction:
           W:brief = {path, at, inputs, answers}, W:issue_bodies[<n>] for every issue it embedded
           (both lanes, Minor 20), and consumed_at of the answers it embedded (informational, M5). A crash in between leaves a brief whose inputs
           are not recorded: the engine briefs again. No git, no network, no subprocess (M15).

USAGE
  python3 bin/brief.py --item K [--out PATH] [--dry-run]

EXIT CODES
  0 written (or unchanged)   1 no open round and no issue, or no such item (nothing to brief)
  2 usage   6 a needed body is not in the snapshot, the state cannot be read, or the brief
  cannot be written (AG-8)
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sys
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))
import rules  # noqa: E402  brief_inputs, task_source, valid_key, TASK_KINDS_FOR_ROUNDS
import state  # noqa: E402  the one writer of state/

SOURCES = {"inline": "pr_comments", "review": "pr_reviews", "conversation": "issue_comments"}
WHERE = {"inline": "an inline comment on the diff", "review": "a review body",
         "conversation": "the pull request's conversation"}
VERDICTS = (("fast", "the fast gate"), ("e2e", "the e2e build"), ("review", "the review"))
AREA = re.compile(r"^src/([A-Za-z0-9_-]+)/")
PRODUCT_RULES = (
    "AGENTS.md",
    "CONTRIBUTING.md",
    ".agents/skills/woodwork-contributing/SKILL.md",
    ".agents/skills/woodwork-tests/SKILL.md",
)
FIX_SKILL = ".agents/skills/woodwork-review-loop/SKILL.md"
SHOTS_SKILL = ".agents/skills/woodwork-screenshots/SKILL.md"
SHOTS_NOTE = ("read its rules; never run scripts/pr_shots.py --upload raw in this clone, where "
              "origin is upstream and fork is ours: a wrapper that pushes to fork's pr-media is "
              "a pending orchestrator task; `No picture: <reason>` is valid when nothing is "
              "visible")
SRC_PATH = re.compile(r"\bsrc/[A-Za-z0-9_./-]+\b")
EXCERPT_LINES = 40
TEXT_MAX = 20000
STATUS = "status: DONE, status: DONE_WITH_CONCERNS, status: NEEDS_CONTEXT or status: BLOCKED"


class Nothing(Exception):
    """Exit 1: nothing to brief (no open round and no issue, or no such item)."""


class Missing(Exception):
    """Exit 6: a body the brief needs is not in the snapshot (or the state is inconsistent)."""


@dataclass
class Brief:
    text: str
    path: str                 # relative to ORCH_DIR: briefs/work/<K>/r<n>-fix.md | implement.md
    inputs: dict
    answers: list
    issue_bodies: dict        # {"<n>": body_sha256} of every issue it embedded (Minor 20)


def _stamp() -> str:
    """Now, for W:brief.at and consumed_at: the only clock brief.py reads (AG-4: the content
    never depends on it; record() alone calls it)."""
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def digest(value) -> str:
    canonical = json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return "sha256:" + hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def fenced(text: str) -> str:
    """The text verbatim, in a fence longer than any run of backticks inside it, so a body that
    carries its own ``` or ```` fences cannot close ours."""
    longest = max((len(m.group(0)) for m in re.finditer(r"`+", text)), default=0)
    bar = "`" * max(3, longest + 1)
    return f"{bar}\n{text}\n{bar}"


# -- the parts -----------------------------------------------------------------------------------

def round_tasks(item: dict, queue: list) -> tuple[list[dict], list[str], list[str]]:
    """The round's tasks an agent may see, in the round's order; the ids left out (Q2: only
    CodeRabbit findings; B6: never a legacy one); and the ids no longer held (AG-7: a task a
    human dismissed or closed is not briefed, and needs no body). A round task the queue lost
    is Missing."""
    by_id = {str(t.get("id")): t for t in queue if isinstance(t, dict)}
    shown, left_out, closed = [], [], []
    for tid in (item.get("round") or {}).get("tasks") or []:
        task = by_id.get(str(tid))
        if task is None:
            raise Missing(f"round task {tid} is not in the queue")
        if task.get("status") != "taken" or task.get("taken_by") not in (None, item.get("key")):
            closed.append(f"{tid} ({task.get('status')})")
        elif task.get("kind") in rules.TASK_KINDS_FOR_ROUNDS and not task.get("legacy"):
            shown.append(task)
        else:
            left_out.append(str(tid))
    return shown, left_out, closed


def finding(task: dict, snapshot: dict) -> dict:
    """The snapshot entry of a CodeRabbit task, looked up by its source (M9) and comment id. A
    finding a snapshot fetched after it was posted does not have was deleted on GitHub: an entry
    marked gone (AG-7). A snapshot that cannot tell (fetched before it, or no dates) is Missing."""
    source = rules.task_source(task)
    mapping = snapshot.get(SOURCES[source]) if isinstance(snapshot.get(SOURCES[source]),
                                                          dict) else {}
    pr, cid = task.get("pr"), str(task.get("id")).rsplit("-", 1)[-1]
    for entry in mapping.get(str(pr)) or []:
        if isinstance(entry, dict) and str(entry.get("id")) == cid:
            return entry
    fetched, posted = snapshot.get("fetched_at"), task.get("created_at")
    if isinstance(fetched, str) and isinstance(posted, str) and fetched > posted:
        return {"gone": True, "fetched_at": fetched}
    raise Missing(f"{task.get('id')}: its {source} body is not in the snapshot "
                  f"({SOURCES[source]}[{pr}], id {cid})")


def pr_entry(item: dict, prs: dict, snapshot: dict | None) -> dict | None:
    pr = item.get("pr")
    if pr is None:
        return None
    entry = prs.get(str(pr)) if isinstance(prs, dict) else None
    if isinstance(entry, dict):
        return entry
    for e in (snapshot or {}).get("prs") or []:
        if isinstance(e, dict) and e.get("number") == pr:
            return e
    return None


def task_section(i: int, task: dict, entry: dict) -> list[str]:
    source = rules.task_source(task)
    where = WHERE[source]
    if task.get("path"):
        where += f", {task['path']}" + (f":{task['line']}" if task.get("line") is not None else "")
    lines = [f"### {i}. {task['id']}", "", f"- from: {where}",
             f"- url: {task.get('source_url') or entry.get('url') or '(none)'}",
             f"- posted: {task.get('created_at') or '(unknown)'}"
             + (" (stale: older than the pull request's last push)" if task.get("stale") else "")]
    if entry.get("gone"):
        return lines + [f"- note: this finding is no longer on GitHub (the snapshot of "
                        f"{entry['fetched_at']} does not have it): dismiss it, saying so", ""]
    body = entry.get("body") or ""
    if task.get("body_sha256") and hashlib.sha256(body.encode("utf-8")).hexdigest() \
            != task["body_sha256"]:
        lines.append("- note: CodeRabbit edited this body after it was queued; this is the "
                     "current one")
    if entry.get("body_truncated"):
        lines.append("- note: the snapshot truncated this body; read the rest at the url")
    return lines + ["", fenced(body), ""]


def areas(item: dict, pr: dict | None, tasks: list[dict]) -> list[str]:
    files = list((pr or {}).get("files") or []) + [t.get("path") for t in tasks]
    found = sorted({m.group(1) for f in files if isinstance(f, str) for m in [AREA.match(f)] if m})
    return [f"docs/dev/{a}.md" for a in found] + ["docs/dev/known-limits.md"]


def changed_files(pr: dict | None, tasks: list[dict], issue: dict | None) -> list[str]:
    """The files the change touches, as far as the brief knows them: the pull request's file list
    and the findings' paths; before a pull request exists, the `src/...` and `plugin.json` the
    issue body names in its Where section."""
    files = list((pr or {}).get("files") or []) + [t.get("path") for t in tasks]
    if issue is not None:
        body = issue.get("body") or ""
        files += SRC_PATH.findall(body)
        if re.search(r"\bplugin\.json\b", body):
            files.append("plugin.json")
    return [f for f in files if isinstance(f, str)]


def visible(files: list[str]) -> bool:
    """A change the user can see: `src/` or `plugin.json`. A text-only change (docs, a test file)
    is not visible and needs no picture."""
    return any(f == "plugin.json" or f.startswith("src/") for f in files)


def read_first(fix: bool, files: list[str]) -> list[str]:
    """The product's own contract and skills, before the area docs: the developer's current rules
    live there, not only in prompts/*.md (reports/skills-comparison-2026-12-02.md)."""
    out = [f"- {d} (in the product worktree)" for d in PRODUCT_RULES]
    if fix:
        out.append(f"- {FIX_SKILL} (in the product worktree)")
    if visible(files):
        out.append(f"- {SHOTS_SKILL} (in the product worktree: {SHOTS_NOTE})")
    return out


def red_verdicts(item: dict, root: Path) -> list[str]:
    verdicts = item.get("verdicts") if isinstance(item.get("verdicts"), dict) else {}
    out = []
    for kind, label in VERDICTS:
        v = verdicts.get(kind)
        if not (isinstance(v, dict) and v.get("verdict") == "red"):
            continue
        out += [f"### {label}: red at {str(v.get('sha') or '')[:7] or '(no sha)'}", ""]
        if v.get("failed"):
            out.append("failed: " + ", ".join(str(x) for x in v["failed"]))
        out += verdict_file(v.get("file"), root) + [""]
    return out


def verdict_file(name, root: Path) -> list[str]:
    """The failing checks of a verdict file, or the review report verbatim."""
    if not name:
        return ["(no verdict file is recorded)"]
    path = (root / name) if not Path(name).is_absolute() else Path(name)
    try:
        path.resolve().relative_to(root.resolve())
        raw = path.read_text(encoding="utf-8", errors="replace")
    except (OSError, ValueError) as exc:
        return [f"(the verdict file {name} cannot be read: {exc.__class__.__name__})"]
    try:
        doc = json.loads(raw)
    except json.JSONDecodeError:
        doc = None
    if not isinstance(doc, dict):
        return [f"from {name}:", "", fenced(raw[:TEXT_MAX])]
    lines = [f"from {name}:"]
    checks = [c for c in doc.get("checks") or [] if isinstance(c, dict)
              and c.get("status") == "red"]
    for c in checks:
        lines.append(f"- {c.get('check') or c.get('id')}: {c.get('detail') or ''}".rstrip())
        excerpt = c.get("excerpt") or []
        if excerpt:
            lines += ["", fenced("\n".join(str(x) for x in excerpt[-EXCERPT_LINES:])), ""]
    if not checks:
        for key in ("summary", "reason"):
            if doc.get(key):
                lines.append(f"- {key}: {doc[key]}")
        for key in ("excerpt", "tail", "dirty_after"):
            value = doc.get(key)
            if value:
                text = "\n".join(str(x) for x in value) if isinstance(value, list) else str(value)
                lines += ["", f"{key}:", fenced(text[-TEXT_MAX:]), ""]
    return lines


def changed_issues(item: dict, snapshot: dict) -> list[dict]:
    """The item's issues whose body in the snapshot is not the one the item recorded
    (W:issue_bodies): what `issue_body_changed` fires on. By issue number."""
    issues = {e.get("number"): e for e in snapshot.get("issues") or [] if isinstance(e, dict)}
    out = []
    for n, recorded in sorted((item.get("issue_bodies") or {}).items(),
                              key=lambda kv: (len(str(kv[0])), str(kv[0]))):
        entry = issues.get(int(n)) if str(n).isdigit() else None
        if entry is not None and entry.get("body_sha256") != recorded:
            out.append(entry)
    return out


def answered(item: dict, answers: dict) -> list[tuple[str, dict]]:
    """The item's answered questions, by id: what rules.brief_inputs counts, consumed or not."""
    key = item.get("key")
    return sorted((qid, q) for qid, q in answers.items()
                  if isinstance(q, dict) and q.get("subject") == key and q.get("answer") is not None)


COMMANDS = [
    "- `cargo fmt --check` (when it complains: `cargo fmt`, then commit)",
    "- `cargo clippy --all-targets -- -D warnings`",
    "- `cargo test --quiet`",
    "- `python3 build.py <name>`: only the cases whose name matches what you touched; never the "
    "whole `python3 build.py` (the orchestrator's heavy lane runs it, one build at a time)",
]
RULES_FIX = [
    "- Commit only, on top of the branch as it is: never push, pull or fetch; never rebase, "
    "merge, amend, reset or stash; never create a branch, and never `git checkout` or "
    "`git switch` to another one.",
    "- Never open, edit or close a pull request; never comment, reply or resolve anything on "
    "GitHub; never run `gh`.",
    "- Never edit a generated file (`examples/`, `docs/images/`, `docs/banner.png`, "
    "`solidcraft-workshop.json`) nor the tracked `CLAUDE.md`.",
    "- Leave the worktree clean: at the end `git status --porcelain` prints nothing.",
]
RULES_IMPLEMENT = [
    "- One commit on this branch, pushed to the fork as prompts/implement.md says; never "
    "rebase or merge; never create a branch, and never `git checkout` or `git switch` to "
    "another one.",
    "- Never open, edit or close a pull request and never comment on GitHub: a later node "
    "publishes.",
    "- Never edit a generated file (`examples/`, `docs/images/`, `docs/banner.png`, "
    "`solidcraft-workshop.json`) nor the tracked `CLAUDE.md`.",
    "- Leave the worktree clean: at the end `git status --porcelain` prints nothing.",
]


def build(item: dict, queue: list, snapshot: dict | None, answers: dict, prs: dict,
          root: Path) -> Brief:
    key = item.get("key")
    rnd = item.get("round") if isinstance(item.get("round"), dict) else None
    fix = bool(rnd) and rnd.get("closed_at") is None
    if not fix and item.get("issue") is None:
        raise Nothing(f"{key} has no open round and no issue: nothing to brief")
    if not isinstance(snapshot, dict):
        raise Missing("there is no snapshot: the bodies are not known")
    inputs = rules.brief_inputs(item, queue, snapshot, answers)
    node = "fix" if fix else "implement"
    pr = pr_entry(item, prs, snapshot)
    n = (rnd or {}).get("n")
    n = n if isinstance(n, int) and not isinstance(n, bool) and n >= 0 else 0
    report = rules.report_path(root / "reports" / "work" / str(key), n, node)   # no visit (v2.2)
    tasks, left_out, closed, issue = [], [], [], None
    changed = changed_issues(item, snapshot)

    if fix:
        title = f"# Brief: {key}, fix round {rnd.get('n')} of pull request #{item.get('pr')}"
        tasks, left_out, closed = round_tasks(item, queue)
        bodies = [(task, finding(task, snapshot)) for task in tasks]   # every body, or Missing
    else:
        issue = next((e for e in snapshot.get("issues") or [] if isinstance(e, dict)
                      and e.get("number") == item.get("issue")), None)
        if issue is None:
            raise Missing(f"issue #{item.get('issue')} is not in the snapshot")
        title = f"# Brief: {key}, implement issue #{item.get('issue')}"

    files = changed_files(pr, tasks, issue)
    out = [title, "", f"inputs: {digest(inputs)}",
           f"worktree: {item.get('worktree')} (branch {item.get('branch')})", ""]
    if pr is not None:
        out += ["## The pull request", "", f"#{pr.get('number')} {pr.get('title') or ''}".rstrip(),
                f"branch {pr.get('head') or item.get('branch')} into {pr.get('base') or '?'}",
                "files: " + (", ".join(pr.get("files") or []) or "(none listed)"), ""]
    if fix:
        out += ["## The tasks of this round (CodeRabbit findings, quoted verbatim)", ""]
        if not bodies:
            out += ["(no CodeRabbit task to work on in this round)", ""]
        for i, (task, entry) in enumerate(bodies, 1):
            out += task_section(i, task, entry)
        if left_out:
            out += ["Left out, not yours (a maintainer's comment, or a finding from before the "
                    "first v2 triage: a human handles it): " + ", ".join(left_out), ""]
        if closed:
            out += ["Closed already, not yours any more: " + ", ".join(closed), ""]
    else:
        body = issue.get("body") or ""
        out += ["## The issue, verbatim (the issue body is the specification)", "",
                f"#{issue.get('number')} {issue.get('title') or ''}".rstrip(), ""]
        if any(e is issue for e in changed):
            out += ["Its body changed since this item recorded it: this is the new one.", ""]
        out += [fenced(body), ""]
        if issue.get("body_truncated"):
            out += ["(the snapshot truncated this body: read the rest on GitHub)", ""]
    for entry in changed:
        if entry is issue:
            continue
        out += [f"## Issue #{entry.get('number')} changed since this item recorded it: its new "
                "body, verbatim", "", f"#{entry.get('number')} {entry.get('title') or ''}".rstrip(),
                "", fenced(entry.get("body") or ""), ""]
        if entry.get("body_truncated"):
            out += ["(the snapshot truncated this body: read the rest on GitHub)", ""]
    out += ["## Read first", ""] + read_first(fix, files) + \
           [f"- {d} (in the worktree, when it exists)" for d in areas(item, pr, tasks)] + [""]
    red = red_verdicts(item, root)
    if red:
        out += ["## The last red verdicts (what failed last time)", ""] + red
    qas = answered(item, answers)
    if qas:
        out += ["## Questions and answers", ""]
        for qid, q in qas:
            out += [f"### {qid}", "", "The question:", "", fenced(str(q.get("question") or "")),
                    "", "The answer:", "", fenced(str(q.get("answer"))), ""]
    out += ["## The commands", ""] + COMMANDS + [""]
    out += ["## The rules", ""] + (RULES_FIX if fix else RULES_IMPLEMENT) + [""]
    out += ["## Your report", "", f"Write it to {report} (outside the worktree; never inside it).",
            ""]
    if fix:
        out += ["## Your final message", "",
                "As prompts/fix.md says: a few lines of summary; then `commit <the short sha of "
                "HEAD>` (or `commit none`); then one line per task, in this order, each `task "
                "<id>: fixed` or `task <id>: dismissed: <reason>`:", ""]
        out += [f"- {t['id']}" for t in tasks] or ["(no task)"]
        out += ["", f"and last, alone and unformatted, the status line: {STATUS}.", ""]
    else:
        out += ["## Your final message", "",
                "As prompts/implement.md says; its last line is the status line, alone and "
                f"unformatted: {STATUS}.", ""]
    qids = [qid for qid, _ in qas]
    path = f"briefs/work/{key}/" + (f"r{rnd.get('n')}-fix.md" if fix else "implement.md")
    embedded = {str(e.get("number")): e.get("body_sha256") for e in changed}
    if issue is not None:
        embedded[str(issue.get("number"))] = issue.get("body_sha256")
    return Brief("\n".join(out).rstrip("\n") + "\n", path, inputs, qids, embedded)


# -- writing -------------------------------------------------------------------------------------

def write_file(path: Path, text: str) -> bool:
    """Atomic (temp + rename), and only when the bytes change. True when written."""
    data = text.encode("utf-8")
    try:
        if path.read_bytes() == data:
            return False
    except OSError:
        pass
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=path.name + ".", suffix=".tmp")
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)
    return True


def record(key: str, b: Brief, rel_path: str) -> bool:
    """One transaction: W:brief, W:issue_bodies of every embedded issue (both lanes), consumed_at
    of the embedded answers. Nothing changes when nothing differs. True when something was
    written."""
    now = _stamp()
    wrote = False
    with state.transaction("brief", item=key) as tx:
        rec = tx.read(f"work/{key}")
        if not isinstance(rec, dict):
            raise Missing(f"work/{key} vanished while the brief was written")
        new = dict(rec)
        old = rec.get("brief") if isinstance(rec.get("brief"), dict) else {}
        want = {"path": rel_path, "inputs": b.inputs, "answers": b.answers}
        if {k: old.get(k) for k in want} != want:
            new["brief"] = {**want, "at": now}
        bodies = dict(rec.get("issue_bodies") or {})
        if any(bodies.get(n) != sha for n, sha in b.issue_bodies.items()):
            bodies.update(b.issue_bodies)
            new["issue_bodies"] = bodies
        if new != rec:
            tx.write(f"work/{key}", new, "brief:record", item=key, path=rel_path)
            wrote = True
        answers = tx.read("answers", {})
        consumed = []
        if isinstance(answers, dict):
            for qid in b.answers:
                q = answers.get(qid)
                if isinstance(q, dict) and q.get("consumed_at") is None:
                    q["consumed_at"] = now
                    consumed.append(qid)
        if consumed:
            tx.write("answers", answers, "brief:consume", item=key, answers=consumed)
            wrote = True
    return wrote


# -- the command line ----------------------------------------------------------------------------

def parse_args(argv: list[str]) -> argparse.Namespace:
    ap = argparse.ArgumentParser(prog="brief.py", description="The brief of one item, verbatim "
                                 "and deterministic (docs/loop-v2.md §7.2).")
    ap.add_argument("--item", required=True)
    ap.add_argument("--out", default=None, help="write here instead of briefs/work/<K>/…")
    ap.add_argument("--dry-run", action="store_true", help="print the brief; write nothing")
    a = ap.parse_args(argv)
    if not rules.valid_key(a.item):
        ap.error(f"--item {a.item!r} is not an item key")
    return a


def load(key: str) -> tuple:
    """(item, queue, snapshot, answers, prs) from one consistent read, or SystemExit(6)."""
    cut = state.read_many([f"work/{key}", "queue", "snapshot", "answers", "prs"])
    for name, (value, _) in cut.items():
        if isinstance(value, state.Corrupt):
            raise state.StateError(f"{name} cannot be read: {value.error}")
    item, queue, snapshot, answers, prs = (cut[n][0] for n in
                                           (f"work/{key}", "queue", "snapshot", "answers", "prs"))
    for name, value, kind in (("queue", queue, list), ("answers", answers, dict),
                              ("prs", prs, dict), ("snapshot", snapshot, dict),
                              (f"work/{key}", item, dict)):
        if value is not None and not isinstance(value, kind):
            raise state.StateError(f"{name} is not a {kind.__name__}")
    return item, queue or [], snapshot, answers or {}, prs or {}


def main(argv: list[str]) -> int:
    a = parse_args(argv)
    root = state.root()
    item, queue, snapshot, answers, prs = load(a.item)
    if item is None:
        print(f"brief: there is no item {a.item}: nothing to brief", file=sys.stderr)
        return 1
    try:
        b = build(item, queue, snapshot, answers, prs, root)
    except Nothing as exc:
        print(f"brief: {exc}", file=sys.stderr)
        return 1
    except Missing as exc:
        print(f"brief: {exc}: the brief cannot be written (exit 6)", file=sys.stderr)
        return 6
    if a.dry_run:
        sys.stdout.write(b.text)
        return 0
    target = Path(a.out) if a.out else root / b.path
    target = target if target.is_absolute() else Path.cwd() / target
    try:
        rel = str(target.resolve().relative_to(root.resolve()))
    except ValueError:
        rel = str(target.resolve())
    try:
        wrote_file = write_file(target, b.text)
    except OSError as exc:
        print(f"brief: cannot write {target}: {exc} (exit 6)", file=sys.stderr)
        return 6
    try:
        wrote_state = record(a.item, b, rel)
    except Missing as exc:
        print(f"brief: {exc}", file=sys.stderr)
        return 6
    what = "wrote" if wrote_file or wrote_state else "unchanged:"
    print(f"brief: {what} {rel} (inputs {digest(b.inputs)})")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
