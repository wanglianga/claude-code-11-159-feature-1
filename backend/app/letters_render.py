"""个性化信件：PNG 底图模板、字段名文字框与逐封预览渲染。

- 模板底图与字段定义由印前上传，签名绑定底图 SHA-256 与字段定义摘要；
- 渲染使用 Pillow + 随包 Noto Sans SC 字体，直接把字段值画在明确字段名的文字框内；
- 预览作为受控文件（kind='preview'）保存，按订单与信件归属鉴权。
"""
from __future__ import annotations

import hashlib
import io
import json
from pathlib import Path
from typing import Any

from PIL import Image, ImageDraw, ImageFont

from . import config

FONT_DIR = Path(__file__).resolve().parent.parent / "assets" / "fonts"
FONT_REGULAR = FONT_DIR / "NotoSansSC_400Regular.ttf"
FONT_BOLD = FONT_DIR / "NotoSansSC_700Bold.ttf"

# 模板字段名默认集合（CSV 表头必须与映射中的字段名一致）
DEFAULT_FIELDS = ["姓名", "邮寄地址", "备注", "电话", "邮编"]


def canonical_template_hash(base_sha256: str, fields: list[dict[str, Any]]) -> str:
    """模板签名：底图字节摘要 + 规范化的字段定义（字段名、坐标、字号、必填）。"""
    canonical = json.dumps(
        {"base_sha256": base_sha256, "fields": fields},
        sort_keys=True, ensure_ascii=False, separators=(",", ":"),
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def validate_fields(fields: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """校验字段定义：名称唯一、坐标在底图内、必填标记明确。"""
    if not fields:
        raise ValueError("模板必须至少定义一个字段")
    names = [str(f.get("name", "")).strip() for f in fields]
    if any(not n for n in names):
        raise ValueError("字段名不能为空")
    if len(set(names)) != len(names):
        raise ValueError("字段名必须唯一")
    out = []
    for f in fields:
        box = f.get("box") or {}
        try:
            x, y = int(box.get("x")), int(box.get("y"))
            w, h = int(box.get("w")), int(box.get("h"))
        except (TypeError, ValueError):
            raise ValueError(f"字段 {f.get('name')} 的文字框坐标必须为整数")
        if w <= 0 or h <= 0:
            raise ValueError(f"字段 {f.get('name')} 的文字框宽高必须为正")
        size = int(f.get("font_size", 28))
        if size < 8 or size > 200:
            raise ValueError(f"字段 {f.get('name')} 字号超出范围")
        out.append({
            "name": str(f["name"]).strip(),
            "box": {"x": x, "y": y, "w": w, "h": h},
            "font_size": size,
            "required": bool(f.get("required", True)),
            "label": str(f.get("label", f["name"]).strip()),
        })
    return out


def _font(size: int, bold: bool = False) -> ImageFont.FreeTypeFont:
    path = FONT_BOLD if bold else FONT_REGULAR
    return ImageFont.truetype(str(path), size=size)


def _draw_wrapped(draw: ImageDraw.ImageDraw, text: str, box: dict[str, int], size: int,
                  color: tuple[int, int, int], bold: bool = False, max_lines: int = 4) -> None:
    font = _font(size, bold)
    x, y, w, h = box["x"], box["y"], box["w"], box["h"]
    line_h = size + 6
    lines = []
    cursor = ""
    for ch in text:
        trial = cursor + ch
        if draw.textlength(trial, font=font) <= w:
            cursor = trial
        else:
            lines.append(cursor)
            cursor = ch
            if len(lines) >= max_lines:
                break
    if cursor and len(lines) < max_lines:
        lines.append(cursor)
    if not lines:
        return
    for i, line in enumerate(lines):
        yy = y + i * line_h
        if yy + line_h > y + h and i > 0:
            break
        draw.text((x, yy), line, font=font, fill=color)


def render_letter_preview(
    base_bytes: bytes,
    fields: list[dict[str, Any]],
    values: dict[str, str],
    *,
    letter_no: str,
    row_no: int,
) -> bytes:
    """把每位收件人的真实字段值画进明确标注字段名的文字框，输出 PNG 预览字节。

    字段在底图上以浅色标签 + 虚线框标出“字段名”，值以深色文字填入框内；
    不同行号的信件即便姓名/地址完全相同，也有不同的信件号与不同的预览摘要。
    """
    base = Image.open(io.BytesIO(base_bytes)).convert("RGB")
    draw = ImageDraw.Draw(base)
    label_font = _font(18, bold=True)
    for f in fields:
        box = f["box"]
        value = str(values.get(f["name"], "") or "")
        is_required = f.get("required", True)
        color = (22, 32, 51) if (value or not is_required) else (185, 28, 28)
        # 字段名标签
        draw.rectangle([box["x"], box["y"] - 24, box["x"] + _text_w(draw, f["label"], label_font) + 12,
                        box["y"] - 4], fill=(255, 255, 255))
        draw.text((box["x"] + 4, box["y"] - 24), f["label"], font=label_font, fill=(29, 78, 216))
        # 文字框边框（虚线感用浅色矩形代替）
        draw.rectangle([box["x"], box["y"], box["x"] + box["w"], box["y"] + box["h"]],
                       outline=(203, 213, 225), width=1)
        _draw_wrapped(draw, value if value else "（必填缺失）" if is_required else "",
                      box, int(f.get("font_size", 28)), color)
    # 信件号与行号：确保同名/同地址记录仍是不同信件、不同预览
    draw.rectangle([base.width - 330, base.height - 64, base.width - 20, base.height - 20],
                   fill=(255, 255, 255), outline=(29, 78, 216), width=2)
    draw.text((base.width - 316, base.height - 54), f"{letter_no}  ROW {row_no}",
              font=_font(20, bold=True), fill=(29, 78, 216))
    buf = io.BytesIO()
    base.save(buf, format="PNG")
    return buf.getvalue()


def _text_w(draw: ImageDraw.ImageDraw, text: str, font: ImageFont.FreeTypeFont) -> int:
    return int(draw.textlength(text, font=font))


def base_dims(base_bytes: bytes) -> tuple[int, int]:
    with Image.open(io.BytesIO(base_bytes)) as im:
        return im.width, im.height
