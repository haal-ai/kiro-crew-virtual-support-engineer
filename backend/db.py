"""SQLite storage for the Kiro Crew 'virtual-support-engineer' app.

The database lives at ~/.kiro/crew/apps/virtual-support-engineer/data/vse.db.
The data directory is created on first use and restricted to the owner
(chmod 700) because it holds Teams message content.
"""

from __future__ import annotations

import json
import os
import sqlite3
from pathlib import Path

DATA_DIR = Path(os.path.expanduser("~/.kiro/crew/apps/virtual-support-engineer/data"))
# Screenshots from questions: outside ~/.kiro so the read-only answer agents may
# open them (their fs_read allow-list names this folder). Kept 30 days.
IMAGES_DIR = Path.home() / "repos" / "vse-inbox"
IMAGE_RETENTION_DAYS = 30
DB_PATH = DATA_DIR / "vse.db"

SCHEMA = """
CREATE TABLE IF NOT EXISTS channels (
    id INTEGER PRIMARY KEY,
    team_id TEXT,
    thread_id TEXT,
    product TEXT,
    mode TEXT CHECK(mode IN ('shadow','review','auto')),
    supported_versions TEXT,
    default_version TEXT,
    created_at TEXT
);

CREATE TABLE IF NOT EXISTS questions (
    id INTEGER PRIMARY KEY,
    channel_id INTEGER REFERENCES channels(id),
    teams_message_id TEXT,
    author TEXT,
    text TEXT,
    received_at TEXT,
    product TEXT,
    version TEXT,
    category TEXT,
    classifier_confidence REAL,
    status TEXT CHECK(status IN (
        'queued','classified','retrieved','drafted','unparsed',
        'review','approved','rejected','posted','escalated'
    ))
);

CREATE TABLE IF NOT EXISTS events (
    id INTEGER PRIMARY KEY,
    question_id INTEGER REFERENCES questions(id),
    kind TEXT,
    payload TEXT,
    model TEXT,
    input_tokens INTEGER,
    output_tokens INTEGER,
    cost_usd REAL,
    created_at TEXT
);

CREATE TABLE IF NOT EXISTS drafts (
    id INTEGER PRIMARY KEY,
    question_id INTEGER REFERENCES questions(id),
    answer_text TEXT,
    citations TEXT,
    confidence REAL,
    needs_human INTEGER,
    version TEXT,
    created_at TEXT
);

CREATE TABLE IF NOT EXISTS reviews (
    id INTEGER PRIMARY KEY,
    draft_id INTEGER REFERENCES drafts(id),
    verdict TEXT CHECK(verdict IN ('approved','edited','rejected')),
    edited_text TEXT,
    reviewer TEXT,
    created_at TEXT
);

CREATE TABLE IF NOT EXISTS versions (
    product TEXT,
    version TEXT,
    commit_sha TEXT,
    is_default INTEGER,
    created_at TEXT,
    PRIMARY KEY (product, version)
);

CREATE INDEX IF NOT EXISTS idx_questions_teams_message_id
    ON questions(teams_message_id);
CREATE INDEX IF NOT EXISTS idx_questions_channel_received
    ON questions(channel_id, received_at);

-- P2: learning candidates (expert replies seen in a question's thread).
CREATE TABLE IF NOT EXISTS candidates (
    id INTEGER PRIMARY KEY,
    question_id INTEGER REFERENCES questions(id),
    kind TEXT CHECK(kind IN ('expert_reply')),
    author TEXT,
    text TEXT,
    teams_message_id TEXT UNIQUE,
    created_at TEXT,
    status TEXT CHECK(status IN ('open','promoted','dismissed')) DEFAULT 'open'
);

-- Teaching rules per product: subjects the engineer must not bring up unless
-- the question is directly about them, and free-form style notes.
CREATE TABLE IF NOT EXISTS guidance (
    id INTEGER PRIMARY KEY,
    product TEXT NOT NULL,
    kind TEXT CHECK(kind IN ('avoid','note')) NOT NULL,
    subject TEXT,
    text TEXT,
    source_question_id INTEGER,
    created_at TEXT,
    active INTEGER DEFAULT 1
);

-- P2: one row per golden-set run (shadow only, never posted).
CREATE TABLE IF NOT EXISTS golden_runs (
    id INTEGER PRIMARY KEY,
    product TEXT,
    version TEXT,
    started_at TEXT,
    finished_at TEXT,
    total INTEGER,
    passed INTEGER,
    score REAL,
    details TEXT
);

-- P4: app settings as key/value JSON (e.g. the knowledge-pack registry). Additive.
CREATE TABLE IF NOT EXISTS settings (
    key TEXT PRIMARY KEY,
    value TEXT
);
"""

