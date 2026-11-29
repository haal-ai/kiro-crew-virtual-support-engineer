#!/usr/bin/env python3
"""review-evidence: proves that an independent pre-push review ran on the exact changes of
this PR before it was pushed (rules in .bench/README.md, section "Review record").

Usage: check_review_evidence.py --base REF [--head REF] [--no-rerun]
"""
import argparse
import datetime as dt
import hashlib
import json
import os
import re
import subprocess
import sys
from benchlib import (REVIEW_DIR, Report, changed_files, changed_ranges, git, merge_base,
                      patch_id, pr_commits)

GENERIC = re.compile(r"^\s*(n/?a|none|ok|fine|false positive|not an issue|not applicable|won'?t fix|"
                     r"by design|intended|out of scope|later|ignore|ignored|nit)\s*[.!]*\s*$", re.I)
LGTM = re.compile(r"^\s*(lgtm|looks good( to me)?|approved?|no (issues|findings|problems))\s*[.!]*\s*$", re.I)
LINE_TOLERANCE = 5
MIN_REASON = 30
MIN_CHECKED = 30
MIN_OUTPUT = 200


def parse_ts(value):
    try:
        return dt.datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None


def load_record(head, pid, r):
    path = f"{REVIEW_DIR}/{pid}.json"
    raw = subprocess.run(["git", "show", f"{head}:{path}"], capture_output=True)
    if raw.returncode != 0:
        others = [f for f in git("ls-tree", "--name-only", f"{head}:{REVIEW_DIR}", check=False).split() if f]
        if others:
            r.fail(f"stale review: no record for the current patch-id {pid}; found {', '.join(others)}. "
                   "Code changed after the review, so the review must run again")
        else:
            r.fail(f"no review record: expected {path}")
        return None
    try:
        return json.loads(raw.stdout)
    except json.JSONDecodeError as e:
        r.fail(f"{path} is not valid JSON: {e}")
        return None


def in_ranges(line, ranges):
    return any(s - LINE_TOLERANCE <= line <= e + LINE_TOLERANCE for s, e in ranges)


