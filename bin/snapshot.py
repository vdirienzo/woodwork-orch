#!/usr/bin/env python3
"""snapshot.py - one read of GitHub, cached in state/snapshot.json (docs/contracts.md §6).

WHY: every node of the orchestrator needs the same facts about the repo (open issues, open pull
requests, their bodies, their comments, their checks) and GitHub is the truth. Reading it once and
caching the read keeps the nodes consistent with each other and keeps us inside the rate limit; the
cache is allowed to be stale, never wrong - a partial read leaves the previous snapshot in place.

WHAT: reads the open issues, the open pull requests, and for each of them the three comment sources
(`issues/<n>/comments`, `pulls/<n>/comments`, `pulls/<n>/reviews`), the changed files, the head
commit and its check-runs, and writes them to state/snapshot.json in the shape of contracts §6.

RULES (the ones that cost a bug when they are missed)
  * pages, never truncates: the collected list is compared with the API's own count (the search
    endpoint's `total_count`). A list shorter than the count is BLIND, not empty: exit 6, the old
    snapshot stays, the counts say `truncated: true`.
  * a read that fails is not an empty list: exit 6, the old snapshot stays, the reason is printed.
  * bodies are verbatim, truncated at BODY_MAX chars and then flagged `body_truncated`;
    `body_sha256` is the sha256 of the RAW text (UTF-8), computed before the truncation, so a change
    past the cut is still visible.
  * a review with an empty body is kept: the timestamp is a fact (it is how a push is compared with
    CodeRabbit's last look).

USAGE
  python3 bin/snapshot.py                      # refresh if older than SNAPSHOT_MAX_AGE_MIN (15)
  python3 bin/snapshot.py --refresh            # always read
  python3 bin/snapshot.py --max-age-min 60     # this run only
  python3 bin/snapshot.py --from-fixtures DIR  # read captured `gh api` replies, no network, no gh

  stdout: one JSON object (machine-readable summary); stderr: the human lines.

EXIT CODES
  0 done (read or still fresh)   1 the snapshot could not be written   2 usage
  6 could not check (a read failed, or the list is shorter than the API's count)
"""
from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import json
import os
import re
import subprocess
import sys
from pathlib import Path

SCHEMA = 1
BODY_MAX = 200_000
DEFAULT_MAX_AGE_MIN = 15.0  # minutes; SNAPSHOT_MAX_AGE_MIN or --max-age-min override it
CALL_TIMEOUT = 180.0        # seconds for one `gh api`: a hung call is a failed read, not a hang

# pr-checks.yml's own grammar, docs/contracts.md §9.1: a keyword, then the number.
CLOSING_RE = re.compile(r"(?i)\b(?P<kw>closes|fixes|part\s+of|refs)\s+#(?P<n>\d+)")

# A check-run conclusion that must not be reported as green, worst first. `skipped` and `neutral`
# are not failures (a path-filtered job reports `skipped` on a perfectly good commit), so they only
# matter when there is nothing better to report.
FAILISH = ("failure", "timed_out", "cancelled", "startup_failure", "action_required", "stale")
SOFT = ("neutral", "skipped")
RUNNING = ("requested", "queued", "in_progress", "waiting", "pending")

DEFAULT_ROOT = os.path.expanduser("~/Projects/woodwork-orch")


class ReadError(Exception):
    """A read that did not happen. Never turned into an empty list."""


# --------------------------------------------------------------------------- small helpers
def utc_now() -> str:
    return dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_utc(text: str) -> dt.datetime | None:
    try:
        return dt.datetime.strptime(text, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=dt.timezone.utc)
    except (TypeError, ValueError):
        return None


def sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def keep_body(raw) -> dict:
    """The body fields of one entry: verbatim, capped, flagged, and sha256 of the raw text."""
    text = raw if isinstance(raw, str) else ""
    out: dict = {"body": text[:BODY_MAX], "body_sha256": sha256_text(text)}
    if len(text) > BODY_MAX:
        out["body_truncated"] = True
    return out


