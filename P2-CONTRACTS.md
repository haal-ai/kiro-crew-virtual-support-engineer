# P2 contracts (shared by all P2 workers)

Repo: `/path/to/kiro-crew-virtual-support-engineer`. Kiro Crew 0.9.0
source (read-only reference): `/path/to/kiro-crew-source`.
Old VSE repo (read-only reference): `the original source checkout (not required at runtime)`.
Design: artifact `vse-as-a-kiro-crew-app-design` (sections 5 and 7).

Product `kirocrew`, single supported version `0.9.0`. Its pinned worktree path is
in `versions.worktree_path` (`/path/to/kiro-crew-source`).

## File ownership (write ONLY your files)

| Worker | Owns |
|---|---|
| A answer loop | `backend/answer.py`, `backend/hooks.py`, `backend/result_parse.py`, `app.json`, `agents/vse-answerer.json`, `tests/test_result_parse.py` |
| B Teams posting | `backend/teams_post.py`, `tests/test_teams_post.py` |
| C learning signals | `backend/poller.py`, `tests/test_poller_learning.py` |
| D routes, stats, UI | `backend/routes.py`, `ui/index.mjs`, `tests/test_stats.py` |
| E golden set | `backend/golden.py`, `knowledge/golden/kirocrew-0.9.0.json`, `tests/test_golden.py` |

`backend/db.py` is frozen (schema below). Do not edit it. Do not edit
`backend/ingest.py`, `backend/retrieval.py`, `backend/faq_loader.py`.

## Schema you can rely on (`backend/db.py`)

- `channels`: id, team_id, thread_id, product, mode (shadow|review|auto),
  supported_versions, default_version, created_at, auto_threshold (REAL, NULL means 0.8),
  disclosure (TEXT, NULL means "Kiro Crew Support Engineer (AI assistant)").
- `questions`: id, channel_id, teams_message_id (the ROOT message of the thread),
  author, text, received_at, product, version, category, classifier_confidence,
  status (queued|classified|retrieved|drafted|unparsed|review|approved|rejected|posted|escalated),
  posted_at, posted_message_id.
- `events`: id, question_id, kind, payload (JSON text), model, input_tokens,
  output_tokens, cost_usd, created_at. Event kinds used in P2:
  `classified`, `retrieved` (payload: {hits:[{source,uri,score,rank}], top_score}),
  `spawned` (payload: {spawn_id}), `drafted`, `unparsed` (payload: {raw}),
  `posted` (payload: {message_id}), `post_failed` (payload: {error}),
  `reaction` (payload: {emoji: "like"|"dislike"|..., user}), `followup`,
  `review_approved`, `review_rejected`, `golden`.
- `drafts`: id, question_id, answer_text, citations (JSON text), confidence,
  needs_human, version, created_at.
- `reviews`: id, draft_id, verdict (approved|edited|rejected), edited_text, reviewer, created_at.
- `versions`: product, version, commit_sha, is_default, created_at, worktree_path.
- `candidates`: id, question_id, kind ('expert_reply'), author, text,
  teams_message_id UNIQUE, created_at, status (open|promoted|dismissed).
- `golden_runs`: id, product, version, started_at, finished_at, total, passed, score, details (JSON text).

Use `from .db import get_db, init_db`. Never hold a sqlite connection across an
`await`; open and close it inside `asyncio.to_thread`.

## Interfaces

Worker B implements, everyone else calls:

```python
# backend/teams_post.py
def post_reply(channel: dict, root_message_id: str, text: str, *, disclosure: str) -> dict:
    """Post `text` as a threaded reply under `root_message_id` in the channel given by
    channel["team_id"] / channel["thread_id"] ONLY (no default channel, ever).
    Returns {"ok": bool, "message_id": str | None, "error": str | None}. Never raises."""
```

Worker A implements, D and E call:

```python
# backend/answer.py
async def answer_question(question_id: int, *, ctx=None, post: bool = True) -> dict:
    """Run one question end to end: version detect, retrieve, spawn vse-answerer,
    parse, store draft, apply the channel's mode gate. post=False forces shadow
    (golden runs). Returns {"question_id", "status", "draft_id", "confidence",
    "needs_human", "posted"}. Never raises for a per-question failure."""

async def run_answer(question_text: str, product: str, version: str, *, ctx) -> dict:
    """Retrieve + spawn + parse for a free-form question with no DB writes.
    Returns {"ok", "answer", "citations", "confidence", "needs_human", "raw", "hits"}.
    Used by the golden runner."""
```

Worker A also exposes `def get_app_ctx()` in `backend/hooks.py` returning the ctx
captured at `on_startup` (or None), so routes can call `answer_question(..., ctx=get_app_ctx())`.

## Rules for every worker

- Plain, small, readable code. Match the style of the existing backend files.
- No secrets in logs, events or the DB: never log a token. Apply `ctx.scrub.outbound(...)`
  to Teams text before storing it when a ctx is available.
- Every Teams write goes through `teams_post.post_reply` only.
- Tests: pytest, no network, no gateway. Run them with
  `python3 -m pytest tests/<your test file> -q`
  and `python3 -m py_compile` on every file you changed. Report both results.
- Do not commit. Do not push. The parent commits.
