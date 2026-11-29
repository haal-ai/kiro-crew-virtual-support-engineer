"""Shared helpers for the benchmark harness checks (standard library only)."""
import json
import os
import re
import subprocess
import sys

BRANCH_RE = re.compile(r"^bench/(?P<vendor>[a-z0-9-]+)/(?:main|p(?P<phase>[1-7])-[a-z0-9][a-z0-9._-]*)$")
REVIEW_DIR = ".review"


def git(*args, check=True):
    p = subprocess.run(["git", *args], capture_output=True)
    if check and p.returncode != 0:
        raise SystemExit(f"git {' '.join(args)} failed: {p.stderr.decode('utf8', 'ignore')}")
    return p.stdout.decode("utf8", "ignore")


def merge_base(base, head):
    return git("merge-base", base, head).strip()


def patch_id(base, head):
    diff = subprocess.run(["git", "diff", f"{base}...{head}", "--", ".", f":!{REVIEW_DIR}"],
                          capture_output=True).stdout
    if not diff.strip():
        return ""
    out = subprocess.run(["git", "patch-id", "--stable"], input=diff, capture_output=True).stdout
    return out.decode().split()[0] if out.strip() else ""


def changed_files(base, head):
    out = git("diff", "--name-only", f"{base}...{head}", "--", ".", f":!{REVIEW_DIR}")
    return [f for f in out.splitlines() if f]


def changed_ranges(base, head):
    """New-file line ranges touched by the diff, per file: {path: [(start, end), ...]}."""
    out = git("diff", "-U0", f"{base}...{head}", "--", ".", f":!{REVIEW_DIR}")
    ranges, current = {}, None
    for line in out.splitlines():
        if line.startswith("+++ "):
            path = line[4:]
            current = path[2:] if path.startswith("b/") else None
            if current:
                ranges.setdefault(current, [])
        elif line.startswith("@@") and current:
            m = re.search(r"\+(\d+)(?:,(\d+))?", line)
            start, count = int(m.group(1)), int(m.group(2) or 1)
            ranges[current].append((start, start + max(count, 1) - 1))
    return ranges


def pr_commits(base, head):
    return [c for c in git("rev-list", f"{base}..{head}").split() if c]


def denylist():
    rx = os.environ.get("DENYLIST_REGEX", "").strip()
    if not rx:
        path = os.path.expanduser("~/.config/kirocrew/denylist")
        if os.path.exists(path):
            rx = open(path).read().strip()
    return re.compile(rx) if rx else None


class Report:
    def __init__(self, name):
        self.name, self.errors, self.notes = name, [], []

    def fail(self, msg):
        self.errors.append(msg)

    def note(self, msg):
        self.notes.append(msg)

    def finish(self, extra=None):
        for n in self.notes:
            print(f"note: {n}")
        for e in self.errors:
            print(f"::error title={self.name}::{e}" if os.environ.get("GITHUB_ACTIONS") else f"FAIL: {e}")
        result = {"check": self.name, "valid": not self.errors, "errors": self.errors, **(extra or {})}
        out = os.environ.get("BENCH_RESULT_FILE")
        if out:
            with open(out, "w") as fh:
                json.dump(result, fh, indent=2)
        summary = os.environ.get("GITHUB_STEP_SUMMARY")
        if summary:
            with open(summary, "a") as fh:
                fh.write(f"### {self.name}: {'PASS' if not self.errors else 'FAIL'}\n")
                for e in self.errors:
                    fh.write(f"- {e}\n")
        print(f"{self.name}: {'PASS' if not self.errors else 'FAIL'} ({len(self.errors)} error(s))")
        sys.exit(0 if not self.errors else 1)
