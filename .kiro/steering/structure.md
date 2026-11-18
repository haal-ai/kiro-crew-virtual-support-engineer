---
inclusion: always
---

# Structure — virtual-support-engineer

> Orientation to the real layout. Checked 2026-10-05.
> Branch: `master`. Working tree: **clean** (`git status --short` empty before these steering
> files were added). Last commit `db9d277` (2026-10-04). Local branches (2): `master`, `import/local`.
> Remote: `organization`.

## Top-level layout

```
virtual-support-engineer/
├─ app.json          # manifest: permissions, 2 agents, hooks, 4 pages, vse-poll cron, onInstall
├─ P2-CONTRACTS.md   # P2 phase: worker file ownership, frozen db schema, interfaces, rules
├─ P3-CONTRACTS.md   # P3 phase: channel settings, link format, attachments, SharePoint
├─ icon.svg
├─ agents/           # vse-answerer.json, vse-vision.json
├─ backend/          # Python modules; vendor/ holds teams_auth.py + requirements
├─ knowledge/        # EMPTY now: product knowledge moved to external packs (see P4 below)
├─ presentation/     # deck.json + out/ (deck.html, deck.pptx)
├─ scripts/          # install.sh (data dir chmod 700, pip install vendor requirements)
├─ tests/            # pytest files + conftest.py; tests/fixtures/packs/ holds a 2-version fixture pack
└─ ui/               # index.mjs (main, review, knowledge, stats pages)
```

## Knowledge packs (external, per-product, per-version) — P4

Product knowledge no longer lives in this repo. It lives in its OWN git repo, a **knowledge
pack** (e.g. `~/projects/vse-knowledge/kirocrew`). One VSE can serve several
products (one pack each) and several versions of each product (one git tag per version,
`<pack_id>-<version>`). A pack holds `pack.json` (manifest), `faq/` entries, a `golden/` set,
and a README describing the format.

- `backend/packs.py` reads a pack from a configured LOCATION. Locations come PRIMARILY from the
  app settings store (`db.pack_locations(conn)`, settings key `pack_locations`), edited in the
  dashboard's "Knowledge packs" card (Knowledge tab). The `VSE_PACKS` env var (`pack_id=/abs/path`
  entries, `os.pathsep`-separated) is a documented FALLBACK, merged under the settings. A git URL
  is a documented seam, not built.
- Routes: `GET /settings`, `PUT /settings/packs` (register/replace the registry), `GET /packs`
  (for the channel dropdown), `GET /packs/health` (validate each registered pack: product, version,
  FAQ count, errors). New `settings` key/value table in `backend/db.py` (additive).
- A channel names its pack with `channels.pack_id` (picked from a dropdown, validated against the
  registry so a typo cannot silently break a channel); its version is `channels.default_version`.
  Two channels may point at the same pack at different versions.
- The ingest/retrieval store is keyed by `Pack.store_product` = slug of `pack_id` + version, so
  0.9.0 and 0.11.0 knowledge never mix (FAQ and answers included, not only docs/codemap).
- Golden set and the docs/codemap version pin come from the pack manifest, not a hardcoded
  0.9.0. `golden.load_golden(path)` now requires a path (no built-in default).
- No pack configured for a channel => answering fails with a clear message (escalates), it never
  answers from nothing.
- Tests use `tests/fixtures/packs/demo-0.9.0` and `demo-0.11.0` (same pack id, two versions).

## Where to look

| Capability | Entry file |
|---|---|
| Route table (31 routes) | `backend/routes.py` → `register_routes` |
| Startup / shutdown, answer loop, `get_app_ctx()` | `backend/hooks.py` |
| Teams poller (cron every 60 s) | `backend/poller.py` → `run_poll_cycle` |
| Answer one question end to end; the one posting path | `backend/answer.py` → `answer_question`, `run_answer`, `post_answer` |
| Parse the agent's JSON reply | `backend/result_parse.py` |
| Retrieval / ingest / FAQ loading | `backend/retrieval.py`, `backend/ingest.py`, `backend/faq_loader.py` |
| Knowledge-pack loader (manifest, registry, versioned store key) | `backend/packs.py` → `load_pack`, `resolve_pack`, `Pack.store_product` |
| Local-model verifier (Ollama) | `backend/verify.py` |
| Thread follow-ups (keyword rules) | `backend/followup.py` |
| Threaded Teams reply | `backend/teams_post.py` → `post_reply` |
| SharePoint folder check / upload | `backend/sharepoint.py` → `check_folder`, `upload_files` |
| Public "learn more" links | `backend/links.py` |
| Golden-set runner | `backend/golden.py` |
| Credits telemetry | `backend/telemetry.py` |
| SQLite schema (frozen) | `backend/db.py` |
| Teams sign-in | `backend/vendor/teams_auth.py` |

## Contracts (P2 / P3) summary

- **Frozen schema:** `backend/db.py` must not be edited ad hoc. Tables: `channels`, `questions`,
  `events`, `drafts`, `reviews`, `versions`, `candidates`, `golden_runs`. P3 adds `channels.name`,
  `model`, `sharepoint_url` and `drafts.attachments`. P4 adds `channels.pack_id` (the knowledge
  pack this channel answers from; version is `channels.default_version`) and a new `settings`
  key/value table (holds the `pack_locations` registry).
- **P2 ownership:** A answer loop (`answer.py`, `hooks.py`, `result_parse.py`, `app.json`, answerer agent);
  B Teams posting (`teams_post.py`); C learning (`poller.py`); D routes/stats/UI (`routes.py`, `ui/index.mjs`);
  E golden set (`golden.py`, golden JSON). Also off-limits in P2: `ingest.py`, `retrieval.py`, `faq_loader.py`.
- **P3 ownership:** C channel settings (`routes.py`, `ui/index.mjs`); S SharePoint (`sharepoint.py`);
  P answer pipeline (`answer.py`, `result_parse.py`, answerer agent).
- **Rules:** all Teams writes via `post_reply` (through `answer.post_answer` since P3); no secrets in
  logs/events/DB; tests with no network; never hold a sqlite connection across an `await`.
- **Attachments:** at most 3; plain file names; worktree paths only; size caps (4 MB file, 100 000 chars text).
- The contracts name the repo path `/path/to/kiro-crew-virtual-support-engineer`,
  which is the canonical shared app checkout.
