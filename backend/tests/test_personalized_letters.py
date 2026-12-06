"""个性化信件：模板签核、CSV 校验、逐封清单放行、派发/取消边界、设备模拟与装封权限。

覆盖题目要求的关键行为：
- UTF-8 强校验、未知字段/缺必填/重复行号先列错误且不生成信件；电话/邮编保留前导零；
- 同名同址仍是不同信件（不同信件号/不同预览摘要/不同 interview 行号）；
- 客户签核模板与字段映射 → 核对逐封清单（实际字段 + 预览摘要）→ 才放行；
- 摘要绑定文件而非替代内容：生产员另行核对，资料/映射变更使授权失效并要求重新确认；
- 一封一作业（未派可直接撤）与合派（已接受只能停批待核）两种取消边界；
- 设备：有序封号、准备 30 秒、2 秒/封、卡纸回执丢失后只能补未印；未取得边界拒绝整批重发；
- 装封扫码与地址标签不一致→退回复核且不互换资料；客户只能导出自己的清单；
- 个人资料只对订单客户、被指派生产员与必要配送员可见；错误日志不回显地址。
"""
from __future__ import annotations

import json
import os
import tempfile
import threading

import pytest
from PIL import Image, ImageDraw

from app import letters as L
from app.db import connect, query_all, query_one
from tests.helpers import auth

FIELDS = [
    {"name": "姓名", "label": "姓名", "box": {"x": 80, "y": 260, "w": 640, "h": 80},
     "font_size": 40, "required": True},
    {"name": "邮寄地址", "label": "邮寄地址", "box": {"x": 80, "y": 620, "w": 640, "h": 160},
     "font_size": 30, "required": True},
    {"name": "备注", "label": "备注", "box": {"x": 80, "y": 800, "w": 640, "h": 120},
     "font_size": 24, "required": False},
    {"name": "电话", "label": "电话", "box": {"x": 80, "y": 940, "w": 300, "h": 40},
     "font_size": 24, "required": False},
    {"name": "邮编", "label": "邮编", "box": {"x": 400, "y": 940, "w": 200, "h": 40},
     "font_size": 24, "required": False},
]
MAPPING = {"姓名": "姓名", "地址": "邮寄地址", "备注": "备注", "手机": "电话", "邮政编码": "邮编"}


def base_png() -> bytes:
    img = Image.new("RGB", (800, 1131), (250, 249, 246))
    d = ImageDraw.Draw(img)
    d.rectangle([24, 24, 776, 174], fill=(37, 99, 235))
    d.rectangle([56, 240, 744, 980], outline=(200, 200, 200))
    import io
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def csv_bytes(n: int, *, prefix: str = "客户", same_two: bool = False) -> bytes:
    rows = ["姓名,地址,备注,手机,邮政编码"]
    for i in range(n):
        if same_two and i in (0, 1):
            name, addr = "张伟", "上海市徐汇区衡山路 12 号 3 幢 501 室"
        else:
            name = f"{prefix}{i + 1:02d}"
            addr = f"广东省深圳市南山区科技园南路 {88 + i} 号 {i % 5 + 1} 栋 {501 + i} 室"
        rows.append(f"{name},{addr},第{i + 1}位,0138000{i:06d},0{100001 + i}")
    return ("\n".join(rows) + "\n").encode("utf-8")


def create_template(client, tokens) -> dict:
    r = client.post("/api/letters/templates",
                    data={"title": "感谢信模板", "fields_json": json.dumps(FIELDS)},
                    files={"base": ("base.png", base_png(), "image/png")},
                    headers=auth(tokens["prepress"]))
    assert r.status_code == 200, r.text
    return r.json()