def closing_issues(body) -> list[int]:
    """`Closes #306`, `Part of #261`, `Fixes #12`, `refs #3`: in order, once each.

    `Closes #` with no number is not a reference and is refused, which is the same thing
    pr-checks.yml does.
    """
    text = body if isinstance(body, str) else ""
    seen: list[int] = []
    for m in CLOSING_RE.finditer(text):
        n = int(m.group("n"))
        if n not in seen:
            seen.append(n)
    return seen


def combine_checks(runs: list[dict]) -> dict:
    """One `{status, conclusion}` per pull request, from its check-runs.

    `status` is `completed` only when every run finished; otherwise the least-progressed state
    wins, because a queued job is not a verdict. `conclusion` is the worst failure if there is one
    - `action_required` included: a fork's run that waits for an approval is a fact, not a green -
    then `success`, then `neutral`, then `skipped`. No check-runs at all is `none`, which is not a
    green either: the gate has to look at the check-suites in that case.
    """
    if not runs:
        return {"status": "none", "conclusion": "none"}
    statuses = [str(r.get("status") or "") for r in runs]
    pending = [s for s in RUNNING if s in statuses]
    status = pending[0] if pending else "completed"
    conclusions = [str(r.get("conclusion")) for r in runs if r.get("conclusion")]
    for bad in FAILISH:
        if bad in conclusions:
            return {"status": status, "conclusion": bad}
    for good in ("success",) + SOFT:
        if good in conclusions:
            return {"status": status, "conclusion": good}
    return {"status": status, "conclusion": "none"}


def json_docs(text: str) -> list:
    """`gh api --paginate` prints one JSON document per page, one after the other."""
    dec, out, i = json.JSONDecoder(), [], 0
    while True:
        while i < len(text) and text[i].isspace():
            i += 1
        if i >= len(text):
            return out
        obj, i = dec.raw_decode(text, i)
        out.append(obj)


def dedupe(items: list[dict]) -> list[dict]:
    """Pages can overlap when the list shifts under us; a number appears once."""
    seen, out = set(), []
    for it in items:
        n = it.get("number")
        if n in seen:
            continue
        seen.add(n)
        out.append(it)
    return out


