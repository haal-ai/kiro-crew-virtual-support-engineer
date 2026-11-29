#!/bin/sh
# Pre-push gate: refuses the push unless a valid review record exists for the exact changes
# being pushed (see .bench/README.md). Install with:
#   ln -sf ../../.bench/pre_push_review.sh .git/hooks/pre-push
set -eu
branch=$(git rev-parse --abbrev-ref HEAD)
vendor=$(printf '%s' "$branch" | sed -n 's#^bench/\([a-z0-9-]*\)/p[1-7]-.*#\1#p')
if [ -z "$vendor" ]; then
  echo "pre-push: branch '$branch' must be named bench/<vendor>/p<phase>-<topic>" >&2
  exit 1
fi
git fetch -q origin "+refs/heads/bench/$vendor/main:refs/remotes/origin/bench/$vendor/main" "+refs/tags/bench-start:refs/tags/bench-start"
tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT
git archive bench-start .bench | tar -x -C "$tmp"
base=$(git rev-parse "origin/bench/$vendor/main")
status=0
python3 "$tmp/.bench/check_content.py" --base "$base" --head HEAD --branch "$branch" --allow-missing-denylist || status=1
python3 "$tmp/.bench/check_review_evidence.py" --base "$base" --head HEAD --no-rerun || status=1
for c in $(git rev-list "$(git merge-base "$base" HEAD)..HEAD"); do
  if [ -z "$(git show -s --format='%(trailers:key=Agent-Session,valueonly)' "$c")" ]; then
    echo "pre-push: commit $c has no 'Agent-Session: <url>' trailer" >&2
    status=1
  fi
done
if command -v gitleaks >/dev/null 2>&1; then
  gitleaks git --no-banner --redact --log-opts="$(git merge-base "$base" HEAD)..HEAD" . || status=1
fi
[ "$status" -eq 0 ] || echo "pre-push: blocked. Run make check, then the independent review, then write .review/<patch-id>.json" >&2
exit "$status"