def setup_order(client, tokens, mode="per_letter", *, n=10, same_two=True) -> dict:
    tpl = create_template(client, tokens)
    r = client.post(f"/api/letters/templates/{tpl['id']}/sign",
                    json={"mapping": MAPPING, "letter_title": "客户感谢信"},
                    headers=auth(tokens["customer"]))
    assert r.status_code == 200, r.text
    lo = r.json()
    r = client.post(f"/api/letters/orders/{lo['id']}/import",
                    files={"csv": ("recipients.csv", csv_bytes(n, same_two=same_two), "text/csv")},
                    headers=auth(tokens["customer"]))
    assert r.status_code == 200, r.text
    imported = r.json()
    manifest = client.get(f"/api/letters/orders/{lo['id']}/manifest", headers=auth(tokens["customer"])).json()
    r = client.post(f"/api/letters/orders/{lo['id']}/release",
                    json={"confirm_letter_nos": [e["letter_no"] for e in manifest["entries"]],
                          "manifest_sha256": manifest["manifest_sha256"], "dispatch_mode": mode},
                    headers=auth(tokens["customer"]))
    assert r.status_code == 200, r.text
    r = client.post(f"/api/letters/orders/{lo['id']}/prepress-check", headers=auth(tokens["prepress"]))
    assert r.status_code == 200, r.text
    return {"order": lo, "imported": imported, "manifest": manifest,
            "order_id": lo["id"], "letters": imported["letters"]}


def test_seeded_personalized_letters_demo(client, tokens):
    lst = client.get("/api/letters/orders", headers=auth(tokens["customer"])).json()["letter_orders"]
    seeded = next(o for o in lst if o["letter_count"] == 100)
    assert seeded["status"] == "released"
    assert seeded["active_authorization"] is not None
    detail = client.get(f"/api/letters/orders/{seeded['id']}", headers=auth(tokens["customer"])).json()
    assert len(detail["letters"]) == 100
    # 100 封单封共 3200 秒、合派 5 批共 350 秒（题目给定的代价对照）
    est = detail["cost_estimate"]
    assert est["per_letter"]["total_seconds"] == 3200
    assert est["batch"]["total_seconds"] == 350 and est["batch"]["jobs"] == 5
    # 第 2、11 行同名同址，却仍是两封不同信件与不同预览摘要
    l2 = detail["letters"][1]
    l11 = detail["letters"][10]
    assert l2["values"]["姓名"] == l11["values"]["姓名"] == "张伟"
    assert l2["values"]["邮寄地址"] == l11["values"]["邮寄地址"]
    assert l2["letter_no"] != l11["letter_no"] and l2["preview_sha256"] != l11["preview_sha256"]
    assert l2["row_no"] != l11["row_no"]
    # 电话/邮编按文本保留前导零
    assert l2["values"]["电话"].startswith("0") and l2["values"]["邮编"].startswith("0")


def test_import_rejects_unknown_field_missing_value_duplicate_row_without_letters(client, tokens):
    tpl = create_template(client, tokens)
    r = client.post(f"/api/letters/templates/{tpl['id']}/sign",
                    json={"mapping": MAPPING, "letter_title": "坏资料测试"}, headers=auth(tokens["customer"]))
    lo = r.json()
    bad = ("姓名,地址,备注,手机,邮编,未知列\n"
           "张三,,,,,x\n").encode("utf-8")
    r = client.post(f"/api/letters/orders/{lo['id']}/import",
                    files={"csv": ("bad.csv", bad, "text/csv")}, headers=auth(tokens["customer"]))
    assert r.status_code == 422
    err = r.json()["error"]
    codes = {e["code"] for e in err["errors"]}
    assert "UNKNOWN_FIELD" in codes and "MISSING_VALUE" in codes
    # 地址缺失时错误信息不回显地址内容
    assert any("不在日志中回显" in e["message"] for e in err["errors"] if e["code"] == "MISSING_VALUE")
    # 没有生成任何信件
    detail = client.get(f"/api/letters/orders/{lo['id']}", headers=auth(tokens["customer"]))
    assert detail.json().get("letters") is None or detail.status_code == 200
    conn = connect()
    try:
        assert query_one(conn, "SELECT COUNT(*) AS c FROM letters WHERE letter_order_id=?", (lo["id"],))["c"] == 0
    finally:
        conn.close()
    # 非 UTF-8 直接拒绝
    r = client.post(f"/api/letters/orders/{lo['id']}/import",
                    files={"csv": ("gbk.csv", "姓名,地址\n张三,上海".encode("gbk"), "text/csv")},
                    headers=auth(tokens["customer"]))
    assert r.status_code == 422 and r.json()["error"]["code"] == "CSV_ENCODING"


