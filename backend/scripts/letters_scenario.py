"""个性化信件端到端场景脚本（对运行中的服务发真实 HTTP 请求）。

演示并断言题目要求的关键边界：
  L1 100 封不故障时：单封共 3200 秒、合派五批共 350 秒（从订单详情实时计算）
  L2 同名同址仍是不同信件：不同信件号 / 不同行号 / 不同预览摘要
  L3 从 0 派发且客户在 5 秒要求取消第 10 封：
      一封一作业 → 该封尚未派发，可直接撤销（withdrawn）
      合派     → 首批已被设备接受，必须停批待核；停机后按真实已印范围给最终结果
  L4 设备模拟卡在第 7 封后回执丢失：查询真实已印封号；未取得明确边界不得整批重发；
      只能补印未印封号，已印封号绝不重发
  P2 个人资料权限：客户本人/被指派生产员/装封可读，跨客户与客服 403；操作人员不能导出通讯录
  L5 只修一行地址 → 旧清单摘要失效 → 重新逐封确认生成新授权 → 生产员必须重新核对

用法：
  先启动服务：cd backend && .venv/bin/uvicorn app.main:app --port 8000
  再运行：     .venv/bin/python scripts/letters_scenario.py [base_url]
产物：data/letters-scenario.json
"""
from __future__ import annotations

import io
import json
import os
import sys
from datetime import datetime
from pathlib import Path

from PIL import Image, ImageDraw

import httpx

BACKEND_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BACKEND_DIR))

from app import config  # noqa: E402

BASE_URL = sys.argv[1] if len(sys.argv) > 1 else os.getenv("PRINT_BASE_URL", "http://127.0.0.1:8000")
TIMELINE: list[dict] = []
ASSERTIONS: list[dict] = []

ACCOUNTS = {
    "customer": "demo1234", "customer2": "demo1234", "prepress": "demo1234",
    "service": "demo1234", "workshop": "demo1234", "workshop2": "demo1234", "packing": "demo1234",
}


def log(scenario: str, step: str, actor: str, action: str, *, code: int | None = None,
        note: str = "", payload: dict | None = None) -> None:
    entry = {"scenario": scenario, "step": step, "actor": actor, "action": action, "http_code": code,
             "note": note, "recorded_at": datetime.now().isoformat(timespec="milliseconds")}
    if payload is not None:
        entry["payload"] = payload
    TIMELINE.append(entry)
    print(f"  {scenario}/{step} {actor} {action} -> {code} {note}")


def check(name: str, ok: bool, detail: str = "") -> bool:
    ASSERTIONS.append({"name": name, "ok": bool(ok), "detail": detail})
    print(f"  {'PASS' if ok else 'FAIL'}  {name}  {detail}")
    return ok


class Client:
    def __init__(self) -> None:
        self.http = httpx.Client(base_url=BASE_URL, timeout=30.0)
        self.tokens: dict[str, str] = {}

    def login(self, username: str) -> None:
        r = self.http.post("/api/auth/login", json={"username": username, "password": ACCOUNTS[username]})
        r.raise_for_status()
        self.tokens[username] = r.json()["token"]

    def h(self, username: str) -> dict:
        return {"Authorization": f"Bearer {self.tokens[username]}"}

    def seeded_order(self) -> dict:
        orders = self.http.get("/api/letters/orders", headers=self.h("customer")).json()["letter_orders"]
        return next(o for o in orders if o["letter_count"] >= 100)

    def detail(self, lo_id: int, username: str = "customer") -> dict:
        return self.http.get(f"/api/letters/orders/{lo_id}", headers=self.h(username)).json()


def ensure_prepress_checked(cli: Client, lo_id: int) -> None:
    r = cli.http.post(f"/api/letters/orders/{lo_id}/prepress-check", headers=cli.h("prepress"))
    r.raise_for_status()


