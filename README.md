# Virtual Support Engineer (VSE)

A Kiro Crew app that acts as a support engineer for a Microsoft Teams channel: it reads questions,
finds relevant product knowledge, drafts an answer with citations, and posts it as a threaded
reply (in shadow / review / auto mode per channel).

> **Status: v0.1.0 proof of concept.** It needs more work before it can be deployed and maintained.

## Product knowledge lives in external "knowledge packs"

VSE does not carry product knowledge in this repo any more. Knowledge lives in its OWN git repo —
a **knowledge pack** — so one VSE can support several products, and several versions of each.

- One pack per product (e.g. `vse-knowledge/kirocrew`).
- One git **tag** per product version, named `<pack_id>-<product_version>` (e.g. `kirocrew-0.9.0`,
  `kirocrew-0.11.0`). The pack's `pack.json` at that tag records the version and its golden set.
- A pack holds `pack.json` (manifest), `faq/` entries, `golden/<product>-<version>.json`, a
  `BRIEF.md` authoring guide, and a README. See the pack repo's README for the exact format and
  how to create a pack for a new product.

The loader is `backend/packs.py` (`load_pack`, `resolve_pack`, `Pack`).

### Configuring pack locations

Register packs in the app's OWN settings, from the dashboard: **Knowledge tab → Knowledge packs**
card. Each row is a pack id and the local path to its checked-out pack repo; Save, then Validate
to see the product, version and FAQ count (errors are shown inline). This is stored in the app's
`settings` table (`pack_locations`) and is the primary source of truth.

To serve two versions of one product, check the pack out at each tag into its own directory and
register both under version-suffixed ids (e.g. `kirocrew-0.9.0`, `kirocrew-0.11.0`).

**Fallback (headless/env):** the `VSE_PACKS` environment variable still works — `pack_id=/abs/path`
entries separated by `:` (the OS path separator) — but it is merged UNDER the Settings registry, so
a pack id configured in Settings always wins. Use it only for a non-UI install.

```
VSE_PACKS="kirocrew-0.9.0=/path/to/kirocrew-0.9.0:kirocrew-0.11.0=/path/to/kirocrew-0.11.0"
```

A git URL is a documented seam in `packs.py` (clone-on-demand), deliberately **not** built yet.

### Mapping a channel to a pack + version

Each Teams channel is mapped to a pack by `channels.pack_id` (picked from a dropdown of the
registered packs on the Channels tab — a `pack_id` that is not registered is refused, so a typo
cannot silently break a channel); its version is the channel's `default_version`. Two channels may
point at the **same pack at different versions** (e.g. one for 0.9.0 users, one for 0.11.0 users).

The ingested knowledge store is keyed by `pack_id` + `product_version` (`Pack.store_product`), so
answers for one version never mix with another — FAQ and approved answers included, not only the
version-pinned docs and codemap.

**If a channel has no pack configured, answering fails with a clear message (the question is
escalated). VSE never answers from nothing.**

### Loading a pack's knowledge into the store

Registering a pack is necessary but not sufficient: its FAQ (and, when a worktree is pinned, its
docs/codemap) must be **ingested** into the pack's versioned store before VSE can answer from it.

- **Load knowledge button:** on the **Knowledge packs** card, each registered pack has a *Load
  knowledge* button (`POST /packs/{id}/ingest`). It loads the pack's FAQ into the pack-version's
  store. It is idempotent — re-running replaces that pack-version's FAQ, never duplicates, and never
  touches another version or the approved-answer source. The card shows the last ingest time and
  counts.
- **Docs / codemap** are ingested only when the pack manifest pins an upstream docs/code source AND
  a local worktree is configured for this pack-version in the `versions` table (keyed by
  `store_product` + `product_version`). Otherwise they are skipped with a clear status
  (`docs: not configured`). Nothing is cloned and no worktree is invented.
- **Automatic:** on startup and in the nightly hook, VSE re-ingests any registered pack whose store
  is empty or whose FAQ/worktree content changed (tracked by a content hash per pack-version in the
  `settings` table). This runs in the background with network timeouts, so it never slows the
  gateway.
- **Fail-closed on an empty store:** if a channel's pack is registered but nothing has been ingested
  (zero passages) and no worktree is pinned, the question is escalated with reason
  `pack_not_ingested` instead of spawning the agent with no passages.

## Field-level wording improvement

**Improve wording** uses VSE’s dedicated, tool-free copy editor, not the dashboard prompt
optimizer. It keeps the complete answer or reviewer instruction, including text longer than
250 words, and refuses replacements that alter code, paths, URLs, IDs or numbers. Failures
leave the field untouched. It does not save a draft or post to Teams; existing Simpler English
and approval workflows are unchanged. The registered `vse-wording` worker requires an app
update before this is available in an installed copy. Semantic preservation still depends on
the model and needs live acceptance testing; VSE remains a proof of concept.

## Portable installation

Portability: the answer and screenshot workers use ~/repos/vse-worktrees and ~/repos/vse-inbox under the current user. No publisher folders are required. Configure your own products and Teams access after installation.

## Layout

- `backend/` — Python backend (routes, hooks, answer pipeline, retrieval/ingest, packs, golden…).
- `agents/` — `vse-answerer.json`, `vse-vision.json`, `vse-wording.json`.
- `ui/index.mjs` — dashboard pages (main, review, knowledge, stats).
- `tests/` — pytest (no network, no gateway). `tests/fixtures/packs/` holds a two-version fixture
  pack (`demo-0.9.0`, `demo-0.11.0`) used by the pack and golden tests.
- `knowledge/` — now empty; product knowledge moved to external packs.

## Tests

```
python3 -m pytest tests/ -q
```

## Data

Runtime data lives in `~/.kiro/crew/apps/virtual-support-engineer/data/` (`chmod 700`): `vse.db`
with Teams message content and the Teams sign-in tokens. Do not commit or echo it.

## Local configuration and release checks

Keep deployment-specific URLs, tenant identifiers, credentials, and personal paths outside this repository.
Use the app configuration or documented environment settings. Keep local configuration in an ignored file or in the host credential store.
Do not place access tokens or passwords in `app.json`, sample data, tests, screenshots, or generated reports.

Before installation, install the declared dependencies and run the repository tests and manifest validation.
Use Kiro Crew's normal app update command so the host preserves application data and reloads its backend safely.
Keep runtime `data/`, browser profiles, account databases, and generated evidence separate from source code.

The release process publishes reviewed file snapshots with independent distribution history.
Only `latest` and `next` are maintained release branches. Do not mirror development history or private configuration into a distribution repository.

## Private integration settings

Set `M365_TENANT_ID` before a new Microsoft sign-in. Or store the value as
`m365.tenant_id` in `~/.config/kiro-crew/private-integrations.json`. Set
`KIRO_CREW_PRIVATE_CONFIG` to use another private JSON file. An environment
value takes priority. Restart the app after a tenant change.

The app does not assume a tenant. Without this setting, a valid saved
credential remains available. A new acquisition or forced renewal stops
before opening Chrome or deleting a saved credential. Existing Microsoft
permissions and consent requirements still apply. Keep the private file
outside the repository and limit file access to its owner.

For the optional knowledge-pack integration test, set `VSE_KNOWLEDGE_PACK`
to a local pack directory. This path is not a runtime requirement.