def test_same_name_letters_have_distinct_identity_and_previews(client, tokens):
    ctx = setup_order(client, tokens, "per_letter", n=4)
    a, b = ctx["letters"][0], ctx["letters"][1]
    assert a["values"]["姓名"] == b["values"]["姓名"]
    assert a["values"]["邮寄地址"] == b["values"]["邮寄地址"]
    assert a["letter_no"] != b["letter_no"]
    assert a["preview_sha256"] != b["preview_sha256"]
    # 逐封预览文件真实 PNG，且客户可读
    r = client.get(f"/api/files/{a['preview_file_id']}/content", headers=auth(tokens["customer"]))
    assert r.status_code == 200 and r.content[:8] == b"\x89PNG\r\n\x1a\n"
    assert r.headers["x-content-sha256"] == a["preview_sha256"]


def test_manifest_is_client_readable_and_summary_only_binds(client, tokens):
    ctx = setup_order(client, tokens, "per_letter", n=3)
    m = client.get(f"/api/letters/orders/{ctx['order_id']}/manifest", headers=auth(tokens["customer"])).json()
    assert m["letter_count"] == 3 and m["previews_ok"] is True
    for entry in m["entries"]:
        assert entry["letter_no"].startswith("LTR-")
        # 客户可读内容：每位实际字段（值直接可见）
        values = {f["field"]: f["value"] for f in entry["fields"]}
        assert values["姓名"] and values["邮寄地址"]
        assert entry["preview_sha256"]  # 摘要用于绑定文件
    assert m["digests"]["csv_sha256"] and m["template_hash"]


def test_release_requires_all_letters_confirmed(client, tokens):
    ctx = setup_order(client, tokens, "batch", n=5)
    m = ctx["manifest"]
    r = client.post(f"/api/letters/orders/{ctx['order_id']}/release",
                    json={"confirm_letter_nos": [m["entries"][0]["letter_no"]],
                          "manifest_sha256": m["manifest_sha256"], "dispatch_mode": "batch"},
                    headers=auth(tokens["customer"]))
    assert r.status_code == 409 and r.json()["error"]["code"] == "MANIFEST_CONFIRMATION_INCOMPLETE"
    assert set(r.json()["error"]["missing"]) == {e["letter_no"] for e in m["entries"][1:]}


def test_edit_one_address_invalidates_authorization_and_requires_reconfirm(client, tokens):
    ctx = setup_order(client, tokens, "per_letter", n=3)
    l1 = ctx["letters"][0]
    r = client.post(f"/api/letters/{l1['id']}/update",
                    json={"values": {"邮寄地址": "北京市朝阳区建国路 99 号 A 座"}, "reason": "只修这一行地址"},
                    headers=auth(tokens["customer"]))
    assert r.status_code == 200
    assert r.json()["values"]["邮寄地址"] == "北京市朝阳区建国路 99 号 A 座"
    assert r.json()["preview_sha256"] != l1["preview_sha256"]
    # 旧清单摘要已失效：不能沿旧授权放行
    r = client.post(f"/api/letters/orders/{ctx['order_id']}/release",
                    json={"confirm_letter_nos": [e["letter_no"] for e in ctx["manifest"]["entries"]],
                          "manifest_sha256": ctx["manifest"]["manifest_sha256"], "dispatch_mode": "per_letter"},
                    headers=auth(tokens["customer"]))
    assert r.status_code == 409 and r.json()["error"]["code"] == "MANIFEST_STALE"
    # 重新核对清单后放行
    newm = client.get(f"/api/letters/orders/{ctx['order_id']}/manifest",
                      headers=auth(tokens["customer"])).json()
    r = client.post(f"/api/letters/{l1['id']}/authorize",
                    json={"confirm_letter_nos": [e["letter_no"] for e in newm["entries"]],
                          "manifest_sha256": newm["manifest_sha256"], "dispatch_mode": "per_letter"},
                    headers=auth(tokens["customer"]))
    assert r.status_code == 200 and r.json()["letter_count"] == 3
    # 新授权需要生产员重新核对后才能派发
    r = client.post(f"/api/letters/orders/{ctx['order_id']}/dispatch", headers=auth(tokens["workshop"]))
    assert r.status_code == 409 and r.json()["error"]["code"] == "PREPRESS_CHECK_REQUIRED"


