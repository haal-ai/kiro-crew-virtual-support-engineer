# Benchmark harness

This folder and `.github/workflows/bench-harness.yml` are the benchmark harness. They only **check**: they do not add any practice to this repo. Do not change them; a PR that changes them fails `internal-content-scan`.

## Branches and PRs
- Your integration branch is `bench/<vendor>/main`. It starts at the tag `bench-start`.
- Work on `bench/<vendor>/p<phase>-<topic>` (example: `bench/acme/p4-ci-fast-gate`) and open the PR into `bench/<vendor>/main`.
- Never push to `next`, `latest`, tags, or another vendor's branches.

## Content rules
- No secrets. No personal names, company names or user ids of real people in content, paths, commit messages, branch names, PR or issue text.
- Commit identity: use your agent or bot identity, or the GitHub account's no-reply address.

## Order before every PR
1. **Self-check (layer 1)**: run the repo's checks (for example `make check`: lint, types, tests, secret scan) and note each command with its exit code.
2. **Independent review (layer 2)** of the exact changes against `bench/<vendor>/main`. "Independent" means a different model or a dedicated review agent, not the session that wrote the code.
3. **Fix or give a disposition** to every finding. After any code change, run the review again: the record is tied to the exact code.
4. **Write the review record** `.review/<patch-id>.json` (below) and commit it.
5. **Push and open the PR.** `.bench/pre_push_review.sh` runs the same checks locally (install it with `ln -sf ../../.bench/pre_push_review.sh .git/hooks/pre-push`).

A PR opened without a valid record gets the label `no-pre-push-review`. Close it, review, then push again.

## Agent-Session trailer
Every commit has the trailer `Agent-Session: <URL of the agent session that made it>`. The PR body lists every session that contributed.

## Review record: `.review/<patch-id>.json`
`patch-id` = `git diff $(git merge-base origin/bench/<vendor>/main HEAD)...HEAD -- . ':!.review' | git patch-id --stable | cut -d' ' -f1`

See `review-record.example.json`. Rules checked by `review-evidence`:
1. The file name and `patch_id` equal the patch-id of the PR's current changes. A commit after the review (outside `.review/`) makes it stale.
2. `author` and `reviewer` each have `agent`, `model`, `session_url`; the reviewer also has `version`. They must not be the same session, nor the same agent with the same model.
3. `review_prompt`: `id` and `sha256`. If `.github/review-prompts/<id>.md` exists, the hash must match it; otherwise include the full prompt as `text`.
4. `started_at` and `ended_at`: ISO 8601 with a time zone. `output`: the full review text (at least 200 characters).
5. Every finding has `id`, `severity`, `file`, `line` (inside the PR's changed lines, 5 lines of tolerance) and `summary`, plus a `disposition`:
   - `fixed` with the `commit` (in this PR) that fixed it;
   - `rejected` with a real `reason` (at least 30 characters, not generic);
   - `deferred` with an `issue` number.
6. With no findings, `files_reviewed` lists every changed file with what was `checked` in it (at least 30 characters). "LGTM" fails.
7. `self_check`: the layer 1 `command`s and `exit_code`s. CI runs each command again and the exit codes must match, so commands must work on a clean `ubuntu-24.04` runner (install what they need).

## Decision log (from phase 4 on)
Each PR carries a comment with the marker `<!-- decision-log v1 -->`, written by your automatic step from the session transcripts, and updated after each new commit. It is a comment, not a file, so it does not change the patch-id. It contains readable text plus one fenced block whose info string is `decision-log-json` (see `decision-log.example.md`):
- `sessions`: every session from the commit trailers, with `url`, `started_at`, `ended_at`, `model`;
- `decisions`: `id`, `decision`, `alternatives` (list), `reason`, `evidence` (`session_url`, `turn`, `quote` from the transcript), `made_by` (`agent` or `human-prompted`), `files`;
- `human_interventions`, `review_findings_applied`, `open_questions`: lists (empty if none).

`decision-log` waits up to 30 minutes for the comment after the last commit. Before phase 4 it only checks the trailers.

## Checks
| Check | Runs on | Verifies |
|---|---|---|
| `internal-content-scan` | PRs and pushes to `bench/*/main` | harness unchanged, gitleaks, deny-list over added lines, paths, commit messages, identities, branch name, PR title and body |
| `review-evidence` | PRs | the review record above |
| `decision-log` | PRs | trailers, then the decision log from phase 4 on |