# P2 columns added to tables that already exist in a P0/P1 database.
# (table, column, type). ALTER TABLE ADD COLUMN only; nothing is dropped.
_MIGRATIONS = (
    ("versions", "worktree_path", "TEXT"),
    ("questions", "posted_at", "TEXT"),
    ("questions", "posted_message_id", "TEXT"),
    ("channels", "auto_threshold", "REAL"),
    ("channels", "disclosure", "TEXT"),
    # Channel settings: display name (from the Teams link), model for the
    # answer agent (NULL = agent default), SharePoint folder URL for answer files.
    ("channels", "name", "TEXT"),
    ("channels", "model", "TEXT"),
    ("channels", "sharepoint_url", "TEXT"),
    # Knowledge pack this channel answers from (packs.resolve_pack id). The version is
    # the channel's default_version. NULL = no pack configured (answering fails with a
    # clear message rather than answering from nothing).
    ("channels", "pack_id", "TEXT"),
    # Files the answer agent attached to a draft (JSON list), uploaded only at post time.
    ("drafts", "attachments", "TEXT"),
    # Screenshots in the question (JSON list of {path, name, size, source}) and
    # what the vision step read from them (JSON object).
    ("questions", "images", "TEXT"),
    ("questions", "image_context", "TEXT"),
    # Independent local-model check of each draft (JSON object, see verify.py).
    ("drafts", "verification", "TEXT"),
    # Which answer model a golden run used, so cloud and local runs can be compared.
    ("golden_runs", "model", "TEXT"),
    ("golden_runs", "summary", "TEXT"),
    # Public "Learn more" links for a draft (JSON list of {title, url}), see links.py,
    # and an optional per-version URL template for the product's public docs.
    ("drafts", "links", "TEXT"),
    ("versions", "doc_url_template", "TEXT"),
    # "We have seen your question" reply posted by a reviewer while the question waits.
    ("questions", "acknowledged_at", "TEXT"),
    ("questions", "ack_message_id", "TEXT"),
    # A reply from the asker in an answered thread becomes its own question row
    # (same thread root in teams_message_id, so every existing path posts under it).
    ("questions", "parent_question_id", "INTEGER"),
    ("questions", "followup_kind", "TEXT"),
    ("questions", "followup_message_id", "TEXT"),
)


def _migrate(conn: sqlite3.Connection) -> None:
    for table, column, ctype in _MIGRATIONS:
        cols = {r[1] for r in conn.execute(f"PRAGMA table_info({table})")}
        if column not in cols:
            conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {ctype}")


def _ensure_data_dir(data_dir: Path = DATA_DIR) -> Path:
    """Create the data directory (and parents) and restrict it to the owner."""
    data_dir.mkdir(parents=True, exist_ok=True)
    os.chmod(data_dir, 0o700)
    return data_dir


def get_db(db_path: Path | str | None = None) -> sqlite3.Connection:
    """Open a connection with Row access and foreign-key enforcement on.

    Pass ``db_path`` (e.g. a temp file) in tests; the default is DB_PATH.
    """
    path = Path(db_path) if db_path is not None else DB_PATH
    if db_path is None:
        _ensure_data_dir()
    else:
        path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path))
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


