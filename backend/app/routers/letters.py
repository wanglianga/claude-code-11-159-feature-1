"""个性化信件 API 路由。

角色划分：
- customer：签核模板、导入 CSV、核对逐封清单并放行、更新单封信件、取消申请、导出处理清单；
- prepress：制作模板、核对待生产清单（双重确认之一）、派发/操作设备；
- workshop：派发、接单设备、查询/恢复作业、装封；
- packing：领取装封清单、逐封扫码。
"""
from __future__ import annotations

import json

from fastapi import APIRouter, Depends, File, Form, Query, UploadFile

from .. import letters
from ..deps import current_user, get_db, require_roles
from ..errors import bad_request
from ..schemas import (
    LetterCancelIn, LetterPackingReviewIn, LetterPackingScanIn, LetterPrintIn,
    LetterRecoverIn, LetterReleaseIn, LetterSignTemplateIn, LetterUpdateIn,
)

router = APIRouter(prefix="/api/letters", tags=["letters"])


# ---- 模板 ----

@router.get("/templates")
def list_templates(user: dict = Depends(current_user), conn=Depends(get_db)):
    return {"templates": letters.list_templates(conn, user)}


@router.post("/templates")
async def create_template(
    title: str = Form(...),
    fields_json: str = Form(...),
    base: UploadFile = File(...),
    user: dict = Depends(require_roles("prepress", "service")),
    conn=Depends(get_db),
):
    raw = await base.read()
    if len(raw) > 20 * 1024 * 1024:
        raise bad_request("FILE_TOO_LARGE", "模板底图超过 20MB")
    try:
        fields = json.loads(fields_json)
    except json.JSONDecodeError:
        raise bad_request("TEMPLATE_FIELDS_INVALID", "字段定义必须是合法 JSON")
    if not isinstance(fields, list):
        raise bad_request("TEMPLATE_FIELDS_INVALID", "字段定义必须是 JSON 数组")
    name = base.filename or "template.png"
    return letters.create_template(conn, user, title=title, base_bytes=raw, base_name=name,
                                   base_mime=base.content_type or "image/png", fields=fields)


@router.post("/templates/{template_id}/sign")
def sign_template(template_id: int, body: LetterSignTemplateIn,
                  user: dict = Depends(current_user), conn=Depends(get_db)):
    return letters.sign_template(conn, user, template_id, body.mapping, body.letter_title)


# ---- 订单 ----

@router.get("/orders")
def list_orders(user: dict = Depends(current_user), conn=Depends(get_db)):
    return {"letter_orders": letters.list_letter_orders(conn, user)}


@router.get("/orders/{lo_id}")
def order_detail(lo_id: int, user: dict = Depends(current_user), conn=Depends(get_db)):
    return letters.letter_order_detail(conn, user, lo_id)


@router.post("/orders/{lo_id}/import")
async def import_csv(lo_id: int, csv: UploadFile = File(...),
                     user: dict = Depends(current_user), conn=Depends(get_db)):
    raw = await csv.read()
    if len(raw) > 10 * 1024 * 1024:
        raise bad_request("FILE_TOO_LARGE", "CSV 超过 10MB")
    return letters.import_csv(conn, user, lo_id, raw=raw, filename=csv.filename or "recipients.csv")


@router.get("/orders/{lo_id}/manifest")
def manifest(lo_id: int, user: dict = Depends(current_user), conn=Depends(get_db)):
    lo = letters.get_letter_order(conn, lo_id)
    letters.require_letter_order_access(user, lo)
    return letters.build_manifest(conn, lo)


@router.get("/orders/{lo_id}/imports")
def imports(lo_id: int, user: dict = Depends(current_user), conn=Depends(get_db)):
    lo = letters.get_letter_order(conn, lo_id)
    letters.require_letter_order_access(user, lo)
    from ..db import query_all
    rows = query_all(conn, "SELECT * FROM letter_imports WHERE letter_order_id=? ORDER BY id DESC", (lo_id,))
    return {"imports": [letters.serialize_import(r) for r in rows]}


@router.post("/orders/{lo_id}/release")
def release(lo_id: int, body: LetterReleaseIn, user: dict = Depends(current_user), conn=Depends(get_db)):
    return letters.release_letter_order(conn, user, lo_id,
                                        confirm_letter_nos=body.confirm_letter_nos,
                                        manifest_sha256=body.manifest_sha256,
                                        dispatch_mode=body.dispatch_mode)


@router.post("/orders/{lo_id}/prepress-check")
def prepress_check(lo_id: int, user: dict = Depends(require_roles("prepress")), conn=Depends(get_db)):
    return letters.prepress_check(conn, user, lo_id)


@router.get("/orders/{lo_id}/assigned-check")
def assigned_check(lo_id: int, user: dict = Depends(require_roles("prepress", "workshop", "packing")),
                   conn=Depends(get_db)):
    # 生产/装封角色只读核对清单（不改变授权，不能替代印前核对）
    return letters.assigned_check(conn, user, lo_id)


@router.post("/orders/{lo_id}/dispatch-next")
def dispatch_next(lo_id: int, user: dict = Depends(require_roles("workshop", "prepress")), conn=Depends(get_db)):
    return letters.dispatch_next(conn, user, lo_id)


