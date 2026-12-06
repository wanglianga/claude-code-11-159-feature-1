"""个性化信件业务核心：模板签核、CSV 导入、收件清单授权、设备作业与装封。

设计要点（对应题目约束）：
1. 一封 = 一条 CSV 记录（稳定行号），同名/同地址仍是不同信件与不同信件号；
2. 客户先签核模板（底图 SHA-256 + 明确字段名文字框的字段定义 + 字段映射），
   再核对“逐封实际字段 + 逐封预览摘要”的收件清单后才放行；摘要只绑定文件，不作为客户可读内容；
3. 放行后的授权绑定（导入文件摘要 + 模板签名 + 字段映射 + 逐封信件摘要），
   任何资料或映射变化都使授权失效，必须重新确认受影响清单（不能只改 CSV 仍用旧授权）；
4. 摘要/哈希与模板匹配证明文件与授权绑定；被指派的生产员在研制作业前另行核对（双重确认），
   但任何一方都可以“核清单”而无需摘要即可读懂每位实际字段；
5. 派发两种模式：一封一作业（未派可直接撤销），或最多 20 封合派（整作业一旦被设备接受，
   不保证单封撤销，只能停整作业并核对真实已印范围）。两种模式都提供每封取消申请与最终处理结果，
   前台绝不先显示“取消成功”再让设备继续印；
6. 设备模拟：有序封号作业、每作业准备 30 秒（整作业接受时开启，作业内封号按 2 秒/封）、
   以虚拟时钟记录“已印封号”；卡纸后回执可能丢失，恢复时必须查询已印封号再决定补印，
   未取得明确已印/未印界不得整批重发；
7. 装封人员逐封扫码与地址标签对应，错封退回复核，不互换客户资料；
8. 个人资料只对订单客户、被指派生产员与必要配送员可见；错误日志不整段回显地址。
"""
from __future__ import annotations

import hashlib
import json
import sqlite3
from typing import Any

from . import storage
from .audit import add_event
from .db import now_iso, query_all, query_one, transaction
from .errors import ApiError, bad_request, conflict, forbidden, not_found
from .config import LETTER_MAX_BATCH, LETTER_PER_LETTER_SECONDS, LETTER_PREP_SECONDS

# 每封信件的状态机。ready 为可派发；其余为派发后/生产后状态。
LETTER_STATUSES = {
    "ready", "dispatch_requested", "prior", "queued", "printing", "printed",
    "cancel_pending", "cancelled", "stopped", "packed", "packing_error", "released",
}
ACTIVE_JOB_STATUSES = ("accepted", "printing")


# ---------------------------------------------------------------------------
# 通用
# ---------------------------------------------------------------------------

def get_letter_order(conn: sqlite3.Connection, lo_id: int) -> dict[str, Any]:
    row = query_one(conn, "SELECT * FROM letter_orders WHERE id=?", (lo_id,))
    if not row:
        raise not_found("个性化信件订单不存在")
    return row


def get_letter(conn: sqlite3.Connection, letter_id: int) -> dict[str, Any]:
    row = query_one(conn, "SELECT * FROM letters WHERE id=?", (letter_id,))
    if not row:
        raise not_found("信件不存在")
    return row


def require_letter_order_access(user: dict[str, Any], lo: dict[str, Any], *, write: bool = False) -> None:
    """客户只能访问自己的信件订单；生产/装封角色只读（写权限由各自流程函数另行校验）。"""
    if user["role"] == "customer" and lo["customer_id"] != user["id"]:
        raise forbidden("只能访问自己的个性化信件订单")


def _mask_name(name: str) -> str:
    """在日志/错误信息中掩藏姓名（保留首字）。"""
    name = (name or "").strip()
    if len(name) <= 1:
        return "*"
    return name[0] + "*" * (len(name) - 1)


def _mask_address(address: str) -> str:
    """错误日志不整段回显地址：只保留首尾少量字符，其余以 * 代替。"""
    address = (address or "").strip()
    if len(address) <= 6:
        return "*" * len(address)
    return address[:2] + "*" * (len(address) - 4) + address[-2:]


def _assert_no_active_job(conn: sqlite3.Connection, lo: dict[str, Any]) -> None:
    """有被设备接受的作业正在生产时，资料/映射变更必须先停作业（停下新派发）。"""
    job = query_one(conn, "SELECT * FROM letter_jobs WHERE letter_order_id=? AND status IN ('accepted','printing') ORDER BY id LIMIT 1",
                    (lo["id"],))
    if job:
        raise conflict("PRINT_IN_PROGRESS",
                       f"作业 {job['job_no']} 已开始打印；请先停机并核对已印范围，再改资料并重新确认受影响清单",
                       {"job_no": job["job_no"], "job_id": job["id"]})


def _reject_queued_jobs(conn: sqlite3.Connection, lo_id: int, reason: str) -> list[str]:
    """停止尚未派发（设备未接受）的作业，并把对应信件复位为可重新派发（ready）。

    已印/已装封/已取消的信件不会因旧计划撤销而回退。
    """
    jobs = query_all(conn, "SELECT * FROM letter_jobs WHERE letter_order_id=? AND status='queued'", (lo_id,))
    for j in jobs:
        conn.execute("UPDATE letter_jobs SET status='rejected', stopped_at=?, stop_reason=?, updated_at=? WHERE id=?",
                     (now_iso(), reason, now_iso(), j["id"]))
        for it in query_all(conn, "SELECT * FROM letter_job_items WHERE job_id=? AND status='queued'", (j["id"],)):
            conn.execute("UPDATE letter_job_items SET status='stopped' WHERE id=?", (it["id"],))
            lt = query_one(conn, "SELECT * FROM letters WHERE id=?", (it["letter_id"],))
            if lt and lt["status"] == "queued":
                conn.execute("UPDATE letters SET status='ready', frozen_reason='', updated_at=? WHERE id=?",
                             (now_iso(), it["letter_id"]))
    return [j["job_no"] for j in jobs]


# ---------------------------------------------------------------------------
# 模板与签核
# ---------------------------------------------------------------------------

from . import letters_render, letters_csv


def create_template(conn: sqlite3.Connection, user: dict[str, Any], *, title: str,
                    base_bytes: bytes, base_name: str, base_mime: str,
                    fields: list[dict[str, Any]]) -> dict[str, Any]:
    """印前上传基础模板（PNG 底图 + 明确字段名的文字框）。客户签核前不可用于放行。"""
    if user["role"] not in ("prepress", "service"):
        raise forbidden("只有印前/客服可以制作信件模板")
    try:
        dims = letters_render.base_dims(base_bytes)
    except Exception:
        raise bad_request("TEMPLATE_NOT_PNG", "模板底图必须是可解析的 PNG 图片")
    try:
        norm_fields = letters_render.validate_fields(fields)
    except ValueError as exc:
        raise bad_request("TEMPLATE_FIELDS_INVALID", str(exc))
    for f in norm_fields:
        b = f["box"]
        if b["x"] + b["w"] > dims[0] or b["y"] + b["h"] > dims[1] or b["x"] < 0 or b["y"] < 0:
            raise bad_request("TEMPLATE_BOX_OUT_OF_RANGE",
                              f"字段 {f['name']} 的文字框超出 {dims[0]}x{dims[1]} 底图范围")
    now = now_iso()
    stored = storage.save_bytes(base_bytes, base_name, base_mime)
    with transaction(conn):
        cur = conn.execute(
            """INSERT INTO files (order_id, proof_version_id, letter_id, storage_key, original_name, mime,
                                  size_bytes, sha256, kind, uploaded_by, created_at)
               VALUES (0, NULL, NULL, ?, ?, ?, ?, ?, 'template_base', ?, ?)""",
            (stored.storage_key, base_name, base_mime, stored.size_bytes, stored.sha256, user["id"], now),
        )
        base_file_id = cur.lastrowid
        t_hash = letters_render.canonical_template_hash(stored.sha256, norm_fields)
        cur = conn.execute(
            """INSERT INTO letter_templates (customer_id, title, base_file_id, base_sha256, fields_json,
                                             template_hash, status, created_by, created_at)
               VALUES (0, ?, ?, ?, ?, ?, 'active', ?, ?)""",
            (title.strip() or "信件模板", base_file_id, stored.sha256,
             json.dumps(norm_fields, ensure_ascii=False), t_hash, user["id"], now),
        )
        tid = cur.lastrowid
        add_event(conn, "letter_template_created", user=user,
                  detail={"template_id": tid, "title": title, "template_hash": t_hash[:16],
                          "fields": [f["name"] for f in norm_fields], "dims": dims})
        row = query_one(conn, "SELECT * FROM letter_templates WHERE id=?", (tid,))
    return serialize_template(conn, row)


def serialize_template(conn: sqlite3.Connection, row: dict[str, Any]) -> dict[str, Any]:
    signoff = query_one(conn, "SELECT * FROM letter_template_signoffs WHERE template_id=?", (row["id"],))
    base = query_one(conn, "SELECT * FROM files WHERE id=?", (row["base_file_id"],))
    from .serializers import serialize_file
    return {
        "id": row["id"],
        "customer_id": row["customer_id"],
        "title": row["title"],
        "base_file_id": row["base_file_id"],
        "base_sha256": row["base_sha256"],
        "base_file": serialize_file(dict(base)) if base else None,
        "fields": json.loads(row["fields_json"]),
        "template_hash": row["template_hash"],
        "status": row["status"],
        "created_at": row["created_at"],
        "signed": bool(signoff and signoff["status"] == "active"),
        "signoff": serialize_signoff(signoff) if signoff else None,
    }


def serialize_signoff(row: dict[str, Any] | None) -> dict[str, Any] | None:
    if not row:
        return None
    return {
        "id": row["id"],
        "template_id": row["template_id"],
        "customer_id": row["customer_id"],
        "template_hash": row["template_hash"],
        "mapping": json.loads(row["mapping_json"] or "{}"),
        "status": row["status"],
        "signed_at": row["signed_at"],
        "revoked_at": row["revoked_at"],
    }


def sign_template(conn: sqlite3.Connection, user: dict[str, Any], template_id: int,
                  mapping: dict[str, str], letter_title: str) -> dict[str, Any]:
    """客户签核模板（底图 + 字段定义）与 CSV 表头字段映射，创建个性化信件订单。

    客户签署即记录：模板签名、字段映射、签署人、时间；后续导入必须以该映射为准。
    """
    if user["role"] != "customer":
        raise forbidden("只有客户可以签核模板并创建信件订单")
    tpl = query_one(conn, "SELECT * FROM letter_templates WHERE id=?", (template_id,))
    if not tpl:
        raise not_found("信件模板不存在")
    fields = json.loads(tpl["fields_json"])
    field_names = [f["name"] for f in fields]
    mapping = {str(k).strip(): str(v).strip() for k, v in mapping.items() if str(k).strip()}
    problems = letters_csv.validate_mapping(mapping, field_names)
    if problems:
        raise bad_request("MAPPING_INVALID", "字段映射不合法", {"problems": problems})
    required = [f["name"] for f in fields if f.get("required", True)]
    mapped_targets = set(mapping.values())
    missing = [r for r in required if r not in mapped_targets]
    if missing:
        raise bad_request("MAPPING_INVALID", "模板必填字段缺少 CSV 来源",
                          {"problems": [f"必填字段 {m} 未映射到任何 CSV 列" for m in missing]})
    active = query_one(conn, "SELECT * FROM letter_template_signoffs WHERE template_id=? AND status='active'", (template_id,))
    if active:
        order_in_use = query_one(
            conn,
            """SELECT lo.* FROM letter_orders lo
               WHERE lo.template_id=? AND lo.customer_id=? AND lo.status='released'""",
            (template_id, user["id"]),
        )
        if order_in_use:
            printed = query_one(
                conn,
                """SELECT COUNT(*) AS c FROM letters l JOIN letter_jobs j ON j.letter_order_id=l.letter_order_id
                   WHERE l.letter_order_id=? AND l.status IN ('printed','packed')""",
                (order_in_use["id"],),
            )
            if printed and printed["c"] > 0:
                raise conflict("TEMPLATE_IN_PRODUCTION",
                               "该模板已有信件实际印出；更换模板需在完工后重新签核，不能在打印中换版")
    now = now_iso()
    with transaction(conn):
        conn.execute("UPDATE letter_template_signoffs SET status='revoked', revoked_at=? WHERE template_id=? AND status='active'",
                     (now, template_id))
        cur = conn.execute(
            """INSERT INTO letter_template_signoffs (template_id, customer_id, template_hash, mapping_json,
                                                    signed_at, status)
               VALUES (?, ?, ?, ?, ?, 'active')""",
            (template_id, user["id"], tpl["template_hash"], json.dumps(mapping, ensure_ascii=False), now),
        )
        so_id = cur.lastrowid
        conn.execute("UPDATE letter_templates SET customer_id=?, signed_at=?, signed_by=? WHERE id=?",
                     (user["id"], now, user["id"], template_id))
        cur = conn.execute(
            """INSERT INTO letter_orders (letter_order_no, customer_id, title, template_id, template_signoff_id,
                                          mapping_json, status, dispatch_mode, created_at, updated_at)
               VALUES ('', ?, ?, ?, ?, ?, 'importing', 'per_letter', ?, ?)""",
            (user["id"], letter_title.strip() or tpl["title"], template_id, so_id,
             json.dumps(mapping, ensure_ascii=False), now, now),
        )
        lo_id = cur.lastrowid
        lo_no = f"LPO-{lo_id:06d}"
        conn.execute("UPDATE letter_orders SET letter_order_no=? WHERE id=?", (lo_no, lo_id))
        add_event(conn, "letter_template_signed", user=user,
                  detail={"template_id": template_id, "template_hash": tpl["template_hash"][:16],
                          "letter_order_no": lo_no, "mapping": mapping})
        lo = query_one(conn, "SELECT * FROM letter_orders WHERE id=?", (lo_id,))
    return serialize_letter_order(conn, lo)


