"""SQLite 数据访问层。

设计要点：
- 使用 isolation_level=None 的 autocommit 连接，业务代码显式
  ``BEGIN IMMEDIATE`` / ``COMMIT``，把“检查 + 写入”放进同一个写事务，
  用来保证车间争领、批准与换稿并发、幂等上传等竞争条件的原子性。
- 所有金额以整数“分”存储。
- 时间统一存 UTC ISO-8601 字符串（毫秒），前端按本地时区展示。
"""
from __future__ import annotations

import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime, timezone
from typing import Any

from . import config


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def connect() -> sqlite3.Connection:
    config.ensure_dirs()
    conn = sqlite3.connect(
        str(config.DB_PATH), timeout=15.0, isolation_level=None, check_same_thread=False
    )
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute("PRAGMA busy_timeout=15000")
    conn.execute("PRAGMA synchronous=NORMAL")
    return conn


@contextmanager
def transaction(conn: sqlite3.Connection) -> Iterator[sqlite3.Connection]:
    """显式写事务；异常回滚。"""
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield conn
        conn.execute("COMMIT")
    except Exception:
        try:
            conn.execute("ROLLBACK")
        except sqlite3.Error:
            pass
        raise


SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    username        TEXT NOT NULL UNIQUE,
    password_salt   TEXT NOT NULL,
    password_hash   TEXT NOT NULL,
    display_name    TEXT NOT NULL,
    role            TEXT NOT NULL CHECK (role IN ('customer','service','prepress','workshop')),
    station         TEXT,
    created_at      TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS audit_events (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    order_id    INTEGER,
    actor_id    INTEGER,
    actor_name  TEXT,
    actor_role  TEXT,
    action      TEXT NOT NULL,
    detail      TEXT NOT NULL DEFAULT '{}',
    created_at  TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_events_order ON audit_events(order_id, id);

CREATE TABLE IF NOT EXISTS files (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    order_id         INTEGER NOT NULL REFERENCES orders(id),
    proof_version_id INTEGER,
    storage_key      TEXT NOT NULL,   -- 受控目录内相对路径，服务端生成（内容寻址，可被多记录引用）
    original_name    TEXT NOT NULL,
    mime             TEXT NOT NULL,
    size_bytes       INTEGER NOT NULL,
    sha256           TEXT NOT NULL,
    kind             TEXT NOT NULL CHECK (kind IN ('proof','preview','attachment')),
    uploaded_by      INTEGER REFERENCES users(id),
    created_at       TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_files_order ON files(order_id);
CREATE INDEX IF NOT EXISTS idx_files_proof ON files(proof_version_id);
CREATE INDEX IF NOT EXISTS idx_files_key ON files(storage_key);

CREATE TABLE IF NOT EXISTS orders (
    id                 INTEGER PRIMARY KEY AUTOINCREMENT,
    order_no           TEXT NOT NULL UNIQUE,
    customer_id        INTEGER NOT NULL REFERENCES users(id),
    title              TEXT NOT NULL,
    paper              TEXT NOT NULL,
    size_label         TEXT NOT NULL,
    size_mm            TEXT NOT NULL,
    sides              TEXT NOT NULL CHECK (sides IN ('single','double')),
    quantity           INTEGER NOT NULL CHECK (quantity > 0),
    delivery_date      TEXT NOT NULL,           -- YYYY-MM-DD
    notes              TEXT NOT NULL DEFAULT '',
    status             TEXT NOT NULL,
    spec_version       INTEGER NOT NULL DEFAULT 1,
    frozen_spec_json   TEXT,                    -- 接受报价时冻结的规格快照
    accepted_quote_id  INTEGER,
    created_at         TEXT NOT NULL,
    updated_at         TEXT NOT NULL,
    cancelled_at       TEXT,
    cancel_reason      TEXT
);
CREATE INDEX IF NOT EXISTS idx_orders_customer ON orders(customer_id, id);
CREATE INDEX IF NOT EXISTS idx_orders_status ON orders(status);

CREATE TABLE IF NOT EXISTS quotes (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    order_id        INTEGER NOT NULL REFERENCES orders(id),
    kind            TEXT NOT NULL CHECK (kind IN ('initial','change')),
    change_request_id INTEGER,
    lines_json      TEXT NOT NULL,              -- [{name, amount_fen}]
    amount_fen      INTEGER NOT NULL CHECK (amount_fen >= 0),
    status          TEXT NOT NULL CHECK (status IN ('open','accepted','expired','superseded')),
    note            TEXT NOT NULL DEFAULT '',
    valid_from      TEXT NOT NULL,
    valid_until     TEXT NOT NULL,
    created_by      INTEGER REFERENCES users(id),
    created_at      TEXT NOT NULL,
    accepted_at     TEXT
);
CREATE INDEX IF NOT EXISTS idx_quotes_order ON quotes(order_id, id);

CREATE TABLE IF NOT EXISTS change_requests (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    order_id      INTEGER NOT NULL REFERENCES orders(id),
    customer_id   INTEGER NOT NULL REFERENCES users(id),
    reason        TEXT NOT NULL,
    new_spec_json TEXT NOT NULL,
    status        TEXT NOT NULL CHECK (status IN ('requested','quoted','accepted','rejected','withdrawn')),
    quote_id      INTEGER REFERENCES quotes(id),
    response_note TEXT NOT NULL DEFAULT '',
    created_at    TEXT NOT NULL,
    handled_at    TEXT
);
CREATE INDEX IF NOT EXISTS idx_change_order ON change_requests(order_id, id);

CREATE TABLE IF NOT EXISTS cancel_requests (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    order_id      INTEGER NOT NULL REFERENCES orders(id),
    customer_id   INTEGER NOT NULL REFERENCES users(id),
    reason        TEXT NOT NULL,
    status        TEXT NOT NULL CHECK (status IN ('requested','approved','rejected')),
    decision_note TEXT NOT NULL DEFAULT '',
    handled_by    INTEGER REFERENCES users(id),
    created_at    TEXT NOT NULL,
    handled_at    TEXT
);
CREATE INDEX IF NOT EXISTS idx_cancel_order ON cancel_requests(order_id, id);

CREATE TABLE IF NOT EXISTS proof_versions (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    proof_uuid      TEXT NOT NULL UNIQUE,       -- 每次上传生成的新校样身份
    order_id        INTEGER NOT NULL REFERENCES orders(id),
    spec_version    INTEGER NOT NULL,
    version_no      INTEGER NOT NULL,           -- 同订单内递增
    file_id         INTEGER NOT NULL REFERENCES files(id),
    preview_file_id INTEGER NOT NULL REFERENCES files(id),
    manifest_json   TEXT NOT NULL DEFAULT '[]', -- 简单附件清单
    content_sha256  TEXT NOT NULL,
    note            TEXT NOT NULL DEFAULT '',
    uploaded_by     INTEGER REFERENCES users(id),
    is_current      INTEGER NOT NULL DEFAULT 1, -- 同规格下最新版本
    superseded_by_id INTEGER,
    created_at      TEXT NOT NULL,
    UNIQUE(order_id, version_no)
);
CREATE INDEX IF NOT EXISTS idx_proofs_order ON proof_versions(order_id, id);
CREATE INDEX IF NOT EXISTS idx_proofs_current ON proof_versions(order_id, is_current);

CREATE TABLE IF NOT EXISTS review_tasks (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    proof_version_id INTEGER NOT NULL REFERENCES proof_versions(id),
    track           TEXT NOT NULL CHECK (track IN ('internal','customer')),
    status          TEXT NOT NULL CHECK (status IN ('pending','approved','rejected','withdrawn')),
    valid           INTEGER NOT NULL DEFAULT 1, -- 批准被新版本取代后置 0（失去当前效力）
    requested_at    TEXT,                        -- 客户任务送审时刻；内审在上传时建立
    activated_by    INTEGER REFERENCES users(id),
    viewed_at       TEXT,                         -- 客户“已查看”，绝不等于批准
    acted_at        TEXT,
    actor_id        INTEGER REFERENCES users(id),
    actor_name      TEXT,
    note            TEXT NOT NULL DEFAULT '',
    created_at      TEXT NOT NULL,
    UNIQUE(proof_version_id, track)
);
CREATE INDEX IF NOT EXISTS idx_review_proof ON review_tasks(proof_version_id);
CREATE INDEX IF NOT EXISTS idx_review_pending ON review_tasks(status, valid, track);

CREATE TABLE IF NOT EXISTS permits (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    permit_no       TEXT NOT NULL UNIQUE,
    order_id        INTEGER NOT NULL REFERENCES orders(id),
    proof_version_id INTEGER NOT NULL UNIQUE REFERENCES proof_versions(id),
    spec_version    INTEGER NOT NULL,
    spec_hash       TEXT NOT NULL,
    status          TEXT NOT NULL CHECK (status IN ('issued','claimed','stopped','revoked')),
    issued_at       TEXT NOT NULL,
    claimed_at      TEXT,
    claimed_by_id   INTEGER REFERENCES users(id),
    claimed_by_name TEXT,
    station         TEXT,
    started_at      TEXT,
    work_order_id   INTEGER
);
CREATE INDEX IF NOT EXISTS idx_permits_status ON permits(status, id);
CREATE INDEX IF NOT EXISTS idx_permits_order ON permits(order_id, id);

CREATE TABLE IF NOT EXISTS work_orders (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    wo_no          TEXT NOT NULL UNIQUE,
    permit_id      INTEGER NOT NULL UNIQUE REFERENCES permits(id),
    order_id       INTEGER NOT NULL REFERENCES orders(id),
    proof_version_id INTEGER NOT NULL REFERENCES proof_versions(id),
    claimed_by_id  INTEGER REFERENCES users(id),
    operator_name  TEXT NOT NULL,
    station        TEXT NOT NULL DEFAULT '',
    claimed_at     TEXT NOT NULL,
    started_at     TEXT NOT NULL,
    status         TEXT NOT NULL CHECK (status IN ('active','stopped','completed')),
    stopped_at     TEXT,
    stop_reason    TEXT NOT NULL DEFAULT '',
    completed_at   TEXT
);
CREATE INDEX IF NOT EXISTS idx_wo_status ON work_orders(status, id);
CREATE INDEX IF NOT EXISTS idx_wo_order ON work_orders(order_id, id);

CREATE TABLE IF NOT EXISTS idempotency_keys (
    key        TEXT NOT NULL,
    user_id    INTEGER NOT NULL,
    scope      TEXT NOT NULL,
    fingerprint TEXT NOT NULL DEFAULT '',
    response_json TEXT NOT NULL,
    created_at TEXT NOT NULL,
    PRIMARY KEY (key, user_id, scope)
);
"""


def init_db() -> None:
    config.ensure_dirs()
    conn = connect()
    try:
        conn.executescript(SCHEMA)
    finally:
        conn.close()


def row_to_dict(row: sqlite3.Row | None) -> dict[str, Any] | None:
    return dict(row) if row is not None else None


def query_one(conn: sqlite3.Connection, sql: str, params: tuple[Any, ...] = ()) -> dict[str, Any] | None:
    return row_to_dict(conn.execute(sql, params).fetchone())


def query_all(conn: sqlite3.Connection, sql: str, params: tuple[Any, ...] = ()) -> list[dict[str, Any]]:
    return [dict(r) for r in conn.execute(sql, params).fetchall()]