@router.post("/orders/{lo_id}/dispatch")
def dispatch(lo_id: int, user: dict = Depends(require_roles("workshop", "prepress")), conn=Depends(get_db)):
    return letters.dispatch_next(conn, user, lo_id, enforce_idle=False)


@router.post("/orders/{lo_id}/revoke")
def revoke(lo_id: int, body: LetterCancelIn, user: dict = Depends(current_user), conn=Depends(get_db)):
    return letters.withdraw_authorization(conn, user, lo_id, reason=body.reason)


@router.get("/orders/{lo_id}/packing-list")
def packing_list(lo_id: int, letter_nos: str | None = Query(default=None),
                 user: dict = Depends(require_roles("packing", "workshop")), conn=Depends(get_db)):
    nos = [n.strip() for n in (letter_nos or "").split(",") if n.strip()]
    return letters.dispatch_external(conn, user, lo_id, nos)


@router.post("/orders/{lo_id}/export")
def export(lo_id: int, user: dict = Depends(current_user), conn=Depends(get_db)):
    return letters.customer_export(conn, user, lo_id)


# ---- 作业 / 设备 ----

@router.post("/jobs/{job_id}/accept")
def accept_job(job_id: int, user: dict = Depends(require_roles("workshop", "prepress")), conn=Depends(get_db)):
    return letters.accept_job(conn, user, job_id)


@router.post("/jobs/{job_id}/print")
def print_step(job_id: int, body: LetterPrintIn,
               user: dict = Depends(require_roles("workshop", "prepress")), conn=Depends(get_db)):
    return letters.print_step(conn, user, job_id, count=body.count, jam_at_position=body.jam_at_position)


@router.get("/jobs/{job_id}")
def job_detail(job_id: int, user: dict = Depends(current_user), conn=Depends(get_db)):
    from ..db import query_one
    from ..errors import not_found
    job = query_one(conn, "SELECT * FROM letter_jobs WHERE id=?", (job_id,))
    if not job:
        raise not_found("作业不存在")
    if user["role"] == "customer":
        lo = letters.get_letter_order(conn, job["letter_order_id"])
        letters.require_letter_order_access(user, lo)
    return letters.serialize_job(conn, job)


@router.get("/jobs/{job_id}/query")
def query_job(job_id: int, user: dict = Depends(require_roles("workshop", "prepress", "service")),
              conn=Depends(get_db)):
    return letters.query_job(conn, user, job_id)


@router.post("/jobs/{job_id}/stop")
def stop_job(job_id: int, body: LetterCancelIn,
             user: dict = Depends(require_roles("workshop", "prepress", "service")), conn=Depends(get_db)):
    return letters.stop_job(conn, user, job_id, reason=body.reason)


@router.post("/jobs/{job_id}/recover")
def recover_job(job_id: int, body: LetterRecoverIn,
                user: dict = Depends(require_roles("workshop", "prepress", "service")),
                conn=Depends(get_db)):
    return letters.recover_job(conn, user, job_id, expected_printed_nos=body.expected_printed_nos,
                               action=body.action)


# ---- 单封信件 ----

@router.post("/{letter_id}/authorize")
def authorize_letter(letter_id: int, body: LetterReleaseIn, user: dict = Depends(current_user),
                     conn=Depends(get_db)):
    return letters.authorize_edited_letter(conn, user, letter_id,
                                           manifest_sha256=body.manifest_sha256,
                                           confirm_letter_nos=body.confirm_letter_nos)


@router.get("/{letter_id}/packing-entry")
def packing_entry(letter_id: int, user: dict = Depends(require_roles("packing", "workshop")),
                  conn=Depends(get_db)):
    return letters.packing_entry(conn, user, letter_id)

@router.get("/{letter_id}")
def letter_detail(letter_id: int, user: dict = Depends(current_user), conn=Depends(get_db)):
    letter = letters.get_letter(conn, letter_id)
    lo = letters.get_letter_order(conn, letter["letter_order_id"])
    letters.require_letter_order_access(user, lo)
    return letters.serialize_letter(conn, letter)


@router.post("/{letter_id}/update")
def update_letter(letter_id: int, body: LetterUpdateIn, user: dict = Depends(current_user), conn=Depends(get_db)):
    return letters.update_letter(conn, user, letter_id, body.values, reason=body.reason)


@router.post("/{letter_id}/cancel")
def cancel_letter(letter_id: int, body: LetterCancelIn, user: dict = Depends(current_user), conn=Depends(get_db)):
    return letters.request_cancel(conn, user, letter_id, body.reason)


@router.post("/{letter_id}/packing-scan")
def packing_scan(letter_id: int, body: LetterPackingScanIn,
                 user: dict = Depends(require_roles("packing", "workshop")), conn=Depends(get_db)):
    return letters.packing_scan(conn, user, letter_id,
                                scan_letter_no=body.scan_letter_no,
                                scan_address_label=body.scan_address_label)


@router.post("/{letter_id}/packing-review")
def packing_review(letter_id: int, body: LetterPackingReviewIn,
                   user: dict = Depends(require_roles("packing", "workshop", "service")), conn=Depends(get_db)):
    return letters.complete_packing_review(conn, user, letter_id, decision=body.decision, note=body.note)