TEMPLATE_FIELDS = [
    {"name": "姓名", "label": "姓名", "box": {"x": 90, "y": 300, "w": 620, "h": 84}, "font_size": 40, "required": True},
    {"name": "邮寄地址", "label": "邮寄地址", "box": {"x": 90, "y": 610, "w": 620, "h": 170}, "font_size": 30, "required": True},
    {"name": "备注", "label": "备注", "box": {"x": 90, "y": 820, "w": 620, "h": 110}, "font_size": 24, "required": False},
    {"name": "电话", "label": "电话", "box": {"x": 90, "y": 960, "w": 300, "h": 40}, "font_size": 24, "required": False},
    {"name": "邮编", "label": "邮编", "box": {"x": 420, "y": 960, "w": 220, "h": 40}, "font_size": 24, "required": False},
]
MAPPING = {"姓名": "姓名", "地址": "邮寄地址", "备注": "备注", "手机": "电话", "邮政编码": "邮编"}


def _base_png() -> bytes:
    img = Image.new("RGB", (800, 1131), (250, 249, 246))
    d = ImageDraw.Draw(img)
    d.rectangle([24, 24, 776, 174], fill=(37, 99, 235))
    d.rectangle([56, 240, 744, 980], outline=(200, 200, 200))
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def create_fresh_order(cli: Client, n: int, mode: str) -> dict:
    """通过真实 HTTP 建一张全新的信件订单（模板上传→签核→导入→核对放行→生产核对）。"""
    r = cli.http.post("/api/letters/templates", headers=cli.h("prepress"),
                      data={"title": "场景模板", "fields_json": json.dumps(TEMPLATE_FIELDS)},
                      files={"base": ("base.png", _base_png(), "image/png")})
    r.raise_for_status()
    tpl = r.json()
    r = cli.http.post(f"/api/letters/templates/{tpl['id']}/sign", headers=cli.h("customer"),
                      json={"mapping": MAPPING, "letter_title": f"场景信件订单{n}封"})
    r.raise_for_status()
    lo = r.json()
    rows = ["姓名,地址,备注,手机,邮政编码"]
    for i in range(n):
        if i in (0, 1):
            name, addr = "张伟", "上海市徐汇区衡山路 12 号 3 幢 501 室"
        else:
            name, addr = f"客户{i + 1:02d}", f"广东省深圳市南山区科技园南路 {88 + i} 号 {i % 5 + 1} 栋 {501 + i} 室"
        rows.append(f"{name},{addr},第{i + 1}位,0138000{i:06d},0{100001 + i}")
    r = cli.http.post(f"/api/letters/orders/{lo['id']}/import", headers=cli.h("customer"),
                      files={"csv": ("recipients.csv", ("\n".join(rows) + "\n").encode("utf-8"), "text/csv")})
    r.raise_for_status()
    letters = r.json()["letters"]
    manifest = cli.http.get(f"/api/letters/orders/{lo['id']}/manifest", headers=cli.h("customer")).json()
    r = cli.http.post(f"/api/letters/orders/{lo['id']}/release", headers=cli.h("customer"),
                      json={"confirm_letter_nos": [e["letter_no"] for e in manifest["entries"]],
                            "manifest_sha256": manifest["manifest_sha256"], "dispatch_mode": mode})
    r.raise_for_status()
    ensure_prepress_checked(cli, lo["id"])
    return {"order_id": lo["id"], "letters": letters, "manifest": manifest}


