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
    role            TEXT NOT NULL CHECK (role IN ('customer','service','prepress','workshop','packing')),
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
    order_id         INTEGER,                     -- 0 = 模板/信件/导出文件；NULL/0 不经外键约束
    proof_version_id INTEGER,
    letter_id        INTEGER,
    storage_key      TEXT NOT NULL,   -- 受控目录内相对路径，服务端生成（内容寻址，可被多记录引用）
    original_name    TEXT NOT NULL,
    mime             TEXT NOT NULL,
    size_bytes       INTEGER NOT NULL,
    sha256           TEXT NOT NULL,
    kind             TEXT NOT NULL CHECK (kind IN ('proof','preview','attachment','template_base','letter_preview','import_csv','packing_export')),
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


CREATE TABLE IF NOT EXISTS letter_templates (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    customer_id     INTEGER,
    title           TEXT NOT NULL,
    base_file_id    INTEGER NOT NULL REFERENCES files(id),
    base_sha256     TEXT NOT NULL,
    fields_json     TEXT NOT NULL,
    template_hash   TEXT NOT NULL,
    status          TEXT NOT NULL DEFAULT 'active',
    created_by      INTEGER REFERENCES users(id),
    created_at      TEXT NOT NULL,
    signed_at       TEXT,
    signed_by       INTEGER REFERENCES users(id)
);
CREATE INDEX IF NOT EXISTS idx_lt_customer ON letter_templates(customer_id, id);

CREATE TABLE IF NOT EXISTS letter_template_signoffs (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    template_id     INTEGER NOT NULL REFERENCES letter_templates(id),
    customer_id     INTEGER NOT NULL REFERENCES users(id),
    template_hash   TEXT NOT NULL,
    mapping_json    TEXT NOT NULL,
    signed_at       TEXT NOT NULL,
    revoked_at      TEXT,
    status          TEXT NOT NULL CHECK (status IN ('active','revoked')),
    UNIQUE(template_id)
);
CREATE INDEX IF NOT EXISTS idx_lts_template ON letter_template_signoffs(template_id);

CREATE TABLE IF NOT EXISTS letter_orders (
    id                    INTEGER PRIMARY KEY AUTOINCREMENT,
    letter_order_no       TEXT NOT NULL UNIQUE,       -- LPO-{id:06d}
    customer_id           INTEGER NOT NULL REFERENCES users(id),
    title                 TEXT NOT NULL,
    template_id           INTEGER NOT NULL REFERENCES letter_templates(id),
    template_signoff_id   INTEGER REFERENCES letter_template_signoffs(id),
    mapping_json          TEXT NOT NULL DEFAULT '{}',
    status                TEXT NOT NULL,              -- importing/signed/released/cancelled
    dispatch_mode         TEXT NOT NULL DEFAULT 'per_letter' CHECK (dispatch_mode IN ('per_letter','batch')),
    release_snapshot_json TEXT,
    frozen_order_no       TEXT,
    created_at            TEXT NOT NULL,
    updated_at            TEXT NOT NULL,
    released_at           TEXT,
    cancelled_at          TEXT
);
CREATE INDEX IF NOT EXISTS idx_lpo_customer ON letter_orders(customer_id, id);