# ---------------------------------------------------------------------------
# CSV 导入与错误清单
# ---------------------------------------------------------------------------

def import_csv(conn: sqlite3.Connection, user: dict[str, Any], lo_id: int, *,
               raw: bytes, filename: str) -> dict[str, Any]:
    """以签核映射解析 CSV；错误先列清单，不生成任何信件。通过后再生成唯一信件号并渲染预览。"""
    lo = get_letter_order(conn, lo_id)
    require_letter_order_access(user, lo)
    if user["role"] != "customer":
        raise forbidden("只有订单客户可以导入收件资料")
    if lo["status"] in ("cancelled", "completed"):
        raise conflict("LETTER_ORDER_LOCKED", "订单已取消或已完工，不能替换收件资料")
    _assert_no_active_job(conn, lo)
    signoff = query_one(conn, "SELECT * FROM letter_template_signoffs WHERE id=? AND status='active'",
                        (lo["template_signoff_id"],)) if lo["template_signoff_id"] else None
    if not signoff:
        raise conflict("TEMPLATE_NOT_SIGNED", "模板尚未签核或签署已被撤销，不能导入收件资料")
    tpl = query_one(conn, "SELECT * FROM letter_templates WHERE id=?", (lo["template_id"],))
    if tpl["template_hash"] != signoff["template_hash"]:
        raise conflict("TEMPLATE_CHANGED", "模板底图或字段定义在签核后发生变化，需客户重新签核")
    if signoff["mapping_json"] != lo["mapping_json"]:
        raise conflict("MAPPING_CHANGED", "字段映射在导入前发生变化，需客户重新签核")

    fields = json.loads(tpl["fields_json"])
    field_names = [f["name"] for f in fields]
    required = [f["name"] for f in fields if f.get("required", True)]
    mapping = json.loads(signoff["mapping_json"])
    existing = query_all(conn, "SELECT row_no, status FROM letters WHERE letter_order_id=?", (lo_id,))
    existing_rows = {r["row_no"] for r in existing}
    non_cancelled = [r for r in existing if r["status"] != "cancelled"]
    max_row = max(existing_rows | {1})
    # 若已有非取消信件，此文件视为“追加资料”：行号在已有最后行号之后延续，并按阈值集体失效旧授权；
    # 若已有信件全部被撤销，则从第 2 行重新导入（保持行号稳定）。
    header_ok = _peek_header(raw, mapping)
    append_mode = bool(non_cancelled) and header_ok
    row_offset = max_row if append_mode else 0

    # 校验失败 → 记录错误清单，不留任何信件
    try:
        parsed = letters_csv.parse_csv(raw, mapping=mapping, required_fields=required,
                                       known_fields=field_names,
                                       existing_row_nos=existing_rows if not append_mode else set(),
                                       row_offset=row_offset)
    except letters_csv.CsvError as exc:
        now = now_iso()
        stored = storage.save_bytes(raw, filename, "text/csv")
        with transaction(conn):
            cur = conn.execute(
                """INSERT INTO files (order_id, proof_version_id, letter_id, storage_key, original_name, mime,
                                      size_bytes, sha256, kind, uploaded_by, created_at)
                   VALUES (0, NULL, NULL, ?, ?, 'text/csv', ?, ?, 'import_csv', ?, ?)""",
                (stored.storage_key, filename, stored.size_bytes, stored.sha256, user["id"], now),
            )
            csv_file_id = cur.lastrowid
            conn.execute(
                """INSERT INTO letter_imports (letter_order_id, uploaded_by, original_name, csv_file_id, csv_sha256,
                                               encoding, status, row_count, errors_json, warnings_json, created_at)
                   VALUES (?, ?, ?, ?, ?, 'utf-8', 'rejected', 0, ?, '[]', ?)""",
                (lo_id, user["id"], filename, csv_file_id, stored.sha256,
                 json.dumps([{"row": 0, "field": None, "code": exc.code, "message": exc.message}], ensure_ascii=False), now),
            )
            add_event(conn, "letter_import_rejected", order_id=None, user=user,
                      detail={"letter_order_no": lo["letter_order_no"], "code": exc.code,
                              "message": exc.message, "phase": "encoding"})
        raise ApiError(422, exc.code, exc.message, {"errors": [{"row": 0, "field": None, "code": exc.code, "message": exc.message}], "status": "rejected"})

    if parsed["errors"]:
        # 地址不回显：错误清单中只保留行号/字段/代码，不包含整段地址
        now = now_iso()
        safe_errors = [{**e, "message": _safe_error_message(e)} for e in parsed["errors"]]
        stored = storage.save_bytes(raw, filename, "text/csv")
        with transaction(conn):
            cur = conn.execute(
                """INSERT INTO files (order_id, proof_version_id, letter_id, storage_key, original_name, mime,
                                      size_bytes, sha256, kind, uploaded_by, created_at)
                   VALUES (0, NULL, NULL, ?, ?, 'text/csv', ?, ?, 'import_csv', ?, ?)""",
                (stored.storage_key, filename, stored.size_bytes, stored.sha256, user["id"], now),
            )
            csv_file_id = cur.lastrowid
            conn.execute(
                """INSERT INTO letter_imports (letter_order_id, uploaded_by, original_name, csv_file_id, csv_sha256,
                                               encoding, status, row_count, errors_json, warnings_json, created_at)
                   VALUES (?, ?, ?, ?, ?, 'utf-8', 'rejected', 0, ?, ?, ?)""",
                (lo_id, user["id"], filename, csv_file_id, parsed["sha256"],
                 json.dumps(safe_errors, ensure_ascii=False), json.dumps(parsed["warnings"], ensure_ascii=False), now),
            )
            add_event(conn, "letter_import_rejected", user=user,
                      detail={"letter_order_no": lo["letter_order_no"], "error_count": len(safe_errors),
                              "codes": sorted({e["code"] for e in safe_errors})})
        raise ApiError(422, "IMPORT_VALIDATION_FAILED",
                       "收件资料校验未通过：已逐条列出错误，未生成任何信件",
                       {"status": "rejected", "letter_order_no": lo["letter_order_no"],
                        "encoding": parsed["encoding"], "errors": safe_errors, "warnings": parsed["warnings"],
                        "row_count": 0, "header": parsed["header"], "unknown_fields": parsed["unknown_fields"]})

    # 通过 → 失效旧授权（资料替换必须重新确认受影响清单），并生成新信件
    now = now_iso()
    tpl_fields = fields
    stored = storage.save_bytes(raw, filename, "text/csv")
    new_letters: list[dict[str, Any]] = []
    with transaction(conn):
        old_auth = query_one(conn, "SELECT id FROM letter_authorizations WHERE letter_order_id=? AND status='active'", (lo_id,))
        if old_auth:
            conn.execute("UPDATE letter_authorizations SET status='superseded', superseded_at=?, superseded_reason=? WHERE id=?",
                         (now, "收件资料重新导入，原授权不再有效", old_auth["id"]))
            _reject_queued_jobs(conn, lo_id, "收件资料重新导入，原授权失效，未派作业停止")
        cur = conn.execute(
            """INSERT INTO files (order_id, proof_version_id, letter_id, storage_key, original_name, mime,
                                  size_bytes, sha256, kind, uploaded_by, created_at)
               VALUES (0, NULL, NULL, ?, ?, 'text/csv', ?, ?, 'import_csv', ?, ?)""",
            (stored.storage_key, filename, stored.size_bytes, stored.sha256, user["id"], now),
        )
        csv_file_id = cur.lastrowid
        cur = conn.execute(
            """INSERT INTO letter_imports (letter_order_id, uploaded_by, original_name, csv_file_id, csv_sha256,
                                           encoding, status, row_count, errors_json, warnings_json, created_at)
               VALUES (?, ?, ?, ?, ?, 'utf-8', 'validated', ?, '[]', ?, ?)""",
            (lo_id, user["id"], filename, csv_file_id, parsed["sha256"], parsed["row_count"],
             json.dumps(parsed["warnings"], ensure_ascii=False), now),
        )
        import_id = cur.lastrowid

        base = query_one(conn, "SELECT * FROM letter_templates WHERE id=?", (lo["template_id"],))
        base_file = query_one(conn, "SELECT * FROM files WHERE id=?", (base["base_file_id"],))
        base_path = storage.resolve_path(base_file["storage_key"]) if base_file else None
        base_bytes = base_path.read_bytes() if base_path and base_path.exists() else b""
        for row in parsed["rows"]:
            row_no = row["row_no"]
            # 已有相同行号的信件若再次出现（幂等重导）→ 在无授权前提下视为替换内容，重建信件记录
            existing = query_one(conn, "SELECT * FROM letters WHERE letter_order_id=? AND row_no=?", (lo_id, row_no))
            if existing:
                # 已存在信件：确保有预览（历史信件若缺预览则补齐），并把导入归属更新到当前批次
                if not existing["preview_file_id"]:
                    try:
                        preview_bytes = letters_render.render_letter_preview(
                            base_bytes, tpl_fields, row["values"], letter_no=existing["letter_no"], row_no=row_no)
                    except Exception as exc:
                        raise conflict("PREVIEW_RENDER_FAILED", f"信件 {existing['letter_no']} 预览渲染失败：{exc}")
                    pf = storage.save_bytes(preview_bytes, f"{existing['letter_no']}.png", "image/png")
                    cur = conn.execute(
                        """INSERT INTO files (order_id, proof_version_id, letter_id, storage_key, original_name, mime,
                                              size_bytes, sha256, kind, uploaded_by, created_at)
                           VALUES (0, NULL, ?, ?, ?, 'image/png', ?, ?, 'letter_preview', ?, ?)""",
                        (existing["id"], pf.storage_key, f"{existing['letter_no']}.png", pf.size_bytes, pf.sha256,
                         user["id"], now),
                    )
                    conn.execute("UPDATE letters SET preview_file_id=?, preview_sha256=?, import_id=?, updated_at=? WHERE id=?",
                                 (cur.lastrowid, pf.sha256, import_id, now, existing["id"]))
                else:
                    conn.execute("UPDATE letters SET import_id=?, updated_at=? WHERE id=?", (import_id, now, existing["id"]))
                continue
            cur = conn.execute(
                """INSERT INTO letters (letter_no, letter_order_id, import_id, row_no, values_json, status,
                                        created_at, updated_at)
                   VALUES ('', ?, ?, ?, ?, 'ready', ?, ?)""",
                (lo_id, import_id, row_no, json.dumps(row["values"], ensure_ascii=False), now, now),
            )
            lid = cur.lastrowid
            letter_no = f"LTR-{lid:06d}"
            conn.execute("UPDATE letters SET letter_no=? WHERE id=?", (letter_no, lid))
            # 逐封预览：真实字段值画在明确字段名的文字框内
            try:
                preview_bytes = letters_render.render_letter_preview(
                    base_bytes, tpl_fields, row["values"], letter_no=letter_no, row_no=row_no)
            except Exception as exc:  # 模板底图损坏等
                raise conflict("PREVIEW_RENDER_FAILED", f"信件 {letter_no} 预览渲染失败：{exc}")
            pf = storage.save_bytes(preview_bytes, f"{letter_no}.png", "image/png")
            cur = conn.execute(
                """INSERT INTO files (order_id, proof_version_id, letter_id, storage_key, original_name, mime,
                                      size_bytes, sha256, kind, uploaded_by, created_at)
                   VALUES (0, NULL, ?, ?, ?, 'image/png', ?, ?, 'letter_preview', ?, ?)""",
                (lid, pf.storage_key, f"{letter_no}.png", pf.size_bytes, pf.sha256, user["id"], now),
            )
            preview_file_id = cur.lastrowid
            conn.execute("UPDATE letters SET preview_file_id=?, preview_sha256=? WHERE id=?",
                         (preview_file_id, pf.sha256, lid))
            conn.execute("UPDATE files SET letter_id=? WHERE id=?", (lid, preview_file_id))
            new_letters.append({"id": lid, "letter_no": letter_no, "row_no": row_no, "values": row["values"],
                                "preview_sha256": pf.sha256, "preview_file_id": preview_file_id})
        conn.execute("UPDATE letter_orders SET updated_at=? WHERE id=?", (now, lo_id))
        add_event(conn, "letter_csv_imported", user=user,
                  detail={"letter_order_no": lo["letter_order_no"], "import_id": import_id,
                          "csv_sha256": parsed["sha256"][:16], "row_count": len(new_letters),
                          "encoding": parsed["encoding"], "warnings": len(parsed["warnings"])})
    return {
        "status": "validated",
        "letter_order_no": lo["letter_order_no"],
        "import_id": import_id,
        "encoding": parsed["encoding"],
        "row_count": len(new_letters),
        "errors": [],
        "warnings": parsed["warnings"],
        "header": parsed["header"],
        "letters": new_letters,
    }