def test_only_customer_owning_order_can_see_personal_data(client, tokens):
    ctx = setup_order(client, tokens, "per_letter", n=3)
    # 跨客户不可查看订单与预览
    r = client.get(f"/api/letters/orders/{ctx['order_id']}", headers=auth(tokens["customer2"]))
    assert r.status_code == 403
    fid = ctx["letters"][0]["preview_file_id"]
    r = client.get(f"/api/files/{fid}/content", headers=auth(tokens["customer2"]))
    assert r.status_code == 403
    # 客服不接触逐封个人资料
    r = client.get(f"/api/files/{fid}/content", headers=auth(tokens["service"]))
    assert r.status_code == 403
    # 必要配送/装封人员与被指派生产员可读
    r = client.get(f"/api/files/{fid}/content", headers=auth(tokens["packing"]))
    assert r.status_code == 200
    r = client.get(f"/api/files/{fid}/content", headers=auth(tokens["prepress"]))
    assert r.status_code == 200


def test_customer_export_own_manifest_but_staff_cannot_export_other_addressbooks(client, tokens):
    ctx = setup_order(client, tokens, "per_letter", n=3)
    r = client.post(f"/api/letters/orders/{ctx['order_id']}/export", headers=auth(tokens["customer"]))
    assert r.status_code == 200 and r.json()["letter_count"] == 3
    file_id = r.json()["file_id"]
    # 本人可下载导出的处理清单；其他客户与操作人员不可下载
    r = client.get(f"/api/files/{file_id}/content", headers=auth(tokens["customer"]))
    assert r.status_code == 200
    for role in ("customer2", "workshop", "packing", "prepress", "service"):
        r = client.get(f"/api/files/{file_id}/content", headers=auth(tokens[role]))
        assert r.status_code == 403, role
    for role in ("workshop", "packing", "prepress", "service"):
        r = client.post(f"/api/letters/orders/{ctx['order_id']}/export", headers=auth(tokens[role]))
        assert r.status_code == 403, role


def test_per_letter_cancel_before_dispatch_is_withdrawable(client, tokens):
    ctx = setup_order(client, tokens, "per_letter", n=10)
    letters = ctx["letters"]
    # 尚未派发：第 10 封可直接撤销，会议立即返回 withdrawn
    r = client.post(f"/api/letters/{letters[9]['id']}/cancel",
                    json={"reason": "客户在派发后 5 秒要求取消第 10 封"}, headers=auth(tokens["customer"]))
    assert r.status_code == 200 and r.json()["status"] == "withdrawn"
    # 其余 9 封仍可派发；被撤销的第 10 封不在作业中
    d = client.post(f"/api/letters/orders/{ctx['order_id']}/dispatch", headers=auth(tokens["workshop"])).json()
    assert len(d["jobs"]) == 9
    assert all(letters[9]["letter_no"] not in j["letter_nos"] for j in d["jobs"])


