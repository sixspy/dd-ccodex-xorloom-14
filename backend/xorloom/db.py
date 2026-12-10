"""SQLite 访问 — 环境变量 XORLOOM_DB 默认 data/xorloom.sqlite。

xorloom-14「织造日志半写恢复禁丢块号」新增：
- weave_shifts        班次与恢复前已知块号序列（对齐基准，单一事实源）
- recovery_runs       一次拉起恢复的对齐裁定（三面同源的唯一裁定记录）
- recovery_alarms     缺号缺席告警（不得静默跳过）
- recovery_locks      班次级恢复互斥锁（双织机争用只许一个恢复生效）
- weave_logs 扩展     shift_code/slice_code/state/source/payload_hex（日志残留面）
- formal_cuts 扩展    shift_code/block_nos_json/continuity_ok/recovery_run_id（块号连续面）
- scrap_blocks 扩展   ref_key（废块证据幂等归档）
"""

from __future__ import annotations

import os
import sqlite3
from contextlib import contextmanager
from pathlib import Path

DEFAULT_DB = Path("data/xorloom.sqlite")


def db_path() -> Path:
    raw = os.environ.get("XORLOOM_DB", str(DEFAULT_DB))
    return Path(raw)


def ensure_parent(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)


def connect() -> sqlite3.Connection:
    path = db_path()
    ensure_parent(path)
    conn = sqlite3.connect(str(path), check_same_thread=False, timeout=30.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA busy_timeout = 30000")
    return conn


SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS users (
    id INTEGER PRIMARY KEY,
    username TEXT UNIQUE NOT NULL,
    password TEXT NOT NULL,
    display_name TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS comb_feeds (
    id INTEGER PRIMARY KEY,
    label TEXT NOT NULL,
    raw_hex TEXT NOT NULL,
    byte_len INTEGER NOT NULL,
    created_at TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS cut_traces (
    id INTEGER PRIMARY KEY,
    feed_id INTEGER REFERENCES comb_feeds(id),
    tooth_count INTEGER NOT NULL,
    spindle_id INTEGER NOT NULL,
    summary_json TEXT NOT NULL,
    preview_ok INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS formal_cuts (
    id INTEGER PRIMARY KEY,
    trace_id INTEGER REFERENCES cut_traces(id),
    book_no TEXT NOT NULL,
    version INTEGER NOT NULL,
    status TEXT NOT NULL DEFAULT 'draft',
    promoted_at TEXT,
    shift_code TEXT,
    block_nos_json TEXT,
    continuity_ok INTEGER NOT NULL DEFAULT 0,
    recovery_run_id INTEGER,
    confirmed_at TEXT
);

-- xorloom-14: 每个班次至多一本 confirmed 恢复册（并发双确认的结构闸）
CREATE UNIQUE INDEX IF NOT EXISTS ux_formal_shift_confirmed
    ON formal_cuts(shift_code) WHERE status='confirmed' AND shift_code IS NOT NULL;

CREATE TABLE IF NOT EXISTS scrap_blocks (
    id INTEGER PRIMARY KEY,
    feed_id INTEGER,
    reason_code TEXT NOT NULL,
    detail TEXT,
    ref_key TEXT,
    boxed_at TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE UNIQUE INDEX IF NOT EXISTS ux_scrap_ref_key ON scrap_blocks(ref_key)
    WHERE ref_key IS NOT NULL;

CREATE TABLE IF NOT EXISTS thermal_samples (
    id INTEGER PRIMARY KEY,
    loom_id INTEGER NOT NULL,
    mem_kb INTEGER NOT NULL,
    threshold_kb INTEGER NOT NULL,
    xor_digest_hex TEXT NOT NULL,
    kit_green INTEGER NOT NULL DEFAULT 0,
    sampled_at TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS weave_logs (
    id INTEGER PRIMARY KEY,
    loom_id INTEGER NOT NULL,
    block_no INTEGER NOT NULL,
    half_write INTEGER NOT NULL DEFAULT 0,
    recovered INTEGER NOT NULL DEFAULT 0,
    note TEXT,
    logged_at TEXT NOT NULL DEFAULT (datetime('now')),
    shift_code TEXT,
    slice_code TEXT,
    state TEXT NOT NULL DEFAULT 'committed',
    source TEXT NOT NULL DEFAULT 'log',
    payload_hex TEXT,
    recovery_run_id INTEGER
);

CREATE INDEX IF NOT EXISTS idx_weave_logs_shift_block
    ON weave_logs(shift_code, block_no);

CREATE TABLE IF NOT EXISTS loom_sessions (
    id INTEGER PRIMARY KEY,
    loom_name TEXT NOT NULL,
    buffer_token TEXT NOT NULL,
    active INTEGER NOT NULL DEFAULT 1,
    started_at TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS blackbox_versions (
    version INTEGER PRIMARY KEY,
    label TEXT NOT NULL,
    registered INTEGER NOT NULL DEFAULT 1
);

CREATE TABLE IF NOT EXISTS cut_runs (
    id INTEGER PRIMARY KEY,
    cut_no INTEGER NOT NULL,
    payload_json TEXT,
    status TEXT NOT NULL DEFAULT 'pending',
    created_at TEXT NOT NULL DEFAULT (datetime('now'))
);

-- xorloom-14: 班次与恢复前已知块号序列（对齐基准）
CREATE TABLE IF NOT EXISTS weave_shifts (
    id INTEGER PRIMARY KEY,
    shift_code TEXT UNIQUE NOT NULL,
    loom_id INTEGER NOT NULL,
    shift_name TEXT NOT NULL,
    expected_blocks_json TEXT NOT NULL,
    canonical_slice_code TEXT,
    budget_ms INTEGER NOT NULL DEFAULT 2000,
    created_at TEXT NOT NULL DEFAULT (datetime('now'))
);

-- xorloom-14: 一次拉起恢复的对齐裁定；三面假绿同源都读这张表的最新裁定
CREATE TABLE IF NOT EXISTS recovery_runs (
    id INTEGER PRIMARY KEY,
    run_code TEXT UNIQUE NOT NULL,
    shift_code TEXT NOT NULL,
    loom_id INTEGER NOT NULL,
    holder TEXT NOT NULL DEFAULT 'restart',
    status TEXT NOT NULL,
    expected_json TEXT NOT NULL,
    committed_json TEXT NOT NULL DEFAULT '[]',
    residue_json TEXT NOT NULL DEFAULT '[]',
    missing_json TEXT NOT NULL DEFAULT '[]',
    extra_json TEXT NOT NULL DEFAULT '[]',
    duplicates_json TEXT NOT NULL DEFAULT '[]',
    continuity_ok INTEGER NOT NULL DEFAULT 0,
    aligned INTEGER NOT NULL DEFAULT 0,
    elapsed_ms INTEGER NOT NULL DEFAULT 0,
    budget_ms INTEGER NOT NULL DEFAULT 2000,
    budget_ok INTEGER NOT NULL DEFAULT 1,
    rss_kb INTEGER NOT NULL DEFAULT 0,
    peak_rss_kb INTEGER NOT NULL DEFAULT 0,
    formal_id INTEGER,
    note TEXT,
    created_at TEXT NOT NULL DEFAULT (datetime('now')),
    finished_at TEXT,
    confirmed_at TEXT
);

CREATE INDEX IF NOT EXISTS idx_recovery_runs_shift ON recovery_runs(shift_code, id);

CREATE TABLE IF NOT EXISTS recovery_alarms (
    id INTEGER PRIMARY KEY,
    run_id INTEGER NOT NULL REFERENCES recovery_runs(id),
    shift_code TEXT NOT NULL,
    block_no INTEGER,
    kind TEXT NOT NULL,
    message TEXT NOT NULL,
    acknowledged INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE INDEX IF NOT EXISTS idx_recovery_alarms_run ON recovery_alarms(run_id);

-- xorloom-14: 班次级恢复互斥锁（争用失败现象：两台织机同恢复 → 只允许一个生效）
CREATE TABLE IF NOT EXISTS recovery_locks (
    shift_code TEXT PRIMARY KEY,
    holder TEXT NOT NULL,
    run_code TEXT NOT NULL,
    acquired_at TEXT NOT NULL DEFAULT (datetime('now'))
);
"""

# 旧库补列（CREATE TABLE IF NOT EXISTS 不会改已存在的表）
_COLUMN_MIGRATIONS: dict[str, dict[str, str]] = {
    "weave_logs": {
        "shift_code": "TEXT",
        "slice_code": "TEXT",
        "state": "TEXT NOT NULL DEFAULT 'committed'",
        "source": "TEXT NOT NULL DEFAULT 'log'",
        "payload_hex": "TEXT",
        "recovery_run_id": "INTEGER",
    },
    "formal_cuts": {
        "shift_code": "TEXT",
        "block_nos_json": "TEXT",
        "continuity_ok": "INTEGER NOT NULL DEFAULT 0",
        "recovery_run_id": "INTEGER",
        "confirmed_at": "TEXT",
    },
    "scrap_blocks": {
        "ref_key": "TEXT",
    },
}


def _migrate_columns(conn: sqlite3.Connection) -> None:
    for table, cols in _COLUMN_MIGRATIONS.items():
        existing = {r["name"] for r in conn.execute(f"PRAGMA table_info({table})").fetchall()}
        if not existing:
            continue  # 表由 SCHEMA_SQL 新建，列已在内
        for name, decl in cols.items():
            if name not in existing:
                conn.execute(f"ALTER TABLE {table} ADD COLUMN {name} {decl}")
    conn.commit()


def init_schema(conn: sqlite3.Connection | None = None) -> None:
    own = conn is None
    c = conn or connect()
    try:
        c.executescript(SCHEMA_SQL)
        _migrate_columns(c)
        c.commit()
    finally:
        if own:
            c.close()


@contextmanager
def transaction():
    conn = connect()
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()
