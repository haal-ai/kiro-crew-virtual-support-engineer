#!/usr/bin/env python3
"""internal-content-scan: the deny-list (names that must never enter the repos) over the
added lines, paths, commit messages, commit identities, branch name and PR title/body.

The deny-list itself is never stored in the repo: CI reads the DENYLIST_REGEX secret, local
runs read ~/.config/kirocrew/denylist. Matches are reported by location only, never by value.

Usage: check_content.py --base REF --head REF [--branch NAME] [--pr-text-file FILE]
"""
import argparse
import sys
from benchlib import Report, denylist, git, merge_base, pr_commits


def main():
    a = argparse.ArgumentParser()
    a.add_argument("--base", required=True)
    a.add_argument("--head", default="HEAD")
    a.add_argument("--branch", default="")
    a.add_argument("--pr-text-file", default="")
    a.add_argument("--allow-missing-denylist", action="store_true")
    o = a.parse_args()
    r = Report("internal-content-scan")
    rx = denylist()
    if rx is None:
        if o.allow_missing_denylist:
            r.note("no deny-list available locally; CI runs the full check")
            r.finish()
        r.fail("DENYLIST_REGEX is not configured")
        r.finish()
    base = merge_base(o.base, o.head)
    commits = pr_commits(base, o.head)
    for c in commits:
        meta = git("show", "-s", "--format=%an%n%ae%n%cn%n%ce%n%B", c)
        if rx.search(meta):
            r.fail(f"commit {c[:12]}: message or author/committer identity matches the deny-list")
    diff = git("diff", "-U0", f"{base}...{o.head}")
    current = "?"
    for line in diff.splitlines():
        if line.startswith("+++ "):
            current = line[6:] if line.startswith("+++ b/") else line[4:]
            if rx.search(current):
                r.fail("a file path in the diff matches the deny-list")
                current = "(a file whose path matches)"
        elif line.startswith("+") and not line.startswith("+++") and rx.search(line):
            r.fail(f"added line in {current} matches the deny-list")
    if o.branch and rx.search(o.branch):
        r.fail("branch name matches the deny-list")
    if o.pr_text_file:
        if rx.search(open(o.pr_text_file, encoding="utf8", errors="ignore").read()):
            r.fail("PR title or body matches the deny-list")
    r.finish({"commits_scanned": len(commits)})


if __name__ == "__main__":
    sys.exit(main())
