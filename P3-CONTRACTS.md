# P3 contracts: per-channel settings and answer files

Repo: `/path/to/kiro-crew-virtual-support-engineer`. Read `P2-CONTRACTS.md`
first: its rules (tests, no secrets, no commit, Teams writes) still apply.

## Goal

Each channel is configured with:
1. its Teams channel, given as the link copied from Teams ("Get link to channel"),
2. a SharePoint folder where files that belong to an answer are uploaded,
3. the model the answer agent uses,
4. the sentence that says an AI agent is answering (default
   "Kiro Crew Support Engineer (AI assistant)").

## Schema additions (`backend/db.py`, frozen)

- `channels.name` TEXT: display name (from the link, editable).
- `channels.model` TEXT: model id for the answer agent; NULL or "" = agent default.
- `channels.sharepoint_url` TEXT: https URL of a SharePoint folder; NULL = no uploads.
- `channels.disclosure` TEXT (exists): NULL or "" = default sentence.
- `channels.auto_threshold` REAL (exists): NULL = 0.8.
- `drafts.attachments` TEXT: JSON list of attachments the agent proposed (shape below).

## Teams channel link format

`https://teams.microsoft.com/l/channel/<url-encoded thread id>/<url-encoded name>?groupId=<team id>&tenantId=<tenant>...`
- thread_id = url-decoded 4th path segment (starts with `19:`, ends with `@thread.tacv2` or `@thread.skype`)
- name = url-decoded 5th path segment
- team_id = `groupId` query value (a GUID)
Reject any other host or shape with a clear error.

## Attachment shape (agent output, stored in drafts.attachments)

```json
{"name": "example-config.json", "path": "/abs/path/under/WORKTREE"}   // a file from the pinned worktree
{"name": "fix-steps.md", "content": "text..."}                          // small generated text file
```
Rules: at most 3 attachments; `name` is a plain file name (`[A-Za-z0-9._-]`, max 80 chars,
no path); `path` must resolve inside the version's worktree; generated `content` max
100 000 characters, text only; worktree file max 4 MB. Anything else is dropped (and
logged as an event `attachment_dropped`), never an error for the whole answer.

## Interfaces

Worker S implements:

```python
# backend/sharepoint.py
def check_folder(sharepoint_url: str) -> dict:
    """Resolve the folder; {"ok", "drive_id", "item_id", "web_url", "error"}. Never raises."""

def upload_files(sharepoint_url: str, files: list[dict], *, subfolder: str) -> list[dict]:
    """Upload each {"name", "data": bytes} into <folder>/<subfolder>/.
    Returns one {"name", "ok", "web_url", "error"} per file. Never raises."""
```

Worker P implements in `backend/answer.py`:

```python
async def post_answer(channel: dict, question: dict, text: str, attachments: list[dict], *, ctx=None) -> dict:
    """The ONE posting path. If attachments and channel["sharepoint_url"]: load each file
    (worktree path or generated content), upload with sharepoint.upload_files
    (subfolder = f"question-{question['id']}"), append a "Files:" list of links to text.
    Then teams_post.post_reply(...) with the channel disclosure. Returns
    {"ok", "message_id", "error", "uploads": [...]}. Never raises."""
```

Worker C (routes) calls `answer.post_answer` from the approve route instead of
`teams_post.post_reply`, passing the draft's attachments.

## File ownership (write ONLY your files)

| Worker | Owns |
|---|---|
| C channel settings | `backend/routes.py`, `ui/index.mjs`, `tests/test_channel_settings.py` |
| S SharePoint | `backend/sharepoint.py`, `tests/test_sharepoint.py` |
| P answer pipeline | `backend/answer.py`, `backend/result_parse.py`, `agents/vse-answerer.json`, `tests/test_result_parse.py`, `tests/test_post_answer.py` |