def _peek_header(raw: bytes, mapping: dict[str, str]) -> bool:
    """判断该 CSV 首行是否就是已签核映射中的表头（用于区分追加导入与重新导入）。"""
    try:
        body, _ = letters_csv.decode_utf8(raw, "utf-8")
        first = body.decode("utf-8").splitlines()[0] if body else ""
    except Exception:
        return False
    import csv as _csv
    import io as _io
    try:
        header = next(_csv.reader(_io.StringIO(first)))
    except Exception:
        return False
    return any(col.strip() in mapping for col in header)


def _safe_error_message(e: dict[str, Any]) -> str:
    """错误信息中去掉可能的地址片段（按字段是否为地址型判断）。"""
    msg = str(e.get("message", ""))
    if e.get("code") == "MISSING_VALUE" and e.get("field") in ("邮寄地址", "地址", "address"):
        return f"必填字段 {e.get('field')} 缺少值（地址内容不在日志中回显）"
    return msg


def recompute_previews(conn: sqlite3.Connection, user: dict[str, Any], lo_id: int) -> dict[str, Any]:
    """仅修一行地址后重算该信件预览（不动其他信件）。"""
    lo = get_letter_order(conn, lo_id)
    require_letter_order_access(user, lo)
    if user["role"] != "customer":
        raise forbidden("只有订单客户可以修改收件资料")
    if lo["status"] in ("released", "cancelled"):
        raise conflict("LETTER_ORDER_LOCKED", "订单已放行或已取消，不能修改收件资料")
    return lo  # 由 update_letter 承担具体修改


def update_letter(conn: sqlite3.Connection, user: dict[str, Any], letter_id: int,
                  values_patch: dict[str, str], *, reason: str) -> dict[str, Any]:
    """只修一行地址：局部修改单个信件的字段，重渲染其预览。

    规则：放行后锁定；除非客户在同一事务里显式授权（authorize 另行调用）。
    """
    letter = get_letter(conn, letter_id)
    lo = get_letter_order(conn, letter["letter_order_id"])
    require_letter_order_access(user, lo)
    if user["role"] != "customer":
        raise forbidden("只有订单客户可以修改收件资料")
    if lo["status"] in ("cancelled", "completed"):
        raise conflict("LETTER_ORDER_LOCKED", "订单已取消或已完工，不能修改收件资料")
    _assert_no_active_job(conn, lo)
    if letter["status"] not in ("ready", "queued", "stopped"):
        raise conflict("LETTER_NOT_EDITABLE", f"信件当前状态 {letter['status']}，已实际印出或已装封，不能改资料")
    tpl = query_one(conn, "SELECT * FROM letter_templates WHERE id=?", (lo["template_id"],))
    fields = json.loads(tpl["fields_json"])
    names = [f["name"] for f in fields]
    unknown = [k for k in values_patch if k not in names]
    if unknown:
        raise bad_request("UNKNOWN_FIELD", "修改包含未知字段", {"fields": unknown})
    values = json.loads(letter["values_json"])
    required = [f["name"] for f in fields if f.get("required", True)]
    new_values = {**values}
    new_values.update({k: str(v).strip() for k, v in values_patch.items()})
    for r in required:
        if not new_values.get(r):
            raise bad_request("MISSING_VALUE", f"必填字段 {r} 不能为空")
    now = now_iso()
    with transaction(conn):
        old_auth = query_one(conn, "SELECT id FROM letter_authorizations WHERE letter_order_id=? AND status='active'",
                             (lo["id"],))
        if old_auth:
            conn.execute("UPDATE letter_authorizations SET status='superseded', superseded_at=?, superseded_reason=? WHERE id=?",
                         (now, f"信件 {letter['letter_no']} 收件资料修改：{reason}", old_auth["id"]))
        _reject_queued_jobs(conn, lo["id"], f"信件 {letter['letter_no']} 改资料，原授权失效，未派作业停止")
        base_file = query_one(conn, "SELECT * FROM files WHERE id=?", (tpl["base_file_id"],))
        base_path = storage.resolve_path(base_file["storage_key"]) if base_file else None
        base_bytes = base_path.read_bytes() if base_path and base_path.exists() else b""
        preview_bytes = letters_render.render_letter_preview(
            base_bytes, fields, new_values, letter_no=letter["letter_no"], row_no=letter["row_no"])
        pf = storage.save_bytes(preview_bytes, f"{letter['letter_no']}.png", "image/png")
        cur = conn.execute(
            """INSERT INTO files (order_id, proof_version_id, letter_id, storage_key, original_name, mime,
                                  size_bytes, sha256, kind, uploaded_by, created_at)
               VALUES (0, NULL, ?, ?, ?, 'image/png', ?, ?, 'letter_preview', ?, ?)""",
            (letter["id"], pf.storage_key, f"{letter['letter_no']}.png", pf.size_bytes, pf.sha256, user["id"], now),
        )
        preview_file_id = cur.lastrowid
        old_preview = letter["preview_file_id"]
        conn.execute("UPDATE letters SET values_json=?, preview_file_id=?, preview_sha256=?, status='ready', "
                     "frozen_reason='', updated_at=? WHERE id=?",
                     (json.dumps(new_values, ensure_ascii=False), preview_file_id, pf.sha256, now, letter["id"]))
        # 记录改动但不回显完整地址
        changed = {k: (_mask_address(v) if k in ("邮寄地址", "地址", "address") else v)
                   for k, v in values_patch.items()}
        add_event(conn, "letter_updated", user=user,
                  detail={"letter_no": letter["letter_no"], "letter_order_no": lo["letter_order_no"],
                          "changed_fields": changed, "reason": reason, "authorization_superseded": bool(old_auth)})
        row = query_one(conn, "SELECT * FROM letters WHERE id=?", (letter["id"],))
    return serialize_letter(conn, row)


# ---------------------------------------------------------------------------
# 收件清单：客户核对与放行
# ---------------------------------------------------------------------------