# --------------------------------------------------------------------------- the backends
class GhBackend:
    """The real thing: `gh api`, read-only."""

    kind = "gh"

    def __init__(self, repo: str, gh_bin: str = "gh"):
        self.repo = repo
        self.gh_bin = gh_bin

    def _gh(self, path: str, paginate: bool = True) -> list:
        cmd = [self.gh_bin, "api"]
        if paginate:
            cmd.append("--paginate")
        cmd.append(path)
        try:
            proc = subprocess.run(cmd, capture_output=True, text=True, timeout=CALL_TIMEOUT)
        except OSError as exc:
            raise ReadError(f"cannot run {self.gh_bin}: {exc}") from exc
        except subprocess.TimeoutExpired as exc:
            raise ReadError(f"gh api {path} did not answer within {CALL_TIMEOUT:.0f}s") from exc
        if proc.returncode != 0:
            why = (proc.stderr or proc.stdout or "").strip().splitlines()
            raise ReadError(f"gh api {path} failed ({proc.returncode}): "
                            f"{why[0] if why else 'no message'}")
        try:
            docs = json_docs(proc.stdout)
        except json.JSONDecodeError as exc:
            raise ReadError(f"gh api {path} did not return JSON: {exc}") from exc
        if not docs:
            raise ReadError(f"gh api {path} returned nothing")
        return docs

    def _list(self, path: str) -> list[dict]:
        out: list[dict] = []
        for doc in self._gh(path):
            if isinstance(doc, list):
                out.extend(doc)
            else:
                raise ReadError(f"gh api {path} did not return a list")
        return out

    def _one(self, path: str) -> dict:
        doc = self._gh(path, paginate=False)[0]
        if not isinstance(doc, dict):
            raise ReadError(f"gh api {path} did not return an object")
        return doc

    def _search_total(self, kind: str) -> int:
        q = f"repo:{self.repo}+is:{kind}+is:open&per_page=1"
        doc = self._gh(f"search/issues?q={q}", paginate=False)[0]
        total = doc.get("total_count") if isinstance(doc, dict) else None
        if not isinstance(total, int):
            raise ReadError(f"search for open {kind} carried no total_count")
        return total

    # -- the reads of contracts §6
    def issues(self) -> tuple[list[dict], int]:
        return self._list(f"repos/{self.repo}/issues?state=open&per_page=100"), \
            self._search_total("issue")

    def pulls(self) -> tuple[list[dict], int]:
        return self._list(f"repos/{self.repo}/pulls?state=open&per_page=100"), \
            self._search_total("pr")

    def pr_detail(self, n: int) -> dict:
        return self._one(f"repos/{self.repo}/pulls/{n}")

    def pr_files(self, n: int) -> list[dict]:
        return self._list(f"repos/{self.repo}/pulls/{n}/files?per_page=100")

    def pr_comments(self, n: int) -> list[dict]:
        return self._list(f"repos/{self.repo}/pulls/{n}/comments?per_page=100")

    def pr_reviews(self, n: int) -> list[dict]:
        return self._list(f"repos/{self.repo}/pulls/{n}/reviews?per_page=100")

    def issue_comments(self, n: int) -> list[dict]:
        return self._list(f"repos/{self.repo}/issues/{n}/comments?per_page=100")

    def commit(self, sha: str) -> dict:
        return self._one(f"repos/{self.repo}/commits/{sha}")

    def check_runs(self, sha: str) -> tuple[list[dict], int]:
        runs: list[dict] = []
        total = 0
        for doc in self._gh(f"repos/{self.repo}/commits/{sha}/check-runs?per_page=100"):
            if not isinstance(doc, dict):
                raise ReadError(f"check-runs of {sha} did not return an object")
            runs.extend(doc.get("check_runs") or [])
            total = max(total, int(doc.get("total_count") or 0))
        return runs, total


