"""审计事件与按角色派生的真实待办（不依赖前端默认值）。"""
from __future__ import annotations

import json
import sqlite3
from typing import Any

from .db import now_iso, query_all, query_one


def add_event(
    conn: sqlite3.Connection,
    action: str,
    *,
    order_id: int | None = None,
    user: dict[str, Any] | None = None,
    detail: dict[str, Any] | None = None,
) -> None:
    conn.execute(
        "INSERT INTO audit_events (order_id, actor_id, actor_name, actor_role, action, detail, created_at)"
        " VALUES (?,?,?,?,?,?,?)",
        (
            order_id,
            user["id"] if user else None,
            user["display_name"] if user else None,
            user["role"] if user else None,
            action,
            json.dumps(detail or {}, ensure_ascii=False),
            now_iso(),
        ),
    )


def list_timeline(conn: sqlite3.Connection, order_id: int, limit: int = 200) -> list[dict[str, Any]]:
    rows = query_all(
        conn,
        "SELECT * FROM audit_events WHERE order_id=? ORDER BY id DESC LIMIT ?",
        (order_id, limit),
    )
    for r in rows:
        try:
            r["detail"] = json.loads(r.get("detail") or "{}")
        except json.JSONDecodeError:
            r["detail"] = {}
    return rows


def _todo(kind: str, title: str, *, order_id: int, order_no: str, ref_id: int | None = None,
          ref_type: str = "", detail: str = "", created_at: str | None = None) -> dict[str, Any]:
    return {
        "kind": kind,
        "title": title,
        "order_id": order_id,
        "order_no": order_no,
        "ref_id": ref_id,
        "ref_type": ref_type,
        "detail": detail,
        "created_at": created_at,
    }


