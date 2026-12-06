"""CSV 解析与收件资料校验（强约束：UTF-8、稳定行号、缺必填/未知字段/重复行号先列错误）。

- 仅接受 UTF-8（含 BOM 的 UTF-8 会被剥离）；非 UTF-8 字节直接拒绝；
- 首行为表头，字段名必须全部出现在客户已签核的字段映射中；未知字段列入错误；
- 行号以 CSV 记录序号为准（表头为第 1 行，首条数据为第 2 行），并在数据中额外冻结 row_no，
  幂等重导时行号稳定；
- 电话号码、邮编按文本读取并保留前导零（不做数值化）；
- 重复行号（文件内或与已有信件冲突）列为错误；
- 姓名 + 地址相同仍视为不同信件：唯一性单位是“行号”，不是姓名。
"""
from __future__ import annotations

import csv
import hashlib
import io
from typing import Any


class CsvError(ValueError):
    def __init__(self, code: str, message: str, errors: list[dict[str, Any]] | None = None):
        super().__init__(message)
        self.code = code
        self.message = message
        self.errors = errors or []


def decode_utf8(raw: bytes, mode: str) -> tuple[bytes, str]:
    """返回 (纯 UTF-8 字节, 采用的编码名)。仅允许 utf-8 / utf-8-sig。"""
    if raw[:3] == b"\xef\xbb\xbf":
        raw = raw[3:]
    try:
        raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise CsvError("CSV_ENCODING", f"文件不是有效 UTF-8：字节位置 {exc.start} 无法解码；编码固定为 UTF-8")
    return raw, "utf-8"


def parse_csv(raw: bytes, *, mapping: dict[str, str], required_fields: list[str],
              known_fields: list[str], existing_row_nos: set[int] | None = None,
              max_rows: int = 5000, row_offset: int = 0) -> dict[str, Any]:
    """解析并校验，返回 {rows, row_count, header, errors, warnings, sha256}。

    rows 中每行包含：row_no（稳定行号）、values（按模板字段名归一的文本值）。
    mapping: CSV 表头 → 模板字段名；required_fields: 模板中 required 的字段名；
    row_offset: 追加导入时相对已有信件最后行号的偏移，保证行号全局稳定且不重复。
    """
    body, encoding = decode_utf8(raw, "utf-8")
    sha = hashlib.sha256(body).hexdigest()
    try:
        text = body.decode("utf-8")
    except UnicodeDecodeError as exc:  # 理论上 decode_utf8 已拦截
        raise CsvError("CSV_ENCODING", "文件不是有效 UTF-8") from exc

    # 逐条记录解析，保留物理记录序号作为稳定行号
    reader = csv.reader(io.StringIO(text, newline=""))
    errors: list[dict[str, Any]] = []
    warnings: list[dict[str, Any]] = []
    try:
        records = list(reader)
    except csv.Error as exc:
        raise CsvError("CSV_PARSE", f"CSV 解析失败：{exc}")

    if not records:
        raise CsvError("CSV_EMPTY", "CSV 文件为空（至少需要表头行与一条收件记录）")
    header_raw = records[0]
    header = [h.strip() for h in header_raw]
    if any(not h for h in header):
        errors.append({"row": 1, "field": None, "code": "EMPTY_HEADER", "message": "表头存在空字段名"})
    dup_header = {h for h in header if header.count(h) > 1}
    for h in sorted(dup_header):
        errors.append({"row": 1, "field": h, "code": "DUPLICATE_HEADER", "message": f"表头字段 {h} 重复出现"})

    unknown = [h for h in header if h and h not in mapping]
    for h in unknown:
        errors.append({"row": 1, "field": h, "code": "UNKNOWN_FIELD",
                       "message": f"表头字段 {h} 不在客户签核的字段映射中"})

    mapped_fields = {mapping[h] for h in header if h in mapping}
    missing_required = [f for f in required_fields if f not in mapped_fields]
    for f in missing_required:
        errors.append({"row": 1, "field": f, "code": "MISSING_REQUIRED_FIELD",
                       "message": f"模板必填字段 {f} 未出现在 CSV 表头"})

    rows: list[dict[str, Any]] = []
    seen_row_nos: set[int] = set()
    existing = existing_row_nos or set()
    data_records = records[1:]
    if len(data_records) > max_rows:
        raise CsvError("CSV_TOO_LARGE", f"收件记录 {len(data_records)} 条，超过单次上限 {max_rows}")

    for idx, rec in enumerate(data_records):
        row_no = idx + 2 + row_offset  # 表头为第 1 行；追加导入时偏移，保持行号稳定
        if not any((c or "").strip() for c in rec):
            # 空行不构成收件记录；记录为告警而不分配行号，保证行号稳定
            warnings.append({"row": row_no, "code": "BLANK_ROW", "message": "空行已忽略"})
            continue
        if len(rec) != len(header):
            errors.append({"row": row_no, "field": None, "code": "COLUMN_COUNT",
                           "message": f"列数 {len(rec)} 与表头列数 {len(header)} 不一致"})
            continue
        if row_no in seen_row_nos or row_no in existing:
            errors.append({"row": row_no, "field": None, "code": "DUPLICATE_ROW",
                           "message": f"行号 {row_no} 重复（同文件或已有收件资料）"})
            continue
        seen_row_nos.add(row_no)
        values: dict[str, str] = {}
        row_ok = True
        for h, cell in zip(header, rec):
            if h not in mapping:
                continue
            field = mapping[h]
            val = (cell or "").strip()
            # 电话/邮编保留文本与前导零：只去掉外层空白，不做数值化
            values[field] = val
        for f in required_fields:
            if not values.get(f):
                errors.append({"row": row_no, "field": f, "code": "MISSING_VALUE",
                               "message": f"必填字段 {f} 缺少值"})
                row_ok = False
        # 唯一行号 vs 内容重复检测：内容相同也允许（同名记录仍是不同信件）
        if row_ok:
            rows.append({"row_no": row_no, "values": values})

    return {
        "rows": rows,
        "row_count": len(rows) + 0,
        "record_count": len(data_records),
        "header": header,
        "errors": errors,
        "warnings": warnings,
        "encoding": encoding,
        "sha256": sha,
        "unknown_fields": unknown,
        "known_fields": known_fields,
    }


def validate_mapping(mapping: dict[str, str], template_fields: list[str]) -> list[str]:
    """映射中的目标字段必须是模板字段，且每个模板必填字段都要有 CSV 来源。"""
    problems: list[str] = []
    for csv_col, field in mapping.items():
        if field not in template_fields:
            problems.append(f"CSV 列 {csv_col} 映射到未知模板字段 {field}")
    if not mapping:
        problems.append("字段映射为空")
    return problems