def build_manifest(conn: sqlite3.Connection, lo: dict[str, Any]) -> dict[str, Any]:
    """生成客户可读的逐封清单（每位实际字段 + 逐封预览摘要），摘要只绑定文件。"""
    import_row = query_all(conn, "SELECT * FROM letter_imports WHERE letter_order_id=? AND status='validated' ORDER BY id DESC",
                           (lo["id"],))
    if not import_row:
        raise conflict("NO_VALID_IMPORT", "尚未导入通过校验的收件资料")
    imp = import_row[0]
    tpl = query_one(conn, "SELECT * FROM letter_templates WHERE id=?", (lo["template_id"],))
    signoff = query_one(conn, "SELECT * FROM letter_template_signoffs WHERE template_id=? AND status='active'",
                        (lo["template_id"],))
    if not signoff:
        raise conflict("TEMPLATE_NOT_SIGNED", "模板签核已失效")
    letters = query_all(conn, "SELECT * FROM letters WHERE letter_order_id=? AND import_id=? ORDER BY row_no",
                        (lo["id"], imp["id"]))
    if not letters:
        raise conflict("EMPTY_LETTERS", "该导入没有通过校验的信件")
    entries = []
    for lt in letters:
        fields = json.loads(tpl["fields_json"])
        values = json.loads(lt["values_json"])
        entry_fields = []
        for f in fields:
            entry_fields.append({
                "field": f["name"],
                "label": f["label"],
                "required": f.get("required", True),
                "value": values.get(f["name"], ""),
                "box": f["box"],
            })
        preview_file = query_one(conn, "SELECT * FROM files WHERE id=?", (lt["preview_file_id"],)) if lt["preview_file_id"] else None
        preview_ok = False
        if preview_file:
            ok, _ = storage.verify_file_bytes(preview_file["storage_key"], preview_file["sha256"], preview_file["size_bytes"])
            preview_ok = ok
        entries.append({
            "letter_id": lt["id"],
            "letter_no": lt["letter_no"],
            "row_no": lt["row_no"],
            "status": lt["status"],
            "fields": entry_fields,
            "preview_file_id": lt["preview_file_id"],
            "preview_sha256": lt["preview_sha256"],
            "preview_ok": preview_ok,
            "preview_url": f"/api/files/{lt['preview_file_id']}/content?inline=1" if lt["preview_file_id"] else None,
        })
    # 清单摘要：只用于绑定文件（客户可读内容为上面的 entries）
    digests = {
        "csv_sha256": imp["csv_sha256"],
        "template_hash": tpl["template_hash"],
        "mapping_sha256": hashlib.sha256(json.dumps(json.loads(signoff["mapping_json"]), sort_keys=True,
                                                     ensure_ascii=False, separators=(",", ":")).encode()).hexdigest(),
        "letters": {e["letter_no"]: e["preview_sha256"] for e in entries},
    }
    manifest_payload = {
        "letter_order_no": lo["letter_order_no"],
        "import_id": imp["id"],
        "template_id": tpl["id"],
        "template_hash": tpl["template_hash"],
        "mapping": json.loads(signoff["mapping_json"]),
        "fields": json.loads(tpl["fields_json"]),
        "entries": entries,
        "digests": digests,
    }
    manifest_sha = hashlib.sha256(json.dumps(
        {k: manifest_payload[k] for k in ("letter_order_no", "import_id", "template_hash", "mapping", "digests")},
        sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode()).hexdigest()
    return {
        **manifest_payload,
        "manifest_sha256": manifest_sha,
        "import": serialize_import(imp),
        "letter_count": len(entries),
        "previews_ok": all(e["preview_ok"] for e in entries),
    }


def serialize_import(row: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": row["id"],
        "original_name": row["original_name"],
        "csv_sha256": row["csv_sha256"],
        "encoding": row["encoding"],
        "status": row["status"],
        "row_count": row["row_count"],
        "errors": json.loads(row["errors_json"] or "[]"),
        "warnings": json.loads(row["warnings_json"] or "[]"),
        "csv_file_id": row["csv_file_id"],
        "created_at": row["created_at"],
    }


def release_letter_order(conn: sqlite3.Connection, user: dict[str, Any], lo_id: int,
                         *, confirm_letter_nos: list[str], manifest_sha256: str,
                         dispatch_mode: str) -> dict[str, Any]:
    """客户核对逐封清单后放行：生成绑定文件的新授权。

    校验：客户本人；模板签核/映射未变；清单摘要与提交一致；确认了全部信件号；
    所有逐封预览字节完整。任何不匹配都拒绝放行，直到重新确认受影响清单。
    """
    lo = get_letter_order(conn, lo_id)
    require_letter_order_access(user, lo)
    if user["role"] != "customer":
        raise forbidden("只有订单客户可以核对清单并放行")
    if lo["status"] == "cancelled":
        raise conflict("ORDER_CANCELLED", "订单已取消")
    if dispatch_mode not in ("per_letter", "batch"):
        raise bad_request("DISPATCH_MODE_INVALID", "派发模式必须为 per_letter 或 batch")
    manifest = build_manifest(conn, lo)
    if manifest_sha256 != manifest["manifest_sha256"]:
        raise conflict("MANIFEST_STALE", "收件清单已变化（资料/映射/预览摘要不一致），请重新核对受影响清单后再放行",
                       {"current_manifest_sha256": manifest["manifest_sha256"], "letter_count": manifest["letter_count"]})
    expected = [e["letter_no"] for e in manifest["entries"]]
    if sorted(confirm_letter_nos) != sorted(expected):
        raise conflict("MANIFEST_CONFIRMATION_INCOMPLETE",
                       "必须逐封确认全部信件号后才能放行",
                       {"missing": sorted(set(expected) - set(confirm_letter_nos)),
                        "unexpected": sorted(set(confirm_letter_nos) - set(expected))})
    bad = [e["letter_no"] for e in manifest["entries"] if not e["preview_ok"]]
    if bad:
        raise conflict("PREVIEW_INTEGRITY_FAILED", "逐封预览字节缺失或被修改，禁止放行",
                       {"letters": bad})
    now = now_iso()
    with transaction(conn):
        conn.execute("UPDATE letter_authorizations SET status='superseded', superseded_at=?, superseded_reason=? "
                     "WHERE letter_order_id=? AND status='active'",
                     (now, "客户重新放行，生成新授权", lo_id))
        # 新清单放行：旧计划中未派（设备未接受）的作业全部停止，避免旧清单残留作业继续生产
        _reject_queued_jobs(conn, lo_id, "客户按新清单重新放行，旧未派作业停止")
        summary = {
            "letter_count": manifest["letter_count"],
            "dispatch_mode": dispatch_mode,
            "template_title": query_one(conn, "SELECT title FROM letter_templates WHERE id=?", (lo["template_id"],))["title"],
            "import_name": manifest["import"]["original_name"],
            "csv_sha256_prefix": manifest["import"]["csv_sha256"][:16],
        }
        cur = conn.execute(
            """INSERT INTO letter_authorizations (letter_order_id, import_id, template_id, mapping_json, fields_json,
                                                  evidence_json, digests_json, manifest_sha256, template_hash,
                                                  letter_count, summary_json, status, authorized_by, authorized_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'active', ?, ?)""",
            (lo_id, manifest["import_id"], manifest["template_id"],
             json.dumps(manifest["mapping"], ensure_ascii=False),
             json.dumps(manifest["fields"], ensure_ascii=False),
             json.dumps(manifest["entries"], ensure_ascii=False),
             json.dumps(manifest["digests"], ensure_ascii=False),
             manifest["manifest_sha256"], manifest["template_hash"],
             manifest["letter_count"], json.dumps(summary, ensure_ascii=False), user["id"], now),
        )
        auth_id = cur.lastrowid
        conn.execute("UPDATE letter_orders SET status='released', dispatch_mode=?, released_at=?, "
                     "release_snapshot_json=?, updated_at=? WHERE id=?",
                     (dispatch_mode, now, json.dumps({"manifest_sha256": manifest["manifest_sha256"],
                                                      "authorization_id": auth_id}, ensure_ascii=False), now, lo_id))
        add_event(conn, "letter_order_released", user=user,
                  detail={"letter_order_no": lo["letter_order_no"], "authorization_id": auth_id,
                          "manifest_sha256": manifest["manifest_sha256"][:16], "letter_count": manifest["letter_count"],
                          "dispatch_mode": dispatch_mode})
        lo = query_one(conn, "SELECT * FROM letter_orders WHERE id=?", (lo_id,))
    return serialize_letter_order(conn, lo)


# ---------------------------------------------------------------------------
# 生产核对（被指派生产员）
# ---------------------------------------------------------------------------

def prepress_check(conn: sqlite3.Connection, user: dict[str, Any], lo_id: int) -> dict[str, Any]:
    """被指派的生产员在派发前核对：授权文件绑定匹配 + 通过客户可读清单逐封核对实际字段。

    核对基于“清单内容”（每位实际字段/预览摘要）而非仅摘要；不匹配则锁定派发。
    """
    if user["role"] != "prepress":
        raise forbidden("只有印前生产员可以核对待生产清单")
    lo = get_letter_order(conn, lo_id)
    if lo["status"] != "released":
        raise conflict("ORDER_NOT_RELEASED", "客户尚未放行该订单，生产员不能开始生产")
    auth = query_one(conn, "SELECT * FROM letter_authorizations WHERE letter_order_id=? AND status='active'", (lo_id,))
    if not auth:
        raise conflict("AUTHORIZATION_STALE", "当前授权已失效（资料或映射已变化），需客户重新确认受影响清单")
    # 核对绑定文件：CSV 摘要、模板签名、映射摘要、逐封预览摘要
    imp = query_one(conn, "SELECT * FROM letter_imports WHERE id=?", (auth["import_id"],))
    tpl = query_one(conn, "SELECT * FROM letter_templates WHERE id=?", (auth["template_id"],))
    signoff = query_one(conn, "SELECT * FROM letter_template_signoffs WHERE template_id=? AND status='active'",
                        (auth["template_id"],))
    if not imp or not tpl or not signoff:
        raise conflict("AUTHORIZATION_STALE", "授权引用的导入/模板/签核记录缺失")
    if imp["csv_sha256"] != json.loads(auth["digests_json"])["csv_sha256"]:
        raise conflict("AUTHORIZATION_STALE", "导入文件摘要与授权不一致")
    if tpl["template_hash"] != auth["template_hash"] or signoff["template_hash"] != auth["template_hash"]:
        raise conflict("TEMPLATE_CHANGED", "模板在授权后被修改，需客户重新签核与确认清单")
    if json.loads(auth["mapping_json"]) != json.loads(signoff["mapping_json"]):
        raise conflict("MAPPING_CHANGED", "字段映射与授权不一致，需客户重新确认受影响清单")
    letters = query_all(conn, "SELECT * FROM letters WHERE letter_order_id=? AND import_id=? ORDER BY row_no",
                        (lo_id, auth["import_id"]))
    digests = json.loads(auth["digests_json"])["letters"]
    problems = []
    for lt in letters:
        if digests.get(lt["letter_no"]) != lt["preview_sha256"]:
            problems.append({"letter_no": lt["letter_no"], "reason": "preview_sha256_mismatch"})
        pf = query_one(conn, "SELECT * FROM files WHERE id=?", (lt["preview_file_id"],)) if lt["preview_file_id"] else None
        if not pf:
            problems.append({"letter_no": lt["letter_no"], "reason": "preview_missing"})
        else:
            ok, _ = storage.verify_file_bytes(pf["storage_key"], pf["sha256"], pf["size_bytes"])
            if not ok:
                problems.append({"letter_no": lt["letter_no"], "reason": "preview_bytes_tampered"})
    if problems:
        with transaction(conn):
            add_event(conn, "letter_prepress_check_failed", user=user,
                      detail={"letter_order_no": lo["letter_order_no"], "problems": problems[:100],
                              "problem_count": len(problems)})
        raise conflict("PREPRESS_CHECK_FAILED", "生产员核对发现问题，已锁定派发；请客户重新确认受影响清单",
                       {"problems": problems})
    # 记录核对：生产员核对清单内容（每位实际字段逐封核对），不是只看摘要
    with transaction(conn):
        add_event(conn, "letter_prepress_checked", user=user,
                  detail={"letter_order_no": lo["letter_order_no"], "authorization_id": auth["id"],
                          "letters_checked": len(letters), "manifest_sha256": auth["manifest_sha256"][:16]})
        conn.execute("UPDATE letter_orders SET updated_at=? WHERE id=?", (now_iso(), lo_id))
    evidence = json.loads(auth["evidence_json"])
    return {
        "ok": True,
        "letter_order_no": lo["letter_order_no"],
        "authorization_id": auth["id"],
        "manifest_sha256": auth["manifest_sha256"],
        "letters_checked": len(letters),
        "entries": evidence,
        "summary": json.loads(auth["summary_json"]),
    }


def assigned_check(conn: sqlite3.Connection, user: dict[str, Any], lo_id: int) -> dict[str, Any]:
    """兼容入口：车间/装封角色的“生产核对”只读清单（不改变授权，不能代替印前核对）。"""
    if user["role"] not in ("prepress", "workshop", "packing"):
        raise forbidden("该订单的收件资料仅对订单客户与生产/配送人员可见")
    lo = get_letter_order(conn, lo_id)
    auth = query_one(conn, "SELECT * FROM letter_authorizations WHERE letter_order_id=? AND status='active'", (lo_id,))
    if not auth:
        raise conflict("AUTHORIZATION_STALE", "当前授权已失效")
    return {"entries": json.loads(auth["evidence_json"]), "authorization_id": auth["id"],
            "manifest_sha256": auth["manifest_sha256"]}


# ------------------------------------------------------------------------------------------------------------------------------------------
# 派发与设备模拟
# ------------------------------------------------------------------------------------------------------------------------------------------

def _device(conn: sqlite3.Connection) -> dict[str, Any]:
    row = query_one(conn, "SELECT * FROM letter_device_state WHERE id=1")
    if not row:
        conn.execute("INSERT OR IGNORE INTO letter_device_state (id, virtual_seconds, last_sequence) VALUES (1,0,0)")
        row = query_one(conn, "SELECT * FROM letter_device_state WHERE id=1")
    return row


def _vt(seconds: int) -> str:
    """把虚拟时钟秒数转换成可读时间（以 now 为基准的偏移）。"""
    from datetime import datetime, timedelta, timezone
    base = datetime.now(timezone.utc)
    return (base + timedelta(seconds=seconds)).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _plan_jobs(letters: list[dict[str, Any]], mode: str, max_batch: int = LETTER_MAX_BATCH) -> list[list[dict[str, Any]]]:
    """一封一作业：每个作业 1 封；合派：每批最多 20 封，按行号顺序分块。"""
    if mode == "per_letter":
        return [[lt] for lt in letters]
    return [letters[i:i + max_batch] for i in range(0, len(letters), max_batch)]


def dispatch_next(conn: sqlite3.Connection, user: dict[str, Any], lo_id: int, *,
                  enforce_idle: bool = True) -> dict[str, Any]:
    """派发：完成一作业再派下一作业。

    - dispatch-next（enforce_idle=True）：已有 accepted/printing 的作业时拒绝，只派下一批/下一封；
    - dispatch（enforce_idle=False）：仅在完全空闲时一次性建立全部作业计划（看板演示/小队列）；
      已有任何作业时拒绝以避免重叠。
    """
    if user["role"] not in ("workshop", "prepress"):
        raise forbidden("只有生产/车间人员可以派发信件作业")
    lo = get_letter_order(conn, lo_id)
    if lo["status"] != "released":
        raise conflict("ORDER_NOT_RELEASED", "客户尚未放行，不能派发")
    auth = query_one(conn, "SELECT * FROM letter_authorizations WHERE letter_order_id=? AND status='active'", (lo_id,))
    if not auth:
        raise conflict("AUTHORIZATION_STALE", "授权已失效，需客户重新确认受影响清单")
    active = query_one(conn, "SELECT * FROM letter_jobs WHERE letter_order_id=? AND status IN ('accepted','printing') ORDER BY id LIMIT 1",
                       (lo_id,))
    if active:
        if enforce_idle:
            raise conflict("PREVIOUS_JOB_ACTIVE", f"上一作业 {active['job_no']} 尚未完成，请先完成再派下一作业",
                           {"active_job_no": active["job_no"]})
        raise conflict("PREVIOUS_JOB_ACTIVE", f"已有作业 {active['job_no']} 被设备接受；请走“完成一作业再派下一作业”的 dispatch-next",
                       {"active_job_no": active["job_no"], "hint": "dispatch-next"})
    ready = query_all(conn, "SELECT * FROM letters WHERE letter_order_id=? AND import_id=? AND status='ready' ORDER BY row_no",
                      (lo_id, auth["import_id"]))
    if not ready:
        return {"letter_order_no": lo["letter_order_no"], "jobs": [], "letter_nos": [],
                "message": "没有可派发的信件（可能已全部派发或取消）"}
    check = query_one(conn, "SELECT id FROM audit_events WHERE action='letter_prepress_checked' AND detail LIKE ? ORDER BY id DESC LIMIT 1",
                      (f'%"authorization_id": {auth["id"]}%',))
    if not check:
        raise conflict("PREPRESS_CHECK_REQUIRED", "生产员尚未核对待生产清单，不能派发（双重确认）")
    mode = lo["dispatch_mode"]
    if enforce_idle:
        take = ready[: (LETTER_MAX_BATCH if mode == "batch" else 1)]
    else:
        take = ready
    plan = _plan_jobs(take, mode)
    now = now_iso()
    created = []
    with transaction(conn):
        if mode == "batch" and not enforce_idle:
            # 一次性计划也要用 batch 记录把每次派发串起来，便于审计
            cur = conn.execute("INSERT INTO letter_batches (letter_order_id, mode, created_at) VALUES (?, 'batch', ?)",
                               (lo_id, now))
            batch_id = cur.lastrowid
        else:
            batch_id = None
        for block in plan:
            cur = conn.execute(
                """INSERT INTO letter_jobs (job_no, letter_order_id, authorization_id, batch_id, mode, status,
                                            created_at, updated_at)
                   VALUES ('', ?, ?, ?, ?, 'queued', ?, ?)""",
                (lo_id, auth["id"], batch_id, mode, now, now),
            )
            jid = cur.lastrowid
            jno = f"JOB-{jid:06d}"
            conn.execute("UPDATE letter_jobs SET job_no=? WHERE id=?", (jno, jid))
            for pos, lt in enumerate(block, start=1):
                conn.execute("INSERT INTO letter_job_items (job_id, letter_id, position, status) VALUES (?, ?, ?, 'queued')",
                             (jid, lt["id"], pos))
                conn.execute("UPDATE letters SET status='queued', updated_at=? WHERE id=?", (now, lt["id"]))
            created.append({"job_id": jid, "job_no": jno, "letter_count": len(block),
                            "letter_nos": [x["letter_no"] for x in block], "mode": mode})
        add_event(conn, "letter_jobs_dispatched", user=user,
                  detail={"letter_order_no": lo["letter_order_no"], "dispatch_mode": mode,
                          "jobs": [(x["job_no"], x["letter_count"]) for x in created]})
    return {"letter_order_no": lo["letter_order_no"], "jobs": created,
            "letter_nos": [n for c in created for n in c["letter_nos"]],
            "letter_order": [n for c in created for n in c["letter_nos"]]}


def accept_job(conn: sqlite3.Connection, user: dict[str, Any], job_id: int) -> dict[str, Any]:
    """设备接受整作业：开启 30 秒开机准备，作业内封号按 2 秒/封，返回有序封号槽位。

    若该订单已有 accepted/printing 作业，则新作业保持 queued（完成一作业再派下一作业）。
    """
    if user["role"] not in ("workshop", "prepress"):
        raise forbidden("只有生产/车间人员可以操作设备")
    job = query_one(conn, "SELECT * FROM letter_jobs WHERE id=?", (job_id,))
    if not job:
        raise not_found("作业不存在")
    with transaction(conn):
        job = query_one(conn, "SELECT * FROM letter_jobs WHERE id=?", (job_id,))
        if job["status"] != "queued":
            raise conflict("JOB_NOT_QUEUED", f"作业状态为 {job['status']}，不能接受")
        if not query_one(conn, "SELECT id FROM letter_job_items WHERE job_id=? AND status='queued'", (job_id,)):
            conn.execute("UPDATE letter_jobs SET status='rejected', stopped_at=?, stop_reason='没有待印信件', updated_at=? WHERE id=?",
                         (now_iso(), now_iso(), job_id))
            raise conflict("JOB_EMPTY", "该作业中没有待印信件（可能已被逐封撤销）")
        other = query_one(conn, "SELECT * FROM letter_jobs WHERE letter_order_id=? AND id<>? AND status IN ('accepted','printing')",
                          (job["letter_order_id"], job_id))
        if other:
            raise conflict("PREVIOUS_JOB_ACTIVE", f"上一作业 {other['job_no']} 尚未完成，请先完成再派下一作业",
                           {"active_job_no": other["job_no"]})
        device = _device(conn)
        seq = int(device["last_sequence"]) + 1
        vt = int(device["virtual_seconds"])
        started_vt = vt + LETTER_PREP_SECONDS
        items = query_all(conn, "SELECT * FROM letter_job_items WHERE job_id=? ORDER BY position", (job_id,))
        for it in items:
            stamp = started_vt + (it["position"] - 1) * LETTER_PER_LETTER_SECONDS
            conn.execute("UPDATE letter_job_items SET status='queued', stamp_index=? WHERE id=?", (stamp, it["id"]))
        conn.execute(
            """UPDATE letter_jobs SET status='accepted', accepted_at=?, started_at=?, device_sequence=?,
                                     updated_at=? WHERE id=?""",
            (_vt(vt), _vt(started_vt), seq, now_iso(), job_id),
        )
        conn.execute("UPDATE letter_device_state SET last_sequence=?, active_job_id=? WHERE id=1", (seq, job_id))
        add_event(conn, "letter_job_accepted", user=user,
                  detail={"job_no": job["job_no"], "letter_order_no": job["letter_order_id"],
                          "prep_seconds": LETTER_PREP_SECONDS, "letters": len(items),
                          "sequence": seq, "started_in_vt": started_vt, "mode": job["mode"]})
        job = query_one(conn, "SELECT * FROM letter_jobs WHERE id=?", (job_id,))
    return serialize_job(conn, job)


def print_step(conn: sqlite3.Connection, user: dict[str, Any], job_id: int, *, count: int = 1,
               jam_at_position: int | None = None) -> dict[str, Any]:
    """推进设备：按顺序真实发生逐封打印（2 秒/封），可模拟卡纸在某一封；已印封号立即落库。"""
    if user["role"] not in ("workshop", "prepress"):
        raise forbidden("只有生产/车间人员可以操作设备")
    if count < 1 or count > LETTER_MAX_BATCH:
        raise bad_request("COUNT_INVALID", "单次推进封数超范围")
    with transaction(conn):
        job = query_one(conn, "SELECT * FROM letter_jobs WHERE id=?", (job_id,))
        if not job:
            raise not_found("作业不存在")
        if job["status"] != "accepted":
            raise conflict("JOB_NOT_ACCEPTED", f"作业状态为 {job['status']}，不能推进打印")
        items = query_all(conn, "SELECT * FROM letter_job_items WHERE job_id=? ORDER BY position", (job_id,))
        device = _device(conn)
        vt = int(device["virtual_seconds"])
        printed_now = []
        for it in items:
            if it["status"] != "queued":
                continue
            if jam_at_position is not None and it["position"] >= jam_at_position:
                # 卡纸仅在目标封号处发生：先按顺序印完其前的全部封号，然后在目标封处停机；
                # 此时忽略 count，因为“卡在第 N 封”是确定的物理边界。
                stamp = int(it["stamp_index"] or (vt + LETTER_PER_LETTER_SECONDS))
                conn.execute("UPDATE letter_jobs SET status='stopped', stopped_at=?, stop_reason=?, "
                             "blocked_reason='卡纸：回执可能丢失，需查询已印封号后决定补印', updated_at=? WHERE id=?",
                             (_vt(stamp), "JAM", now_iso(), job_id))
                conn.execute("UPDATE letter_job_items SET status='not_printed' WHERE id=?", (it["id"],))
                letter_row = query_one(conn, "SELECT * FROM letters WHERE id=?", (it["letter_id"],))
                conn.execute("UPDATE letters SET status='stopped', frozen_reason='设备卡纸，已印范围待核实', updated_at=? WHERE id=?",
                             (now_iso(), it["letter_id"]))
                add_event(conn, "letter_job_jammed", user=user,
                          detail={"job_no": job["job_no"], "at_position": it["position"],
                                  "letter_no": letter_row["letter_no"], "last_printed_no": job["last_printed_no"],
                                  "printed_count": job["printed_count"], "receipt_lost": True})
                jammed = True
                break
            if jam_at_position is None and len(printed_now) >= count:
                break
            letter = query_one(conn, "SELECT * FROM letters WHERE id=?", (it["letter_id"],))
            # 派发后取消申请处于待核：不得由前台宣称已取消，实际由打印/停机决定结果
            cancel_pending = query_one(conn, "SELECT * FROM letter_cancellations WHERE letter_id=? AND status='pending'",
                                       (it["letter_id"],))
            # 真实设备：本封开始打印的虚拟时刻
            stamp = int(it["stamp_index"] or (vt + LETTER_PER_LETTER_SECONDS))

            conn.execute("UPDATE letter_job_items SET status='printed', printed_at_vt=? WHERE id=?", (stamp, it["id"]))
            conn.execute("UPDATE letters SET status='printed', updated_at=? WHERE id=?",
                         (now_iso(), it["letter_id"]))
            if cancel_pending:
                # 已派作业中某封已开始打印：取消申请结果 = 已印，不能回退
                conn.execute("UPDATE letter_cancellations SET status='resolved', outcome='printed_before_request', "
                             "resolved_at=?, resolved_by=? WHERE id=?",
                             (now_iso(), user["id"], cancel_pending["id"]))
                add_event(conn, "letter_cancel_resolved", user=user,
                          detail={"letter_no": letter["letter_no"], "outcome": "printed_before_request"})
            printed_now.append(letter["letter_no"])
            device_vt = stamp
            conn.execute("UPDATE letter_jobs SET printed_count=printed_count+1, last_printed_no=?, "
                         "last_signaled_no=?, updated_at=? WHERE id=?",
                         (letter["letter_no"], letter["letter_no"], now_iso(), job_id))
        # 所有可印项都已印 → 作业完成（无卡纸时）
        fresh_job = query_one(conn, "SELECT * FROM letter_jobs WHERE id=?", (job_id,))
        remaining = query_all(conn, "SELECT status FROM letter_job_items WHERE job_id=? AND status<>'printed' AND status<>'not_printed'",
                              (job_id,))
        if not remaining and fresh_job["status"] == "accepted":
            all_items = query_all(conn, "SELECT status FROM letter_job_items WHERE job_id=?", (job_id,))
            if all(i["status"] == "printed" for i in all_items):
                frame = query_one(conn, "SELECT COALESCE(MAX(printed_at_vt),0) AS m FROM letter_job_items WHERE job_id=?",
                                  (job_id,))
                finish_vt = frame["m"] + LETTER_PER_LETTER_SECONDS
                conn.execute("UPDATE letter_jobs SET status='completed', completed_at=?, finished_at=?, "
                             "updated_at=? WHERE id=?",
                             (_vt(finish_vt), _vt(finish_vt), now_iso(), job_id))
                conn.execute("UPDATE letter_device_state SET active_job_id=NULL WHERE id=1")
                add_event(conn, "letter_job_completed", user=user,
                          detail={"job_no": job["job_no"], "printed_count": len(all_items),
                                  "last_print_seconds": finish_vt})
        # 虚拟时钟推进到本作业最后一个已印封号的“印完”时刻（开始 + 2 秒/封）
        advance = query_one(conn, "SELECT COALESCE(MAX(printed_at_vt),-1) AS m FROM letter_job_items WHERE job_id=?", (job_id,))
        vt_end = (advance["m"] + LETTER_PER_LETTER_SECONDS) if advance["m"] >= 0 else 0
        conn.execute("UPDATE letter_device_state SET virtual_seconds=MAX(virtual_seconds, ?) WHERE id=1", (vt_end,))
        job = query_one(conn, "SELECT * FROM letter_jobs WHERE id=?", (job_id,))
    return {"job": serialize_job(conn, job), "printed": printed_now, "conflated": _conflated(job)}


def _conflated(job: dict[str, Any]) -> bool:
    return bool(job.get("conflated_letters"))


def query_job(conn: sqlite3.Connection, user: dict[str, Any], job_id: int) -> dict[str, Any]:
    """设备状态查询：返回真实已印封号与明确已印/未印界；不会把未确认的封号当作已印。"""
    if user["role"] not in ("workshop", "prepress", "service"):
        raise forbidden("仅生产/车间/客服可查询设备作业")
    job = query_one(conn, "SELECT * FROM letter_jobs WHERE id=?", (job_id,))
    if not job:
        raise not_found("作业不存在")
    items = query_all(conn, "SELECT ji.*, l.letter_no, l.row_no FROM letter_job_items ji "
                            "JOIN letters l ON l.id=ji.letter_id WHERE ji.job_id=? ORDER BY ji.position", (job_id,))
    printed = [i for i in items if i["status"] == "printed"]
    boundary = {
        "printed": [i["letter_no"] for i in printed],
        "last_printed_no": printed[-1]["letter_no"] if printed else None,
        "next_not_printed_no": next((i["letter_no"] for i in items if i["status"] in ("queued", "not_printed")), None),
        "boundary_confirmed": job["status"] != "stopped" or bool(job["last_printed_no"]),
    }
    device = _device(conn)

    query = {"job_no": job["job_no"], "status": job["status"], "printed_count": len(printed),
             "last_printed_no": boundary["last_printed_no"], "next_not_printed_no": boundary["next_not_printed_no"],
             "virtual_seconds": int(device["virtual_seconds"]), "query_at": now_iso()}
    conn.execute("UPDATE letter_device_state SET last_query=? WHERE id=1", (json.dumps(query, ensure_ascii=False),))
    add_event(conn, "letter_device_queried", user=user, detail=query)
    return {"job_no": job["job_no"], "status": job["status"], "sequence": job["device_sequence"],
            "boundary": boundary, "items": [{k: i[k] for k in ("position", "letter_no", "row_no", "status")} for i in items],
            "device": query}


def recover_job(conn: sqlite3.Connection, user: dict[str, Any], job_id: int, *,
                expected_printed_nos: list[str], action: str) -> dict[str, Any]:
    """卡纸/回执丢失后恢复：先用“已印封号查询结果”确认边界再决定补印/重发。

    action:
      - verify: 仅核对，不产生新作业；
      - reprint_unprinted: 为“未印”的封号补印（只补未印区间，绝不对已印封号重发）；
      - reprint_all: 明确要求整批判重发（仅当没有任何已印封号时允许；否则拒绝，避免重复印）。
    没有明确已印/未印界（设备从未报告任何已印且又不是全新）→ 一律拒绝整批重发。
    """
    if user["role"] not in ("workshop", "prepress", "service"):
        raise forbidden("仅生产/车间/客服可以处理作业恢复")
    with transaction(conn):
        job = query_one(conn, "SELECT * FROM letter_jobs WHERE id=?", (job_id,))
        if not job:
            raise not_found("作业不存在")
        if job["status"] != "stopped":
            raise conflict("JOB_NOT_STOPPED", f"作业状态为 {job['status']}，无需恢复")
        items = query_all(conn, "SELECT ji.*, l.letter_no FROM letter_job_items ji JOIN letters l ON l.id=ji.letter_id "
                                "WHERE ji.job_id=? ORDER BY ji.position", (job_id,))
        actually_printed = [i["letter_no"] for i in items if i["status"] == "printed"]
        if action == "verify":
            add_event(conn, "letter_job_verified", user=user,
                      detail={"job_no": job["job_no"], "printed": actually_printed,
                              "unprinted": [i["letter_no"] for i in items if i["status"] != "printed"]})
            return {"job_no": job["job_no"], "status": job["status"],
                    "printed": actually_printed, "boundary_confirmed": bool(job["last_printed_no"] or actually_printed),
                    "expected_printed_nos": expected_printed_nos}
        pending_items = [i for i in items if i["status"] in ("queued", "not_printed")]
        if action == "reprint_all":
            if actually_printed or job["printed_count"] > 0:
                raise conflict("UNBOUNDED_REPRINT",
                               "设备已报告部分封号已印，不能整批重发（会造成重复信件）；只能补印未印封号",
                               {"printed": actually_printed, "last_printed_no": job["last_printed_no"]})
            if not expected_printed_nos:
                raise conflict("BOUNDARY_UNCONFIRMED",
                               "未取得明确已印/未印界（提交的已印封号为空），不得整批重发",
                               {"actual_printed": actually_printed})
            if not actually_printed and job["last_printed_no"]:
                raise conflict("BOUNDARY_UNCONFIRMED", "已印界不一致，不能整批重发")
        if sorted(expected_printed_nos) != sorted(actually_printed):
            raise conflict("PRINTED_BOUNDARY_MISMATCH",
                           "提交的已印封号与设备记录的已印范围不一致，拒绝恢复；请先查询设备已印封号",
                           {"actual_printed": actually_printed, "submitted": expected_printed_nos})
        if action in ("reprint_unprinted", "reprint_all"):
            pending = [i for i in items if i["status"] in ("queued", "not_printed")]
            if not pending:
                raise conflict("NOTHING_TO_REPRINT", "没有未印封号需要补印")
            cur = conn.execute(
                """INSERT INTO letter_jobs (job_no, letter_order_id, authorization_id, batch_id, mode, status,
                                            device_sequence, created_at, updated_at, blocked_reason)
                   VALUES ('', ?, ?, ?, ?, 'queued', 0, ?, ?, ?)""",
                (job["letter_order_id"], job["authorization_id"], job["batch_id"], job["mode"],
                 now_iso(), now_iso(), f"补印原作业 {job['job_no']} 的未印封号"),
            )
            new_job_id = cur.lastrowid
            new_job_no = f"JOB-{new_job_id:06d}"
            conn.execute("UPDATE letter_jobs SET job_no=? WHERE id=?", (new_job_no, new_job_id))
            for pos, it in enumerate(pending, start=1):
                conn.execute("INSERT INTO letter_job_items (job_id, letter_id, position, status) VALUES (?, ?, ?, 'queued')",
                             (new_job_id, it["letter_id"], pos))
                conn.execute("UPDATE letter_job_items SET status='prior' WHERE id=?", (it["id"],))
                conn.execute("UPDATE letters SET status='queued', frozen_reason='', updated_at=? WHERE id=?",
                             (now_iso(), it["letter_id"]))
            conn.execute("UPDATE letter_jobs SET updated_at=? WHERE id=?", (now_iso(), job_id))
            add_event(conn, "letter_job_reprint_created", user=user,
                      detail={"original_job_no": job["job_no"], "new_job_no": new_job_no,
                              "reprinted": [i["letter_no"] for i in pending],
                              "already_printed_untouched": actually_printed, "action": action})
            new_job = query_one(conn, "SELECT * FROM letter_jobs WHERE id=?", (new_job_id,))
            return {"job_no": job["job_no"], "new_job": serialize_job(conn, new_job),
                    "reprinted": [i["letter_no"] for i in pending],
                    "already_printed_untouched": actually_printed,
                    "boundary_confirmed": True}
    raise bad_request("ACTION_INVALID", "未知恢复动作")


# ------------------------------------------------------------------------------------------------------------------------------------------
# 取消申请与最终结果
# ------------------------------------------------------------------------------------------------------------------------------------------

def request_cancel(conn: sqlite3.Connection, user: dict[str, Any], letter_id: int, reason: str) -> dict[str, Any]:
    """客户对一封提出取消申请。

    - 未派（ready 或尚在 queued 且设备未接受）：可直接撤销，结果为 withdrawn；
    - 已派（作业被设备接受/正在打印）：绝不显示“取消成功”；进入 pending 待核，
      实际结果由打印/停机确定（最终处理结果为 printed_before_request / stopped_not_printed 等）。
    """
    letter = get_letter(conn, letter_id)
    lo = get_letter_order(conn, letter["letter_order_id"])
    require_letter_order_access(user, lo)
    if user["role"] != "customer":
        raise forbidden("只有订单客户可以申请取消信件")
    if letter["status"] in ("cancelled",):
        raise conflict("ALREADY_CANCELLED", "该信件已取消")
    if letter["status"] in ("printed", "packed"):
        raise conflict("LETTER_ALREADY_PRINTED", "该信件已实际印出/已装封，不能取消", {"letter_no": letter["letter_no"]})
    now = now_iso()
    item = query_one(conn, "SELECT ji.*, j.status AS job_status FROM letter_job_items ji JOIN letter_jobs j ON j.id=ji.job_id "
                           "WHERE ji.letter_id=? ORDER BY ji.id DESC LIMIT 1", (letter_id,))
    device = _device(conn)
    with transaction(conn):
        open_existing = query_one(conn, "SELECT * FROM letter_cancellations WHERE letter_id=? AND status='pending'", (letter_id,))
        if open_existing:
            raise conflict("CANCEL_ALREADY_OPEN", "该信件已有待核取消申请")
        job_accepted = item is not None and item["job_status"] in ACTIVE_JOB_STATUSES
        if letter["status"] in ("ready", "queued") and not job_accepted:
            # 未派发（或作业尚未被设备接受）：可直接撤销本封。两种模式都适用。
            if item:
                conn.execute("UPDATE letter_job_items SET status='stopped' WHERE id=?", (item["id"],))
            conn.execute("UPDATE letters SET status='cancelled', updated_at=? WHERE id=?", (now, letter_id))
            cur = conn.execute(
                """INSERT INTO letter_cancellations (letter_id, letter_order_id, job_id, requested_by, reason, status, outcome,
                                                    created_at, created_vt, resolved_at, resolved_by, resolved_note)
                   VALUES (?, ?, ?, ?, ?, 'resolved', 'withdrawn', ?, ?, ?, ?, '未派发，撤销成功')""",
                (letter_id, lo["id"], item["job_id"] if item else None, user["id"], reason.strip(), now,
                 int(device["virtual_seconds"]), now, user["id"]),
            )
            add_event(conn, "letter_cancel_withdrawn", user=user,
                      detail={"letter_no": letter["letter_no"], "letter_order_no": lo["letter_order_no"],
                              "reason": reason})
            return {"status": "withdrawn", "letter_no": letter["letter_no"],
                    "message": "该信件尚未派发（或作业未被设备接受），已直接撤销，不会印出",
                    "cancellation_id": cur.lastrowid}
        if item is None or item["status"] == "printed":
            if item and item["status"] == "printed":
                raise conflict("LETTER_ALREADY_PRINTED", "该信件已实际印出，不能取消", {"letter_no": letter["letter_no"]})
        # 已派：作业被设备接受
        cur = conn.execute(
            """INSERT INTO letter_cancellations (letter_id, letter_order_id, job_id, requested_by, reason, status,
                                                created_at, created_vt)
               VALUES (?, ?, ?, ?, ?, 'pending', ?, ?)""",
            (letter_id, lo["id"], item["job_id"] if item else None, user["id"], reason.strip(), now,
             int(device["virtual_seconds"])),
        )
        conn.execute("UPDATE letters SET status='cancel_pending', updated_at=? WHERE id=?", (now, letter_id))
        add_event(conn, "letter_cancel_requested", user=user,
                  detail={"letter_no": letter["letter_no"], "job_no": item["job_no"] if "job_no" in item else None,
                          "letter_order_no": lo["letter_order_no"], "job_status": item["job_status"] if item else None})
        return {"status": "pending", "letter_no": letter["letter_no"], "cancellation_id": cur.lastrowid,
                "message": "该信件所在作业已被设备接受；取消申请待核，最终以停机与已印范围为准，前台不宣称已取消"}


def stop_job(conn: sqlite3.Connection, user: dict[str, Any], job_id: int, *, reason: str,
             resolve_pending: bool = True) -> dict[str, Any]:
    """停整作业并核对已印范围；待核取消申请按真实情况给最终结果。"""
    if user["role"] not in ("workshop", "prepress", "service"):
        raise forbidden("只有生产/车间/客服可以停机")
    with transaction(conn):
        job = query_one(conn, "SELECT * FROM letter_jobs WHERE id=?", (job_id,))
        if not job:
            raise not_found("作业不存在")
        if job["status"] not in ACTIVE_JOB_STATUSES:
            raise conflict("JOB_NOT_ACTIVE", f"作业状态为 {job['status']}，不能停机")
        items = query_all(conn, "SELECT ji.*, l.letter_no FROM letter_job_items ji JOIN letters l ON l.id=ji.letter_id "
                                "WHERE ji.job_id=? ORDER BY ji.position", (job_id,))
        printed = [i["letter_no"] for i in items if i["status"] == "printed"]
        unprinted = [i for i in items if i["status"] != "printed"]
        conn.execute("UPDATE letter_jobs SET status='stopped', stopped_at=?, stop_reason=?, updated_at=? WHERE id=?",
                     (now_iso(), reason.strip() or "STOP", now_iso(), job_id))
        for i in unprinted:
            conn.execute("UPDATE letter_job_items SET status='not_printed' WHERE id=?", (i["id"],))
            lt = query_one(conn, "SELECT * FROM letters WHERE id=?", (i["letter_id"],))
            if lt["status"] not in ("cancelled", "cancel_pending"):
                conn.execute("UPDATE letters SET status='stopped', frozen_reason=?, updated_at=? WHERE id=?",
                             (f"作业 {job['job_no']} 停机，未印", now_iso(), i["letter_id"]))
        resolved = []
        if resolve_pending:
            cancels = query_all(conn, "SELECT * FROM letter_cancellations WHERE job_id=? AND status='pending'", (job_id,))
            for c in cancels:
                lt = query_one(conn, "SELECT * FROM letters WHERE id=?", (c["letter_id"],))
                if lt["letter_no"] in printed:
                    outcome = "stopped_printed"
                    conn.execute("UPDATE letters SET status='printed', frozen_reason='停机前已实际印出', updated_at=? WHERE id=?",
                                 (now_iso(), lt["id"]))
                else:
                    outcome = "stopped_not_printed"
                    conn.execute("UPDATE letters SET status='cancelled', frozen_reason='停机后确认未印，取消生效', updated_at=? WHERE id=?",
                                 (now_iso(), lt["id"]))
                conn.execute("UPDATE letter_cancellations SET status='resolved', outcome=?, resolved_at=?, resolved_by=? WHERE id=?",
                             (outcome, now_iso(), user["id"], c["id"]))
                resolved.append({"letter_no": lt["letter_no"], "outcome": outcome})
                add_event(conn, "letter_cancel_resolved", user=user,
                          detail={"letter_no": lt["letter_no"], "outcome": outcome, "job_no": job["job_no"]})
        conn.execute("UPDATE letter_device_state SET active_job_id=NULL WHERE id=1")
        add_event(conn, "letter_job_stopped", user=user,
                  detail={"job_no": job["job_no"], "reason": reason, "printed": printed,
                          "unprinted": [i["letter_no"] for i in unprinted], "resolved_cancels": resolved})
        job = query_one(conn, "SELECT * FROM letter_jobs WHERE id=?", (job_id,))
    return {"job": serialize_job(conn, job), "printed": printed,
            "unprinted": [i["letter_no"] for i in unprinted], "resolved_cancellations": resolved,
            "boundary_confirmed": bool(job["last_printed_no"] or printed)}


def withdraw_authorization(conn: sqlite3.Connection, user: dict[str, Any], lo_id: int, *, reason: str) -> dict[str, Any]:
    """打印中撤权：客户撤销授权，立即停止新派发；已派作业停整批待核（不再保留旧授权）。"""
    lo = get_letter_order(conn, lo_id)
    require_letter_order_access(user, lo)
    if user["role"] != "customer":
        raise forbidden("只有订单客户可以撤权")
    now = now_iso()
    with transaction(conn):
        auth = query_one(conn, "SELECT * FROM letter_authorizations WHERE letter_order_id=? AND status='active'", (lo_id,))
        if not auth:
            raise conflict("NO_ACTIVE_AUTHORIZATION", "没有可撤销的授权")
        conn.execute("UPDATE letter_authorizations SET status='superseded', superseded_at=?, superseded_reason=? WHERE id=?",
                     (now, f"客户撤权：{reason}", auth["id"]))
        jobs = query_all(conn, "SELECT * FROM letter_jobs WHERE letter_order_id=? AND status IN ('queued','accepted','printing')",
                         (lo_id,))
        stopped = []
        for j in jobs:
            if j["status"] == "queued":
                conn.execute("UPDATE letter_jobs SET status='rejected', stopped_at=?, stop_reason=?, updated_at=? WHERE id=?",
                             (now, f"客户撤权，未派作业取消：{reason}", now, j["id"]))
                for it in query_all(conn, "SELECT * FROM letter_job_items WHERE job_id=? AND status='queued'", (j["id"],)):
                    conn.execute("UPDATE letter_job_items SET status='stopped' WHERE id=?", (it["id"],))
                    conn.execute("UPDATE letters SET status='cancelled', frozen_reason='客户撤权，未派', updated_at=? WHERE id=?",
                                 (now, it["letter_id"]))
                stopped.append({"job_no": j["job_no"], "action": "rejected"})
            else:
                # 已接受作业：停整作业，已印照实、未印取消
                items = query_all(conn, "SELECT ji.*, l.letter_no FROM letter_job_items ji JOIN letters l ON l.id=ji.letter_id "
                                        "WHERE ji.job_id=? ORDER BY ji.position", (j["id"]))
                printed = [i for i in items if i["status"] == "printed"]
                conn.execute("UPDATE letter_jobs SET status='stopped', stopped_at=?, stop_reason=?, updated_at=? WHERE id=?",
                             (now, f"客户撤权停整作业：{reason}", now, j["id"]))
                for i in items:
                    if i["status"] == "printed":
                        continue
                    conn.execute("UPDATE letter_job_items SET status='not_printed' WHERE id=?", (i["id"],))
                    conn.execute("UPDATE letters SET status='cancelled', frozen_reason='客户撤权，停机未印', updated_at=? WHERE id=?",
                                 (now, i["letter_id"]))
                for c in query_all(conn, "SELECT * FROM letter_cancellations WHERE job_id=? AND status='pending'", (j["id"],)):
                    lt = query_one(conn, "SELECT * FROM letters WHERE id=?", (c["letter_id"],))
                    outcome = "stopped_printed" if lt["letter_no"] in [x["letter_no"] for x in printed] else "stopped_not_printed"
                    conn.execute("UPDATE letter_cancellations SET status='resolved', outcome=?, resolved_at=?, resolved_by=? WHERE id=?",
                                 (outcome, now, user["id"], c["id"]))
                stopped.append({"job_no": j["job_no"], "action": "stopped",
                                "printed": [x["letter_no"] for x in printed]})
        conn.execute("UPDATE letter_orders SET status='released', updated_at=? WHERE id=?", (now, lo_id))
        conn.execute("UPDATE letter_device_state SET active_job_id=NULL WHERE id=1")
        add_event(conn, "letter_authorization_revoked", user=user,
                  detail={"letter_order_no": lo["letter_order_no"], "reason": reason,
                          "jobs": stopped, "new_dispatch_blocked": True})
    return {"letter_order_no": lo["letter_order_no"], "authorization_revoked": True, "jobs": stopped}


# ------------------------------------------------------------------------------------------------------------------------------------------
# 装封：逐封扫码与地址标签对应，错封退回复核
# ------------------------------------------------------------------------------------------------------------------------------------------

def packing_scan(conn: sqlite3.Connection, user: dict[str, Any], letter_id: int, *,
                 scan_letter_no: str, scan_address_label: str) -> dict[str, Any]:
    """装封人员逐封扫码：信件号与地址标签必须对应；错封不互换资料，退回复核。"""
    if user["role"] not in ("packing", "workshop"):
        raise forbidden("只有装封/配送人员可以扫码装封")
    letter = get_letter(conn, letter_id)
    lo = get_letter_order(conn, letter["letter_order_id"])
    if letter["status"] != "printed":
        raise conflict("LETTER_NOT_PRINTED", f"信件状态 {letter['status']}，尚未实际印出，不能装封")
    values = json.loads(letter["values_json"])
    expected_address = values.get("邮寄地址") or values.get("地址") or ""
    now = now_iso()
    with transaction(conn):
        fresh = query_one(conn, "SELECT * FROM letters WHERE id=?", (letter_id,))
        if fresh["status"] == "packed":
            raise conflict("ALREADY_PACKED", "该信件已装封")
        ok = (scan_letter_no.strip() == fresh["letter_no"]) and (scan_address_label.strip() == expected_address.strip())
        cur = conn.execute(
            """INSERT INTO letter_packing (letter_id, letter_order_id, packed_by, packed_at, scan_letter_no,
                                           scan_address_label, expected_address_label, result, return_status, created_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, '', ?)""",
            (letter_id, lo["id"], user["id"], now if ok else None, scan_letter_no.strip(),
             scan_address_label.strip(), expected_address, "ok" if ok else "mismatch", now),
        )
        packing_id = cur.lastrowid
        if ok:
            conn.execute("UPDATE letters SET status='packed', updated_at=? WHERE id=?", (now, letter_id))
            packing_result = "ok"
        else:
            # 错封：信件退回复核，绝不交换两位客户资料
            conn.execute("UPDATE letters SET status='packing_error', frozen_reason='扫码与地址标签不符，已退回复核', updated_at=? WHERE id=?",
                         (now, letter_id))
            conn.execute("UPDATE letter_packing SET return_status='pending' WHERE id=?", (packing_id,))
            packing_result = "mismatch"
            add_event(conn, "letter_packing_mismatch", user=user,
                      detail={"letter_no": letter["letter_no"], "letter_order_no": lo["letter_order_no"],
                              "scanned": _mask_address(scan_address_label), "expected": _mask_address(expected_address),
                              "returned_for_review": True})
        out = query_one(conn, "SELECT COUNT(*) AS c FROM letters WHERE letter_order_id=? "
                              "AND status NOT IN ('packed','cancelled')", (lo["id"],))
        if out["c"] == 0:
            conn.execute("UPDATE letter_orders SET status='completed', updated_at=? WHERE id=?", (now, lo["id"]))
        row = query_one(conn, "SELECT * FROM letter_packing WHERE id=?", (packing_id,))
    return {"result": packing_result, "letter_no": letter["letter_no"],
            "expected_address_label": expected_address, "scan_address_label": scan_address_label,
            "message": "扫码与地址标签一致，装封完成" if packing_result == "ok"
                       else "扫码与地址标签不一致：该信件已退回复核，不做资料互换"}


def authorize_edited_letter(conn: sqlite3.Connection, user: dict[str, Any], letter_id: int,
                            *, manifest_sha256: str, confirm_letter_nos: list[str]) -> dict[str, Any]:
    """资料修改后重新放行：客户必须重新核对清单，并逐封确认全部信件号；
    授权绑定新的清单摘要，未确认者不生成授权。"""
    letter = get_letter(conn, letter_id)
    lo = get_letter_order(conn, letter["letter_order_id"])
    require_letter_order_access(user, lo)
    if user["role"] != "customer":
        raise forbidden("只有订单客户可以重新确认")
    if lo["status"] == "cancelled":
        raise conflict("ORDER_CANCELLED", "订单已取消")
    active_job = query_one(conn, "SELECT * FROM letter_jobs WHERE letter_order_id=? AND status IN ('accepted','printing') ORDER BY id LIMIT 1",
                           (lo["id"],))
    if active_job:
        raise conflict("PRINT_IN_PROGRESS", f"作业 {active_job['job_no']} 打印中；请先停机核对已印范围，再重新确认清单",
                       {"job_no": active_job["job_no"]})
    manifest = build_manifest(conn, lo)
    if manifest_sha256 != manifest["manifest_sha256"]:
        raise conflict("MANIFEST_STALE", "修改后的清单摘要不一致，请重新加载受影响清单",
                       {"current_manifest_sha256": manifest["manifest_sha256"]})
    expected = [e["letter_no"] for e in manifest["entries"]]
    if sorted(confirm_letter_nos) != sorted(expected):
        raise conflict("MANIFEST_CONFIRMATION_INCOMPLETE", "必须逐封确认全部信件号后才能重新放行",
                       {"missing": sorted(set(expected) - set(confirm_letter_nos)),
                        "unexpected": sorted(set(confirm_letter_nos) - set(expected))})
    if any(not e["preview_ok"] for e in manifest["entries"]):
        raise conflict("PREVIEW_INTEGRITY_FAILED", "逐封预览字节不完整，禁止放行")
    now = now_iso()
    with transaction(conn):
        conn.execute("UPDATE letter_authorizations SET status='superseded', superseded_at=?, "
                     "superseded_reason=? WHERE letter_order_id=? AND status='active'",
                     (now, f"信件 {letter['letter_no']} 资料修改后重新确认", lo["id"]))
        summary = {"letter_count": manifest["letter_count"], "dispatch_mode": lo["dispatch_mode"],
                   "reason": f"reconfirm after edit {letter['letter_no']}"}
        cur = conn.execute(
            """INSERT INTO letter_authorizations (letter_order_id, import_id, template_id, mapping_json, fields_json,
                                                  evidence_json, digests_json, manifest_sha256, template_hash,
                                                  letter_count, summary_json, status, authorized_by, authorized_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'active', ?, ?)""",
            (lo["id"], manifest["import_id"], manifest["template_id"],
             json.dumps(manifest["mapping"], ensure_ascii=False), json.dumps(manifest["fields"], ensure_ascii=False),
             json.dumps(manifest["entries"], ensure_ascii=False), json.dumps(manifest["digests"], ensure_ascii=False),
             manifest["manifest_sha256"], manifest["template_hash"], manifest["letter_count"],
             json.dumps(summary, ensure_ascii=False), user["id"], now),
        )
        auth_id = cur.lastrowid
        conn.execute("UPDATE letters SET status='ready', frozen_reason='', updated_at=? WHERE id=?", (now, letter["id"]))
        conn.execute("UPDATE letter_orders SET status='released', released_at=?, updated_at=? WHERE id=?",
                     (now, now, lo["id"]))
        add_event(conn, "letter_authorization_reconfirmed", user=user,
                  detail={"letter_order_no": lo["letter_order_no"], "letter_no": letter["letter_no"],
                          "authorization_id": auth_id, "manifest_sha256": manifest["manifest_sha256"][:16]})
    return {"authorization_id": auth_id, "manifest_sha256": manifest["manifest_sha256"],
            "letter_count": manifest["letter_count"], "letter_no": letter["letter_no"]}


def packing_entry(conn: sqlite3.Connection, user: dict[str, Any], letter_id: int) -> dict[str, Any]:
    """装封人员的装箱明细：信件号与对应地址标签（逐封扫码时以地址标签比对）。"""
    if user["role"] not in ("packing", "workshop"):
        raise forbidden("只有装封/配送人员可以读取装箱明细")
    letter = get_letter(conn, letter_id)
    lo = get_letter_order(conn, letter["letter_order_id"])
    if lo["status"] not in ("released", "completed"):
        raise conflict("ORDER_NOT_RELEASED", "订单尚未放行，不能装封")
    if letter["status"] not in ("printed", "packed", "packing_error"):
        raise conflict("LETTER_NOT_PRINTED", "该信件尚未实际印出")
    values = json.loads(letter["values_json"])
    return {"letter_no": letter["letter_no"], "status": letter["status"],
            "address_label": values.get("邮寄地址") or values.get("地址") or "",
            "recipient_address": values.get("邮寄地址") or "",
            "packed_by": user["display_name"]}


def complete_packing_review(conn: sqlite3.Connection, user: dict[str, Any], letter_id: int,
                            *, decision: str, note: str) -> dict[str, Any]:
    """错封复核：确认无误可重新装封；仍未解决则保持退回状态。"""
    if user["role"] not in ("packing", "workshop", "service"):
        raise forbidden("只有装封/车间/客服可以复核错封")
    letter = get_letter(conn, letter_id)
    if letter["status"] != "packing_error":
        raise conflict("NOT_IN_PACKING_ERROR", "该信件不在错封待复核状态")
    now = now_iso()
    with transaction(conn):
        if decision == "reverify":
            conn.execute("UPDATE letters SET status='printed', frozen_reason='复核通过，可重新装封', updated_at=? WHERE id=?",
                         (now, letter_id))
        conn.execute("UPDATE letter_packing SET return_status='reverified' WHERE letter_id=? AND return_status='pending'", (letter_id,))
        add_event(conn, "letter_packing_reviewed", user=user,
                  detail={"letter_no": letter["letter_no"], "decision": decision, "note": note})
    return {"letter_no": letter["letter_no"], "status": "printed" if decision == "reverify" else letter["status"]}


# ------------------------------------------------------------------------------------------------------------------------------------------
# 导出：客户导出自己的处理清单；操作人员不能导出其他订单通讯录
# ------------------------------------------------------------------------------------------------------------------------------------------

def customer_export(conn: sqlite3.Connection, user: dict[str, Any], lo_id: int) -> dict[str, Any]:
    """客户导出自己的处理清单（收件资料与生产状态），返回 CSV 字节与下载文件记录。"""
    lo = get_letter_order(conn, lo_id)
    if user["role"] != "customer":
        raise forbidden("只有订单客户可以导出自己的处理清单；操作/生产人员不能导出其他订单通讯录")
    require_letter_order_access(user, lo)
    letters = query_all(conn, "SELECT * FROM letters WHERE letter_order_id=? ORDER BY row_no", (lo["id"],))
    tpl = query_one(conn, "SELECT * FROM letter_templates WHERE id=?", (lo["template_id"],))
    fields = json.loads(tpl["fields_json"])
    jobs = query_all(conn, "SELECT * FROM letter_jobs WHERE letter_order_id=? ORDER BY id", (lo["id"],))
    header = ["信件号", "行号"] + [f["name"] for f in fields] + ["当前生产状态", "冻结原因"]
    lines = [",".join(_csv_cell(h) for h in header)]
    for lt in letters:
        values = json.loads(lt["values_json"])
        row = [lt["letter_no"], str(lt["row_no"])] + [values.get(f["name"], "") for f in fields] + \
              [lt["status"], lt["frozen_reason"]]
        lines.append(",".join(_csv_cell(c) for c in row))
    # 作业与取消最终结果附在处理清单末尾，客户可自行核对
    lines.append("")
    lines.append(",".join(_csv_cell(h) for h in ["作业号", "模式", "状态", "已印", "已印封号", "停机理"]))
    for j in jobs:
        lines.append(",".join(_csv_cell(c) for c in [j["job_no"], j["mode"], j["status"], str(j["printed_count"]),
                             j["last_printed_no"] or "", j["stop_reason"] or ""]))
    lines.append("")
    lines.append(",".join(_csv_cell(h) for h in ["信件号", "取消申请", "取消最终结果", "请求时间", "处理时间"]))
    for c in query_all(conn, "SELECT c.*, l.letter_no FROM letter_cancellations c JOIN letters l ON l.id=c.letter_id "
                             "WHERE c.letter_order_id=? ORDER BY c.id", (lo["id"],)):
        lines.append(",".join(_csv_cell(str(x)) for x in [c["letter_no"], c["status"], c["outcome"],
                             c["created_at"], c["resolved_at"] or ""]))
    body = ("﻿" + "\n".join(lines) + "\n").encode("utf-8")
    stored = storage.save_bytes(body, f"{lo['letter_order_no']}-处理清单.csv", "text/csv")
    now = now_iso()
    with transaction(conn):
        cur = conn.execute(
            """INSERT INTO files (order_id, proof_version_id, letter_id, storage_key, original_name, mime,
                                  size_bytes, sha256, kind, uploaded_by, created_at)
               VALUES (0, NULL, NULL, ?, ?, 'text/csv', ?, ?, 'packing_export', ?, ?)""",
            (stored.storage_key, f"{lo['letter_order_no']}-处理清单.csv", stored.size_bytes, stored.sha256,
             user["id"], now),
        )
        file_id = cur.lastrowid
        add_event(conn, "letter_order_exported", user=user,
                  detail={"letter_order_no": lo["letter_order_no"], "file_id": file_id,
                          "letter_count": len(letters)})
    return {"file_id": file_id, "download_url": f"/api/files/{file_id}/content?download=1",
            "letter_order_no": lo["letter_order_no"], "letter_count": len(letters)}


def _csv_cell(v: str) -> str:
    s = str(v if v is not None else "")
    if any(ch in s for ch in (",", '"', "\n", "\r")):
        return '"' + s.replace('"', '""') + '"'
    return s


# ------------------------------------------------------------------------------------------------------------------------------------------
# 序列化
# ------------------------------------------------------------------------------------------------------------------------------------------

def serialize_letter(conn: sqlite3.Connection, row: dict[str, Any]) -> dict[str, Any]:
    lo = query_one(conn, "SELECT * FROM letter_orders WHERE id=?", (row["letter_order_id"],))
    tpl = query_one(conn, "SELECT * FROM letter_templates WHERE id=?", (lo["template_id"],))
    fields = json.loads(tpl["fields_json"])
    values = json.loads(row["values_json"])
    from .serializers import serialize_file
    preview = query_one(conn, "SELECT * FROM files WHERE id=?", (row["preview_file_id"],)) if row["preview_file_id"] else None
    pending_cancel = query_one(conn, "SELECT * FROM letter_cancellations WHERE letter_id=? ORDER BY id DESC LIMIT 1", (row["id"],))
    job_item = query_one(conn, "SELECT ji.*, j.job_no, j.status AS job_status FROM letter_job_items ji "
                               "JOIN letter_jobs j ON j.id=ji.job_id WHERE ji.letter_id=? ORDER BY ji.id DESC LIMIT 1", (row["id"],))
    return {
        "id": row["id"],
        "letter_no": row["letter_no"],
        "letter_order_id": row["letter_order_id"],
        "row_no": row["row_no"],
        "status": row["status"],
        "frozen_reason": row["frozen_reason"],
        "values": values,
        "fields": [{"name": f["name"], "label": f["label"], "required": f.get("required", True),
                    "value": values.get(f["name"], "")} for f in fields],
        "preview_file": serialize_file(dict(preview)) if preview else None,
        "preview_sha256": row["preview_sha256"],
        "cancel": _serialize_cancel(pending_cancel) if pending_cancel else None,
        "job": {"job_no": job_item["job_no"], "job_status": job_item["job_status"], "item_status": job_item["status"],
                "position": job_item["position"]} if job_item else None,
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
    }


def _serialize_cancel(row: dict[str, Any]) -> dict[str, Any]:
    return {"id": row["id"], "letter_id": row["letter_id"], "status": row["status"], "outcome": row["outcome"],
            "reason": row["reason"], "created_at": row["created_at"], "resolved_at": row["resolved_at"],
            "resolved_note": row["resolved_note"]}


def serialize_job(conn: sqlite3.Connection, row: dict[str, Any]) -> dict[str, Any]:
    items = query_all(conn, "SELECT ji.*, l.letter_no, l.row_no FROM letter_job_items ji JOIN letters l ON l.id=ji.letter_id "
                            "WHERE ji.job_id=? ORDER BY ji.position", (row["id"],))
    return {
        "id": row["id"],
        "job_no": row["job_no"],
        "letter_order_id": row["letter_order_id"],
        "authorization_id": row["authorization_id"],
        "mode": row["mode"],
        "status": row["status"],
        "blocked_reason": row["blocked_reason"],
        "printed_count": row["printed_count"],
        "last_printed_no": row["last_printed_no"],
        "device_sequence": row["device_sequence"],
        "accepted_at": row["accepted_at"],
        "started_at": row["started_at"],
        "finished_at": row["finished_at"],
        "stopped_at": row["stopped_at"],
        "completed_at": row["completed_at"],
        "stop_reason": row["stop_reason"],
        "items": [{k: i[k] for k in ("position", "letter_no", "row_no", "status", "stamp_index", "printed_at_vt")} for i in items],
        "prep_seconds": LETTER_PREP_SECONDS,
        "per_letter_seconds": LETTER_PER_LETTER_SECONDS,
    }


def serialize_letter_order(conn: sqlite3.Connection, row: dict[str, Any]) -> dict[str, Any]:
    tpl = query_one(conn, "SELECT * FROM letter_templates WHERE id=?", (row["template_id"],))
    signoff = query_one(conn, "SELECT * FROM letter_template_signoffs WHERE id=?", (row["template_signoff_id"],)) \
        if row["template_signoff_id"] else None
    active_auth = query_one(conn, "SELECT * FROM letter_authorizations WHERE letter_order_id=? AND status='active'", (row["id"],))
    letters_count = query_one(conn, "SELECT COUNT(*) AS c FROM letters WHERE letter_order_id=?", (row["id"],))["c"]
    last_import = query_one(conn, "SELECT * FROM letter_imports WHERE letter_order_id=? ORDER BY id DESC LIMIT 1", (row["id"],))
    jobs = query_all(conn, "SELECT * FROM letter_jobs WHERE letter_order_id=? ORDER BY id", (row["id"],))
    return {
        "id": row["id"],
        "letter_order_no": row["letter_order_no"],
        "customer_id": row["customer_id"],
        "title": row["title"],
        "template_id": row["template_id"],
        "template": serialize_template(conn, tpl) if tpl else None,
        "mapping": json.loads(row["mapping_json"] or "{}"),
        "status": row["status"],
        "dispatch_mode": row["dispatch_mode"],
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
        "released_at": row["released_at"],
        "cancelled_at": row["cancelled_at"],
        "letter_count": letters_count,
        "signoff": serialize_signoff(signoff),
        "active_authorization": serialize_authorization(active_auth) if active_auth else None,
        "last_import": serialize_import(last_import) if last_import else None,
        "jobs": [serialize_job(conn, j) for j in jobs],
        "release_snapshot": json.loads(row["release_snapshot_json"]) if row["release_snapshot_json"] else None,
    }


def serialize_authorization(row: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": row["id"],
        "letter_order_id": row["letter_order_id"],
        "import_id": row["import_id"],
        "template_id": row["template_id"],
        "template_hash": row["template_hash"],
        "manifest_sha256": row["manifest_sha256"],
        "letter_count": row["letter_count"],
        "status": row["status"],
        "summary": json.loads(row["summary_json"] or "{}"),
        "authorized_at": row["authorized_at"],
        "superseded_at": row["superseded_at"],
        "superseded_reason": row["superseded_reason"],
        "digests": json.loads(row["digests_json"] or "{}"),
    }


def list_letter_orders(conn: sqlite3.Connection, user: dict[str, Any]) -> list[dict[str, Any]]:
    if user["role"] == "customer":
        rows = query_all(conn, "SELECT * FROM letter_orders WHERE customer_id=? ORDER BY id DESC", (user["id"],))
    else:
        rows = query_all(conn, "SELECT * FROM letter_orders ORDER BY id DESC")
    return [serialize_letter_order(conn, r) for r in rows]


def list_templates(conn: sqlite3.Connection, user: dict[str, Any]) -> list[dict[str, Any]]:
    rows = query_all(conn, "SELECT * FROM letter_templates ORDER BY id DESC")
    return [serialize_template(conn, r) for r in rows]


def letter_order_detail(conn: sqlite3.Connection, user: dict[str, Any], lo_id: int) -> dict[str, Any]:
    lo = get_letter_order(conn, lo_id)
    require_letter_order_access(user, lo)
    data = serialize_letter_order(conn, lo)
    data["cancel_context"] = cancel_context(conn, lo)
    data["cost_estimate"] = estimate_costs(query_one(conn, "SELECT COUNT(*) AS c FROM letters WHERE letter_order_id=?",
                                                      (lo_id,))["c"])
    auth = query_one(conn, "SELECT * FROM letter_authorizations WHERE letter_order_id=? AND status='active'", (lo_id,))
    letters = query_all(conn, "SELECT * FROM letters WHERE letter_order_id=? ORDER BY row_no", (lo_id,))
    data["letters"] = [serialize_letter(conn, lt) for lt in letters]
    data["can_dispatch"] = bool(auth) and user["role"] in ("workshop", "prepress") and lo["status"] == "released"
    data["cancel_boundary"] = {
        "context_seconds": 5,
        "explanation": "客户在派发开始后 5 秒内要求取消：一封一作业中该封尚未派发 → 可直接撤销；合派首批已被设备接受 → 必须停批待核。",
    }
    return data


def estimate_costs(letter_count: int) -> dict[str, Any]:
    """两种派发模式的准备/打印时间估计（不依赖历史作业，直接用于展示）。

    给出“100 封不故障时单封共 3200 秒、20 封五批共 350 秒”等对照，作为每个订单的实时计算值。
    """
    per_batches = letter_count
    per_total = per_batches * (LETTER_PREP_SECONDS + LETTER_PER_LETTER_SECONDS)
    batch_total = 0
    remaining = letter_count
    batch_jobs = 0
    while remaining > 0:
        n = min(LETTER_MAX_BATCH, remaining)
        batch_jobs += 1
        batch_total += LETTER_PREP_SECONDS + LETTER_PER_LETTER_SECONDS * n
        remaining -= n
    return {
        "letters": letter_count,
        "per_letter": {"jobs": per_batches, "prep_seconds": per_batches * LETTER_PREP_SECONDS,
                       "total_seconds": per_total},
        "batch": {"jobs": batch_jobs, "prep_seconds": batch_jobs * LETTER_PREP_SECONDS,
                  "total_seconds": batch_total, "max_batch": LETTER_MAX_BATCH},
        "cancel_boundary": {
            "context_seconds": 5,
            "per_letter": "该第 10 封的作业尚未派发，可直接撤销；只有作业被设备接受后才须停整作业核对",
            "batch": "首批 20 封已被设备接受，第 10 封取消只能停整批并核对已印范围",
        },
    }


def cancel_context(conn: sqlite3.Connection, lo: dict[str, Any]) -> dict[str, Any]:
    """展示“吞吐与撤回边界”的代价对照（纯信息，不影响实际派发模式）。"""
    letters = query_one(conn, "SELECT COUNT(*) AS c FROM letters WHERE letter_order_id=?", (lo["id"],))["c"]
    if letters == 0:
        return {"letters": 0}
    per_jobs = letters
    batch_jobs = (letters + LETTER_MAX_BATCH - 1) // LETTER_MAX_BATCH
    per_total = per_jobs * (LETTER_PREP_SECONDS + LETTER_PER_LETTER_SECONDS)
    batch_total = 0
    remaining = letters
    while remaining > 0:
        n = min(LETTER_MAX_BATCH, remaining)
        batch_total += LETTER_PREP_SECONDS + LETTER_PER_LETTER_SECONDS * n
        remaining -= n
    return {
        "letters": letters,
        "per_letter": {"jobs": per_jobs, "prep_seconds": per_jobs * LETTER_PREP_SECONDS,
                       "total_seconds": per_total},
        "batch": {"jobs": batch_jobs, "prep_seconds": batch_jobs * LETTER_PREP_SECONDS,
                  "total_seconds": batch_total},
        "note": "一封一作业准备多（每封各自开机 30 秒，100 封共 3000 秒准备），但每封是可独立撤回的作业；合派少做开机准备（5 批仅 150 秒），却把更多尚未印出的个人信件提前锁进不可单独取消的作业，首批一旦被设备接受，单封取消只能停批待核。",
    }


def dispatch_external(conn: sqlite3.Connection, user: dict[str, Any], lo_id: int,
                      letter_nos: list[str]) -> dict[str, Any]:
    """外部装封/配送人员领取装封清单与每封信件号（不改变生产状态）。"""
    if user["role"] not in ("packing", "workshop"):
        raise forbidden("只有装封/配送人员可以领取装封清单")
    lo = get_letter_order(conn, lo_id)
    if lo["status"] not in ("released", "completed"):
        raise conflict("ORDER_NOT_RELEASED", "订单尚未放行")
    letters = query_all(conn, "SELECT * FROM letters WHERE letter_order_id=? ORDER BY row_no", (lo["id"],))
    if letter_nos:
        wanted = set(letter_nos)
        letters = [lt for lt in letters if lt["letter_no"] in wanted]
    return {
        "letter_order_no": lo["letter_order_no"],
        "letters": [{"letter_id": lt["id"], "letter_no": lt["letter_no"], "row_no": lt["row_no"],
                     "status": lt["status"],
                     "address_label": (json.loads(lt["values_json"]).get("邮寄地址") or "")}
                    for lt in letters],
        "count": len(letters),
    }


def find_letter_by_no(conn: sqlite3.Connection, letter_no: str) -> dict[str, Any] | None:
    return query_one(conn, "SELECT * FROM letters WHERE letter_no=?", (letter_no,))
