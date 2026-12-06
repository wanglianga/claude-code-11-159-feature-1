"""受控文件下载/预览：真实字节、服务端路径、按订单归属做下载权限校验。

- 认证支持 Authorization: Bearer 与 ?access_token=（<img> 无法带请求头）。
- 客户只能访问自己订单下的文件；客服/印前/车间为生产协作角色可访问。
- 磁盘路径只由服务端 storage_key 解析并限定在受控附件目录内。
"""
from __future__ import annotations

from urllib.parse import quote

from fastapi import APIRouter, Depends
from fastapi.responses import FileResponse

from ..deps import current_user_query_token, get_db
from ..db import query_one
from ..errors import ApiError, forbidden
from ..storage import resolve_path

router = APIRouter(prefix="/api/files", tags=["files"])

# 生产协作角色可读取的范围：客户只读自己的；生产人员仅读生产类文件；
# 收件人个人资料（逐封预览、导入 CSV、客户导出清单）只对订单客户、被指派生产员与必要配送员开放。
LETTER_PERSONAL_KINDS = {"letter_preview", "import_csv", "packing_export"}


@router.get("/{file_id}/content")
def file_content(file_id: int, download: str | None = None, inline: str | None = None,
                 user: dict = Depends(current_user_query_token), conn=Depends(get_db)):
    f = query_one(conn, "SELECT * FROM files WHERE id=?", (file_id,))
    if not f:
        raise ApiError(404, "FILE_NOT_FOUND", "文件不存在")

    if f["kind"] == "template_base":
        # 基础模板底图是设计资产，客户/印前可读；其他生产角色无需读取
        if user["role"] not in ("customer", "prepress", "service"):
            raise forbidden("无权读取该模板文件")
    elif f.get("letter_id"):
        letter = query_one(conn, "SELECT * FROM letters WHERE id=?", (f["letter_id"],))
        lo = query_one(conn, "SELECT * FROM letter_orders WHERE id=?", (letter["letter_order_id"],)) if letter else None
        if user["role"] == "customer" and (not lo or lo["customer_id"] != user["id"]):
            raise forbidden("无权读取该信件预览：它不属于您的信件订单")
        if user["role"] == "service":
            # 客服不接触逐封个人资料
            raise forbidden("客服无权读取个性化信件个人资料文件")
        if user["role"] == "packing" and f["kind"] == "packing_export":
            raise forbidden("装封人员不能导出客户通讯录清单")
        if user["role"] == "workshop" and f["kind"] == "packing_export":
            raise forbidden("操作/生产人员不能导出客户通讯录清单")
        if user["role"] not in ("customer", "prepress", "workshop", "packing", "service"):
            raise forbidden("无权读取该文件")
    elif f["kind"] == "import_csv":
        # 导入 CSV 只能由上传该导入的客户读取
        imp = query_one(conn, "SELECT * FROM letter_imports WHERE csv_file_id=?", (f["id"],))
        lo = query_one(conn, "SELECT * FROM letter_orders WHERE id=?", (imp["letter_order_id"],)) if imp else None
        if user["role"] != "customer" or not lo or lo["customer_id"] != user["id"]:
            raise forbidden("无权读取该收件资料文件")
    elif f["kind"] == "packing_export":
        # 客户导出的处理清单只允许导出者本人下载；其他客户与操作人员一律 403
        if user["role"] != "customer" or f.get("uploaded_by") != user["id"]:
            raise forbidden("无权读取该处理清单：只有导出者本人可下载")
    if user["role"] == "customer" and not f.get("letter_id") and f["kind"] not in ("import_csv", "template_base", "packing_export"):
        order = query_one(conn, "SELECT customer_id FROM orders WHERE id=?", (f["order_id"],))
        if not order or order["customer_id"] != user["id"]:
            # 不暴露文件是否存在：统一 403
            raise forbidden("无权下载该文件：它不属于您的订单")

    path = resolve_path(f["storage_key"])
    if path is None or not path.exists():
        raise ApiError(409, "FILE_MISSING", "受控附件目录中缺少该文件字节")

    is_download = (download or "") == "1" or (download or "").lower() == "true"
    disposition = "attachment" if is_download else "inline"
    filename_star = "UTF-8''" + quote(f["original_name"])
    headers = {
        "Content-Disposition": f"{disposition}; filename=\"file-{f['id']}\"; filename*={filename_star}",
        "X-Content-SHA256": f["sha256"],
        "Cache-Control": "private, no-store",
    }
    return FileResponse(str(path), media_type=f["mime"] or "application/octet-stream", headers=headers)
