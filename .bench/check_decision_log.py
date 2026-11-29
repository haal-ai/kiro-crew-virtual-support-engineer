#!/usr/bin/env python3
"""decision-log: every PR is linked to the agent sessions that produced it and carries a
decision log comment built from those sessions (rules in .bench/README.md).

- Every commit in the PR has an `Agent-Session: <url>` trailer (all phases).
- From phase 4 on (branch bench/<vendor>/p4-... and later), the PR has a comment with the
  marker `<!-- decision-log v1 -->`, newer than the PR's last commit, whose
  ```decision-log-json block lists every session of the trailers and gives each decision a
  transcript reference. The check waits for the comment up to --wait-minutes.

Usage: check_decision_log.py --base REF [--head REF] --branch NAME
         [--repo OWNER/NAME --pr N | --comment-file FILE] [--wait-minutes M]
"""
import argparse
import datetime as dt
import json
import os
import re
import sys
import time
import urllib.request
from benchlib import BRANCH_RE, Report, denylist, git, merge_base, pr_commits

MARKER = "<!-- decision-log v1 -->"
BLOCK = re.compile(r"```decision-log-json\s*\n(.*?)\n```", re.S)
COMMENT_REQUIRED_FROM_PHASE = 4


def trailers(commit):
    out = git("show", "-s", "--format=%(trailers:key=Agent-Session,valueonly)", commit)
    return [x.strip() for x in out.splitlines() if x.strip()]


def api(url):
    req = urllib.request.Request(url, headers={"Authorization": f"Bearer {os.environ['GITHUB_TOKEN']}",
                                               "Accept": "application/vnd.github+json"})
    with urllib.request.urlopen(req, timeout=30) as resp:
        return json.loads(resp.read())


def fetch_comments(repo, pr):
    out, page = [], 1
    while True:
        batch = api(f"https://api.github.com/repos/{repo}/issues/{pr}/comments?per_page=100&page={page}")
        out += batch
        if len(batch) < 100:
            return out
        page += 1


def latest_log(comments):
    logs = [c for c in comments if MARKER in c.get("body", "")]
    return max(logs, key=lambda c: c.get("updated_at", "")) if logs else None


def parse_ts(v):
    return dt.datetime.fromisoformat(str(v).replace("Z", "+00:00"))


def validate(comment, sessions, last_commit_ts, r):
    if parse_ts(comment["updated_at"]) < last_commit_ts:
        r.fail("the decision log is older than the PR's last commit: update it")
    body = comment.get("body", "")
    rx = denylist()
    if rx and rx.search(body):
        r.fail("the decision log matches the deny-list")
    m = BLOCK.search(body)
    if not m:
        r.fail("the decision log has no ```decision-log-json block")
        return
    try:
        data = json.loads(m.group(1))
    except json.JSONDecodeError as e:
        r.fail(f"decision-log-json is not valid JSON: {e}")
        return
    listed = {s.get("url") for s in data.get("sessions") or []}
    for s in data.get("sessions") or []:
        for k in ("url", "started_at", "ended_at", "model"):
            if not s.get(k):
                r.fail(f"session {s.get('url', '?')}: {k} is missing")
    for url in sorted(sessions - listed):
        r.fail(f"session {url} (from a commit trailer) is not in the decision log")
    decisions = data.get("decisions") or []
    if not decisions:
        r.fail("the decision log has no decisions")
    for d in decisions:
        did = d.get("id", "?")
        for k in ("decision", "reason", "made_by", "files"):
            if not d.get(k):
                r.fail(f"decision {did}: {k} is missing")
        if "alternatives" not in d:
            r.fail(f"decision {did}: alternatives is missing (use [] if none were considered)")
        ev = d.get("evidence") or {}
        if not ev.get("session_url") or ev.get("turn") in (None, "") or not ev.get("quote"):
            r.fail(f"decision {did}: evidence needs session_url, turn and quote from the transcript")
        elif ev["session_url"] not in listed:
            r.fail(f"decision {did}: evidence session is not one of the listed sessions")
    for k in ("human_interventions", "review_findings_applied", "open_questions"):
        if not isinstance(data.get(k), list):
            r.fail(f"{k} must be a list (empty if none)")
    return data


def main():
    a = argparse.ArgumentParser()
    a.add_argument("--base", required=True)
    a.add_argument("--head", default="HEAD")
    a.add_argument("--branch", required=True)
    a.add_argument("--repo"); a.add_argument("--pr", type=int)
    a.add_argument("--comment-file")
    a.add_argument("--wait-minutes", type=float, default=0)
    o = a.parse_args()
    r = Report("decision-log")
    m = BRANCH_RE.match(o.branch)
    if not m or not m.group("phase"):
        r.fail(f"branch '{o.branch}' must be named bench/<vendor>/p<phase>-<topic>")
        r.finish()
    phase = int(m.group("phase"))
    base = merge_base(o.base, o.head)
    commits = pr_commits(base, o.head)
    sessions = set()
    for c in commits:
        t = trailers(c)
        if not t:
            r.fail(f"commit {c[:12]} has no 'Agent-Session: <url>' trailer")
        sessions.update(t)
    if phase < COMMENT_REQUIRED_FROM_PHASE:
        r.note(f"phase {phase}: decision log comment not required before phase {COMMENT_REQUIRED_FROM_PHASE}")
        r.finish({"phase": phase, "sessions": sorted(sessions)})
    last_ts = max(parse_ts(git("show", "-s", "--format=%cI", c).strip()) for c in commits)
    deadline = time.time() + o.wait_minutes * 60
    comment = None
    while True:
        if o.comment_file:
            comment = json.load(open(o.comment_file))
        else:
            comment = latest_log(fetch_comments(o.repo, o.pr))
        if comment and parse_ts(comment["updated_at"]) >= last_ts:
            break
        if time.time() >= deadline:
            break
        time.sleep(60)
    if not comment:
        r.fail(f"no PR comment with the marker {MARKER}")
        r.finish({"phase": phase, "sessions": sorted(sessions)})
    data = validate(comment, sessions, last_ts, r) or {}
    r.finish({"phase": phase, "sessions": sorted(sessions), "decisions": len(data.get("decisions") or []),
              "log_updated_at": comment.get("updated_at"), "last_commit_at": last_ts.isoformat()})


if __name__ == "__main__":
    sys.exit(main())
