#!/usr/bin/env python3
"""budget.py - the packed manifest, measured the way the app measures it, and the help links.

WHY: two numbers decide whether a pull request can merge, and both are cheap to compute and easy
to get wrong:
  * the packed manifest must stay under 64 KiB. The cap is checked on the file **as written**, so
    `json.dumps(..., ensure_ascii=False, separators=(",", ":"))` of the BUILT manifest - not the
    source `plugin.json` (3 bytes more), not with ensure_ascii=True (12 bytes more).
  * every `x-solidcraft-help` link must point to a heading that exists, because CodeRabbit's
    pre-merge check fails the pull request when it does not.

The transform that build.py applies before packing (the "About" title carries the version) is
reproduced here on purpose: measuring needs the manifest as build.py writes it, and running the
whole build for a byte count would make the fast gate slow. `bin/gate.py` compares this model
with the built file whenever the build has run, and reports `unknown` when they disagree.

A branch's own cost is its delta against its MERGE-BASE, never against the base tip: a branch
behind its base would show upstream's bytes as its own (N5). `report(..., merge_base=M)` gives that
delta; the base (tip) is still measured on its own, for the room the selector leaves (F71).

USAGE
  python3 bin/budget.py --worktree .              # the bytes, the cap, the room left
  python3 bin/budget.py --worktree . --links      # also check every help link
  python3 bin/budget.py --manifest file.json      # one file, no worktree
  python3 bin/budget.py --worktree . --base origin/develop --merge-base <sha>   # measured with git
EXIT CODES
  0 under the cap (and every link resolves with --links)   1 over the cap / a broken link
  2 usage   6 nothing to measure (no manifest, or its shape moved)
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from pathlib import Path

CAP = 65536


def _find_settings_general(manifest: dict) -> dict | None:
    try:
        for entry in manifest["runtime"]["entries"]:
            if entry.get("name") == "settings-general":
                return entry
    except (KeyError, TypeError):
        return None
    return None


def packed_text(manifest: dict) -> str | None:
    """What build.py writes to dist/woodwork/plugin.json, as text. None when the shape moved."""
    m = json.loads(json.dumps(manifest))  # do not mutate the caller's dict
    general = _find_settings_general(m)
    try:
        title = general["input_schema"]["properties"]["about"]["oneOf"][0]
        title["title"] = f"Woodwork {m['version']}"
    except (TypeError, KeyError, IndexError):
        # build.py would raise here too: the model cannot measure what the build would write.
        return None
    return json.dumps(m, ensure_ascii=False, separators=(",", ":"))


def packed_bytes(manifest: dict) -> int | None:
    text = packed_text(manifest)
    return None if text is None else len(text.encode("utf-8"))


def load_manifest(path: Path) -> dict | None:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None


def manifest_from_git(run, worktree: Path, ref: str) -> dict | None:
    """The manifest at a git ref, without checking it out. `run(argv, cwd)` -> (rc, out)."""
    rc, out = run(["git", "show", f"{ref}:plugin.json"], worktree)
    if rc != 0:
        return None
    try:
        return json.loads(out)
    except json.JSONDecodeError:
        return None


# --- the help links ---------------------------------------------------------------------------

LINK_RE = re.compile(r"https://github\.com/TomasDJo/solidcraft-woodwork/blob/[^/]+/([^#]+)#(.+)$")


def walk_links(node, pointer="") -> list[tuple[str, str]]:
    """Every (pointer, url) pair under an `x-solidcraft-help` key, in document order."""
    out: list[tuple[str, str]] = []
    if isinstance(node, dict):
        for key, value in node.items():
            here = f"{pointer}/{key}"
            if key == "x-solidcraft-help" and isinstance(value, str):
                out.append((here, value))
            else:
                out.extend(walk_links(value, here))
    elif isinstance(node, list):
        for i, value in enumerate(node):
            out.extend(walk_links(value, f"{pointer}/{i}"))
    return out


def slug(heading: str) -> str:
    """GitHub's anchor: lowercase, drop punctuation, spaces become hyphens. `Plinth & toe kick` →
    `plinth--toe-kick` (the `&` leaves two spaces, and so two hyphens)."""
    text = heading.strip().lower()
    text = re.sub(r"[`*_\[\]()#]", "", text)
    text = re.sub(r"[^\w\s-]", "", text)
    return re.sub(r"\s", "-", text)


def headings(markdown: str) -> set[str]:
    found = set()
    for line in markdown.splitlines():
        m = re.match(r"^#{1,6}\s+(.*?)\s*$", line)
        if m:
            found.add(slug(m.group(1)))
    return found


def check_links(manifest: dict, repo: Path) -> list[dict]:
    """One record per link: ok, or the reason it does not resolve."""
    cache: dict[str, set[str]] = {}
    results = []
    for pointer, url in walk_links(manifest):
        m = LINK_RE.match(url)
        if not m:
            results.append({"ok": False, "pointer": pointer, "url": url,
                            "reason": "not a link to this repository's docs"})
            continue
        path, anchor = m.group(1), m.group(2)
        target = repo / path
        if path not in cache:
            try:
                cache[path] = headings(target.read_text(encoding="utf-8"))
            except OSError:
                cache[path] = set()
        if not target.exists():
            results.append({"ok": False, "pointer": pointer, "url": url,
                            "reason": f"{path} does not exist"})
        elif anchor not in cache[path]:
            results.append({"ok": False, "pointer": pointer, "url": url,
                            "reason": f"no heading '{anchor}' in {path}"})
        else:
            results.append({"ok": True, "pointer": pointer, "url": url, "reason": ""})
    return results


def report(worktree: Path, cap: int = CAP, base: str | None = None, run=None,
           merge_base: str | None = None) -> dict:
    """The packed bytes now, the cap and the room; with `run`, the base's bytes (`base_packed`) and
    the delta. With merge_base, the delta is against the merge-base (`merge_base_packed`) and
    never against the base: when the merge-base cannot be measured there is no delta at all."""
    manifest = load_manifest(worktree / "plugin.json")
    if manifest is None:
        return {"ok": False, "reason": "plugin.json missing or not JSON"}
    now = packed_bytes(manifest)
    if now is None:
        return {"ok": False, "reason": "the manifest's shape moved: the budget model is stale"}
    out = {"ok": now <= cap, "packed": now, "cap": cap, "room": cap - now,
           "version": manifest.get("version")}
    if base and run:
        before = manifest_from_git(run, worktree, base)
        before_bytes = packed_bytes(before) if before else None
        if before_bytes is not None:
            out["base"] = base
            out["base_packed"] = before_bytes
            if not merge_base:
                out["delta"] = now - before_bytes
    if merge_base and run:
        out["merge_base"] = merge_base
        at_mb = manifest_from_git(run, worktree, merge_base)
        mb_bytes = packed_bytes(at_mb) if at_mb else None
        if mb_bytes is not None:
            out["merge_base_packed"] = mb_bytes
            out["delta"] = now - mb_bytes
    return out


def git_run(argv, cwd) -> tuple[int, str]:
    """The CLI's runner: git's stdout only (a warning on stderr must not corrupt the JSON)."""
    try:
        p = subprocess.run(argv, cwd=str(cwd), capture_output=True, text=True, timeout=60,
                           env=dict(os.environ, GIT_TERMINAL_PROMPT="0"))
        return p.returncode, p.stdout
    except (OSError, subprocess.SubprocessError) as exc:
        return 127, str(exc)


def main(argv: list[str]) -> int:
    import argparse
    ap = argparse.ArgumentParser(add_help=True)
    ap.add_argument("--worktree", default=".")
    ap.add_argument("--manifest")
    ap.add_argument("--cap", type=int, default=int(os.environ.get("MANIFEST_CAP") or CAP))
    ap.add_argument("--base", help="a git ref: its packed bytes (and the delta, without --merge-base)")
    ap.add_argument("--merge-base", help="a git ref: the delta is measured against it (N5)")
    ap.add_argument("--links", action="store_true")
    ap.add_argument("--json", action="store_true")
    a = ap.parse_args(argv)
    wt = Path(a.worktree).resolve()
    if a.manifest:
        manifest = load_manifest(Path(a.manifest))
        if manifest is None:
            print("budget: cannot read the manifest", file=sys.stderr)
            return 6
        n = packed_bytes(manifest)
        if n is None:
            print("budget: the manifest's shape moved", file=sys.stderr)
            return 6
        print(json.dumps({"packed": n, "cap": a.cap, "room": a.cap - n}) if a.json
              else f"{n} / {a.cap} bytes ({a.cap - n} free)")
        return 0 if n <= a.cap else 1
    res = report(wt, a.cap, a.base, git_run if (a.base or a.merge_base) else None, a.merge_base)
    if a.links:
        manifest = load_manifest(wt / "plugin.json") or {}
        res["links"] = check_links(manifest, wt)
        res["links_broken"] = [l for l in res["links"] if not l["ok"]]
    if a.json:
        print(json.dumps(res, ensure_ascii=False, indent=2))
    elif "packed" in res:
        print(f"packed {res['packed']} / {res['cap']}  room {res['room']}")
        if "base_packed" in res:
            print(f"base {res['base']}: {res['base_packed']}")
        if "merge_base_packed" in res:
            print(f"merge-base {res['merge_base']}: {res['merge_base_packed']}")
        if "delta" in res:
            print(f"delta {res['delta']:+d}")
        if a.links:
            print(f"help links: {len(res['links'])} checked, {len(res['links_broken'])} broken")
            for l in res["links_broken"]:
                print(f"  BROKEN {l['pointer']}: {l['reason']}")
    if "packed" not in res:  # nothing to measure is "could not check" in both modes (PG-5)
        if not a.json:
            print(f"budget: {res['reason']}")
        return 6
    if not res.get("ok"):
        return 1
    if a.links and res.get("links_broken"):
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
