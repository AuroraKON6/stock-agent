"""个人入口专用：含 CID/Type0 字体的文本层 PDF 按物理页提取。

机构解析器（:mod:`stock_agent.evidence_parsing` 的 ``pdf-text-v1``）按设计只接受
简单字体，遇到 ``/Type0``、``/CIDFontType*``、``/Identity-H`` 会显式拒绝；本模块
**不修改**它，只在个人入口为这些真实公告（巨潮/WPS 导出的中文 PDF）增加一层
字体感知解码：

- 复用既有的经典对象扫描（``_pdf_scan_objects``）、流解码（``_pdf_stream_bytes``）
  与物理页顺序规则，保持页码稳定；
- 新增内容流 tokenizer（保留字体名）、``Tf`` 字体跟踪与 ``/ToUnicode`` CMap
  （``bfchar`` / ``bfrange``）解码；``Identity-H`` 按 2 字节 CID 取字；
- 简单字体仍沿用原有 cp1252 解码；无 ToUnicode 的 CID 字体不会被猜测成别的字，
  该字体输出的字符被丢弃并记录 ``unmapped_cids``，若整页没有任何可解码文字则
  显式拒绝；
- 无文本层（扫描件）、加密、对象流等子集外输入保持与机构解析器一致的显式拒绝，
  不做 OCR、不伪造正文。

输出形状与 ``extract_body`` 的 PDF 分支一致：``status`` + ``pages``
（``page`` 物理页码、``text``、``char_count``、``text_sha256``、``row_count``、
``table_like``）与 ``parser_version``。
"""
from __future__ import annotations

import hashlib
import re
from typing import Any, Dict, List, Optional, Tuple

from .evidence_parsing import (
    _PDF_CONTENTS,
    _PDF_KIDS,
    _PDF_PAGE_TYPE,
    _PDF_PAGES_TYPE,
    _PDF_REF,
    _pdf_decode_string,
    _pdf_stream_bytes,
    _pdf_table_like,
)

PERSONAL_PDF_PARSER_VERSION = "personal-pdf-text-v1"
# 个人镜像固定的兼容阅读器：压缩对象流 PDF 由它按物理页读取。
PYPDF_PIN = "6.21.4"
MAX_PDF_BYTES = 2 * 1024 * 1024

_FONT_RESOURCE = re.compile(rb"/([A-Za-z0-9#+._-]+)\s+(\d+)\s+\d+\s+R")
_RESOURCES_REF = re.compile(rb"/Resources\s+(\d+)\s+\d+\s+R")
_RESOURCES_INLINE = re.compile(rb"/Resources\s*<<")
_PARENT_REF = re.compile(rb"/Parent\s+(\d+)\s+\d+\s+R")
_FONT_DICT = re.compile(rb"/Font\s*<<")
_TO_UNICODE_REF = re.compile(rb"/ToUnicode\s+(\d+)\s+\d+\s+R")
_ENCODING_REF = re.compile(rb"/Encoding\s+(\d+)\s+\d+\s+R")
_CONTENTS_REF = re.compile(rb"/Contents\s+(\d+)\s+\d+\s+R")
_CONTENTS_ARRAY = re.compile(rb"/Contents\s*\[(.*?)\]", re.S)


class _Refusal(Exception):
    def __init__(self, status: str, reason: str) -> None:
        super().__init__(reason)
        self.status = status
        self.reason = reason


# --------------------------------------------------------------------------- #
# 内容流 tokenizer（与机构解析器同一语法，额外保留字体名 /Name）
# --------------------------------------------------------------------------- #