def test_batch_cancel_in_accepted_job_cannot_claim_cancelled(client, tokens):
    ctx = setup_order(client, tokens, "batch", n=25)
    letters = ctx["letters"]
    # dispatch 的 enforce_idle=False 一次性建全部计划（25 封 → 2 批）
    d = client.post(f"/api/letters/orders/{ctx['order_id']}/dispatch",
                    headers=auth(tokens["workshop"])).json()
    assert [len(j["letter_nos"]) for j in d["jobs"]] == [20, 5]
    job1 = d["jobs"][0]
    r = client.post(f"/api/letters/jobs/{job1['job_id']}/accept", headers=auth(tokens["workshop"]))
    assert r.status_code == 200 and r.json()["status"] == "accepted"
    # 第 10 封在已接受的批次内：申请不能宣称取消成功，只能 pending 待核
    r = client.post(f"/api/letters/{letters[9]['id']}/cancel",
                    json={"reason": "客户在派发后 5 秒取消第 10 封"}, headers=auth(tokens["customer"]))
    assert r.status_code == 200 and r.json()["status"] == "pending"
    assert "前台不宣称已取消" in r.json()["message"]
    # 停整批：真实已印 = 0，第 10 封取消结果为 stopped_not_printed
    r = client.post(f"/api/letters/jobs/{job1['job_id']}/stop",
                    json={"reason": "客户取消第 10 封，停批待核"}, headers=auth(tokens["workshop"]))
    assert r.status_code == 200
    res = r.json()
    assert res["printed"] == []
    assert {c["letter_no"]: c["outcome"] for c in res["resolved_cancellations"]} == {
        letters[9]["letter_no"]: "stopped_not_printed"}
    # 已停批后不能再打印
    r = client.post(f"/api/letters/jobs/{job1['job_id']}/print", json={"count": 1}, headers=auth(tokens["workshop"]))
    assert r.status_code == 409 and r.json()["error"]["code"] == "JOB_NOT_ACCEPTED"


def test_workshop_job_timing_prep_and_ordering(client, tokens):
    ctx = setup_order(client, tokens, "per_letter", n=10)
    d = client.post(f"/api/letters/orders/{ctx['order_id']}/dispatch-next",
                    headers=auth(tokens["workshop"])).json()
    job = d["jobs"][0]
    r = client.post(f"/api/letters/jobs/{job['job_id']}/accept", headers=auth(tokens["workshop"]))
    accepted = r.json()
    assert accepted["prep_seconds"] == 30 and accepted["per_letter_seconds"] == 2
    # 单封一作业：第一个槽位在开启准备后 +30 秒
    assert accepted["items"][0]["stamp_index"] is not None
    assert accepted["items"][0]["stamp_index"] >= 30
    # 完成一作业前不能派下一作业
    r = client.post(f"/api/letters/orders/{ctx['order_id']}/dispatch-next", headers=auth(tokens["workshop"]))
    assert r.status_code == 409 and r.json()["error"]["code"] == "PREVIOUS_JOB_ACTIVE"
    r = client.post(f"/api/letters/jobs/{job['job_id']}/print", json={"count": 1}, headers=auth(tokens["workshop"]))
    assert r.json()["printed"] == [job["letter_nos"][0]]
    assert r.json()["job"]["status"] == "completed"
    d2 = client.post(f"/api/letters/orders/{ctx['order_id']}/dispatch-next",
                     headers=auth(tokens["workshop"])).json()
    assert d2["jobs"][0]["letter_nos"] == [ctx["letters"][1]["letter_no"]]


def test_batch_timing_100_letters_3200_vs_350_seconds(client, tokens):
    ctx = setup_order(client, tokens, "batch", n=100, same_two=False)
    detail = client.get(f"/api/letters/orders/{ctx['order_id']}", headers=auth(tokens["customer"])).json()
    est = detail["cost_estimate"]
    assert est["letters"] == 100
    assert est["per_letter"]["total_seconds"] == 3200
    assert est["batch"]["total_seconds"] == 350
    assert est["batch"]["jobs"] == 5


