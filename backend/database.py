"""Local SQLite repository. Connections never cross request threads."""
import json
import sqlite3
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path


def now():
    return datetime.now(timezone.utc).isoformat()


def uid():
    return uuid.uuid4().hex


def encode(value):
    return json.dumps(value, ensure_ascii=False, default=str, allow_nan=False)


class Database:
    def __init__(self, path: Path):
        self.path = path
        path.parent.mkdir(parents=True, exist_ok=True)
        with self.connection() as db:
            db.execute("PRAGMA journal_mode=WAL")
            db.executescript("""
                CREATE TABLE IF NOT EXISTS settings (id INTEGER PRIMARY KEY CHECK(id=1), value TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS ui_language (
                    id INTEGER PRIMARY KEY CHECK(id=1), language TEXT NOT NULL CHECK(language IN ('zh-CN','en')));
                CREATE TABLE IF NOT EXISTS ui_theme (
                    id INTEGER PRIMARY KEY CHECK(id=1), theme TEXT NOT NULL CHECK(theme IN ('light','dark')));
                CREATE TABLE IF NOT EXISTS ui_layout (
                    id INTEGER PRIMARY KEY CHECK(id=1),
                    context_width INTEGER CHECK(context_width BETWEEN 240 AND 520),
                    sidebar_width INTEGER CHECK(sidebar_width BETWEEN 215 AND 400));
                CREATE TABLE IF NOT EXISTS llm_profiles (
                    id TEXT PRIMARY KEY, name TEXT NOT NULL, config TEXT NOT NULL,
                    created_at TEXT NOT NULL, updated_at TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS models (
                    id TEXT PRIMARY KEY, name TEXT NOT NULL, source TEXT NOT NULL, port INTEGER,
                    fingerprint TEXT NOT NULL, context TEXT NOT NULL, created_at TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS released_snapshots (
                    model_id TEXT PRIMARY KEY REFERENCES models(id) ON DELETE CASCADE,
                    schema_signature TEXT NOT NULL, connection_digest TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS conversations (
                    id TEXT PRIMARY KEY, title TEXT NOT NULL, mode TEXT NOT NULL,
                    model_id TEXT NOT NULL REFERENCES models(id), query_name TEXT NOT NULL DEFAULT '',
                    created_at TEXT NOT NULL, updated_at TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS messages (
                    id TEXT PRIMARY KEY, conversation_id TEXT NOT NULL REFERENCES conversations(id) ON DELETE CASCADE,
                    role TEXT NOT NULL, content TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'complete', created_at TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS conversation_contexts (
                    conversation_id TEXT PRIMARY KEY REFERENCES conversations(id) ON DELETE CASCADE,
                    automatic INTEGER NOT NULL DEFAULT 1, through_rowid INTEGER NOT NULL DEFAULT 0,
                    folded_count INTEGER NOT NULL DEFAULT 0, notes TEXT NOT NULL DEFAULT '[]');
                CREATE INDEX IF NOT EXISTS messages_by_conversation ON messages(conversation_id);
                CREATE TABLE IF NOT EXISTS analysis_checkpoints (
                    message_id TEXT PRIMARY KEY REFERENCES messages(id) ON DELETE CASCADE,
                    version TEXT NOT NULL, payload TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS message_clarifications (
                    message_id TEXT PRIMARY KEY REFERENCES messages(id) ON DELETE CASCADE,
                    payload TEXT NOT NULL, created_at TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS llm_generations (
                    id TEXT PRIMARY KEY,
                    message_id TEXT REFERENCES messages(id) ON DELETE CASCADE,
                    model_id TEXT REFERENCES models(id) ON DELETE CASCADE,
                    stage TEXT NOT NULL, attempt INTEGER NOT NULL,
                    diagnostic TEXT NOT NULL, created_at TEXT NOT NULL);
                CREATE INDEX IF NOT EXISTS llm_generations_message ON llm_generations(message_id);
                CREATE TABLE IF NOT EXISTS message_images (
                    id TEXT PRIMARY KEY, message_id TEXT REFERENCES messages(id) ON DELETE CASCADE,
                    name TEXT NOT NULL, mime_type TEXT NOT NULL, width INTEGER NOT NULL, height INTEGER NOT NULL,
                    size INTEGER NOT NULL, data BLOB NOT NULL, created_at TEXT NOT NULL,
                    position INTEGER NOT NULL DEFAULT 0);
                CREATE INDEX IF NOT EXISTS message_images_message ON message_images(message_id);
                CREATE TABLE IF NOT EXISTS artifacts (
                    id TEXT PRIMARY KEY, message_id TEXT NOT NULL REFERENCES messages(id) ON DELETE CASCADE,
                    model_id TEXT NOT NULL REFERENCES models(id), kind TEXT NOT NULL, name TEXT NOT NULL,
                    expression TEXT NOT NULL, home_table TEXT NOT NULL, validation TEXT NOT NULL,
                    applied_at TEXT, created_at TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS audit (
                    id TEXT PRIMARY KEY, artifact_id TEXT, action TEXT NOT NULL, detail TEXT NOT NULL, created_at TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS analysis_queries (
                    id TEXT PRIMARY KEY, message_id TEXT NOT NULL REFERENCES messages(id) ON DELETE CASCADE,
                    model_id TEXT NOT NULL REFERENCES models(id), title TEXT NOT NULL, dax TEXT NOT NULL,
                    result TEXT NOT NULL, created_at TEXT NOT NULL);
                CREATE INDEX IF NOT EXISTS analysis_message ON analysis_queries(message_id);
                CREATE TABLE IF NOT EXISTS analysis_templates (
                    id TEXT PRIMARY KEY, model_id TEXT NOT NULL REFERENCES models(id),
                    source_message_id TEXT REFERENCES messages(id) ON DELETE SET NULL,
                    name TEXT NOT NULL, prompt TEXT NOT NULL, defaults_json TEXT NOT NULL,
                    revision INTEGER NOT NULL, created_at TEXT NOT NULL, updated_at TEXT NOT NULL, queries_json TEXT);
                CREATE TABLE IF NOT EXISTS analysis_template_runs (
                    id TEXT PRIMARY KEY, template_id TEXT REFERENCES analysis_templates(id) ON DELETE SET NULL,
                    conversation_id TEXT NOT NULL UNIQUE REFERENCES conversations(id) ON DELETE CASCADE,
                    snapshot TEXT NOT NULL, status TEXT NOT NULL, error TEXT NOT NULL DEFAULT '',
                    created_at TEXT NOT NULL);
                CREATE INDEX IF NOT EXISTS template_runs_template ON analysis_template_runs(template_id,created_at);
                CREATE TABLE IF NOT EXISTS field_observations (
                    id TEXT PRIMARY KEY, message_id TEXT NOT NULL REFERENCES messages(id) ON DELETE CASCADE,
                    result TEXT NOT NULL, created_at TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS model_semantics (
                    model_id TEXT PRIMARY KEY REFERENCES models(id) ON DELETE CASCADE,
                    fingerprint TEXT NOT NULL, payload TEXT NOT NULL, updated_at TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS model_reports (
                    model_id TEXT PRIMARY KEY REFERENCES models(id) ON DELETE CASCADE,
                    payload TEXT NOT NULL, updated_at TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS model_dictionary_bindings (
                    model_id TEXT PRIMARY KEY REFERENCES models(id) ON DELETE CASCADE,
                    dictionary_id TEXT NOT NULL REFERENCES models(id), is_current INTEGER NOT NULL);
                CREATE UNIQUE INDEX IF NOT EXISTS dictionary_current_snapshot ON model_dictionary_bindings(dictionary_id) WHERE is_current=1;
                CREATE VIEW IF NOT EXISTS current_model_semantics AS SELECT COALESCE(b.model_id,s.model_id) AS model_id,
                    s.model_id AS dictionary_id,s.fingerprint,s.payload,s.updated_at FROM model_semantics s
                    LEFT JOIN model_dictionary_bindings b ON b.dictionary_id=s.model_id AND b.is_current=1;
                CREATE TABLE IF NOT EXISTS conversation_bindings (
                    conversation_id TEXT NOT NULL REFERENCES conversations(id) ON DELETE CASCADE,
                    literal TEXT NOT NULL, table_name TEXT, column_name TEXT, created_at TEXT NOT NULL,
                    PRIMARY KEY(conversation_id,literal));
                CREATE TABLE IF NOT EXISTS field_value_profiles (
                    model_id TEXT NOT NULL REFERENCES models(id) ON DELETE CASCADE,
                    table_name TEXT NOT NULL, column_name TEXT NOT NULL, fingerprint TEXT NOT NULL,
                    payload TEXT NOT NULL, checked_at TEXT NOT NULL,
                    PRIMARY KEY(model_id,table_name,column_name));
                CREATE TABLE IF NOT EXISTS model_value_lookups (
                    model_id TEXT NOT NULL REFERENCES models(id) ON DELETE CASCADE,
                    literal TEXT NOT NULL, fingerprint TEXT NOT NULL, payload TEXT NOT NULL,
                    checked_at TEXT NOT NULL, PRIMARY KEY(model_id,literal));
                CREATE TABLE IF NOT EXISTS scope_value_hints (
                    model_id TEXT NOT NULL REFERENCES models(id) ON DELETE CASCADE,
                    fingerprint TEXT NOT NULL, literal TEXT NOT NULL,
                    table_name TEXT NOT NULL, column_name TEXT NOT NULL,
                    PRIMARY KEY(model_id,fingerprint,literal,table_name,column_name));
                CREATE INDEX IF NOT EXISTS field_observations_message ON field_observations(message_id);
                CREATE INDEX IF NOT EXISTS messages_conversation ON messages(conversation_id,created_at);
                CREATE TABLE IF NOT EXISTS conversation_model_syncs (
                    id TEXT PRIMARY KEY,
                    conversation_id TEXT NOT NULL REFERENCES conversations(id) ON DELETE CASCADE,
                    previous_model_id TEXT NOT NULL REFERENCES models(id),
                    model_id TEXT NOT NULL REFERENCES models(id),
                    message_rowid INTEGER NOT NULL, created_at TEXT NOT NULL);
                CREATE INDEX IF NOT EXISTS conversation_model_syncs_conversation ON conversation_model_syncs(conversation_id);
                CREATE INDEX IF NOT EXISTS artifacts_message ON artifacts(message_id);
            """)
            if db.execute('PRAGMA user_version').fetchone()[0] == 0:
                db.execute('PRAGMA user_version=1')
            if 'position' not in {r['name'] for r in db.execute('PRAGMA table_info(message_images)')}:
                db.execute('ALTER TABLE message_images ADD COLUMN position INTEGER NOT NULL DEFAULT 0')
            if 'sidebar_width' not in {r['name'] for r in db.execute('PRAGMA table_info(ui_layout)')}:
                db.execute('ALTER TABLE ui_layout ADD COLUMN sidebar_width INTEGER CHECK(sidebar_width BETWEEN 215 AND 400)')
            if 'queries_json' not in {r['name'] for r in db.execute('PRAGMA table_info(analysis_templates)')}:
                db.execute('ALTER TABLE analysis_templates ADD COLUMN queries_json TEXT')

    @contextmanager
    def connection(self):
        db = sqlite3.connect(self.path, timeout=20)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA foreign_keys=ON")
        try:
            yield db
            db.commit()
        except BaseException:
            db.rollback()
            raise
        finally:
            db.close()

    def one(self, sql, params=()):
        with self.connection() as db:
            row = db.execute(sql, params).fetchone()
            return dict(row) if row else None

    def all(self, sql, params=()):
        with self.connection() as db:
            return [dict(row) for row in db.execute(sql, params).fetchall()]

    def execute(self, sql, params=()):
        with self.connection() as db:
            return db.execute(sql, params).rowcount

    def audit(self, action, detail, artifact_id=None):
        self.execute("INSERT INTO audit VALUES (?,?,?,?,?)", (uid(), artifact_id, action, encode(detail), now()))