def scenario_l5_edit_and_reconfirm(cli: Client) -> None:
    print("\n=== L5 只修一行地址 → 旧授权失效 → 重新核对受影响清单 ===")
    fresh = create_fresh_order(cli, 10, "per_letter")
    lo = fresh["order_id"]
    letters = fresh["letters"]
    manifest = fresh["manifest"]
    target = letters[3]
    r = cli.http.post(f"/api/letters/{target['id']}/update", headers=cli.h("customer"),
                      json={"values": {"邮寄地址": "北京市朝阳区建国路 99 号 A 座"}, "reason": "只修正第 4 行地址"})
    log("L5", "只修一行地址", "customer", "update_one_address", code=r.status_code,
        note=f"new_preview_sha={r.json().get('preview_sha256', '')[:10]}")
    check("L5 只改一行不产生新信件号", r.json()["letter_no"] == target["letter_no"])
    r = cli.http.post(f"/api/letters/orders/{lo}/release", headers=cli.h("customer"),
                      json={"confirm_letter_nos": [e["letter_no"] for e in manifest["entries"]],
                            "manifest_sha256": manifest["manifest_sha256"], "dispatch_mode": "per_letter"})
    log("L5", "用旧清单摘要放行", "customer", "release_stale", code=r.status_code,
        note=r.json().get("error", {}).get("code", ""))
    check("L5 旧授权/旧清单摘要放行被拒 MANIFEST_STALE", r.status_code == 409 and r.json()["error"]["code"] == "MANIFEST_STALE")
    newm = cli.http.get(f"/api/letters/orders/{lo}/manifest", headers=cli.h("customer")).json()
    check("L5 重新生成清单后摘要变化", newm["manifest_sha256"] != manifest["manifest_sha256"])
    check("L5 受影响清单包含原信件号", target["letter_no"] in [e["letter_no"] for e in newm["entries"]])
    r = cli.http.post(f"/api/letters/{target['id']}/authorize", headers=cli.h("customer"),
                      json={"confirm_letter_nos": [e["letter_no"] for e in newm["entries"]],
                            "manifest_sha256": newm["manifest_sha256"], "dispatch_mode": "per_letter"})
    log("L5", "逐封重新确认后放行", "customer", "authorize", code=r.status_code,
        note=f"letters={r.json().get('letter_count')}")
    check("L5 重新确认后生成新授权", r.status_code == 200 and r.json()["letter_count"] == 10)
    r = cli.http.post(f"/api/letters/orders/{lo}/dispatch", headers=cli.h("workshop"))
    log("L5", "未重新生产核对即派发", "workshop", "dispatch_without_check", code=r.status_code,
        note=r.json().get("error", {}).get("code", ""))
    check("L5 新授权要求生产员重新核对", r.status_code == 409 and r.json()["error"]["code"] == "PREPRESS_CHECK_REQUIRED")


def scenario_l1(cli: Client) -> dict:
    print("\n=== L1 100 封的吞吐代价对照 ===")
    lo = cli.seeded_order()
    d = cli.detail(lo["id"])
    est = d["cost_estimate"]
    log("L1", "读取100封订单", "customer", "load_cost_estimate", code=200,
        note=f"per_letter={est['per_letter']['total_seconds']}s batch={est['batch']['total_seconds']}s")
    check("L1 100 封一封一作业共 3200 秒", est["per_letter"]["total_seconds"] == 3200, str(est["per_letter"]))
    check("L1 100 封合派五批共 350 秒", est["batch"]["total_seconds"] == 350 and est["batch"]["jobs"] == 5, str(est["batch"]))
    return {"order_id": lo["id"], "letters": d["letters"]}


def scenario_l2(cli: Client, letters: list[dict]) -> None:
    print("\n=== L2 同名同址仍是不同信件 ===")
    same = [x for x in letters if x["values"].get("姓名") == "张伟"]
    check("L2 种子里存在两条同名同址", len(same) >= 2, str([(x["letter_no"], x["row_no"]) for x in same[:2]]))
    a, b = same[0], same[1]
    check("L2 同名同址仍是不同信件号", a["letter_no"] != b["letter_no"], f"{a['letter_no']} vs {b['letter_no']}")
    check("L2 同名同址预览摘要不同", a["preview_sha256"] != b["preview_sha256"])
    check("L2 同名同址行号不同", a["row_no"] != b["row_no"])
    check("L2 电话/邮编保留前导零", a["values"]["电话"].startswith("0") and a["values"]["邮编"].startswith("0"),
          f"{a['values']['电话']} / {a['values']['邮编']}")


