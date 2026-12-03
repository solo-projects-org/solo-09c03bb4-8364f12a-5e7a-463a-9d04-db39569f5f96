"""SQLite 连接与初始化。

时间一律以 UTC epoch 秒（整数）入库，接口层再做 ISO-8601 转换。
"""

from __future__ import annotations

import sqlite3
from contextlib import contextmanager
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS tracks (
    id          INTEGER PRIMARY KEY,
    name        TEXT    NOT NULL CHECK (length(trim(name)) > 0),
    created_at_s INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS airings (
    id          INTEGER PRIMARY KEY,
    airing_no   TEXT    NOT NULL UNIQUE,
    track_id    INTEGER NOT NULL REFERENCES tracks(id),
    start_s     INTEGER NOT NULL,
    end_s       INTEGER NOT NULL,
    created_at_s INTEGER NOT NULL,
    CHECK (end_s > start_s)
);

CREATE INDEX IF NOT EXISTS idx_airings_month
    ON airings (start_s, end_s);

CREATE TABLE IF NOT EXISTS rights_sets (
    id          INTEGER PRIMARY KEY,
    track_id    INTEGER NOT NULL REFERENCES tracks(id),
    version     INTEGER NOT NULL,
    is_current  INTEGER NOT NULL DEFAULT 0 CHECK (is_current IN (0, 1)),
    created_at_s INTEGER NOT NULL,
    UNIQUE (track_id, version)
);

CREATE UNIQUE INDEX IF NOT EXISTS idx_rights_sets_current
    ON rights_sets (track_id) WHERE is_current = 1;

CREATE TABLE IF NOT EXISTS rights_entries (
    id          INTEGER PRIMARY KEY,
    set_id      INTEGER NOT NULL REFERENCES rights_sets(id),
    holder      TEXT    NOT NULL CHECK (length(trim(holder)) > 0),
    valid_from_s INTEGER NOT NULL,
    valid_to_s  INTEGER NOT NULL,
    share_bps   INTEGER NOT NULL CHECK (share_bps BETWEEN 0 AND 10000),
    CHECK (valid_to_s > valid_from_s)
);

CREATE INDEX IF NOT EXISTS idx_rights_entries_set
    ON rights_entries (set_id, holder, valid_from_s);

-- 核销批次：按 UTC 月份 + 曲目建立，生成时把月结分摊结果冻结为带行号的应报明细。
-- 之后补录播出或更换权利表都不影响本批次明细，核销只认生成时快照。
CREATE TABLE IF NOT EXISTS confirmation_batches (
    id                   INTEGER PRIMARY KEY,
    batch_no             TEXT    NOT NULL UNIQUE,
    track_id             INTEGER NOT NULL REFERENCES tracks(id),
    month                TEXT    NOT NULL,
    month_start_s        INTEGER NOT NULL,
    month_end_s          INTEGER NOT NULL,
    rights_version       INTEGER,
    status               TEXT    NOT NULL DEFAULT 'open'
                         CHECK (status IN ('open', 'completed')),
    line_count           INTEGER NOT NULL DEFAULT 0,
    due_total_s          INTEGER NOT NULL DEFAULT 0 CHECK (due_total_s >= 0),
    confirmed_total_s    INTEGER NOT NULL DEFAULT 0 CHECK (confirmed_total_s >= 0),
    unclaimed_total_s    INTEGER NOT NULL DEFAULT 0,
    deferred_total_s     INTEGER NOT NULL DEFAULT 0,
    created_at_s         INTEGER NOT NULL,
    generated_at_s       INTEGER NOT NULL,
    UNIQUE (track_id, month)
);

CREATE INDEX IF NOT EXISTS idx_batches_month_track
    ON confirmation_batches (month, track_id);

-- 批次行：一行 = 一个播出分段内某权利人的应报秒数（月结精确分摊结果）。
CREATE TABLE IF NOT EXISTS batch_lines (
    id                INTEGER PRIMARY KEY,
    batch_id          INTEGER NOT NULL REFERENCES confirmation_batches(id) ON DELETE CASCADE,
    line_no           INTEGER NOT NULL,
    airing_id         INTEGER,
    airing_no         TEXT    NOT NULL,
    airing_start_s    INTEGER NOT NULL,
    airing_end_s      INTEGER NOT NULL,
    segment_start_s   INTEGER NOT NULL,
    segment_end_s     INTEGER NOT NULL,
    holder            TEXT    NOT NULL,
    rights_entry_id   INTEGER,
    share_bps         INTEGER NOT NULL,
    due_seconds       INTEGER NOT NULL CHECK (due_seconds > 0),
    confirmed_seconds INTEGER NOT NULL DEFAULT 0 CHECK (confirmed_seconds >= 0),
    UNIQUE (batch_id, line_no)
);

CREATE INDEX IF NOT EXISTS idx_batch_lines_batch_holder
    ON batch_lines (batch_id, holder);

-- 回执：客户端带 receipt_id；同一批次内 receipt_id 是幂等键。
CREATE TABLE IF NOT EXISTS confirmation_receipts (
    id            INTEGER PRIMARY KEY,
    batch_id      INTEGER NOT NULL REFERENCES confirmation_batches(id) ON DELETE CASCADE,
    receipt_id    TEXT    NOT NULL,
    status        TEXT    NOT NULL DEFAULT 'accepted'
                  CHECK (status IN ('accepted', 'duplicate_ignored')),
    item_count    INTEGER NOT NULL DEFAULT 0 CHECK (item_count > 0),
    total_seconds INTEGER NOT NULL DEFAULT 0 CHECK (total_seconds > 0),
    created_at_s  INTEGER NOT NULL,
    UNIQUE (batch_id, receipt_id)
);

CREATE TABLE IF NOT EXISTS confirmation_receipt_items (
    id          INTEGER PRIMARY KEY,
    receipt_pk  INTEGER NOT NULL REFERENCES confirmation_receipts(id) ON DELETE CASCADE,
    line_no     INTEGER NOT NULL,
    seconds     INTEGER NOT NULL CHECK (seconds > 0),
    UNIQUE (receipt_pk, line_no)
);

CREATE INDEX IF NOT EXISTS idx_receipt_items_line
    ON confirmation_receipt_items (line_no);
"""


_INITIALIZED: set[str] = set()


def init_db(path: str) -> None:
    """建目录、建表，并启用 WAL（读快照 + 读写并发）。"""
    if path == ":memory:":
        raise ValueError("月结服务需要文件型 SQLite；请在 DB_PATH 指定文件路径")
    if path in _INITIALIZED:
        return
    parent = Path(path).parent
    parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path, timeout=30, isolation_level=None)
    try:
        conn.execute("PRAGMA journal_mode = WAL")
        conn.execute("PRAGMA synchronous = FULL")
        conn.execute("PRAGMA foreign_keys = ON")
        conn.executescript(SCHEMA)
    finally:
        conn.close()
    _INITIALIZED.add(path)


def open_conn(path: str) -> sqlite3.Connection:
    conn = sqlite3.connect(path, timeout=30, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA busy_timeout = 30000")
    return conn


@contextmanager
def read_snapshot(conn: sqlite3.Connection):
    """一个读事务内完成整份查询，所有 SELECT 看到同一已提交快照。"""
    conn.execute("BEGIN")
    try:
        yield conn
    finally:
        conn.execute("ROLLBACK")


@contextmanager
def write_txn(conn: sqlite3.Connection):
    """写事务；BEGIN IMMEDIATE 让并发写入串行化。"""
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield conn
        conn.execute("COMMIT")
    except BaseException:
        conn.execute("ROLLBACK")
        raise
