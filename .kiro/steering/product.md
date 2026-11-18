---
inclusion: always
---

# Product — virtual-support-engineer (Virtual Support Engineer app, VSE)

> Orientation summary. There is **no README.md** in this repo. Authoritative detail lives in
> `app.json`, `P2-CONTRACTS.md`, `P3-CONTRACTS.md` and the module docstrings in `backend/`.
> The design artifact `vse-as-a-kiro-crew-app-design` is cited by the source but is not in the repo.
> Written 2026-10-05 from commit `db9d277`.

## What it is

A Kiro Crew app. It acts as a support engineer for a Microsoft Teams channel. It reads
questions from the channel, finds relevant knowledge, drafts an answer with citations,
and posts it as a threaded reply. Knowledge is per product: FAQ, approved answers, and
version-pinned docs and code (product `kirocrew`, version `0.9.0`).

## Who uses it

- **Askers** in a Teams channel who post product questions.
- **Reviewers / support owners** who approve, edit or reject drafts in the review queue.

## Major capability areas

- **Poll:** a cron (`vse-poll`, every 60 s) pulls new root messages from each configured channel.
- **Answer:** classify, detect version, retrieve (answers > faq > docs > codemap), spawn the
  `vse-answerer` agent, parse its JSON, store the draft.
- **Posting modes per channel:** `shadow` (draft only), `review` (human approves first),
  `auto` (posts when confidence ≥ threshold, default 0.8).
- **Verify:** an independent check by a local Ollama model (default `qwen3.8:27b`) before auto-posting.
- **Screenshots:** a `vse-vision` agent reads images in a question.
- **Follow-ups and learning:** keyword rules read thread replies; reactions and expert replies become signals and candidates.
- **Answer files:** up to 3 attachments uploaded to a per-channel SharePoint folder.
- **Golden runs:** score answer quality against `knowledge/golden/kirocrew-0.9.0.json`.
- **Stats:** credits used, read from Kiro Crew usage telemetry.

## Status

- **v0.1.0 proof of concept** (from `app.json`): needs more work before it can be
  deployed and maintained.
- The most mature of the Teams apps (32 commits, 17 test files), built in phases P0–P3.
- It can post to a **live** Teams channel in `auto` mode. Treat channel mode changes with care.
