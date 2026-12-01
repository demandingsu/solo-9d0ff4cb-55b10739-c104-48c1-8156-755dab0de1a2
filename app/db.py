"""SQLite 持久化层：录音、撤播段、播放单、已下发快照。"""

from __future__ import annotations

import os
import sqlite3
from contextlib import contextmanager
from typing import Iterator


SCHEMA = """
PRAGMA journal_mode=WAL;
PRAGMA foreign_keys=ON;

CREATE TABLE IF NOT EXISTS recordings (
    id              TEXT PRIMARY KEY,
    title           TEXT NOT NULL,
    duration_ms     INTEGER NOT NULL CHECK (duration_ms >= 0)
);

-- 编辑发起、经确认后生效的撤播段（录音坐标，半开区间 [start_ms, end_ms)）。
CREATE TABLE IF NOT EXISTS recalls (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    recording_id    TEXT NOT NULL REFERENCES recordings(id),
    start_ms        INTEGER NOT NULL CHECK (start_ms >= 0),
    end_ms          INTEGER NOT NULL CHECK (end_ms > start_ms),
    reason          TEXT,
    status          TEXT NOT NULL DEFAULT 'pending'
                    CHECK (status IN ('pending','confirmed','cancelled')),
    created_at      TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')),
    confirmed_at    TEXT
);

-- 播放单：一张单由若干节目片段按序组成，同一段录音可反复用。
CREATE TABLE IF NOT EXISTS playlists (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    playlist_no     TEXT NOT NULL UNIQUE,       -- 对外单号
    title           TEXT NOT NULL,
    created_at      TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now'))
);

-- 单内条目：顺序、录音编号、要播的毫秒区间。
CREATE TABLE IF NOT EXISTS playlist_items (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    playlist_id     INTEGER NOT NULL REFERENCES playlists(id),
    position        INTEGER NOT NULL CHECK (position >= 0),
    recording_id    TEXT NOT NULL REFERENCES recordings(id),
    start_ms        INTEGER NOT NULL CHECK (start_ms >= 0),
    end_ms          INTEGER NOT NULL CHECK (end_ms > start_ms),
    UNIQUE (playlist_id, position)
);

-- 已下发播放单快照（取单时生成，之后内容不变）。
CREATE TABLE IF NOT EXISTS dispatches (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    delivery_no     TEXT NOT NULL UNIQUE,       -- 下发单号（凭此查询当时内容）
    playlist_id     INTEGER NOT NULL REFERENCES playlists(id),
    playlist_no     TEXT NOT NULL,
    playlist_title  TEXT NOT NULL,
    generated_at    TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now'))
);

CREATE TABLE IF NOT EXISTS dispatch_items (
    id                  INTEGER PRIMARY KEY AUTOINCREMENT,
    dispatch_id         INTEGER NOT NULL REFERENCES dispatches(id),
    position            INTEGER NOT NULL CHECK (position >= 0),
    recording_id        TEXT NOT NULL,
    recording_title     TEXT NOT NULL,
    start_ms            INTEGER NOT NULL,
    end_ms              INTEGER NOT NULL,
    timeline_start_ms   INTEGER NOT NULL,
    duration_ms         INTEGER NOT NULL CHECK (duration_ms > 0),
    -- 撤播后该条目有重叠部分被替换为等长静音时为 1，区间仍为原区间。
    muted               INTEGER NOT NULL CHECK (muted IN (0,1)),
    fully_muted         INTEGER NOT NULL CHECK (fully_muted IN (0,1)),
    mute_spans          TEXT NOT NULL DEFAULT '[]',  -- JSON
    UNIQUE (dispatch_id, position)
);

-- 播放器回执：一场播出里，按回执号报送、可整份更正的下发单实播区间。
-- 同一场次只认首次受理的下发单：一旦受理，后续换单一律拒收。
CREATE TABLE IF NOT EXISTS playback_receipts (
    receipt_no      TEXT PRIMARY KEY,           -- 回执号（整份更正/重发用同一号）
    session_no      TEXT NOT NULL,              -- 场次号
    delivery_no     TEXT NOT NULL REFERENCES dispatches(delivery_no),
    revision        INTEGER NOT NULL DEFAULT 1
                    CHECK (revision >= 1),      -- 首次受理为 1，每次整份更正 +1
    received_at     TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')),
    updated_at      TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now'))
);

-- 回执内按节目时间线计的已播区间（半开）。
CREATE TABLE IF NOT EXISTS receipt_spans (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    receipt_no      TEXT NOT NULL
                    REFERENCES playback_receipts(receipt_no) ON DELETE CASCADE,
    start_ms        INTEGER NOT NULL CHECK (start_ms >= 0),
    end_ms          INTEGER NOT NULL CHECK (end_ms > start_ms)
);

-- 每场次首次受理的下发单（场内换单由代码拒收）。
CREATE TABLE IF NOT EXISTS session_dispatches (
    session_no      TEXT PRIMARY KEY,
    delivery_no     TEXT NOT NULL REFERENCES dispatches(delivery_no)
);

CREATE INDEX IF NOT EXISTS idx_items_playlist ON playlist_items(playlist_id, position);
CREATE INDEX IF NOT EXISTS idx_recalls_recording ON recalls(recording_id, status, start_ms);
CREATE INDEX IF NOT EXISTS idx_dispatch_items_dispatch ON dispatch_items(dispatch_id, position);
CREATE INDEX IF NOT EXISTS idx_dispatch_items_recording ON dispatch_items(recording_id);
CREATE INDEX IF NOT EXISTS idx_receipts_session ON playback_receipts(session_no);
CREATE INDEX IF NOT EXISTS idx_receipt_spans_receipt ON receipt_spans(receipt_no, start_ms);
"""


def db_path_default() -> str:
    return os.environ.get("REPLAY_DB", "data/replay.db")


def connect(path: str | None = None) -> sqlite3.Connection:
    path = path or db_path_default()
    # 连接按请求独享；同步路由可能在不同线程收尾，故关掉线程归属检查。
    conn = sqlite3.connect(
        path, isolation_level=None, timeout=30, check_same_thread=False
    )
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys=ON")
    return conn


def init_db(path: str | None = None) -> None:
    path = path or db_path_default()
    if path != ":memory:":
        parent = os.path.dirname(path)
        if parent:
            os.makedirs(parent, exist_ok=True)
    conn = connect(path)
    try:
        conn.executescript(SCHEMA)
    finally:
        conn.close()


@contextmanager
def transaction(conn: sqlite3.Connection) -> Iterator[sqlite3.Connection]:
    """写事务：BEGIN IMMEDIATE 让撤播确认与取单串行化，整单只看到同一状态。"""
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield conn
    except BaseException:
        conn.execute("ROLLBACK")
        raise
    else:
        conn.execute("COMMIT")


@contextmanager
def read_snapshot(conn: sqlite3.Connection) -> Iterator[sqlite3.Connection]:
    """只读事务：多条 SELECT 共用同一个 WAL 快照，避免读到半更新数据。"""
    conn.execute("BEGIN DEFERRED")
    try:
        yield conn
    except BaseException:
        conn.execute("ROLLBACK")
        raise
    else:
        conn.execute("COMMIT")