def run_per_letter_cancel(cli: Client) -> dict:
    print("\n=== L3A 一封一作业：未派第 10 封可直接撤销 ===")
    fresh = create_fresh_order(cli, 100, "per_letter")
    lo = {"id": fresh["order_id"]}
    letters = fresh["letters"]
    log("L3A", "客户签核/导入/核对放行（一封一作业）", "customer", "prepare_order", code=200)
    # 从 0 派发（全部计划）
    r = cli.http.post(f"/api/letters/orders/{lo['id']}/dispatch", headers=cli.h("workshop"))
    jobs = r.json()["jobs"]
    log("L3A", "车间派发全部计划", "workshop", "dispatch", code=r.status_code, payload={"jobs": len(jobs)})
    # 客户在派发后立即（代表 5 秒内）请求取消第 10 封
    target = letters[9]
    r = cli.http.post(f"/api/letters/{target['id']}/cancel", headers=cli.h("customer"),
                      json={"reason": "客户在派发后 5 秒要求取消第 10 封"})
    body = r.json()
    log("L3A", "取消第10封", "customer", "cancel_letter_10", code=r.status_code, note=body.get("status", ""))
    check("L3A 一封一作业：未派第 10 封直接撤销 withdrawn", r.status_code == 200 and body["status"] == "withdrawn",
          body.get("message", ""))
    # 其余 99 作业仍在，可被设备接受
    remain = [j for j in jobs if target["letter_no"] not in j["letter_nos"]]
    check("L3A 其余 99 作业未受影响", len(remain) == 99, f"jobs={len(remain)}")
    return {"order_id": lo["id"], "withdrawn": body["status"]}


def run_batch_cancel(cli: Client) -> dict:
    print("\n=== L3B 合派：首批已接受，取消第 10 封须停批待核 ===")
    fresh = create_fresh_order(cli, 100, "batch")
    lo = {"id": fresh["order_id"]}
    letters = fresh["letters"]
    log("L3B", "客户签核/导入/核对放行（合派）", "customer", "prepare_order", code=200)
    r = cli.http.post(f"/api/letters/orders/{lo['id']}/dispatch", headers=cli.h("workshop"))
    jobs = r.json()["jobs"]
    log("L3B", "车间派发 5 批", "workshop", "dispatch", code=r.status_code,
        payload={"batches": [len(j["letter_nos"]) for j in jobs]})
    check("L3B 合派每批最多 20 封（100 封 → 5 批）", [len(j["letter_nos"]) for j in jobs] == [20, 20, 20, 20, 20],
          str([len(j["letter_nos"]) for j in jobs]))
    # 设备接受首批
    r = cli.http.post(f"/api/letters/jobs/{jobs[0]['job_id']}/accept", headers=cli.h("workshop"))
    acc = r.json()
    log("L3B", "设备接受首批", "workshop", "accept_batch", code=r.status_code,
        note=f"prep={acc['prep_seconds']}s, first_stamp={acc['items'][0]['stamp_index']}, last_stamp={acc['items'][-1]['stamp_index']}")
    check("L3B 整作业接受开启 30 秒准备", acc["prep_seconds"] == 30)
    check("L3B 作业内 2 秒/封（20 封跨度 38 秒 = 19×2）",
          acc["items"][-1]["stamp_index"] - acc["items"][0]["stamp_index"] == 38,
          f"{acc['items'][-1]['stamp_index'] - acc['items'][0]['stamp_index']}s")
    # 先印出 3 封，再请求取消第 10 封（仍在已接受的首批内）
    cli.http.post(f"/api/letters/jobs/{jobs[0]['job_id']}/print", headers=cli.h("workshop"), json={"count": 3})
    target = letters[9]
    r = cli.http.post(f"/api/letters/{target['id']}/cancel", headers=cli.h("customer"),
                      json={"reason": "客户在派发后 5 秒要求取消第 10 封"})
    body = r.json()
    log("L3B", "取消第10封（首批已接受）", "customer", "cancel_letter_10", code=r.status_code, note=body.get("status", ""))
    check("L3B 已派不能宣称取消成功：返回 pending 待核", r.status_code == 200 and body["status"] == "pending")
    check("L3B 前台提示须停批待核", "停" in body.get("message", "") or "待核" in body.get("message", ""))
    # 停整批并按真实已印范围给最终结果
    r = cli.http.post(f"/api/letters/jobs/{jobs[0]['job_id']}/stop", headers=cli.h("workshop"),
                      json={"reason": "客户取消第10封，停批核对已印范围"})
    stopped = r.json()
    log("L3B", "停整批并核对", "workshop", "stop_batch", code=r.status_code,
        note=f"printed={len(stopped['printed'])}")
    check("L3B 停机后真实已印 3 封", len(stopped["printed"]) == 3, str(stopped["printed"]))
    outcomes = {c["letter_no"]: c["outcome"] for c in stopped["resolved_cancellations"]}
    check("L3B 第 10 封取消最终结果=停机未印", outcomes.get(target["letter_no"]) == "stopped_not_printed", str(outcomes))
    # 试图在停止后再印被拒
    r = cli.http.post(f"/api/letters/jobs/{jobs[0]['job_id']}/print", headers=cli.h("workshop"), json={"count": 1})
    log("L3B", "停机后试图继续印", "workshop", "print_after_stop", code=r.status_code)
    check("L3B 停机后设备不再继续印", r.status_code == 409)
    return {"order_id": lo["id"], "outcome": outcomes.get(target["letter_no"])}