def _tokenize(content: str) -> List[Tuple[str, Any]]:
    """Kinds: str, num, name, op, arr_open, arr_close; dicts are skipped."""
    tokens: List[Tuple[str, Any]] = []
    index, size = 0, len(content)
    while index < size:
        char = content[index]
        if char in " \t\r\n\f\x00":
            index += 1
            continue
        if char == "(":
            raw = bytearray()
            depth = 1
            index += 1
            while index < size and depth:
                current = content[index]
                if current == "\\" and index + 1 < size:
                    nxt = content[index + 1]
                    if nxt == "n":
                        raw.append(10)
                        index += 2
                    elif nxt == "r":
                        raw.append(13)
                        index += 2
                    elif nxt == "t":
                        raw.append(9)
                        index += 2
                    elif nxt == "b":
                        raw.append(8)
                        index += 2
                    elif nxt == "f":
                        raw.append(12)
                        index += 2
                    elif nxt in "()\\":
                        raw.append(ord(nxt))
                        index += 2
                    elif nxt == "\n":
                        index += 2
                    elif nxt == "\r":
                        index += 2
                        if index < size and content[index] == "\n":
                            index += 1
                    elif nxt in "01234567":
                        digits = ""
                        offset = index + 1
                        while offset < size and len(digits) < 3 and \
                                content[offset] in "01234567":
                            digits += content[offset]
                            offset += 1
                        raw.append(int(digits, 8) & 0xFF)
                        index = offset
                    else:
                        raw.append(ord(nxt))
                        index += 2
                    continue
                if current == "(":
                    depth += 1
                elif current == ")":
                    depth -= 1
                    if not depth:
                        index += 1
                        break
                raw.append(ord(current) & 0xFF)
                index += 1
            tokens.append(("str", bytes(raw)))
            continue
        if char == "<" and index + 1 < size and content[index + 1] == "<":
            depth = 0
            index += 2
            while index < size:
                if content.startswith("<<", index):
                    depth += 1
                    index += 2
                elif content.startswith(">>", index):
                    if depth == 0:
                        index += 2
                        break
                    depth -= 1
                    index += 2
                else:
                    index += 1
            continue
        if char == "<":
            index += 1
            digits = ""
            while index < size and content[index] != ">":
                if content[index] in "0123456789abcdefABCDEF":
                    digits += content[index]
                index += 1
            index += 1
            if len(digits) % 2:
                digits += "0"
            tokens.append(("str", bytes.fromhex(digits)))
            continue
        if char == "[":
            tokens.append(("arr_open", None))
            index += 1
            continue
        if char == "]":
            tokens.append(("arr_close", None))
            index += 1
            continue
        match = re.match(r"[+-]?(?:\d+\.?\d*|\.\d+)", content[index:])
        if match and char in "+-.0123456789":
            tokens.append(("num", float(match.group(0))))
            index += len(match.group(0))
            continue
        match = re.match(r"/[A-Za-z0-9#+._-]*", content[index:])
        if match:
            tokens.append(("name", match.group(0)[1:]))
            index += len(match.group(0))
            continue
        match = re.match(r"[A-Za-z'\"*]{1,3}", content[index:])
        if match:
            tokens.append(("op", match.group(0)))
            index += len(match.group(0))
            continue
        index += 1
    return tokens


# --------------------------------------------------------------------------- #
# ToUnicode CMap
# --------------------------------------------------------------------------- #

def _utf16be(hex_digits: str) -> str:
    try:
        raw = bytes.fromhex(hex_digits)
    except ValueError:
        return ""
    if not raw:
        return ""
    if len(raw) % 2:
        # 规范写 UTF-16BE；奇数长度的历史写法按高位补 0 处理（不猜字义）。
        raw = b"\x00" + raw
    try:
        return raw.decode("utf-16-be")
    except UnicodeDecodeError:
        return raw.decode("utf-16-be", errors="replace")


def _increment_utf16be(base: bytes, offset: int) -> str:
    if not base or offset <= 0:
        return _utf16be(base.hex())
    if len(base) % 2:
        base = b"\x00" + base
    units = [int.from_bytes(base[index:index + 2], "big")
             for index in range(0, len(base), 2)]
    units[-1] = (units[-1] + offset) & 0xFFFF
    return b"".join(unit.to_bytes(2, "big") for unit in units).decode(
        "utf-16-be", errors="replace")


