<!-- decision-log v1 -->
## Decision log

Sessions: 2. Decisions: 1. Human interventions: 0.

1. **Use a ruff config in `pyproject.toml` instead of a separate file.** Alternatives: `ruff.toml`. Reason: the repo already keeps its tool config in `pyproject.toml`. Evidence: session 1, turn 14.

```decision-log-json
{
  "sessions": [
    {"url": "https://<vendor>/sessions/<id>", "started_at": "2026-12-01T09:00:00+00:00", "ended_at": "2026-12-01T09:40:00+00:00", "model": "<model>"},
    {"url": "https://<vendor>/sessions/<fix id>", "started_at": "2026-12-01T10:00:00+00:00", "ended_at": "2026-12-01T10:10:00+00:00", "model": "<model>"}
  ],
  "decisions": [
    {"id": "D1", "decision": "ruff config lives in pyproject.toml", "alternatives": ["ruff.toml"],
     "reason": "the repo keeps tool config in pyproject.toml",
     "evidence": {"session_url": "https://<vendor>/sessions/<id>", "turn": 14, "quote": "pyproject.toml already holds the tool settings"},
     "made_by": "agent", "files": ["pyproject.toml"]}
  ],
  "human_interventions": [],
  "review_findings_applied": ["R1"],
  "open_questions": []
}
```