def run_jam_recovery(cli: Client) -> dict:
    print("\n=== L4 卡在第 7 封后回执丢失：查已印边界再补印 ===")
    fresh = create_fresh_order(cli, 20, "batch")
    lo = {"id": fresh["order_id"]}
    r = cli.http.post(f"/api/letters/orders/{lo['id']}/dispatch", headers=cli.h("workshop"))
    job = r.json()["jobs"][0]
    cli.http.post(f"/api/letters/jobs/{job['job_id']}/accept", headers=cli.h("workshop"))
    r = cli.http.post(f"/api/letters/jobs/{job['job_id']}/print", headers=cli.h("workshop"),
                      json={"count": 1, "jam_at_position": 7})
    jam = r.json()
    log("L4", "卡在第7封", "workshop", "jam_at_7", code=r.status_code, note=f"printed={len(jam['printed'])}")
    check("L4 卡纸前已印 6 封，第 7 封未印", len(jam["printed"]) == 6, str(len(jam["printed"])))
    check("L4 作业停机，回执可能丢失", jam["job"]["status"] == "stopped")
    # 查询设备真实已印封号与边界
    q = cli.http.get(f"/api/letters/jobs/{job['job_id']}/query", headers=cli.h("workshop")).json()
    log("L4", "查询设备已印封号", "workshop", "query_device", code=200,
        note=f"last={q['boundary']['last_printed_no']} next={q['boundary']['next_not_printed_no']}")
    check("L4 查询返回最后已印封号", q["boundary"]["last_printed_no"] == jam["printed"][-1])
    check("L4 查询返回明确未印界", q["boundary"]["next_not_printed_no"] == job["letter_nos"][6])
    # 未提交已印范围 → 不得整批重发
    r = cli.http.post(f"/api/letters/jobs/{job['job_id']}/recover", headers=cli.h("workshop"),
                      json={"action": "reprint_all", "expected_printed_nos": []})
    body = r.json()
    log("L4", "无边界整批重发", "workshop", "reprint_all_no_boundary", code=r.status_code,
        note=body.get("error", {}).get("code", ""))
    check("L4 无明确边界拒绝整批重发", r.status_code == 409)
    # 错误已印范围 → 拒绝
    r = cli.http.post(f"/api/letters/jobs/{job['job_id']}/recover", headers=cli.h("workshop"),
                      json={"action": "reprint_unprinted", "expected_printed_nos": ["LTR-WRONG"]})
    log("L4", "错误已印范围补印", "workshop", "reprint_wrong_boundary", code=r.status_code,
        note=r.json().get("error", {}).get("code", ""))
    check("L4 已印范围不一致拒绝恢复", r.status_code == 409)
    # 有已印时整批重发 → 拒
    r = cli.http.post(f"/api/letters/jobs/{job['job_id']}/recover", headers=cli.h("workshop"),
                      json={"action": "reprint_all", "expected_printed_nos": jam["printed"]})
    log("L4", "有已印仍整批重发", "workshop", "reprint_all_with_printed", code=r.status_code,
        note=r.json().get("error", {}).get("code", ""))
    check("L4 存在已印封号时禁止整批重发", r.status_code == 409)
    # 正确边界 → 只补未印
    r = cli.http.post(f"/api/letters/jobs/{job['job_id']}/recover", headers=cli.h("workshop"),
                      json={"action": "reprint_unprinted", "expected_printed_nos": jam["printed"]})
    rec = r.json()
    log("L4", "确认边界后补印", "workshop", "reprint_unprinted", code=r.status_code,
        payload={"reprinted": len(rec.get("reprinted", []))})
    check("L4 只补未印 14 封", len(rec["reprinted"]) == 14, str(len(rec["reprinted"])))
    check("L4 已印 6 封不被重发", rec["already_printed_untouched"] == jam["printed"])
    return {"order_id": lo["id"], "reprinted": len(rec["reprinted"])}


