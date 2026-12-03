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