def todos_for_user(conn: sqlite3.Connection, user: dict[str, Any]) -> list[dict[str, Any]]:
    """所有待办均由数据库中的真实请求/任务状态派生。"""
    role = user["role"]
    uid = user["id"]
    todos: list[dict[str, Any]] = []

    if role == "customer":
        orders = query_all(conn, "SELECT * FROM orders WHERE customer_id=? ORDER BY id DESC", (uid,))
        for o in orders:
            if o["status"] in ("cancelled", "completed"):
                continue
            # 待接受的报价（取最新 open）
            q = query_one(
                conn,
                "SELECT * FROM quotes WHERE order_id=? AND status='open' ORDER BY id DESC LIMIT 1",
                (o["id"],),
            )
            if q:
                expired = q["valid_until"] < now_iso()
                todos.append(_todo(
                    "quote_accept",
                    f"报价待接受：{q['amount_fen'] / 100:.2f} 元" + ("（已过有效期，需客服重新报价）" if expired else ""),
                    order_id=o["id"], order_no=o["order_no"], ref_id=q["id"], ref_type="quote",
                    detail=f"报价行 {len(json.loads(q['lines_json']))} 项，有效期至 {q['valid_until']}",
                    created_at=q["created_at"],
                ))
            # 待客户审批的校样
            tasks = query_all(
                conn,
                """SELECT t.*, p.version_no, p.proof_uuid FROM review_tasks t
                   JOIN proof_versions p ON p.id=t.proof_version_id
                   WHERE p.order_id=? AND t.track='customer' AND t.status='pending'
                     AND t.valid=1 AND t.requested_at IS NOT NULL AND p.is_current=1
                   ORDER BY t.requested_at""",
                (o["id"],),
            )
            for t in tasks:
                todos.append(_todo(
                    "customer_review",
                    f"校样 v{t['version_no']} 待您明确批准或退改",
                    order_id=o["id"], order_no=o["order_no"], ref_id=t["proof_version_id"],
                    ref_type="proof", detail=f"请求于 {t['requested_at']} 送出；“已查看”不能替代批准",
                    created_at=t["requested_at"],
                ))
            # 待客户接受的变更报价
            cr = query_one(
                conn,
                "SELECT * FROM change_requests WHERE order_id=? AND status='quoted' ORDER BY id DESC LIMIT 1",
                (o["id"],),
            )
            if cr:
                cq = query_one(conn, "SELECT * FROM quotes WHERE id=?", (cr["quote_id"],))
                todos.append(_todo(
                    "change_quote_accept",
                    f"变更报价待接受：{cq['amount_fen'] / 100:.2f} 元" if cq else "变更报价待接受",
                    order_id=o["id"], order_no=o["order_no"], ref_id=cr["id"], ref_type="change_request",
                    detail="接受后规格才会冻结为新版本，旧工单将停工", created_at=cr["handled_at"] or cr["created_at"],
                ))
            # 取消申请处理中
            crc = query_one(
                conn,
                "SELECT * FROM cancel_requests WHERE order_id=? AND status='requested' ORDER BY id DESC LIMIT 1",
                (o["id"],),
            )
            if crc:
                todos.append(_todo(
                    "cancel_pending", "取消申请等待客服受理",
                    order_id=o["id"], order_no=o["order_no"], ref_id=crc["id"], ref_type="cancel_request",
                    detail=crc["reason"], created_at=crc["created_at"],
                ))
        # 个性化信件：待签核/待导入/待核对放行（真实清单状态派生）
        for tpl in query_all(conn, "SELECT * FROM letter_templates WHERE customer_id=? OR customer_id IS NULL ORDER BY id DESC",
                              (uid,)):
            sg = query_one(conn, "SELECT * FROM letter_template_signoffs WHERE template_id=? AND status='active'", (tpl["id"],))
            if not sg:
                todos.append(_todo("letter_template_sign", f"信件模板待签核：{tpl['title']}",
                                   order_id=0, order_no=f"TPL-{tpl['id']:04d}", ref_id=tpl["id"],
                                   ref_type="letter_template", created_at=tpl["created_at"]))
        for lo in query_all(conn, "SELECT * FROM letter_orders WHERE customer_id=? ORDER BY id DESC", (uid,)):
            if lo["status"] in ("cancelled", "completed"):
                continue
            last = query_all(conn, "SELECT * FROM letter_imports WHERE letter_order_id=? ORDER BY id DESC LIMIT 1", (lo["id"],))
            letters_n = query_one(conn, "SELECT COUNT(*) AS c FROM letters WHERE letter_order_id=?", (lo["id"],))["c"]
            auth = query_one(conn, "SELECT id FROM letter_authorizations WHERE letter_order_id=? AND status='active'", (lo["id"],))
            if not last or last[0]["status"] != "validated":
                kind = "letter_import" if last and last[0]["status"] == "rejected" else "letter_import_due"
                todos.append(_todo(kind, f"收件资料待导入/修正：{lo['letter_order_no']}",
                                   order_id=0, order_no=lo["letter_order_no"], ref_id=lo["id"],
                                   ref_type="letter_order", created_at=lo["updated_at"]))
            elif not auth:
                todos.append(_todo("letter_manifest_confirm", f"收件清单待核对放行：{lo['letter_order_no']}（{letters_n} 封）",
                                   order_id=0, order_no=lo["letter_order_no"], ref_id=lo["id"],
                                   ref_type="letter_order", detail="逐封核对实际字段与预览后才放行", created_at=lo["updated_at"]))


    elif role == "service":
        for o in query_all(conn, "SELECT * FROM orders WHERE status IN ('pending_quote','quoted') ORDER BY id"):
            open_q = query_one(conn, "SELECT id FROM quotes WHERE order_id=? AND kind='initial' AND status='open'", (o["id"],))
            if not open_q:
                todos.append(_todo("quote_due", f"新需求待报价：{o['title']}", order_id=o["id"], order_no=o["order_no"],
                                   ref_id=o["id"], ref_type="order", detail=f"{o['paper']} / {o['size_label']} / {o['quantity']} 份",
                                   created_at=o["created_at"]))
        for cr in query_all(conn, "SELECT * FROM change_requests WHERE status IN ('requested','quoted') ORDER BY id"):
            o = query_one(conn, "SELECT order_no FROM orders WHERE id=?", (cr["order_id"],))
            todos.append(_todo(
                "change_quote_due",
                f"变更申请待报价/更新报价：{cr['reason'][:30]}",
                order_id=cr["order_id"], order_no=o["order_no"] if o else "", ref_id=cr["id"], ref_type="change_request",
                detail=cr["status"], created_at=cr["created_at"],
            ))
        for crc in query_all(conn, "SELECT * FROM cancel_requests WHERE status='requested' ORDER BY id"):
            o = query_one(conn, "SELECT order_no FROM orders WHERE id=?", (crc["order_id"],))
            todos.append(_todo(
                "cancel_handle_due", f"取消申请待受理：{crc['reason'][:30]}",
                order_id=crc["order_id"], order_no=o["order_no"] if o else "", ref_id=crc["id"], ref_type="cancel_request",
                created_at=crc["created_at"],
            ))

    elif role == "prepress":
        # 内审待办
        for t in query_all(
            conn,
            """SELECT t.*, p.order_id, p.version_no, o.order_no FROM review_tasks t
               JOIN proof_versions p ON p.id=t.proof_version_id
               JOIN orders o ON o.id=p.order_id
               WHERE t.track='internal' AND t.status='pending' AND t.valid=1
               ORDER BY t.created_at""",
        ):
            todos.append(_todo("internal_review", f"内审待办理：{t['order_no']} 校样 v{t['version_no']}",
                               order_id=t["order_id"], order_no=t["order_no"], ref_id=t["proof_version_id"],
                               ref_type="proof", created_at=t["created_at"]))
        # 内审已过、尚未送客户
        for p in query_all(
            conn,
            """SELECT p.*, o.order_no FROM proof_versions p JOIN orders o ON o.id=p.order_id
               WHERE p.is_current=1 AND p.spec_version=o.spec_version""",
        ):
            ct = query_one(conn, "SELECT * FROM review_tasks WHERE proof_version_id=? AND track='customer'", (p["id"],))
            it = query_one(conn, "SELECT * FROM review_tasks WHERE proof_version_id=? AND track='internal'", (p["id"],))
            if it and it["status"] == "approved" and it["valid"] == 1 and ct and ct["requested_at"] is None:
                todos.append(_todo("send_customer", f"内审已通过，待送客户：{p['order_no']} v{p['version_no']}",
                                   order_id=p["order_id"], order_no=p["order_no"], ref_id=p["id"], ref_type="proof",
                                   created_at=it["acted_at"]))
            # 任一轨退改 → 待上传新稿
            rejected = query_all(
                conn,
                "SELECT track, note, acted_at FROM review_tasks WHERE proof_version_id=? AND status='rejected'",
                (p["id"],),
            )
            if rejected:
                tracks = "、".join("内审" if r["track"] == "internal" else "客户" for r in rejected)
                todos.append(_todo("rework_due", f"{tracks}退改，待上传新版校样：{p['order_no']} v{p['version_no']}",
                                   order_id=p["order_id"], order_no=p["order_no"], ref_id=p["id"], ref_type="proof",
                                   detail="；".join(r["note"] for r in rejected if r["note"])[:200],
                                   created_at=max(r["acted_at"] or p["created_at"] for r in rejected)))

    elif role == "workshop":
        for p in query_all(
            conn,
            """SELECT pm.*, o.order_no, o.title FROM permits pm JOIN orders o ON o.id=pm.order_id
               WHERE pm.status='issued' ORDER BY pm.issued_at""",
        ):
            todos.append(_todo("claim_due", f"生产许可待领取：{p['permit_no']}（{p['order_no']} {p['title']}）",
                               order_id=p["order_id"], order_no=p["order_no"], ref_id=p["id"], ref_type="permit",
                               created_at=p["issued_at"]))
        for wo in query_all(
            conn,
            """SELECT wo.*, o.order_no FROM work_orders wo JOIN orders o ON o.id=wo.order_id
               WHERE wo.status='active' ORDER BY wo.started_at DESC""",
        ):
            todos.append(_todo("work_active", f"进行中工单 {wo['wo_no']}：{wo['order_no']}（{wo['operator_name']}）",
                               order_id=wo["order_id"], order_no=wo["order_no"], ref_id=wo["id"], ref_type="work_order",
                               detail=f"工位 {wo['station'] or '未填'}，开工 {wo['started_at']}", created_at=wo["started_at"]))
        for wo in query_all(
            conn,
            """SELECT wo.*, o.order_no FROM work_orders wo JOIN orders o ON o.id=wo.order_id
               WHERE wo.status='stopped' ORDER BY wo.stopped_at DESC LIMIT 10""",
        ):
            todos.append(_todo("work_stopped", f"已停工工单 {wo['wo_no']}：{wo['stop_reason'][:40]}",
                               order_id=wo["order_id"], order_no=wo["order_no"], ref_id=wo["id"], ref_type="work_order",
                               detail=wo["stop_reason"], created_at=wo["stopped_at"]))

        # 个性化信件：待派发 / 进行中作业 / 取消待核（由真实状态派生）
        for lo in query_all(conn, "SELECT * FROM letter_orders WHERE status='released' ORDER BY id"):
            ready = query_one(conn, "SELECT COUNT(*) AS c FROM letters WHERE letter_order_id=? AND status='ready'", (lo["id"],))
            if ready and ready["c"] > 0:
                todos.append(_todo("letter_dispatch_due", f"个性化信件待派发：{lo['letter_order_no']}（{ready['c']} 封）",
                                   order_id=0, order_no=lo["letter_order_no"], ref_id=lo["id"], ref_type="letter_order",
                                   detail=lo["title"], created_at=lo["updated_at"]))
        for j in query_all(conn, "SELECT * FROM letter_jobs WHERE status IN ('accepted','printing') ORDER BY id"):
            todos.append(_todo("letter_job_active", f"信件作业进行中：{j['job_no']}（真实已印 {j['printed_count']} 封）",
                               order_id=0, order_no=j["job_no"], ref_id=j["id"], ref_type="letter_job",
                               detail=j["blocked_reason"], created_at=j["accepted_at"]))

    elif role == "packing":
        for lt in query_all(conn, "SELECT * FROM letters WHERE status='printed' ORDER BY id LIMIT 20"):
            todos.append(_todo("letter_packing_due", f"待逐封扫码装封：{lt['letter_no']}",
                               order_id=0, order_no=lt["letter_no"], ref_id=lt["id"], ref_type="letter",
                               detail="扫码信件号与地址标签必须对应", created_at=lt["updated_at"]))
        for lt in query_all(conn, "SELECT * FROM letters WHERE status='packing_error' ORDER BY id LIMIT 10"):
            todos.append(_todo("letter_packing_error", f"错封退回复核：{lt['letter_no']}",
                               order_id=0, order_no=lt["letter_no"], ref_id=lt["id"], ref_type="letter",
                               detail="不互换客户资料，退回复核", created_at=lt["updated_at"]))

    return todos