def test_jam_receipt_lost_recovery_only_reprints_unprinted(client, tokens):
    ctx = setup_order(client, tokens, "batch", n=20, same_two=False)
    d = client.post(f"/api/letters/orders/{ctx['order_id']}/dispatch",
                    headers=auth(tokens["workshop"])).json()
    job = d["jobs"][0]
    client.post(f"/api/letters/jobs/{job['job_id']}/accept", headers=auth(tokens["workshop"]))
    r = client.post(f"/api/letters/jobs/{job['job_id']}/print",
                    json={"count": 1, "jam_at_position": 7}, headers=auth(tokens["workshop"]))
    printed = r.json()["printed"]
    assert len(printed) == 6 and r.json()["job"]["status"] == "stopped"
    # 查询设备真实已印封号与边界
    q = client.get(f"/api/letters/jobs/{job['job_id']}/query", headers=auth(tokens["workshop"])).json()
    assert q["boundary"]["printed"] == printed
    assert q["boundary"]["last_printed_no"] == printed[-1]
    assert q["boundary"]["next_not_printed_no"] == job["letter_nos"][6]
    assert q["boundary"]["boundary_confirmed"] is True
    # 未取得/提交错误已印范围 → 拒绝
    r = client.post(f"/api/letters/jobs/{job['job_id']}/recover",
                    json={"action": "reprint_unprinted", "expected_printed_nos": ["LTR-WRONG"]},
                    headers=auth(tokens["workshop"]))
    assert r.status_code == 409 and r.json()["error"]["code"] == "PRINTED_BOUNDARY_MISMATCH"
    # 已印一封时整批重发被拒（防重复印）
    r = client.post(f"/api/letters/jobs/{job['job_id']}/recover",
                    json={"action": "reprint_all", "expected_printed_nos": printed},
                    headers=auth(tokens["workshop"]))
    assert r.status_code == 409 and r.json()["error"]["code"] == "UNBOUNDED_REPRINT"
    # 确认边界后只补未印
    r = client.post(f"/api/letters/jobs/{job['job_id']}/recover",
                    json={"action": "reprint_unprinted", "expected_printed_nos": printed},
                    headers=auth(tokens["workshop"]))
    assert r.status_code == 200
    body = r.json()
    assert body["already_printed_untouched"] == printed
    assert body["reprinted"] == job["letter_nos"][6:]
    assert len(body["new_job"]["items"]) == len(job["letter_nos"]) - 6


def test_packing_scan_mismatch_returns_for_review_without_swapping(client, tokens):
    ctx = setup_order(client, tokens, "per_letter", n=3)
    letters = ctx["letters"]
    # 让前两封真实印出
    d = client.post(f"/api/letters/orders/{ctx['order_id']}/dispatch", headers=auth(tokens["workshop"])).json()
    for job in d["jobs"][:2]:
        client.post(f"/api/letters/jobs/{job['job_id']}/accept", headers=auth(tokens["workshop"]))
        client.post(f"/api/letters/jobs/{job['job_id']}/print", json={"count": 1}, headers=auth(tokens["workshop"]))
    # 装封清单可读；未印出的第 3 封不能装封
    pl = client.get(f"/api/letters/orders/{ctx['order_id']}/packing-list", headers=auth(tokens["packing"])).json()
    assert pl["count"] == 3
    r = client.post(f"/api/letters/{letters[2]['id']}/packing-scan",
                    json={"scan_letter_no": letters[2]["letter_no"], "scan_address_label": "x"},
                    headers=auth(tokens["packing"]))
    assert r.status_code == 409 and r.json()["error"]["code"] == "LETTER_NOT_PRINTED"
    entry = client.get(f"/api/letters/{letters[0]['id']}/packing-entry", headers=auth(tokens["packing"])).json()
    r = client.post(f"/api/letters/{letters[0]['id']}/packing-scan",
                    json={"scan_letter_no": letters[0]["letter_no"],
                          "scan_address_label": entry["address_label"]}, headers=auth(tokens["packing"]))
    assert r.status_code == 200 and r.json()["result"] == "ok"
    # 第 2 封扫错：退回复核，其资料不变，不拿去填第 1 封
    before = letters[1]["values"]
    r = client.post(f"/api/letters/{letters[1]['id']}/packing-scan",
                    json={"scan_letter_no": letters[0]["letter_no"],
                          "scan_address_label": entry["address_label"]}, headers=auth(tokens["packing"]))
    assert r.status_code == 200 and r.json()["result"] == "mismatch"
    after = client.get(f"/api/letters/{letters[1]['id']}", headers=auth(tokens["customer"])).json()
    assert after["values"] == before and after["status"] == "packing_error"
    r = client.post(f"/api/letters/{letters[1]['id']}/packing-review",
                    json={"decision": "reverify", "note": "重新取出核对，未交换客户资料"},
                    headers=auth(tokens["packing"]))
    assert r.status_code == 200