def init_db(db_path: Path | str | None = None) -> None:
    """Create every table and index if missing. Safe to call repeatedly."""
    conn = get_db(db_path)
    try:
        conn.executescript(SCHEMA)
        _migrate(conn)
        conn.commit()
    finally:
        conn.close()


def load_guidance(conn: sqlite3.Connection, product: str | None) -> list[dict]:
    """Active teaching rules for *product*, oldest first."""
    if not product:
        return []
    rows = conn.execute(
        "SELECT id, kind, subject, text FROM guidance WHERE product = ? AND active = 1 "
        "ORDER BY id", (product,)).fetchall()
    return [dict(r) for r in rows]


def guidance_lines(rules: list[dict]) -> list[str]:
    """Rules as plain instructions for the answer prompt."""
    out = []
    for r in rules:
        subject = (r.get("subject") or "").strip()
        why = (r.get("text") or "").strip()
        if r.get("kind") == "avoid" and subject:
            line = (f"Do not mention or recommend {subject} unless the question is directly "
                    f"about {subject}.")
            if why:
                line += f" Reason: {why}"
            out.append(line)
        elif why:
            out.append(why)
    return out


# ── settings (P4: app key/value store) ────────────────────────────────────────

#: settings key holding the knowledge-pack registry: {pack_id: local_checkout_path}.
PACK_LOCATIONS_KEY = "pack_locations"


def get_setting(conn: sqlite3.Connection, key: str, default=None):
    """Read one app setting. JSON-decoded when it parses, else the raw text."""
    row = conn.execute("SELECT value FROM settings WHERE key = ?", (key,)).fetchone()
    if row is None:
        return default
    try:
        return json.loads(row["value"])
    except (TypeError, ValueError):
        return row["value"]


def set_setting(conn: sqlite3.Connection, key: str, value) -> None:
    """Write one app setting (value is JSON-encoded). Upsert."""
    conn.execute("INSERT INTO settings (key, value) VALUES (?, ?) "
                 "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                 (key, json.dumps(value)))


def pack_locations(conn: sqlite3.Connection) -> dict[str, str]:
    """The registered knowledge packs: ``{pack_id: local_path}`` (empty when none)."""
    value = get_setting(conn, PACK_LOCATIONS_KEY, {})
    if not isinstance(value, dict):
        return {}
    return {str(k): str(v) for k, v in value.items() if str(k).strip() and str(v).strip()}


def set_pack_locations(conn: sqlite3.Connection, locations: dict[str, str]) -> None:
    """Replace the whole pack registry."""
    clean = {str(k).strip(): str(v).strip() for k, v in (locations or {}).items()
             if str(k).strip() and str(v).strip()}
    set_setting(conn, PACK_LOCATIONS_KEY, clean)


# ── pack ingest state (P4: per pack-version ingest record) ─────────────────────

#: settings key holding the ingest state of each pack-version:
#: {store_product: {content_hash, last_ingest_at, pack_id, product_version, counts, errors}}.
PACK_INGEST_KEY = "pack_ingest"


def pack_ingest_state(conn: sqlite3.Connection) -> dict[str, dict]:
    """Every pack-version's last ingest record, keyed by store_product ({} when none)."""
    value = get_setting(conn, PACK_INGEST_KEY, {})
    if not isinstance(value, dict):
        return {}
    return {str(k): v for k, v in value.items() if isinstance(v, dict)}


def get_pack_ingest(conn: sqlite3.Connection, store_product: str) -> dict | None:
    """One pack-version's last ingest record, or None when it was never ingested."""
    return pack_ingest_state(conn).get(str(store_product))


def set_pack_ingest(conn: sqlite3.Connection, store_product: str, record: dict) -> None:
    """Write (replace) one pack-version's ingest record. Upsert into the whole map."""
    state = pack_ingest_state(conn)
    state[str(store_product)] = dict(record)
    set_setting(conn, PACK_INGEST_KEY, state)