class FixtureBackend:
    """The captured `gh api` replies, laid out as directories.

    counts/issues.json      the search reply the API's own count comes from ([total_count])
    counts/prs.json
    issues/pages/001.json   one file per page, joined in file-name order
    pulls/pages/001.json
    issues/<n>/comments.json          (an issue's, and a pull request's, issue-comments)
    pulls/<n>/detail.json             pulls/<n>
    pulls/<n>/files.json  pulls/<n>/comments.json  pulls/<n>/reviews.json
    commits/<sha>.json    checks/<sha>.json
    """

    kind = "fixtures"

    def __init__(self, root: str | Path):
        self.root = Path(root)
        if not self.root.is_dir():
            raise ReadError(f"no such fixture directory: {self.root}")

    def _read(self, rel: str):
        p = self.root / rel
        if not p.is_file():
            raise ReadError(f"fixture missing: {p}")
        try:
            return json.loads(p.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise ReadError(f"fixture unreadable: {p}: {exc}") from exc

    def _pages(self, rel: str) -> list[dict]:
        pages = sorted((self.root / rel).glob("*.json"))
        if not pages:
            raise ReadError(f"no fixture pages under {self.root / rel}")
        out: list[dict] = []
        for p in pages:
            page = self._read(f"{rel}/{p.name}")
            if not isinstance(page, list):
                raise ReadError(f"fixture {p} is not a list")
            out.extend(page)
        return out

    def _total(self, rel: str) -> int:
        doc = self._read(rel)
        total = doc.get("total_count") if isinstance(doc, dict) else None
        if not isinstance(total, int):
            raise ReadError(f"fixture {self.root / rel} carries no total_count")
        return total

    def issues(self) -> tuple[list[dict], int]:
        return self._pages("issues/pages"), self._total("counts/issues.json")

    def pulls(self) -> tuple[list[dict], int]:
        return self._pages("pulls/pages"), self._total("counts/prs.json")

    def pr_detail(self, n: int) -> dict:
        return self._read(f"pulls/{n}/detail.json")

    def pr_files(self, n: int) -> list[dict]:
        return self._read(f"pulls/{n}/files.json")

    def pr_comments(self, n: int) -> list[dict]:
        return self._read(f"pulls/{n}/comments.json")

    def pr_reviews(self, n: int) -> list[dict]:
        return self._read(f"pulls/{n}/reviews.json")

    def issue_comments(self, n: int) -> list[dict]:
        return self._read(f"issues/{n}/comments.json")

    def commit(self, sha: str) -> dict:
        return self._read(f"commits/{sha}.json")

    def check_runs(self, sha: str) -> tuple[list[dict], int]:
        doc = self._read(f"checks/{sha}.json")
        if not isinstance(doc, dict):
            raise ReadError(f"fixture checks/{sha}.json is not an object")
        return doc.get("check_runs") or [], int(doc.get("total_count") or 0)


# --------------------------------------------------------------------------- the collector
def _login(obj) -> str | None:
    user = (obj or {}).get("user") or {}
    return user.get("login")


def collect(backend) -> tuple[dict, dict]:
    """Read everything. Returns (snapshot, counts) ; raises ReadError. Never writes."""
    issues_raw, api_issues = backend.issues()
    pulls_raw, api_prs = backend.pulls()

    issues = dedupe([i for i in issues_raw if "pull_request" not in i])
    # the issue list interleaves the pull requests; the pulls endpoint is the one to trust for them
    pulls = dedupe(pulls_raw)

    counts = {"issues_open": len(issues), "prs_open": len(pulls)}
    short = {}
    over = {}
    if len(issues) < api_issues:
        short["issues"] = (len(issues), api_issues)
    elif len(issues) > api_issues:
        over["issues"] = (len(issues), api_issues)
    if len(pulls) < api_prs:
        short["prs"] = (len(pulls), api_prs)
    elif len(pulls) > api_prs:
        over["prs"] = (len(pulls), api_prs)

    snap: dict = {"schema": SCHEMA, "fetched_at": utc_now(), "counts": counts,
                  "issues": [], "prs": [], "issue_comments": {}, "pr_comments": {},
                  "pr_reviews": {}, "checks": {}}

    for it in issues:
        n = int(it["number"])
        entry = {"number": n, "title": it.get("title") or "",
                 "labels": [lb.get("name") for lb in it.get("labels") or []],
                 "comments": int(it.get("comments") or 0),
                 "created_at": it.get("created_at"), "updated_at": it.get("updated_at")}
        entry.update(keep_body(it.get("body")))
        snap["issues"].append(entry)

    for pr in pulls:
        n = int(pr["number"])
        head = pr.get("head") or {}
        sha = head.get("sha") or ""
        detail = backend.pr_detail(n)          # carries `mergeable`; the list reply never does
        commit = backend.commit(sha) if sha else {}
        pushed = ((commit.get("commit") or {}).get("committer") or {}).get("date")
        entry = {"number": n, "title": pr.get("title") or "", "author": _login(pr),
                 "head": head.get("ref"),
                 "head_repo": (head.get("repo") or {}).get("full_name"),
                 "base": (pr.get("base") or {}).get("ref"),
                 "draft": bool(pr.get("draft")),
                 "sha": sha, "pushed_at": pushed,
                 "created_at": pr.get("created_at"), "updated_at": pr.get("updated_at"),
                 "mergeable": detail.get("mergeable", pr.get("mergeable")),
                 "files": [f.get("filename") for f in backend.pr_files(n) if f.get("filename")],
                 "closing_issues": closing_issues(pr.get("body"))}
        entry.update(keep_body(pr.get("body")))
        snap["prs"].append(entry)

        runs, total = backend.check_runs(sha) if sha else ([], 0)
        if len(runs) < total:
            short[f"checks:{n}"] = (len(runs), total)
        snap["checks"][str(n)] = combine_checks(runs)

    for it in snap["issues"] + snap["prs"]:
        n = str(it["number"])
        snap["issue_comments"][n] = [
            {"id": c.get("id"), "author": _login(c), "created_at": c.get("created_at"),
             "url": c.get("html_url"), **keep_body(c.get("body"))}
            for c in backend.issue_comments(int(n))
        ]
    for pr in snap["prs"]:
        n = str(pr["number"])
        snap["pr_comments"][n] = [
            {"id": c.get("id"), "author": _login(c), "created_at": c.get("created_at"),
             "path": c.get("path"), "line": c.get("line"),
             # an outdated finding has `line: null` and keeps where it was: bin/triage.py reads it
             "original_line": c.get("original_line"), "url": c.get("html_url"),
             # the thread this comment answers (null for a thread's first comment): triage tells
             # a reply in a finding's own thread from any later comment (F45, contract C20)
             "in_reply_to_id": c.get("in_reply_to_id"),
             **keep_body(c.get("body"))}
            for c in backend.pr_comments(int(n))
        ]
        snap["pr_reviews"][n] = [
            {"id": r.get("id"), "author": _login(r), "submitted_at": r.get("submitted_at"),
             "state": r.get("state"), "url": r.get("html_url"), **keep_body(r.get("body"))}
            for r in backend.pr_reviews(int(n))
        ]

    return snap, {"short": short, "over": over,
                  "api": {"issues": api_issues, "prs": api_prs}}


# --------------------------------------------------------------------------- the cache
def root() -> Path:
    return Path(os.environ.get("ORCH_DIR") or DEFAULT_ROOT)


def snapshot_path() -> Path:
    return root() / "state" / "snapshot.json"


def age_minutes(path: Path) -> float | None:
    """How old the cached snapshot says it is, from its own `fetched_at` (not its mtime)."""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    when = parse_utc(data.get("fetched_at")) if isinstance(data, dict) else None
    if when is None:
        return None
    return (dt.datetime.now(dt.timezone.utc) - when).total_seconds() / 60.0


def write_snapshot(snapshot: dict) -> None:
    """Through bin/state.py: it rebuilds state.json and logs the read (contracts §5)."""
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    import state  # noqa: PLC0415 - the path has to be set first

    state.write("snapshot", snapshot, "snapshot", fetched_at=snapshot["fetched_at"],
                counts=snapshot["counts"])


# --------------------------------------------------------------------------- main
def parse_args(argv: list[str]) -> argparse.Namespace:
    ap = argparse.ArgumentParser(add_help=True, description=__doc__.splitlines()[0])
    ap.add_argument("--refresh", action="store_true", help="read even if the cache is fresh")
    ap.add_argument("--max-age-min", type=float, default=None,
                    help=f"how old the cache may be (default {DEFAULT_MAX_AGE_MIN:g}, "
                         "or SNAPSHOT_MAX_AGE_MIN)")
    ap.add_argument("--from-fixtures", metavar="DIR", default=None,
                    help="read captured `gh api` replies instead of calling gh")
    return ap.parse_args(argv)


def max_age_from(args) -> float:
    if args.max_age_min is not None:
        if args.max_age_min < 0:
            raise ValueError("--max-age-min must be 0 or more")
        return float(args.max_age_min)
    raw = os.environ.get("SNAPSHOT_MAX_AGE_MIN", "")
    if raw.strip():
        try:
            return max(0.0, float(raw))
        except ValueError as exc:
            raise ValueError(f"SNAPSHOT_MAX_AGE_MIN is not a number: {raw!r}") from exc
    return DEFAULT_MAX_AGE_MIN


def say(obj: dict) -> None:
    print(json.dumps(obj, ensure_ascii=False, sort_keys=True))


def warn(msg: str) -> None:
    print(f"snapshot: {msg}", file=sys.stderr)


def main(argv: list[str]) -> int:
    args = parse_args(argv)
    try:
        max_age = max_age_from(args)
    except ValueError as exc:
        warn(str(exc))
        return 2

    path = snapshot_path()
    if not args.refresh:
        age = age_minutes(path)
        if age is not None and 0 <= age < max_age:
            try:
                cached = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):   # raced with another writer: read again
                cached = {}
            say({"ok": True, "fresh": True, "snapshot": str(path),
                 "fetched_at": cached.get("fetched_at"), "counts": cached.get("counts")})
            warn(f"{path} is {age:.1f} min old (< {max_age:g}); --refresh to read again")
            return 0

    try:
        backend = (FixtureBackend(args.from_fixtures) if args.from_fixtures
                   else GhBackend(os.environ.get("UPSTREAM_REPO", "TomasDJo/solidcraft-woodwork"),
                                  os.environ.get("GH_BIN", "gh")))
        snapshot, meta = collect(backend)
    except ReadError as exc:
        say({"ok": False, "snapshot": str(path), "reason": str(exc)})
        warn(f"could not check: {exc}")
        warn("the previous snapshot is untouched")
        return 6
    except (KeyError, IndexError, TypeError, ValueError) as exc:
        # a reply the schema does not recognise is a read we cannot use: still "could not check",
        # never an empty list and never a green (contracts §4)
        why = f"a reply is not the shape contracts §6 expects: {type(exc).__name__}: {exc}"
        say({"ok": False, "snapshot": str(path), "reason": why})
        warn(f"could not check: {why}")
        warn("the previous snapshot is untouched")
        return 6

    counts = dict(snapshot["counts"])
    summary = {"ok": True, "fresh": False, "snapshot": str(path), "source": backend.kind,
               "fetched_at": snapshot["fetched_at"], "counts": counts,
               "api_counts": meta["api"]}
    if meta["short"]:
        # blind, not empty: the list is short of what the API says exists. The old snapshot is a
        # better answer than a partial one, so nothing is written.
        counts["truncated"] = True
        summary["ok"] = False
        summary["short"] = {k: {"collected": v[0], "api": v[1]}
                            for k, v in meta["short"].items()}
        say(summary)
        for what, (got, want) in meta["short"].items():
            warn(f"{what}: collected {got} of {want} - the list is blind, not empty")
        warn("the previous snapshot is untouched")
        return 6

    for what, (got, want) in meta["over"].items():
        warn(f"{what}: collected {got}, the API's count said {want} - the count is stale, "
             "the list is the longer truth")

    try:
        write_snapshot(snapshot)
    except SystemExit as exc:              # bin/state.py's own contract: 6 for "cannot write"
        code = exc.code if isinstance(exc.code, int) else 6
        why = exc.code if not isinstance(exc.code, int) else "state.py refused the write"
        say({"ok": False, "snapshot": str(path), "reason": str(why)})
        warn(f"cannot write {path}: {why}")
        return code or 6
    except OSError as exc:
        say({"ok": False, "snapshot": str(path), "reason": str(exc)})
        warn(f"cannot write {path}: {exc}")
        return 1

    summary["comments"] = {"issue": sum(len(v) for v in snapshot["issue_comments"].values()),
                           "inline": sum(len(v) for v in snapshot["pr_comments"].values()),
                           "reviews": sum(len(v) for v in snapshot["pr_reviews"].values())}
    say(summary)
    warn(f"wrote {path}: {counts['issues_open']} issues, {counts['prs_open']} prs")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