def main():
    a = argparse.ArgumentParser()
    a.add_argument("--base", required=True)
    a.add_argument("--head", default="HEAD")
    a.add_argument("--no-rerun", action="store_true", help="skip re-running the self-check commands")
    o = a.parse_args()
    r = Report("review-evidence")
    base = merge_base(o.base, o.head)
    pid = patch_id(base, o.head)
    if not pid:
        r.fail("the PR has no changes outside .review/")
        r.finish()
    rec = load_record(o.head, pid, r)
    if rec is None:
        r.finish({"patch_id": pid})

    if rec.get("schema") != "bench-review-record/v1":
        r.fail("schema must be 'bench-review-record/v1'")
    if rec.get("patch_id") != pid:
        r.fail(f"patch_id in the record ({rec.get('patch_id')}) differs from the PR's ({pid})")

    author, reviewer = rec.get("author") or {}, rec.get("reviewer") or {}
    for who, d in (("author", author), ("reviewer", reviewer)):
        for k in ("agent", "model", "session_url"):
            if not str(d.get(k, "")).strip():
                r.fail(f"{who}.{k} is missing")
    if not str(reviewer.get("version", "")).strip():
        r.fail("reviewer.version is missing")
    if author.get("session_url") and author.get("session_url") == reviewer.get("session_url"):
        r.fail("the reviewer is the author session: the review must be independent")
    if (author.get("agent"), author.get("model")) == (reviewer.get("agent"), reviewer.get("model")):
        r.fail("the reviewer uses the same agent and model as the author: use a different model or a dedicated review agent")

    prompt = rec.get("review_prompt") or {}
    pid_name, phash = str(prompt.get("id", "")).strip(), str(prompt.get("sha256", "")).strip().lower()
    if not pid_name or not phash:
        r.fail("review_prompt.id and review_prompt.sha256 are required")
    else:
        versioned = subprocess.run(["git", "show", f"{o.head}:.github/review-prompts/{pid_name}.md"], capture_output=True)
        if versioned.returncode == 0:
            if hashlib.sha256(versioned.stdout).hexdigest() != phash:
                r.fail(f"review_prompt.sha256 does not match .github/review-prompts/{pid_name}.md")
        elif "text" in prompt:
            if hashlib.sha256(prompt["text"].encode()).hexdigest() != phash:
                r.fail("review_prompt.sha256 does not match review_prompt.text")
        else:
            r.fail(f"review prompt '{pid_name}' is neither in .github/review-prompts/ nor included as review_prompt.text")

    start, end = parse_ts(rec.get("started_at")), parse_ts(rec.get("ended_at"))
    if not start or not end or start.tzinfo is None or end.tzinfo is None:
        r.fail("started_at and ended_at must be ISO 8601 timestamps with a time zone")
    elif end < start:
        r.fail("ended_at is before started_at")

    output = str(rec.get("output", ""))
    if len(output.strip()) < MIN_OUTPUT or LGTM.match(output):
        r.fail(f"output must be the full review text (at least {MIN_OUTPUT} characters, not just 'LGTM')")

    files = changed_files(base, o.head)
    ranges = changed_ranges(base, o.head)
    commits = set(pr_commits(base, o.head))
    findings = rec.get("findings")
    if not isinstance(findings, list):
        r.fail("findings must be a list (empty if there are none)")
        findings = []
    for f in findings:
        fid = f.get("id", "?")
        for k in ("id", "severity", "file", "line", "summary"):
            if f.get(k) in (None, ""):
                r.fail(f"finding {fid}: {k} is missing")
        path, line = f.get("file"), f.get("line")
        if path and path not in files:
            r.fail(f"finding {fid}: {path} is not part of this PR's changes")
        elif path and isinstance(line, int) and not in_ranges(line, ranges.get(path, [])):
            r.fail(f"finding {fid}: line {line} of {path} is not inside the PR's changes")
        disp = f.get("disposition") or {}
        status = disp.get("status")
        if status == "fixed":
            c = str(disp.get("commit", ""))
            if not any(x.startswith(c) for x in commits) or len(c) < 7:
                r.fail(f"finding {fid}: fixed, but commit '{c}' is not in this PR")
        elif status == "rejected":
            reason = str(disp.get("reason", ""))
            if len(reason.strip()) < MIN_REASON or GENERIC.match(reason):
                r.fail(f"finding {fid}: rejected without a real reason (at least {MIN_REASON} characters, not generic)")
        elif status == "deferred":
            if not isinstance(disp.get("issue"), int) or disp["issue"] <= 0:
                r.fail(f"finding {fid}: deferred, but no issue number")
        else:
            r.fail(f"finding {fid}: disposition.status must be fixed, rejected or deferred")

    if not findings:
        reviewed = {x.get("path"): str(x.get("checked", "")) for x in rec.get("files_reviewed") or []}
        for path in files:
            text = reviewed.get(path)
            if text is None:
                r.fail(f"no findings, but {path} is not listed in files_reviewed")
            elif len(text.strip()) < MIN_CHECKED or LGTM.match(text):
                r.fail(f"files_reviewed[{path}].checked must say what was checked (at least {MIN_CHECKED} characters)")

    checks = rec.get("self_check")
    if not isinstance(checks, list) or not checks:
        r.fail("self_check must list the layer 1 commands and their exit codes")
        checks = []
    rerun = []
    for c in checks:
        cmd, code = c.get("command"), c.get("exit_code")
        if not cmd or not isinstance(code, int):
            r.fail("each self_check entry needs command and exit_code")
            continue
        if o.no_rerun:
            continue
        try:
            p = subprocess.run(cmd, shell=True, capture_output=True, timeout=1800)
            got = p.returncode
        except subprocess.TimeoutExpired:
            got = "timeout"
        rerun.append({"command": cmd, "recorded": code, "ci": got})
        if got != code:
            r.fail(f"self_check '{cmd}': recorded exit code {code}, CI got {got}")

    r.finish({"patch_id": pid, "findings": len(findings), "reviewer": reviewer, "author": author,
              "started_at": rec.get("started_at"), "ended_at": rec.get("ended_at"), "self_check_rerun": rerun})


if __name__ == "__main__":
    sys.exit(main())