CREATE TABLE IF NOT EXISTS letter_imports (
    id                INTEGER PRIMARY KEY AUTOINCREMENT,
    letter_order_id   INTEGER NOT NULL REFERENCES letter_orders(id),
    uploaded_by       INTEGER REFERENCES users(id),
    original_name     TEXT NOT NULL,
    csv_file_id       INTEGER NOT NULL REFERENCES files(id),
    csv_sha256        TEXT NOT NULL,
    encoding          TEXT NOT NULL DEFAULT 'utf-8',
    status            TEXT NOT NULL,                  -- validated/rejected
    row_count         INTEGER NOT NULL DEFAULT 0,
    errors_json       TEXT NOT NULL DEFAULT '[]',
    warnings_json     TEXT NOT NULL DEFAULT '[]',
    created_at        TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_li_order ON letter_imports(letter_order_id, id);

CREATE TABLE IF NOT EXISTS letters (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    letter_no       TEXT NOT NULL UNIQUE,             -- LTR-{id:06d}
    letter_order_id INTEGER NOT NULL REFERENCES letter_orders(id),
    import_id       INTEGER REFERENCES letter_imports(id),
    row_no          INTEGER NOT NULL,                 -- CSV 稳定行号
    values_json     TEXT NOT NULL,
    preview_file_id INTEGER REFERENCES files(id),
    preview_sha256  TEXT,
    status          TEXT NOT NULL,                    -- ready/dispatch_requested/.../packed/error
    frozen_reason   TEXT NOT NULL DEFAULT '',
    created_at      TEXT NOT NULL,
    updated_at      TEXT NOT NULL,
    UNIQUE(letter_order_id, row_no)
);
CREATE INDEX IF NOT EXISTS idx_letters_order ON letters(letter_order_id, id);
CREATE INDEX IF NOT EXISTS idx_letters_status ON letters(status);

CREATE TABLE IF NOT EXISTS letter_authorizations (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    letter_order_id INTEGER NOT NULL REFERENCES letter_orders(id),
    import_id       INTEGER NOT NULL REFERENCES letter_imports(id),
    template_id     INTEGER NOT NULL REFERENCES letter_templates(id),
    mapping_json    TEXT NOT NULL,
    fields_json     TEXT NOT NULL,
    evidence_json   TEXT NOT NULL,                    -- 逐封收件资料 + 预览摘要（新客户可读）
    digests_json    TEXT NOT NULL,                    -- 摘要只用于绑定文件（绑定文件而非替代内容）
    manifest_sha256 TEXT NOT NULL,
    template_hash   TEXT NOT NULL,
    letter_count    INTEGER NOT NULL,
    summary_json    TEXT NOT NULL DEFAULT '{}',
    status          TEXT NOT NULL CHECK (status IN ('active','superseded')),
    authorized_by   INTEGER REFERENCES users(id),
    authorized_at   TEXT NOT NULL,
    superseded_at   TEXT,
    superseded_reason TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_la_order ON letter_authorizations(letter_order_id, id);

CREATE TABLE IF NOT EXISTS letter_batches (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    letter_order_id INTEGER NOT NULL REFERENCES letter_orders(id),
    mode            TEXT NOT NULL CHECK (mode IN ('per_letter','batch')),
    created_at      TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS letter_jobs (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    job_no          TEXT NOT NULL UNIQUE,             -- JOB-{id:06d}
    letter_order_id INTEGER NOT NULL REFERENCES letter_orders(id),
    authorization_id INTEGER NOT NULL REFERENCES letter_authorizations(id),
    batch_id        INTEGER REFERENCES letter_batches(id),
    mode            TEXT NOT NULL CHECK (mode IN ('per_letter','batch')),
    status          TEXT NOT NULL,                    -- queued/printing/accepted/stopped/rejected/completed
    blocked_reason  TEXT NOT NULL DEFAULT '',
    printed_count   INTEGER NOT NULL DEFAULT 0,
    last_printed_no TEXT,
    last_signaled_no TEXT,
    conflated_letters TEXT NOT NULL DEFAULT '',  -- ';' 分割的重复封号信号
    device_sequence INTEGER NOT NULL DEFAULT 0,
    accepted_at     TEXT,
    started_at      TEXT,                             -- 虚拟时钟上界：开启整作业（先开机准备）
    dispatched_at   TEXT,                             -- 虚拟时钟下界：逐封实际开始
    finished_at     TEXT,
    stopped_at      TEXT,
    completed_at    TEXT,
    stop_reason     TEXT NOT NULL DEFAULT '',
    created_at      TEXT NOT NULL,
    updated_at      TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_lj_order ON letter_jobs(letter_order_id, id);
CREATE INDEX IF NOT EXISTS idx_lj_status ON letter_jobs(status);

CREATE TABLE IF NOT EXISTS letter_job_items (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    job_id          INTEGER NOT NULL REFERENCES letter_jobs(id),
    letter_id       INTEGER NOT NULL REFERENCES letters(id),
    position        INTEGER NOT NULL,
    status          TEXT NOT NULL,                    -- prior/queued/printing/printed/stopped/not_printed
    stamp_index     INTEGER,                          -- 虚拟时钟下界：印刷开始时刻
    printed_at_vt   INTEGER,
    UNIQUE(job_id, letter_id),
    UNIQUE(job_id, position)
);
CREATE INDEX IF NOT EXISTS idx_lji_job ON letter_job_items(job_id, position);

CREATE TABLE IF NOT EXISTS letter_cancellations (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    letter_id       INTEGER NOT NULL REFERENCES letters(id),
    letter_order_id INTEGER NOT NULL REFERENCES letter_orders(id),
    job_id          INTEGER REFERENCES letter_jobs(id),
    requested_by    INTEGER NOT NULL REFERENCES users(id),
    reason          TEXT NOT NULL,
    status          TEXT NOT NULL,                    -- pending/withdrawn/resolved
    outcome         TEXT NOT NULL DEFAULT '',         -- withdrawn/stopped_printed/stopped_not_printed/printed_before_request
    created_at      TEXT NOT NULL,
    created_vt      INTEGER,
    resolved_at     TEXT,
    resolved_by     INTEGER REFERENCES users(id),
    resolved_note   TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_lc_letter ON letter_cancellations(letter_id, id);
CREATE INDEX IF NOT EXISTS idx_lc_status ON letter_cancellations(status);

CREATE TABLE IF NOT EXISTS letter_packing (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    letter_id       INTEGER NOT NULL REFERENCES letters(id),
    letter_order_id INTEGER NOT NULL REFERENCES letter_orders(id),
    packed_by       INTEGER REFERENCES users(id),
    packed_at       TEXT,
    scan_letter_no TEXT NOT NULL,
    scan_address_label TEXT NOT NULL,
    expected_address_label TEXT NOT NULL,
    result          TEXT NOT NULL CHECK (result IN ('ok','mismatch')),
    return_status   TEXT NOT NULL DEFAULT '',          -- pending/reverified
    revert_at       TEXT,
    created_at      TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_lp_order ON letter_packing(letter_order_id, id);

CREATE TABLE IF NOT EXISTS letter_device_state (
    id              INTEGER PRIMARY KEY CHECK (id=1),
    virtual_seconds INTEGER NOT NULL DEFAULT 0,
    last_sequence   INTEGER NOT NULL DEFAULT 0,
    active_job_id   INTEGER,
    last_query      TEXT NOT NULL DEFAULT '{}'
);
INSERT OR IGNORE INTO letter_device_state (id, virtual_seconds, last_sequence) VALUES (1, 0, 0);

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


def _migrate(conn: sqlite3.Connection) -> None:
    """对早期数据库做向后兼容的结构补丁（新交付库无需执行）。"""
    cols = {r["name"] for r in conn.execute("PRAGMA table_info(files)").fetchall()}
    if "letter_id" not in cols:
        try:
            conn.execute("ALTER TABLE files ADD COLUMN letter_id INTEGER")
        except sqlite3.OperationalError:
            pass


def init_db() -> None:
    config.ensure_dirs()
    conn = connect()
    try:
        conn.executescript(SCHEMA)
        _migrate(conn)
    finally:
        conn.close()


def row_to_dict(row: sqlite3.Row | None) -> dict[str, Any] | None:
    return dict(row) if row is not None else None


def query_one(conn: sqlite3.Connection, sql: str, params: tuple[Any, ...] = ()) -> dict[str, Any] | None:
    return row_to_dict(conn.execute(sql, params).fetchone())


def query_all(conn: sqlite3.Connection, sql: str, params: tuple[Any, ...] = ()) -> list[dict[str, Any]]:
    return [dict(r) for r in conn.execute(sql, params).fetchall()]