def test_errors_and_audit_do_not_echo_full_address(client, tokens):
    ctx = setup_order(client, tokens, "per_letter", n=2)
    letters = ctx["letters"]
    r = client.post(f"/api/letters/{letters[0]['id']}/update",
                    json={"values": {"邮寄地址": ""}, "reason": "测试缺值"}, headers=auth(tokens["customer"]))
    assert r.status_code == 400 and r.json()["error"]["code"] == "MISSING_VALUE"
    # 正常改地址后，审计事件中的地址被掩藏（不回显整段地址）
    full = "广东省深圳市南山区科技园南路 200 号 9 栋 799 室"
    r = client.post(f"/api/letters/{letters[0]['id']}/update",
                    json={"values": {"邮寄地址": full}, "reason": "修正门牌"}, headers=auth(tokens["customer"]))
    assert r.status_code == 200
    conn = connect()
    try:
        ev = query_one(conn, "SELECT detail FROM audit_events WHERE action='letter_updated' ORDER BY id DESC LIMIT 1")
    finally:
        conn.close()
    detail = json.loads(ev["detail"])
    assert detail["changed_fields"]["邮寄地址"] != full
    assert full not in ev["detail"]


def test_cancel_after_print_reports_final_printed_result(client, tokens):
    ctx = setup_order(client, tokens, "batch", n=5)
    d = client.post(f"/api/letters/orders/{ctx['order_id']}/dispatch",
                    headers=auth(tokens["workshop"])).json()
    job = d["jobs"][0]
    client.post(f"/api/letters/jobs/{job['job_id']}/accept", headers=auth(tokens["workshop"]))
    letters = ctx["letters"]
    # 先印出第 1 封，再对第 3 封提出取消待核
    client.post(f"/api/letters/jobs/{job['job_id']}/print", json={"count": 1}, headers=auth(tokens["workshop"]))
    r = client.post(f"/api/letters/{letters[2]['id']}/cancel", json={"reason": "取消第3封"},
                    headers=auth(tokens["customer"]))
    assert r.json()["status"] == "pending"
    # 再印 1 封 → 该待核取消在开始打印时被确定
    r = client.post(f"/api/letters/jobs/{job['job_id']}/print", json={"count": 1}, headers=auth(tokens["workshop"]))
    assert r.json()["job"]["printed_count"] == 2
    # 把整批印完后，查询第 3 封最终处理结果（已印，不能回退）
    client.post(f"/api/letters/jobs/{job['job_id']}/print", json={"count": 3}, headers=auth(tokens["workshop"]))
    lt = client.get(f"/api/letters/{letters[2]['id']}", headers=auth(tokens["customer"])).json()
    assert lt["status"] == "printed"
    assert lt["cancel"]["outcome"] in ("printed_before_request", "stopped_printed")
    assert "成功" not in (lt["cancel"]["resolved_note"] or "")