def _parse_tounicode(stream: bytes) -> Dict[bytes, str]:
    text = stream.decode("latin-1")
    mapping: Dict[bytes, str] = {}
    for block in re.findall(r"beginbfchar(.*?)endbfchar", text, re.S):
        for source, target in re.findall(
                r"<([0-9A-Fa-f]+)>\s*<([0-9A-Fa-f]*)>", block):
            if source:
                mapping[bytes.fromhex(source)] = _utf16be(target)
    for block in re.findall(r"beginbfrange(.*?)endbfrange", text, re.S):
        pattern = re.compile(
            r"<([0-9A-Fa-f]+)>\s*<([0-9A-Fa-f]+)>\s*"
            r"(?:<([0-9A-Fa-f]*)>|\[(.*?)\])", re.S)
        for match in pattern.finditer(block):
            low_hex, high_hex, single, array_body = match.groups()
            low, high = int(low_hex, 16), int(high_hex, 16)
            if high < low:
                continue
            width = max(1, len(low_hex) // 2)
            if array_body is not None:
                destinations = re.findall(r"<([0-9A-Fa-f]*)>", array_body)
                for offset, target in enumerate(destinations):
                    if low + offset > high:
                        break
                    mapping[(low + offset).to_bytes(width, "big")] = _utf16be(target)
            else:
                base = bytes.fromhex(single or "")
                for offset in range(high - low + 1):
                    mapping[(low + offset).to_bytes(width, "big")] = \
                        _increment_utf16be(base, offset)
    return mapping


def _codespace_width(stream: bytes) -> int:
    text = stream.decode("latin-1")
    widths = []
    for block in re.findall(r"begincodespacerange(.*?)endcodespacerange", text, re.S):
        for low in re.findall(r"<([0-9A-Fa-f]+)>\s*<[0-9A-Fa-f]+>", block):
            widths.append(max(1, len(low) // 2))
    return widths[0] if widths else 0


# --------------------------------------------------------------------------- #
# 字体与页面资源
# --------------------------------------------------------------------------- #

def _balanced_dict(raw: bytes, start: int) -> bytes:
    if raw[start:start + 2] != b"<<":
        return b""
    depth = 0
    index = start
    while index < len(raw):
        if raw.startswith(b"<<", index):
            depth += 1
            index += 2
        elif raw.startswith(b">>", index):
            depth -= 1
            index += 2
            if depth == 0:
                return raw[start:index]
        else:
            index += 1
    return raw[start:]


def _page_resources(objects: Dict[int, Dict[str, Any]],
                    page: Dict[str, Any]) -> bytes:
    seen = set()
    current = page
    while current is not None:
        raw = current["dict"]
        match = _RESOURCES_REF.search(raw)
        if match:
            target = objects.get(int(match.group(1)))
            return target["dict"] if target else b""
        match = _RESOURCES_INLINE.search(raw)
        if match:
            return _balanced_dict(raw, match.end() - 2)
        parent = _PARENT_REF.search(raw)
        if parent is None:
            return b""
        number = int(parent.group(1))
        if number in seen:
            return b""
        seen.add(number)
        current = objects.get(number)
    return b""


def _font_info(objects: Dict[int, Dict[str, Any]],
               font_object: Dict[str, Any]) -> Dict[str, Any]:
    raw = font_object["dict"]
    type0 = bool(re.search(rb"/Subtype\s*/Type0\b", raw))
    cmap: Dict[bytes, str] = {}
    match = _TO_UNICODE_REF.search(raw)
    if match:
        target = objects.get(int(match.group(1)))
        if target is not None:
            try:
                cmap = _parse_tounicode(_pdf_stream_bytes(target))
            except _Refusal:
                cmap = {}
    if type0:
        code_width = 0
        if rb"/Identity-H" in raw or rb"/Identity-V" in raw:
            code_width = 2
        else:
            encoding = _ENCODING_REF.search(raw)
            if encoding:
                target = objects.get(int(encoding.group(1)))
                if target is not None:
                    try:
                        code_width = _codespace_width(_pdf_stream_bytes(target))
                    except _Refusal:
                        code_width = 0
        return {"type0": True, "code_width": code_width or 2,
                "cmap": cmap, "decodable": bool(cmap)}
    return {"type0": False, "code_width": 1, "cmap": cmap,
            "decodable": True}


def _font_map(objects: Dict[int, Dict[str, Any]],
              resources: bytes,
              cache: Dict[int, Dict[str, Any]]) -> Dict[str, Dict[str, Any]]:
    match = _FONT_DICT.search(resources)
    if not match:
        return {}
    block = _balanced_dict(resources, match.end() - 2)
    fonts: Dict[str, Dict[str, Any]] = {}
    for name, number in _FONT_RESOURCE.findall(block):
        key = int(number)
        if key not in cache:
            target = objects.get(key)
            cache[key] = _font_info(objects, target) if target else \
                {"type0": False, "code_width": 1, "cmap": {}, "decodable": True}
        fonts[name.decode("latin-1")] = cache[key]
    return fonts


# --------------------------------------------------------------------------- #
# 文本解码与行拼接
# --------------------------------------------------------------------------- #

def _is_wide(char: str) -> bool:
    code = ord(char)
    return (0x1100 <= code <= 0x115F or 0x2E80 <= code <= 0xA4CF
            or 0xAC00 <= code <= 0xD7A3 or 0xF900 <= code <= 0xFAFF
            or 0xFE30 <= code <= 0xFE4F or 0xFF00 <= code <= 0xFF60
            or 0xFFE0 <= code <= 0xFFE6 or 0x20000 <= code <= 0x3FFFD)


def _advance(text: str, size: float, *, cjk_context: bool = False) -> float:
    total = 0.0
    for char in text:
        code = ord(char)
        if char == " ":
            total += 0.25 * size
        elif _is_wide(char):
            total += 1.0 * size
        elif cjk_context and 0x2000 <= code <= 0x206F:
            # 中文行内的弯引号/破折号/省略号通常是全角字形。
            total += 1.0 * size
        else:
            total += 0.5 * size
    return total


def _decode_text(raw: bytes, font: Optional[Dict[str, Any]],
                 notes: Dict[str, int]) -> str:
    if font and font.get("type0"):
        width = int(font.get("code_width") or 2)
        mapping = font.get("cmap") or {}
        chunks = []
        for index in range(0, len(raw) - width + 1, width):
            chunk = mapping.get(raw[index:index + width])
            if chunk is None:
                notes["unmapped_cids"] = notes.get("unmapped_cids", 0) + 1
                # 保留缺口：不能把缺失字符悄悄粘成别的数字/词。
                chunks.append("\ufffd")
                continue
            chunks.append(chunk)
        if len(raw) % width:
            notes["truncated_codes"] = notes.get("truncated_codes", 0) + 1
            chunks.append("\ufffd")
        return "".join(chunks)
    if font and font.get("cmap"):
        chunks = []
        for byte in raw:
            chunk = font["cmap"].get(bytes([byte]))
            if chunk is None:
                chunks.append(_pdf_decode_string(bytes([byte]), notes))
            else:
                chunks.append(chunk)
        return "".join(chunks)
    return _pdf_decode_string(raw, notes)


def _multiply(left: List[float], right: List[float]) -> List[float]:
    """PDF 矩阵乘法：left 先应用，right 后应用（行向量约定）。"""
    la, lb, lc, ld, le, lf = left
    ra, rb, rc, rd, re, rf = right
    return [
        la * ra + lb * rc,
        la * rb + lb * rd,
        lc * ra + ld * rc,
        lc * rb + ld * rd,
        le * ra + lf * rc + re,
        le * rb + lf * rd + rf,
    ]


def _page_items(tokens: List[Tuple[str, Any]],
                fonts: Dict[str, Dict[str, Any]],
                notes: Dict[str, int]) -> List[Dict[str, Any]]:
    items: List[Dict[str, Any]] = []
    operands: List[Any] = []
    ctm = [1.0, 0.0, 0.0, 1.0, 0.0, 0.0]
    ctm_stack: List[List[float]] = []
    line_matrix = [1.0, 0.0, 0.0, 1.0, 0.0, 0.0]
    matrix = list(line_matrix)
    leading = 0.0
    font: Optional[Dict[str, Any]] = None
    size = 0.0

    def move(tx: float, ty: float) -> None:
        nonlocal line_matrix, matrix
        a, b, c, d, e, f = line_matrix
        line_matrix = [a, b, c, d,
                       tx * a + ty * c + e,
                       tx * b + ty * d + f]
        matrix = list(line_matrix)

    def emit(text: str) -> None:
        items.append(_item(matrix, ctm, size, text))

    for kind, value in tokens:
        if kind in ("num", "str", "name"):
            operands.append(value)
        elif kind == "arr_open":
            operands.append("[")
        elif kind == "arr_close":
            collected: List[Any] = []
            while operands and operands[-1] != "[":
                collected.insert(0, operands.pop())
            if operands:
                operands.pop()
            operands.append(collected)
        elif kind == "op":
            if value == "q":
                ctm_stack.append(list(ctm))
                operands.clear()
            elif value == "Q":
                ctm = ctm_stack.pop() if ctm_stack else [1.0, 0.0, 0.0, 1.0, 0.0, 0.0]
                operands.clear()
            elif value == "cm" and len(operands) >= 6 and all(
                    isinstance(item, float) for item in operands[-6:]):
                ctm = _multiply([float(item) for item in operands[-6:]], ctm)
                operands.clear()
            elif value == "BT":
                line_matrix = [1.0, 0.0, 0.0, 1.0, 0.0, 0.0]
                matrix = list(line_matrix)
                operands.clear()
            elif value == "ET":
                operands.clear()
            elif value == "Tm" and len(operands) >= 6 and all(
                    isinstance(item, float) for item in operands[-6:]):
                line_matrix = [float(item) for item in operands[-6:]]
                matrix = list(line_matrix)
                operands.clear()
            elif value in ("Td", "TD") and len(operands) >= 2 and all(
                    isinstance(item, float) for item in operands[-2:]):
                tx, ty = operands[-2], operands[-1]
                if value == "TD":
                    leading = -ty
                move(tx, ty)
                operands.clear()
            elif value == "TL" and operands and isinstance(operands[-1], float):
                leading = operands[-1]
                operands.clear()
            elif value == "T*":
                move(0.0, -leading)
                operands.clear()
            elif value == "Tf":
                # PDF 语法：/FontName size Tf（字体名在前，字号在后）。
                if len(operands) >= 2 and isinstance(operands[-2], str):
                    font = fonts.get(operands[-2])
                    if isinstance(operands[-1], float):
                        size = operands[-1]
                operands.clear()
            elif value == "Tj" and operands and isinstance(operands[-1], bytes):
                text = _decode_text(operands[-1], font, notes)
                if text:
                    emit(text)
                operands.clear()
            elif value == "TJ" and operands and isinstance(operands[-1], list):
                chunks = [part for part in operands[-1] if isinstance(part, bytes)]
                text = "".join(_decode_text(part, font, notes) for part in chunks)
                if text:
                    emit(text)
                operands.clear()
            elif value in ("'", '"'):
                move(0.0, -leading)
                if operands and isinstance(operands[-1], bytes):
                    text = _decode_text(operands[-1], font, notes)
                    if text:
                        emit(text)
                operands.clear()
            else:
                operands.clear()
    return items


def _item(matrix: List[float], ctm: List[float], size: float,
          text: str) -> Dict[str, Any]:
    """设备坐标 + 有效字号（文本矩阵 × CTM 缩放后的水平字号）。"""
    effective = _multiply(matrix, ctm)
    scale = (effective[0] * effective[0] + effective[1] * effective[1]) ** 0.5
    return {"x": round(effective[4], 3), "y": round(effective[5], 3),
            "size": round(size * scale, 4) if scale else size, "text": text}


def _assemble_rows(items: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    rows: Dict[float, List[Dict[str, Any]]] = {}
    for item in items:
        rows.setdefault(item["y"], []).append(item)
    ordered: List[Dict[str, Any]] = []
    for y in sorted(rows, reverse=True):  # PDF y grows upward: top row first
        cells = sorted(rows[y], key=lambda cell: cell["x"])
        row_text = "".join(str(cell["text"]) for cell in cells)
        row_cjk = any(_is_wide(char) for char in row_text)
        parts: List[str] = []
        cells_x: List[float] = []
        previous: Optional[Dict[str, Any]] = None
        for cell in cells:
            text = str(cell["text"])
            if not text:
                continue
            if previous is not None:
                previous_text = str(previous["text"])
                previous_size = float(previous.get("size") or 0.0)
                current_size = float(cell.get("size") or 0.0)
                base_size = max(previous_size, current_size)
                if base_size > 0:
                    expected = float(previous["x"]) + _advance(
                        previous_text, previous_size or base_size,
                        cjk_context=row_cjk)
                    gap = float(cell["x"]) - expected
                    if gap > 0.35 * base_size and not previous_text.endswith(" ") \
                            and not text.startswith(" "):
                        parts.append(" ")
            parts.append(text)
            cells_x.append(float(cell["x"]))
            previous = cell
        text = "".join(parts).strip()
        if text:
            ordered.append({"y": y, "text": text, "cells": cells_x})
    return ordered


# --------------------------------------------------------------------------- #
# 页面遍历与入口
# --------------------------------------------------------------------------- #

def _page_numbers(objects: Dict[int, Dict[str, Any]]) -> Tuple[List[int], str]:
    root = None
    for number, obj in objects.items():
        if _PDF_PAGES_TYPE.search(obj["dict"]) and b"/Parent" not in obj["dict"]:
            root = number
            break
    if root is None:
        for number, obj in objects.items():
            if _PDF_PAGES_TYPE.search(obj["dict"]):
                root = number
                break
    if root is None:
        return (sorted(number for number, obj in objects.items()
                       if _PDF_PAGE_TYPE.search(obj["dict"])), "object_scan")
    page_ids: List[int] = []
    seen = set()

    def walk(number: int) -> None:
        if number in seen:
            raise _Refusal("unsupported_pdf_feature",
                           "cyclic page tree")
        seen.add(number)
        obj = objects.get(number)
        if obj is None:
            return
        if _PDF_PAGE_TYPE.search(obj["dict"]):
            page_ids.append(number)
            return
        match = _PDF_KIDS.search(obj["dict"])
        if match is None:
            return
        for reference in _PDF_REF.findall(match.group(1)):
            walk(int(reference))

    walk(root)
    return page_ids, "pages_tree"


def _page_content(objects: Dict[int, Dict[str, Any]],
                  page: Dict[str, Any]) -> bytes:
    raw = page["dict"]
    array = _CONTENTS_ARRAY.search(raw)
    references: List[int] = []
    if array:
        references = [int(value) for value in _PDF_REF.findall(array.group(1))]
    else:
        single = _CONTENTS_REF.search(raw)
        if single:
            references = [int(single.group(1))]
    chunks: List[bytes] = []
    for reference in references:
        target = objects.get(reference)
        if target is not None:
            chunks.append(_pdf_stream_bytes(target))
    return b"\n".join(chunks)


def extract_pdf_text_personal(data: bytes) -> Dict[str, Any]:
    """CID/Type0 + ToUnicode 感知的文本层提取；显式拒绝，不做 OCR。

    返回 ``stock_agent.personal_research._parse_document`` 需要的
    ``status``/``pages``/``parser_version`` 结构。
    """
    base: Dict[str, Any] = {"parser_version": PERSONAL_PDF_PARSER_VERSION,
                            "detected_format": "pdf"}
    if not isinstance(data, (bytes, bytearray)):
        raise TypeError("extract_pdf_text_personal accepts bytes only")
    payload = bytes(data)
    if not payload:
        return {**base, "status": "empty", "reason": "empty pdf"}
    if len(payload) > MAX_PDF_BYTES:
        return {**base, "status": "too_large",
                "reason": "pdf exceeds the personal extraction size limit"}
    if b"/Encrypt" in payload:
        return {**base, "status": "encrypted",
                "reason": "encrypted pdf requires a password; refusing to guess"}
    if b"/ObjStm" in payload:
        return {**base, "status": "unsupported_pdf_feature",
                "reason": "compressed object streams are outside the text-layer subset"}
    try:
        from .evidence_parsing import _pdf_scan_objects

        objects = _pdf_scan_objects(payload)
        if not objects:
            return {**base, "status": "needs_ocr",
                    "reason": "pdf has no readable page objects"}
        page_ids, page_order = _page_numbers(objects)
        if not page_ids:
            return {**base, "status": "needs_ocr",
                    "reason": "pdf has no readable pages"}
        font_cache: Dict[int, Dict[str, Any]] = {}
        pages: List[Dict[str, Any]] = []
        total_unmapped = 0
        for number, page_id in enumerate(page_ids, start=1):
            page = objects[page_id]
            resources = _page_resources(objects, page)
            fonts = _font_map(objects, resources, font_cache)
            notes: Dict[str, int] = {}
            content = _page_content(objects, page)
            tokens = _tokenize(content.decode("latin-1"))
            if not fonts and any(kind == "op" and value in {"Tj", "TJ", "'", '"'}
                                 for kind, value in tokens):
                # 字体资源只在直接字典里（非对象引用）时无法安全解码；
                # 宁可按字体子集外拒绝，也不把 cp1252 猜测当成正文。
                raise _Refusal(
                    "unsupported_pdf_feature",
                    "font resources could not be resolved to font objects")
            items = _page_items(tokens, fonts, notes)
            rows = _assemble_rows(items)
            text = "\n".join(row["text"] for row in rows)
            total_unmapped += notes.get("unmapped_cids", 0)
            page_incomplete = bool(notes.get("unmapped_cids")
                                   or notes.get("truncated_codes"))
            pages.append({
                "page": number,
                "text": text,
                "char_count": len(text),
                "text_sha256": hashlib.sha256(text.encode("utf-8")).hexdigest(),
                "row_count": len(rows),
                "table_like": _pdf_table_like(rows),
                "text_incomplete": page_incomplete,
            })
    except _Refusal as refusal:
        return {**base, "status": refusal.status, "reason": refusal.reason}
    except Exception as exc:  # 结构异常统一转成显式 corrupt，不伪装成功
        return {**base, "status": "corrupt",
                "reason": "pdf structure could not be parsed ({0})".format(
                    type(exc).__name__)}
    if not any(page["text"] for page in pages):
        return {**base, "status": "unsupported_pdf_feature",
                "reason": "text layer present but no encodable text was found "
                          "(CID fonts without ToUnicode); refusing to guess"}
    incomplete_pages = [page["page"] for page in pages if page["text_incomplete"]]
    return {
        **base,
        "status": "ok",
        "text": "\n".join(page["text"] for page in pages),
        "char_count": sum(page["char_count"] for page in pages),
        "page_count": len(pages),
        "pages": pages,
        "incomplete_pages": incomplete_pages,
        "notes": {"encoding": "tounicode-cmap",
                  "page_order": page_order,
                  **({"unmapped_cids": total_unmapped} if total_unmapped else {}),
                  **({"incomplete_pages": incomplete_pages} if incomplete_pages else {})},
    }


def _sanitize_pypdf_text(text: str) -> str:
    cleaned = "".join(
        char if ord(char) >= 32 or char in "\t\n\r" else " "
        for char in text)
    # pypdf 常在数字与中文单位之间留排版空格；金额展示改为紧邻，
    # 不影响表格列之间的中文空格。
    cleaned = re.sub(r"(?<=\d)\s+(?=[\u4e00-\u9fff%％])", "", cleaned)
    cleaned = re.sub(r"(?<=[\u4e00-\u9fff])\s+(?=\d)", "", cleaned)
    return "\n".join(line.rstrip() for line in cleaned.splitlines()).strip()


def extract_pdf_text_pypdf(data: bytes) -> Dict[str, Any]:
    """用固定版 pypdf 读取文本层 PDF（覆盖压缩对象流等子集外结构）。

    只负责按物理页取文字：加密/无文本层/读取失败都返回显式状态；缺
    ToUnicode 时 pypdf 留下的 NUL/替换字符/数字间制表符会被标记为
    ``text_incomplete``，由个人入口拒绝认证该页引用。
    """
    import io

    base: Dict[str, Any] = {"parser_version": "pypdf-{0}".format(PYPDF_PIN),
                            "detected_format": "pdf"}
    if not isinstance(data, (bytes, bytearray)):
        raise TypeError("extract_pdf_text_pypdf accepts bytes only")
    payload = bytes(data)
    if not payload:
        return {**base, "status": "empty", "reason": "empty pdf"}
    if len(payload) > MAX_PDF_BYTES:
        return {**base, "status": "too_large",
                "reason": "pdf exceeds the personal extraction size limit"}
    try:
        import pypdf
        from pypdf import PdfReader
    except ImportError:
        return {**base, "status": "unsupported_pdf_feature",
                "reason": ("pypdf=={0} is required for compressed object-stream "
                           "PDFs and is not installed").format(PYPDF_PIN)}
    reader = None
    last_error: Optional[Exception] = None
    for strict in (True, False):
        try:
            reader = PdfReader(io.BytesIO(payload), strict=strict)
            break
        except Exception as exc:  # pypdf 的严格/宽松两档都不接受才算损坏
            last_error = exc
    if reader is None:
        return {**base, "status": "corrupt",
                "reason": "pypdf could not read the pdf ({0})".format(
                    type(last_error).__name__)}
    try:
        if reader.is_encrypted:
            return {**base, "status": "encrypted",
                    "reason": "encrypted pdf requires a password; refusing to guess"}
        pages: List[Dict[str, Any]] = []
        for number, page in enumerate(reader.pages, start=1):
            try:
                raw_text = page.extract_text() or ""
            except Exception:
                raw_text = ""
            incomplete = ("\ufffd" in raw_text or "\x00" in raw_text
                          or re.search(r"\d\t+\d", raw_text) is not None)
            cleaned = _sanitize_pypdf_text(raw_text)
            pages.append({
                "page": number,
                "text": cleaned,
                "char_count": len(cleaned),
                "text_sha256": hashlib.sha256(
                    cleaned.encode("utf-8")).hexdigest(),
                "row_count": len(cleaned.splitlines()) if cleaned else 0,
                "table_like": False,
                "text_incomplete": bool(incomplete),
            })
    except Exception as exc:
        return {**base, "status": "corrupt",
                "reason": "pypdf page extraction failed ({0})".format(
                    type(exc).__name__)}
    if not any(page["text"] for page in pages):
        return {**base, "status": "needs_ocr",
                "reason": "pdf has no extractable text layer; scanned document "
                          "requires OCR"}
    incomplete_pages = [page["page"] for page in pages if page["text_incomplete"]]
    version = getattr(pypdf, "__version__", PYPDF_PIN)
    return {
        **base,
        "status": "ok",
        "parser_version": "pypdf-{0}".format(version),
        "text": "\n".join(page["text"] for page in pages),
        "char_count": sum(page["char_count"] for page in pages),
        "page_count": len(pages),
        "pages": pages,
        "incomplete_pages": incomplete_pages,
        "notes": {"reader": "pypdf", "version": version,
                  **({"incomplete_pages": incomplete_pages} if incomplete_pages else {})},
    }