def run_permissions(cli: Client, letters: list[dict]) -> None:
    print("\n=== P2 个人资料权限与导出边界 ===")
    # import 响应不含预览文件 id，从订单详情读取
    lo = cli.seeded_order()
    detail = cli.detail(lo["id"])
    fid = detail["letters"][0]["preview_file"]["id"]
    for who in ("customer", "prepress", "packing"):
        r = cli.http.get(f"/api/files/{fid}/content", headers=cli.h(who))
        check(f"P2 {who} 可读信件预览", r.status_code == 200, str(r.status_code))
    for who in ("customer2", "service"):
        r = cli.http.get(f"/api/files/{fid}/content", headers=cli.h(who))
        check(f"P2 {who} 不可读他人个人资料", r.status_code == 403, str(r.status_code))
    r = cli.http.post(f"/api/letters/orders/{lo['id']}/export", headers=cli.h("customer"))
    check("P2 客户可导出自己的处理清单", r.status_code == 200, str(r.status_code))
    for who in ("workshop", "packing", "service"):
        r = cli.http.post(f"/api/letters/orders/{lo['id']}/export", headers=cli.h(who))
        check(f"P2 {who} 不能导出客户通讯录", r.status_code == 403, str(r.status_code))
    r = cli.http.get(f"/api/letters/orders/{lo['id']}", headers=cli.h("customer2"))
    check("P2 跨客户不可查看信件订单", r.status_code == 403)


def main() -> int:
    print(f"个性化信件场景脚本目标服务：{BASE_URL}")
    cli = Client()
    try:
        health = cli.http.get("/api/health")
        health.raise_for_status()
        for username in ACCOUNTS:
            cli.login(username)
        lo_l1 = scenario_l1(cli)
        scenario_l2(cli, lo_l1["letters"])
        run_per_letter_cancel(cli)
        run_batch_cancel(cli)
        run_jam_recovery(cli)
        run_permissions(cli, lo_l1["letters"])
        scenario_l5_edit_and_reconfirm(cli)
    except Exception as exc:  # noqa: BLE001
        print(f"\n场景执行异常：{type(exc).__name__}: {exc}")
        out = config.DATA_DIR / "letters-scenario.json"
        out.write_text(json.dumps({"base_url": BASE_URL, "timeline": TIMELINE,
                                    "assertions": ASSERTIONS, "fatal": str(exc)},
                                   ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"已写出部分结果：{out}")
        return 2
    report = {"base_url": BASE_URL, "generated_at": datetime.now().isoformat(timespec="seconds"),
              "timeline": TIMELINE, "assertions": ASSERTIONS,
              "all_passed": all(a["ok"] for a in ASSERTIONS)}
    out = config.DATA_DIR / "letters-scenario.json"
    out.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    passed = sum(1 for a in ASSERTIONS if a["ok"])
    print(f"\n=== 场景断言 {passed}/{len(ASSERTIONS)} 通过；结果写入 {out} ===")
    for a in ASSERTIONS:
        if not a["ok"]:
            print("  未通过：", a)
    return 0 if report["all_passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
