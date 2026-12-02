"""阶段 1：个人 A 股研究直通入口（HTML / 文本层 PDF → 分版本研究与反证）。

四个 Python 边界（网页分支直接调用，不经过机构任务板、审批或后台调度）::

    open_case(store, *, config, symbol, question, filename, document: bytes)
    follow_up(store, *, config, case_id, question, parent_task_id=None)
    get_case(store, *, case_id)
    list_cases(store)

设计约定：

- 每一问都是一个 ``TaskStore`` 任务版本；首问的 ``task_id`` 就是稳定
  ``case_id``，追问通过 ``parent_task_id`` 挂到所选版本，旧版本与原件永不覆盖。
  案件关联写在既有的 ``case_id`` / ``parent_task_id`` 列和 ``input_payload`` 里，
  不新增数据库、不做迁移，旧记录仍可由 ``list_cases`` 读出。
- 个人任务在 ``TaskStore.create_task`` 的同一事务里以 ``leased`` 状态创建
  （``role_id=personal_research``），**绝不调用** ``claim_next``；通用队列与
  租约恢复都不会领取或回填个人版本，因此首问/追问没有 queued 窗口，也不会
  被旧 worker 抢走。
- 数值优先由 Python 决定：引用先在解析出的原文段落/物理页中逐字核对，
  指标数值从核对到的原文片段里重新解析（模型给的值只作为待比对声明）；
  结论与指标都要绑定到原文事实的期间（中期/全年/本次）、口径（每股/总额）、
  金额与单位，金额出现在同一段但期间或口径不符时同样标「待核实」；
  可声明的派生指标由 :mod:`stock_agent.fact_calculators` 以 Decimal 重算，
  并用 :mod:`stock_agent.facts_service` 核对模型声明（个人入口另支持
  「股数 × 每股金额 → 总额」的窄乘法）。原文里找不到、或引用对不上原文的
  结论一律标注「待核实」，缺值保持 ``null``。
- 模型入口沿用本地 ``llm_agent`` 配置（OpenAI-compatible ``base_url`` / ``model``，
  密钥只从 ``LLM_API_KEY`` / ``DEEPSEEK_API_KEY`` 环境变量读取），每日次数与
  单次超时使用个人入口自己的有限默认值（``personal_research`` 配置节），
  计数复用 ``research_attempt_started`` 事件账本（``reserve_model_attempt``）。
  未显式配置模型时只记录失败版本，不会发起调用；错误信息不含凭据。
- 原件按 sha256 内容寻址保存在 TaskStore 同目录的 ``personal_documents/``，
  案件详情给出路径与摘要，重开数据库后仍可回查；引用带文件名、物理页/段落
  编号与原文片段。文本层 PDF 优先走机构冻结的 ``pdf-text-v1``；遇到中文公告
  常见的 CID/Type0 + ToUnicode 字体时，由 :mod:`stock_agent.personal_pdf`
  按物理页解码；压缩对象流等子集外结构交给固定版 ``pypdf``（6.21.4，个人
  镜像需安装同一版本）按物理页读取（扫描件仍显式报错，不做 OCR）。

配置与默认值（全部为有限值，不含密钥本身）：

- ``llm_agent.base_url`` / ``llm_agent.model`` / ``llm_agent.enabled``：沿用
  本地既有模型配置；环境变量 ``LLM_BASE_URL`` / ``LLM_MODEL`` 可覆盖。
- ``llm_agent.reasoning_effort``：可选；设置后随请求发送（本机 Ollama
  qwen3 需要 ``none`` 才返回正文），未设置时请求体保持原样。
- 密钥环境变量：``LLM_API_KEY``（通用）或 ``DEEPSEEK_API_KEY``（base_url 含
  deepseek 时优先）；密钥只进 Authorization 请求头，不进任务、结果或错误。
- ``personal_research.daily_model_call_limit``：默认 20，必须 >=1（0 不是
  "不限额"，会被拒绝）。
- ``personal_research.model_timeout_seconds``：默认 90，允许 1..600 秒。
- ``personal_research.model_client``：仅测试/隔离替身使用的可调用对象；
  不配置时使用真实 OpenAI-compatible HTTP 客户端。

与现有 ``TaskStore`` 一样，同一实例的写事务需要调用方串行（网页分支沿用
现有的 board 锁）；模型调用发生在事务之外，不会长时间占住数据库。
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import socket
import time
import urllib.error
import urllib.request
import uuid
from decimal import Decimal, InvalidOperation
from html.parser import HTMLParser
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

from .evidence_parsing import _BLOCK_TAGS, _DROP_CONTENT_TAGS, extract_body
from .fact_calculators import FactCalculationError, execute_operation
from .facts_service import FactVerificationError, verify_computed_fact
from .llm_agent import _read_json_response_with_deadline, _select_api_key
from .personal_pdf import _is_wide, extract_pdf_text_personal, extract_pdf_text_pypdf
from .task_runtime import TaskStore
from .task_runtime.store import TaskRuntimeError

SCHEMA_VERSION = "personal-research-v1"
PROMPT_VERSION = "personal_research_v1"
DOCUMENT_STORE_DIR = "personal_documents"
PERSONAL_WORKER_ID = "personal-research-entry"

# 个人入口的有限默认值（通用 budget_guard 的 0 是"不限额"，个人入口不继承它）。
DEFAULT_DAILY_MODEL_CALL_LIMIT = 20
DEFAULT_MODEL_TIMEOUT_SECONDS = 90
MAX_MODEL_TIMEOUT_SECONDS = 600
MAX_DAILY_MODEL_CALL_LIMIT = 1000

MAX_DOCUMENT_BYTES = 2 * 1024 * 1024
MAX_QUESTION_CHARS = 2000
MAX_SYMBOL_CHARS = 32
MAX_FILENAME_CHARS = 200
MAX_PROMPT_DOCUMENT_CHARS = 60000
MAX_ANALYSIS_ITEMS = 40
MAX_CITATIONS = 60
MAX_METRICS = 40
MIN_QUOTE_CHARS = 4
LEASE_TTL_SECONDS = 900

ALLOWED_PERSONAL_CONFIG_FIELDS = {
    "daily_model_call_limit",
    "model_timeout_seconds",
    "model_client",
}

SYSTEM_PROMPT = """你是一名个人 A 股研究助手。你只能依据用户提供的公告原文回答，\
不得引入原文之外的事实、数据或推测。你必须返回一个 JSON 对象，且只返回 JSON。\
所有引用必须逐字复制原文中的片段；原文中没有依据的结论也要照常输出，但要在正文里说明\
依据不足，不得编造 quote。"""

_WRAPPING_QUOTES = (("“", "”"), ("「", "」"), ("『", "』"), ('"', '"'), ("'", "'"))
_NUMBER_RE = re.compile(r"[-+]?\d[\d,]*(?:\.\d+)?")
_CLAIM_NUMBER_RE = re.compile(r"^[-+]?\d[\d,]*(?:\.\d+)?$")
# <head> 里的 title/meta 是文档元数据，不是可引用的正文；正文抽取仍复用
# evidence_parsing 的块级/丢弃标签口径，仅额外丢弃 head。
_PARAGRAPH_DROP_TAGS = set(_DROP_CONTENT_TAGS) | {"head", "title"}
# 同比天然跨两个期间；fact_calculators 的 A29 规则要求显式允许并写进回执。
_PERIOD_SPANNING_OPERATIONS = {"yoy_growth"}


class PersonalResearchError(ValueError):
    """可读的个人入口输入/状态错误（消息不含凭据）。"""


class ModelCallError(RuntimeError):
    """模型请求失败；消息已脱敏，可直接展示。"""


class ModelOutputError(ValueError):
    """模型输出无法按约定解析；消息可直接展示。"""


# --------------------------------------------------------------------------- #
# 配置
# --------------------------------------------------------------------------- #

def _personal_options(config: Dict[str, Any]) -> Dict[str, Any]:
    """个人入口的有限配额与超时（默认保守，可配置，但 0 不是不限额）。"""
    raw = (config or {}).get("personal_research") or {}
    if not isinstance(raw, dict):
        raise PersonalResearchError("personal_research 配置必须是对象")
    unexpected = set(raw) - ALLOWED_PERSONAL_CONFIG_FIELDS
    if unexpected:
        raise PersonalResearchError(
            "personal_research 配置有未知字段：{0}".format(sorted(unexpected)))
    limit = raw.get("daily_model_call_limit", DEFAULT_DAILY_MODEL_CALL_LIMIT)
    if isinstance(limit, bool) or not isinstance(limit, int) or limit < 1:
        raise PersonalResearchError(
            "daily_model_call_limit 必须是 >=1 的整数；个人入口不接受 0（0 在通用"
            " budget_guard 中表示不限额，这里必须使用有限上限）")
    if limit > MAX_DAILY_MODEL_CALL_LIMIT:
        raise PersonalResearchError(
            "daily_model_call_limit 不得超过 {0}".format(MAX_DAILY_MODEL_CALL_LIMIT))
    timeout = raw.get("model_timeout_seconds", DEFAULT_MODEL_TIMEOUT_SECONDS)
    if isinstance(timeout, bool) or not isinstance(timeout, int) or \
            not 1 <= timeout <= MAX_MODEL_TIMEOUT_SECONDS:
        raise PersonalResearchError(
            "model_timeout_seconds 必须是 1..{0} 的整数".format(MAX_MODEL_TIMEOUT_SECONDS))
    client = raw.get("model_client")
    if client is not None and not callable(client):
        raise PersonalResearchError("model_client 必须是可调用对象（测试替身入口）")
    return {"daily_model_call_limit": limit, "model_timeout_seconds": timeout,
            "model_client": client}


def _llm_settings(config: Dict[str, Any]) -> Dict[str, Any]:
    """本地既有 llm_agent 配置：OpenAI-compatible 地址、模型与密钥环境变量。"""
    llm = (config or {}).get("llm_agent") or {}
    if not isinstance(llm, dict):
        raise PersonalResearchError("llm_agent 配置必须是对象")
    base_url = str(os.environ.get("LLM_BASE_URL") or llm.get("base_url")
                   or "https://api.deepseek.com/v1").strip()
    model = str(os.environ.get("LLM_MODEL") or llm.get("model")
                or "deepseek-v4-pro").strip()
    if not base_url or not model:
        raise PersonalResearchError("llm_agent.base_url / model 不能为空")
    # 与 llm_agent 使用同一套密钥环境变量（LLM_API_KEY / DEEPSEEK_API_KEY），
    # 密钥只在内存中用于请求头，绝不写入任务、结果、日志或错误消息。
    api_key = _select_api_key(base_url)
    enabled = llm.get("enabled") is True
    # 本地 Ollama 的 qwen3 需要显式 reasoning_effort=none 才返回正文；只在
    # 配置里设置了该字段时发送，其它兼容端点保持各自原有请求。
    reasoning_effort = str(llm.get("reasoning_effort") or "").strip()
    return {"base_url": base_url, "model": model, "api_key": api_key,
            "enabled": enabled, "configured": enabled and bool(api_key),
            "reasoning_effort": reasoning_effort}


# --------------------------------------------------------------------------- #
# 输入校验
# --------------------------------------------------------------------------- #

def _require_text(value: Any, *, field: str, max_chars: int) -> str:
    text = str(value or "").strip()
    if not text:
        raise PersonalResearchError("{0} 不能为空".format(field))
    if any(ord(char) < 32 and char not in "\t\n\r" for char in text):
        raise PersonalResearchError("{0} 含有不支持的控制字符".format(field))
    if len(text) > max_chars:
        raise PersonalResearchError("{0} 超过 {1} 个字符".format(field, max_chars))
    return text


def _require_symbol(symbol: Any) -> str:
    return _require_text(symbol, field="股票代码", max_chars=MAX_SYMBOL_CHARS)


def _require_question(question: Any) -> str:
    return _require_text(question, field="研究问题", max_chars=MAX_QUESTION_CHARS)


def _require_filename(filename: Any) -> str:
    raw = str(filename or "").replace("\\", "/")
    name = raw.rsplit("/", 1)[-1].strip()
    name = "".join(char for char in name if ord(char) >= 32)
    if not name:
        name = "announcement"
    return name[:MAX_FILENAME_CHARS]


def _require_document(document: Any) -> bytes:
    if not isinstance(document, (bytes, bytearray)):
        raise PersonalResearchError("document 必须是 bytes（原件字节）")
    payload = bytes(document)
    if not payload:
        raise PersonalResearchError("document 为空，无法研究")
    if len(payload) > MAX_DOCUMENT_BYTES:
        raise PersonalResearchError(
            "document 超过 {0} 字节上限".format(MAX_DOCUMENT_BYTES))
    return payload


def _require_case_id(case_id: Any) -> str:
    value = str(case_id or "").strip()
    if not value:
        raise PersonalResearchError("case_id 不能为空")
    return value


# --------------------------------------------------------------------------- #
# 原文解析：段落（HTML）/ 物理页（文本层 PDF）
# --------------------------------------------------------------------------- #

class _ParagraphExtractor(HTMLParser):
    """按块级元素切分可见正文；丢弃 script/style 等不可见内容。

    与 :func:`stock_agent.evidence_parsing.extract_body` 使用同一组块级/丢弃标签，
    保证分段结果和共享正文抽取的可见文本口径一致。
    """

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.paragraphs: List[str] = []
        self._buffer: List[str] = []
        self._drop_depth = 0

    def handle_starttag(self, tag, attrs) -> None:
        if tag in _PARAGRAPH_DROP_TAGS:
            self._drop_depth += 1
        elif tag in _BLOCK_TAGS:
            self._flush()

    def handle_endtag(self, tag) -> None:
        if tag in _PARAGRAPH_DROP_TAGS and self._drop_depth:
            self._drop_depth -= 1
        elif tag in _BLOCK_TAGS:
            self._flush()

    def handle_data(self, data) -> None:
        if not self._drop_depth and data:
            self._buffer.append(data)

    def _flush(self) -> None:
        text = " ".join("".join(self._buffer).split())
        self._buffer = []
        if text:
            self.paragraphs.append(text)

    def finish(self) -> List[str]:
        try:
            self.close()
        finally:
            self._flush()
        return self.paragraphs


def _html_paragraphs(document: bytes) -> List[str]:
    try:
        source = document.decode("utf-8-sig", errors="strict")
    except UnicodeError as exc:
        raise PersonalResearchError("HTML 原件不是有效 UTF-8") from exc
    extractor = _ParagraphExtractor()
    try:
        extractor.feed(source)
        paragraphs = extractor.finish()
    except Exception as exc:  # html.parser 在极端输入下会抛错
        raise PersonalResearchError("HTML 解析失败：{0}".format(type(exc).__name__)) from exc
    return paragraphs


_PARSE_FAILURE_MESSAGES = {
    "empty": "原件为空，没有可研究的正文",
    "not_utf8": "HTML/文本原件不是有效 UTF-8",
    "too_large": "原件超过正文抽取大小上限",
    "needs_ocr": "PDF 没有可读文本层（扫描件需要 OCR），当前只接受含文本层的 PDF",
    "encrypted": "PDF 已加密，无法读取原文",
    "corrupt": "PDF 结构损坏，无法读取原文",
    "unsupported_pdf_feature": "PDF 使用了当前解析器不支持的字体/对象结构",
    "unsupported_format": "不支持的原件格式，只接受 HTML 或含文本层 PDF",
    "unsupported_content": "原件包含不支持的控制字符",
}


def _parse_failure_message(parsed: Dict[str, Any]) -> str:
    status = str(parsed.get("status") or "unknown")
    base = _PARSE_FAILURE_MESSAGES.get(status) or "原件正文解析失败（{0}）".format(status)
    reason = str(parsed.get("reason") or "").strip()
    return base + ("：{0}".format(reason) if reason else "")


def _parse_document(document: bytes) -> Dict[str, Any]:
    """解析原件为可回查的段落/页片段；失败是明确拒绝，不返回空文本。

    PDF 先走机构冻结的 ``extract_body``（简单字体子集）；当它因 CID/Type0 等
    受支持范围外的字体拒绝时，个人入口再用 ``personal_pdf`` 的 ToUnicode
    解码层按物理页重试 —— 旧解析器与机构模块不改，扫描件仍显式报错。
    """
    parsed = extract_body(document)
    status = str(parsed.get("status") or "")
    if status != "ok":
        fmt = str(parsed.get("detected_format") or "")
        if fmt == "pdf" and status == "unsupported_pdf_feature":
            # 个人 CID/对象流文本层：优先用固定版 pypdf（KONM-205 镜像已装），
            # 只有在它不可用/读不了时才退回内置 CID 解码层。
            fallback = extract_pdf_text_pypdf(document)
            if str(fallback.get("status") or "") != "ok":
                personal = extract_pdf_text_personal(document)
                if str(personal.get("status") or "") == "ok":
                    fallback = personal
                elif "pypdf" in str(fallback.get("reason") or ""):
                    raise PersonalResearchError(_parse_failure_message(fallback))
                else:
                    raise PersonalResearchError(_parse_failure_message(personal))
            parsed = fallback
            status = "ok"
        else:
            raise PersonalResearchError(_parse_failure_message(parsed))
    fmt = str(parsed.get("detected_format") or "text")
    page_count = 0
    unreadable_pages: List[int] = []
    if fmt == "pdf":
        pages = parsed.get("pages") or []
        page_count = int(parsed.get("page_count") or len(pages))
        leading_subjects, leading_conditions = _leading_contexts(pages)
        segments: List[Dict[str, Any]] = []
        for page in pages:
            text = str(page.get("text") or "")
            number = int(page.get("page") or (len(segments) + 1))
            if not text.strip():
                unreadable_pages.append(number)
                continue
            segments.append({"kind": "pdf_page", "number": number, "text": text,
                             "text_incomplete": bool(
                                 page.get("text_incomplete")),
                             "leading_subject": leading_subjects.get(number, ""),
                             "leading_condition": leading_conditions.get(
                                 number, "")})
        if not segments:
            raise PersonalResearchError("PDF 文本层没有可用文字")
        segment_kind = "pdf_page"
        parser_version = str(parsed.get("parser_version") or "")
    elif fmt == "html":
        paragraphs = _html_paragraphs(document)
        segments = [{"kind": "html_paragraph", "number": index, "text": text}
                    for index, text in enumerate(paragraphs, start=1)]
        if not segments:
            raise PersonalResearchError("HTML 没有可读的可见正文")
        segment_kind = "html_paragraph"
        parser_version = str(parsed.get("parser_version") or "")
    else:
        text = str(parsed.get("text") or "")
        paragraphs = [" ".join(part.split())
                      for part in re.split(r"\n\s*\n", text) if part.strip()]
        if not paragraphs and text.strip():
            paragraphs = [" ".join(text.split())]
        segments = [{"kind": "text_paragraph", "number": index, "text": part}
                    for index, part in enumerate(paragraphs, start=1)]
        if not segments:
            raise PersonalResearchError("文本原件没有可读正文")
        segment_kind = "text_paragraph"
        parser_version = str(parsed.get("parser_version") or "")
    return {"format": fmt, "parser_version": parser_version,
            "segment_kind": segment_kind, "segments": segments,
            "page_count": page_count,
            "unreadable_pages": unreadable_pages,
            "incomplete_pages": [segment["number"] for segment in segments
                                 if segment.get("text_incomplete")]}


def _segment_label(segment: Dict[str, Any]) -> str:
    kind = segment.get("kind")
    number = int(segment.get("number") or 0)
    if kind == "pdf_page":
        return "第{0}页".format(number)
    return "第{0}段".format(number)


# --------------------------------------------------------------------------- #
# 原件保存与回查（内容寻址，和 TaskStore 同目录）
# --------------------------------------------------------------------------- #

def _document_store_root(store: TaskStore) -> Path:
    return Path(store.db_path).parent / DOCUMENT_STORE_DIR


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _store_document(store: TaskStore, document: bytes, *, parsed: Dict[str, Any],
                    filename: str) -> Dict[str, Any]:
    sha = hashlib.sha256(document).hexdigest()
    root = _document_store_root(store)
    root.mkdir(parents=True, exist_ok=True)
    path = root / sha
    if path.is_file() and _sha256_file(path) == sha:
        pass  # 同一原件（内容寻址）已在案件中，不覆盖、不复制
    else:
        temp_path = root / (sha + ".tmp-" + uuid.uuid4().hex[:8])
        with temp_path.open("wb") as handle:
            handle.write(document)
        os.replace(temp_path, path)
    return {
        "filename": filename,
        "sha256": sha,
        "byte_size": len(document),
        "format": parsed["format"],
        "parser_version": parsed["parser_version"],
        "segment_kind": parsed["segment_kind"],
        "segment_count": len(parsed["segments"]),
        "page_count": parsed.get("page_count") or 0,
        "unreadable_pages": parsed.get("unreadable_pages") or [],
        "incomplete_pages": parsed.get("incomplete_pages") or [],
        "path": str(path),
        "relative_path": "{0}/{1}".format(DOCUMENT_STORE_DIR, sha),
    }


def _load_document(store: TaskStore, document: Dict[str, Any]) -> bytes:
    """按案件记录回读原件（允许工作目录整体移动，仍按相对路径兜底）。"""
    sha = str(document.get("sha256") or "")
    if not sha:
        raise PersonalResearchError("案件缺少原件摘要，无法重新解析")
    candidates = []
    if document.get("path"):
        candidates.append(Path(str(document["path"])))
    if document.get("relative_path"):
        candidates.append(Path(store.db_path).parent / str(document["relative_path"]))
    for path in candidates:
        if path.is_file():
            data = path.read_bytes()
            if hashlib.sha256(data).hexdigest() != sha:
                raise PersonalResearchError("原件摘要不一致，拒绝使用被改动的原件")
            return data
    raise PersonalResearchError(
        "原件文件缺失，无法追问：{0}".format(document.get("filename") or "announcement"))


# --------------------------------------------------------------------------- #
# 模型请求（OpenAI-compatible；超时/错误消息脱敏）
# --------------------------------------------------------------------------- #

def _http_completion(request: Dict[str, Any]) -> Dict[str, Any]:
    """默认客户端：POST {base_url}/chat/completions，带总墙钟超时。"""
    base_url = str(request.get("base_url") or "").rstrip("/")
    model = str(request.get("model") or "")
    timeout = int(request.get("timeout_seconds") or DEFAULT_MODEL_TIMEOUT_SECONDS)
    api_key = _select_api_key(base_url)
    if not api_key:
        raise ModelCallError(
            "未配置模型密钥：请设置 LLM_API_KEY 或 DEEPSEEK_API_KEY 环境变量")
    body = {
        "model": model,
        "temperature": 0.2,
        "messages": [
            {"role": "system", "content": str(request.get("system_prompt") or "")},
            {"role": "user", "content": str(request.get("user_content") or "")},
        ],
        "response_format": {"type": "json_object"},
    }
    if str(request.get("reasoning_effort") or ""):
        body["reasoning_effort"] = str(request["reasoning_effort"])
    payload = json.dumps(body, ensure_ascii=False).encode("utf-8")
    http_request = urllib.request.Request(
        base_url + "/chat/completions",
        data=payload,
        headers={"Content-Type": "application/json",
                 "Authorization": "Bearer {0}".format(api_key)},
        method="POST",
    )
    started = time.monotonic()
    try:
        with urllib.request.urlopen(http_request, timeout=timeout) as response:
            response_body = _read_json_response_with_deadline(
                response, timeout, started)
    except urllib.error.HTTPError as exc:
        # 不回显请求头、请求体或 URL，避免任何凭据进入消息。
        raise ModelCallError("模型服务返回 HTTP {0}".format(int(exc.code))) from None
    except (TimeoutError, socket.timeout):
        raise ModelCallError("模型调用超时（{0} 秒）".format(timeout)) from None
    except urllib.error.URLError as exc:
        reason = getattr(exc, "reason", None)
        if isinstance(reason, (TimeoutError, socket.timeout)):
            raise ModelCallError("模型调用超时（{0} 秒）".format(timeout)) from None
        raise ModelCallError("模型服务连接失败（{0}）".format(
            type(reason).__name__ if reason is not None else "URLError")) from None
    except (ValueError, json.JSONDecodeError):
        raise ModelCallError("模型响应不是有效 JSON") from None
    try:
        choice = response_body["choices"][0]
        content = choice["message"]["content"]
        if not isinstance(content, str) or not content.strip():
            raise ModelCallError("模型响应没有正文")
    except (KeyError, IndexError, TypeError):
        raise ModelCallError("模型响应不是有效的 Chat Completions 格式") from None
    return {
        "content": content,
        "model": str(response_body.get("model") or model),
        "request_id": str(response_body.get("id") or ""),
        "finish_reason": str(choice.get("finish_reason") or ""),
        "usage": response_body.get("usage") if isinstance(
            response_body.get("usage"), dict) else {},
    }


def _invoke_model(llm: Dict[str, Any], options: Dict[str, Any], *,
                  system_prompt: str, user_content: str) -> Tuple[str, Dict[str, Any]]:
    """调用模型；``personal_research.model_client`` 是隔离的测试替身接缝。"""
    request = {
        "base_url": llm["base_url"],
        "model": llm["model"],
        "timeout_seconds": options["model_timeout_seconds"],
        "system_prompt": system_prompt,
        "user_content": user_content,
    }
    if llm.get("reasoning_effort"):
        request["reasoning_effort"] = llm["reasoning_effort"]
    client: Optional[Callable[[Dict[str, Any]], Any]] = options.get("model_client")
    try:
        if client is None:
            result = _http_completion(request)
        else:
            result = client(dict(request))
    except ModelCallError:
        raise
    except (TimeoutError, socket.timeout):
        raise ModelCallError(
            "模型调用超时（{0} 秒）".format(options["model_timeout_seconds"])) from None
    except Exception as exc:  # 替身或网络层意外错误，消息保持脱敏
        raise ModelCallError(
            "模型调用失败（{0}）".format(type(exc).__name__)) from None
    if isinstance(result, dict):
        content = str(result.get("content") or "")
        meta = {key: result[key] for key in
                ("model", "request_id", "finish_reason", "usage") if key in result}
    elif isinstance(result, str):
        content, meta = result, {}
    else:
        raise ModelCallError("模型客户端返回类型无效")
    if not content.strip():
        raise ModelCallError("模型响应没有正文")
    return content, meta


# --------------------------------------------------------------------------- #
# 提示词与模型输出解析
# --------------------------------------------------------------------------- #

def _build_user_prompt(*, symbol: str, question: str, parsed: Dict[str, Any],
                       prior: Optional[Dict[str, Any]]) -> str:
    lines = ["标的：{0}".format(symbol), "本次问题：{0}".format(question), ""]
    if prior:
        lines.append("此前版本的研究（仅作参考，仍以公告原文为准）：")
        lines.append("上一问：{0}".format(prior.get("question") or ""))
        for item in (prior.get("analysis") or [])[:8]:
            lines.append("- 已有分析：{0}".format(str(item)[:500]))
        for item in (prior.get("counterevidence") or [])[:8]:
            lines.append("- 已有反证：{0}".format(str(item)[:500]))
        lines.append("")
    lines.append("公告原文（引用必须逐字复制，编号是段落/物理页）：")
    used = 0
    truncated = False
    for segment in parsed["segments"]:
        line = "【{0}】{1}".format(_segment_label(segment), segment["text"])
        if segment.get("text_incomplete"):
            line += "【本页文本层有未映射字符，引用需谨慎】"
        if used + len(line) > MAX_PROMPT_DOCUMENT_CHARS:
            if not used:
                # 单段就超过上限：至少给模型一个截断后的开头，而不是空原文。
                lines.append(line[:MAX_PROMPT_DOCUMENT_CHARS] + "（已截断）")
            truncated = True
            break
        lines.append(line)
        used += len(line)
    if truncated:
        lines.append("（原文过长，后续内容已省略）")
    for number in parsed.get("unreadable_pages") or []:
        lines.append("（第{0}页没有可读文本，未列入可引用原文）".format(number))
    lines.append("")
    lines.append(
        "请返回严格 JSON：\n"
        '{"analysis":[{"text":"分析结论","citation_ids":["c1"]}],\n'
        ' "counterevidence":[{"text":"反证或风险","citation_ids":["c2"]}],\n'
        ' "citations":[{"id":"c1","quote":"逐字原文片段"}],\n'
        ' "metrics":[{"name":"指标名","value":数值或null,"unit":"单位",'
        '"period":"期间","citation_id":"c1"}]}\n'
        "规则：citation 的 quote 必须逐字出现在上面的原文里；metrics 的数值必须能由"
        "原文引用确认，找不到就写 null；需要计算的派生指标可额外给出 "
        '{"computation":{"operation":"sum|difference|ratio|yoy_growth|convert_unit|multiply",'
        '"inputs":["直接由原文核实的指标名", "..."]}}。不要输出 JSON 以外的内容。')
    return "\n".join(lines)


def _strip_code_fence(text: str) -> str:
    body = text.strip()
    if body.startswith("```"):
        body = body.split("\n", 1)[1] if "\n" in body else ""
        if body.rstrip().endswith("```"):
            body = body.rstrip()[:-3]
    return body.strip()


def _normalize_quote(quote: Any) -> str:
    text = str(quote or "").strip()
    for opening, closing in _WRAPPING_QUOTES:
        if len(text) >= 2 and text.startswith(opening) and text.endswith(closing):
            text = text[len(opening):-len(closing)].strip()
            break
    return text


def _normalize_for_match(text: str) -> Tuple[str, List[int]]:
    """空白归一：CJK 旁的换行/空格不产生差异，其它空白折叠成一个空格。

    PDF 行拼接会在中文句子中间留下空白；引用是否「逐字一致」不应取决于这种
    排版空白。返回规范化文本及每个字符在原串中的下标（用于回填原文片段）。
    """
    chars: List[str] = []
    mapping: List[int] = []
    index = 0
    size = len(text)
    while index < size:
        char = text[index]
        if char.isspace():
            end = index
            while end < size and text[end].isspace():
                end += 1
            previous = chars[-1] if chars else ""
            following = text[end] if end < size else ""
            if previous and following and not (_is_wide(previous) or _is_wide(following)):
                if chars[-1] != " ":
                    chars.append(" ")
                    mapping.append(index)
            index = end
            continue
        chars.append(char)
        mapping.append(index)
        index += 1
    normalized = "".join(chars)
    if normalized.endswith(" "):
        remaining = len(normalized) - 1
        normalized = normalized[:remaining]
        mapping = mapping[:remaining]
    return normalized, mapping


def _locate_quote(quote: str, parsed: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    needle, _ = _normalize_for_match(quote)
    if not needle:
        return None
    for segment in parsed["segments"]:
        normalized, mapping = _normalize_for_match(segment["text"])
        at = normalized.find(needle)
        if at == -1:
            continue
        start = mapping[at]
        end = mapping[at + len(needle) - 1] + 1
        return {"segment": segment, "start": start, "end": end,
                "source_text": segment["text"][start:end]}
    return None


def _normalize_text_items(raw: Any, *, field: str) -> List[Dict[str, Any]]:
    if raw is None:
        return []
    if not isinstance(raw, list):
        raise ModelOutputError("{0} 必须是数组".format(field))
    items: List[Dict[str, Any]] = []
    for entry in raw[:MAX_ANALYSIS_ITEMS]:
        if isinstance(entry, str):
            text, ids = entry.strip(), []
        elif isinstance(entry, dict):
            text = str(entry.get("text") or "").strip()
            raw_ids = entry.get("citation_ids")
            if raw_ids is None and entry.get("citation_id") is not None:
                raw_ids = [entry.get("citation_id")]
            ids = [str(value).strip() for value in (raw_ids or [])
                   if str(value or "").strip()]
        else:
            continue
        if text:
            items.append({"text": text[:2000], "citation_ids": ids})
    if raw and not items:
        raise ModelOutputError("{0} 没有可解析的文本条目".format(field))
    return items


def _normalize_citations(raw: Any) -> List[Dict[str, Any]]:
    if raw is None:
        return []
    if not isinstance(raw, list):
        raise ModelOutputError("citations 必须是数组")
    citations: List[Dict[str, Any]] = []
    seen = set()
    for index, entry in enumerate(raw[:MAX_CITATIONS], start=1):
        if isinstance(entry, dict):
            quote = _normalize_quote(entry.get("quote"))
            citation_id = str(entry.get("id") or "c{0}".format(index)).strip()
        elif isinstance(entry, str):
            quote, citation_id = _normalize_quote(entry), "c{0}".format(index)
        else:
            continue
        if not quote or citation_id in seen:
            continue
        seen.add(citation_id)
        citations.append({"id": citation_id or "c{0}".format(index), "quote": quote})
    return citations


def _normalize_metrics(raw: Any) -> List[Dict[str, Any]]:
    """兼容数组与 {指标名: 数值} 两种写法；数值只是模型的"声明"。"""
    if raw is None:
        return []
    if isinstance(raw, dict):
        entries: List[Any] = [{"name": name, "value": value}
                              for name, value in raw.items()]
    elif isinstance(raw, list):
        entries = raw
    else:
        raise ModelOutputError("metrics 必须是数组或对象")
    metrics: List[Dict[str, Any]] = []
    for entry in entries[:MAX_METRICS]:
        if not isinstance(entry, dict):
            continue
        name = str(entry.get("name") or "").strip()
        if not name:
            continue
        raw_ids = entry.get("citation_ids")
        if raw_ids is None and entry.get("citation_id") is not None:
            raw_ids = [entry.get("citation_id")]
        computation = entry.get("computation")
        metrics.append({
            "name": name[:120],
            "claimed_value": entry.get("value"),
            "unit": str(entry.get("unit") or "").strip() or None,
            "period": str(entry.get("period") or "").strip() or None,
            "citation_ids": [str(value).strip() for value in (raw_ids or [])
                             if str(value or "").strip()],
            "quote": _normalize_quote(entry.get("quote")) or None,
            "computation": computation if isinstance(computation, dict) else None,
        })
    return metrics


def _parse_model_payload(content: str) -> Dict[str, Any]:
    body = _strip_code_fence(content)
    try:
        data = json.loads(body)
    except (ValueError, TypeError) as exc:
        raise ModelOutputError("模型输出不是有效 JSON") from exc
    if not isinstance(data, dict):
        raise ModelOutputError("模型输出必须是 JSON 对象")
    return data


# --------------------------------------------------------------------------- #
# 引用与数值校验
# --------------------------------------------------------------------------- #

def _claim_decimal(value: Any) -> Optional[Decimal]:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float)):
        return Decimal(str(value))
    if isinstance(value, str) and _CLAIM_NUMBER_RE.match(value.strip()):
        try:
            return Decimal(value.strip().replace(",", ""))
        except InvalidOperation:
            return None
    return None


def _numbers_in(text: str) -> List[Decimal]:
    found: List[Decimal] = []
    for match in _NUMBER_RE.finditer(text):
        try:
            number = Decimal(match.group(0).replace(",", ""))
        except InvalidOperation:
            continue
        if number not in found:
            found.append(number)
    return found


# 结论/指标必须由引用原文支持的确定性要素：指标名词、金额、单位、限定语。
# 同组词视为同一指标的不同说法（如 分红/红利/派息），组内任一命中即可。
_KEYWORD_GROUPS = (
    ("营业总收入", "营业收入", "营收", "销售额", "收入"),
    ("归母净利润", "净利润", "利润总额", "利润"),
    ("毛利率",),
    ("净利率",),
    ("每股收益", "每股"),
    ("现金红利", "股息", "红利", "分红", "派息"),
    ("现金流",),
    ("净资产", "总资产", "负债", "资产负债率"),
    ("研发",),
    ("营业成本", "成本", "费用"),
    ("回购",),
    ("市值",),
)
_METRIC_KEYWORDS = tuple(keyword for group in _KEYWORD_GROUPS
                         for keyword in group)
_METRIC_KEYWORD_GROUP = {keyword: group for group in _KEYWORD_GROUPS
                         for keyword in group}
_QUALIFIER_STEMS = (
    "审计", "含税", "免税", "预计", "实际", "通过", "同意", "完成",
    "终止", "取消", "有效", "无效", "减持", "增持", "质押", "冻结",
    "承诺", "保证",
)
_NEGATION_PREFIXES = ("未", "不", "无", "非", "暂不", "尚未", "未经", "免", "否")
# 英文公告的最小限定语对照（用于同一限定的跨语言核对）。
_ENGLISH_QUALIFIERS = {
    "审计": (("audited", "positive"), ("unaudited", "negative"),
             ("not audited", "negative")),
    "含税": (("including tax", "positive"), ("tax included", "positive"),
             ("excluding tax", "negative"), ("tax excluded", "negative")),
    "预计": (("preliminary", "positive"), ("expected", "positive"),
             ("estimated", "positive")),
    "实际": (("actual", "positive"),),
}
_UNIT_TOKENS = ("亿元", "万元", "千元", "百万元", "元/股", "港元", "美元",
                "欧元", "%", "％", "元", "股")
# 同一类期间/口径用于把结论与指标的数额绑定到同一条事实。
_PERIOD_MARKERS = (
    ("前三季度", "ytd"), ("半年度", "interim"), ("中期", "interim"),
    ("年度合计", "full_year"), ("全年", "full_year"),
    ("一季度", "q1"), ("第二季度", "q2"), ("第三季度", "q3"),
    ("第四季度", "q4"), ("本次", "current"), ("本期", "current"),
    ("上期", "prior"),
)
_AGGREGATE_MARKERS = ("总额", "合计", "共计", "总金额", "累计")
# 适用主体：同一金额在不同股东类别段落里出现时不能互相背书。
_SUBJECT_MARKERS = (
    ("QFII", "qfii"), ("合格境外机构投资者", "qfii"),
    ("沪股通", "stock_connect"), ("香港联交所", "stock_connect"),
    ("境内个人", "domestic_individual"), ("自然人股东", "domestic_individual"),
    ("证券投资基金", "domestic_individual"), ("个人投资者", "domestic_individual"),
    ("全球存托凭证", "gdr"), ("GDR", "gdr"),
    ("所有股东", "all_shareholders"), ("全体股东", "all_shareholders"),
    ("全部股东", "all_shareholders"),
    ("其他投资者", "other"),
)


def _keyword_support(text: str, evidence_texts: List[str]) -> Tuple[bool, str]:
    """结论提到的每个指标名词（按同义词组）都必须出现在引用原文里。"""
    keywords = [keyword for keyword in _METRIC_KEYWORDS if keyword in text]
    if not keywords:
        return True, ""
    checked = set()
    for keyword in keywords:
        group = _METRIC_KEYWORD_GROUP.get(keyword, (keyword,))
        if group in checked:
            continue
        checked.add(group)
        if not any(member in evidence
                   for member in group
                   for evidence in evidence_texts):
            return False, "结论中的「{0}」未在引用原文中出现".format(keyword)
    return True, ""


def _numbers_support(text: str, evidence_texts: List[str]) -> Tuple[bool, str]:
    """结论里的每个数值都必须能在引用原文中找到（按 Decimal 比较）。"""
    numbers = _numbers_in(text)
    if not numbers:
        return True, ""
    evidence_numbers = set()
    for evidence in evidence_texts:
        evidence_numbers.update(_numbers_in(evidence))
    missing = [number for number in numbers if number not in evidence_numbers]
    if missing:
        return False, "结论中的数值 {0} 未在引用原文中出现".format(
            ", ".join(str(number) for number in missing))
    return True, ""


def _units_support(text: str, evidence_texts: List[str]) -> Tuple[bool, str]:
    """结论里的金额/百分比单位必须与引用原文一致。"""
    units = [unit for unit in _UNIT_TOKENS if unit in text]
    for unit in units:
        if not any(unit in evidence for evidence in evidence_texts):
            return False, "结论中的单位「{0}」未在引用原文中出现".format(unit)
    return True, ""


def _qualifier_polarities(text: str, stem: str) -> set:
    polarities = set()
    for match in re.finditer(re.escape(stem), text):
        prefix = text[max(0, match.start() - 4):match.start()]
        negative = any(marker in prefix for marker in _NEGATION_PREFIXES)
        polarities.add("negative" if negative else "positive")
    for term, polarity in _ENGLISH_QUALIFIERS.get(stem, ()):
        if re.search(r"(?<![a-z])" + re.escape(term) + r"(?![a-z])",
                     text.lower()):
            polarities.add(polarity)
    return polarities


def _qualifier_support(text: str, evidence_texts: List[str]) -> Tuple[bool, str]:
    """审计/含税/预计等限定语必须同时出现在原文，且否定/肯定方向一致。"""
    for stem in _QUALIFIER_STEMS:
        if stem not in text:
            continue
        claim_polarities = _qualifier_polarities(text, stem)
        evidence_polarities = set()
        for evidence in evidence_texts:
            evidence_polarities |= _qualifier_polarities(evidence, stem)
        if not evidence_polarities:
            return False, "结论中的「{0}」未在引用原文中出现".format(stem)
        if claim_polarities - evidence_polarities:
            return False, "结论对「{0}」的表述与引用原文的否定/肯定方向不一致".format(
                stem)
    return True, ""


def _claim_supported(text: str,
                     evidence: List[Dict[str, str]]) -> Tuple[bool, str]:
    if _has_value_number(text) and not _value_assertions_affirmative(text):
        return False, "结论不是肯定等值/归属（含附加谓语或排除措辞）"
    if _predicate_negated(text):
        return False, "结论的数值说明含否定/排除语素，无法确认其成立"
    # 适用范围条件（可能来自上一页/前一小节）也是引文证据的一部分：
    # 结论里的期限数字（如 1 个月、1 年）由它支撑。
    evidence_texts = ["{0} {1}".format(item["text"], item.get("condition") or "")
                      for item in evidence]
    for check in (_keyword_support, _numbers_support, _units_support,
                  _qualifier_support):
        ok, reason = check(text, evidence_texts)
        if not ok:
            return False, reason
    return _facts_support(text, evidence)


def _metric_anchor(source_text: str, name: str) -> Optional[int]:
    """指标名在引用原文中的位置；找不到就是证据不足，不做模糊猜测。"""
    positions: List[int] = []
    for group in _KEYWORD_GROUPS:
        if not any(member in name for member in group):
            continue
        for member in group:
            if member in source_text:
                positions.append(source_text.find(member))
    if name and name in source_text:
        positions.append(source_text.find(name))
    if re.search(r"[A-Za-z]", name):
        match = re.search(re.escape(name), source_text, re.IGNORECASE)
        if match:
            positions.append(match.start())
    return min(positions) if positions else None


def _anchor_number(source_text: str, anchor: int) -> Optional[Decimal]:
    """取指标名之后最近的数值；其后无数值时取之前最近的数值。"""
    numbers: List[Tuple[int, Decimal]] = []
    for match in _NUMBER_RE.finditer(source_text):
        try:
            numbers.append((match.start(),
                            Decimal(match.group(0).replace(",", ""))))
        except InvalidOperation:
            continue
    after = [value for position, value in numbers if position >= anchor]
    if after:
        return after[0]
    before = [value for position, value in numbers if position < anchor]
    return before[-1] if before else None


def _metric_unit_supported(unit: Optional[str], source_text: str) -> bool:
    if not unit:
        return True
    if unit in source_text:
        return True
    parts = [part for part in re.split(r"[/每]", unit) if part]
    return bool(parts) and all(part in source_text for part in parts)


def _period_of(text: str) -> str:
    """把文本里的期间词归一到同一组（中期/半年度、全年/年度合计…）。"""
    for marker, group in _PERIOD_MARKERS:
        if marker in text:
            return group
    return ""


def _caliber_of(text: str) -> str:
    """每股口径与总额/合计口径分开；无法判断时为空。

    「每股累计/每股合计」仍是每股口径，所以 per_share 优先于 aggregate。
    """
    if any(marker in text for marker in ("每股", "元/股", "元／股")):
        return "per_share"
    if any(marker in text for marker in _AGGREGATE_MARKERS):
        return "aggregate"
    return ""


def _unit_after(text: str, end: int) -> str:
    tail = text[end:end + 6].lstrip()
    for token in sorted(_UNIT_TOKENS, key=len, reverse=True):
        if tail.startswith(token):
            return token
    return ""


def _subject_of(text: str) -> str:
    """把股东类别归一到 qfii / stock_connect / domestic_individual / gdr…"""
    for marker, subject in _SUBJECT_MARKERS:
        if marker in text:
            return subject
    return ""


def _sets_subject_scope(clause: str) -> bool:
    """只有「（N）对于…股东」这类适用对象句才把主体传给后续金额句。

    「登记在册的全体股东」这类程序性描述不是适用范围声明，不能把后面的
    分红事实错误地标成全体股东专属。
    """
    stripped = clause.strip()
    if not _subject_of(stripped):
        return False
    return bool(re.match(r"^[（(]?\d*[）)]?\s*对于", stripped)
                or stripped.startswith("对于")
                or "适用于" in stripped)


def _trailing_subject_of(prefix: str) -> str:
    """引文之前最近的适用范围句决定该位置所属的小节主体。"""
    subject = ""
    for clause in re.split(r"[，。；\n！？、]", prefix):
        if _sets_subject_scope(clause):
            subject = _subject_of(clause)
    return subject


def _condition_of(clause: str) -> str:
    """提取持股期限/适用条件短语；没有条件词时为空。"""
    stripped = clause.strip()
    if not stripped or ("持股期限" not in stripped and "条件" not in stripped):
        return ""
    text = stripped
    for separator in ("：", ":"):
        if separator in text:
            text = text.rsplit(separator, 1)[1]
    text = text.strip().rstrip("，,。；;").rstrip("的").strip()
    if "持股期限" not in text and "条件" not in text:
        return ""
    return text


_PUNCT_NORMALIZE = str.maketrans({
    "（": "(", "）": ")", "，": ",", "。": ".", "；": ";",
    "：": ":", "、": ",", "％": "%", "％": "%",
})


def _normalize_condition_text(text: str) -> str:
    """去空白、统一全/半角标点；保留括号端点与尾部「的」。"""
    return re.sub(r"\s+", "", str(text)).translate(_PUNCT_NORMALIZE)


def _condition_core(text: str) -> str:
    """条件基准串：规范化后去掉尾部「的」与句末标点。"""
    return _normalize_condition_text(text).rstrip("的,.;:")


def _condition_fragment(text: str, baseline: str) -> Optional[str]:
    """从结论的某个分句开头取出条件片段；必须与基准串逐字相等。

    fail-closed：条件必须位于分句开头、后接「的」/标点/结束。多一个字
    （之外/以外/并非/不再/条件…）、少一个字、语序改变、或条件前面还有
    修饰/否定词，都返回 ``None``（无法可靠核对）。
    """
    needle = _condition_core(baseline)
    if not needle:
        return None
    for clause in re.split(r"[，。；\n！？、：:]", str(text)):
        normalized = _normalize_condition_text(clause).strip("“”\"'「」『』【】[]")
        if not normalized:
            continue
        if not normalized.startswith(needle):
            continue
        rest = normalized[len(needle):]
        if rest and rest[0] not in "的,.;:":
            continue
        return needle
    return None


def _condition_exact_match(text: str, baseline: str) -> bool:
    return _condition_fragment(text, baseline) is not None


_PREDICATE_NEGATION_MORPHEMES = ("不", "未", "无", "非", "勿", "别")


def _predicate_negated(text: str, *, require_number: bool = True) -> bool:
    """谓词/数值所在分句出现否定或排除语素时，fail-closed 拒绝认证。

    只做「语素在分句里是否出现」的范围判断，不枚举具体短语；含数字的
    主张按数值分句检查，指标名按整名检查。非常/不断/非经常性损益等
    非否定用法会偏保守，按证据不足处理。
    """
    for clause in re.split(r"[，。；\n！？、：:]", str(text)):
        if require_number and _NUMBER_RE.search(clause) is None:
            continue
        normalized = re.sub(r"\s+", "", clause)
        if any(morpheme in normalized
               for morpheme in _PREDICATE_NEGATION_MORPHEMES):
            return True
    return False


_METRIC_NOUNS = (
    "税负", "税率", "红利", "股息", "派息", "分红", "金额", "总额",
    "收入", "利润", "净利率", "毛利率", "现金流", "成本", "费用",
    "股本", "市值", "收益", "比率", "比例", "净值", "资产", "负债",
    "每股", "EPS", "EBITDA",
)
_ASCII_METRIC_NOUNS = (
    "revenue", "income", "profit", "dividend", "eps", "margin",
    "cash_flow", "net_profit", "earnings",
)
# 数值后面只允许这些括号限定；其它括号内容（除外/排除…）不认证。
_TRAILING_QUALIFIERS = {"含税", "不含税", "税后", "税前"}
_RELATION_WORDS = ("等于", "为", "是")


def _value_positions(text: str) -> List[Dict[str, Any]]:
    """带单位的数值位置（百分比/货币/股数），条件里的 1个月/1年 不算。"""
    values: List[Dict[str, Any]] = []
    for match in _NUMBER_RE.finditer(text):
        unit = _unit_after(text, match.end())
        if unit in _UNIT_TOKENS:
            values.append({"start": match.start(), "end": match.end(),
                           "unit": unit})
    return values


def _strip_trailing_qualifiers(text: str) -> str:
    """只去掉白名单括号限定（含税/税后…）与句末标点；其它括号不认证。"""
    text = text.strip().rstrip("，,。；;、 \t\n")
    while text:
        match = re.search(r"[（(]([^（）()]*)[）)]$", text)
        if match is None:
            break
        content = re.sub(r"\s+", "", match.group(1))
        if content not in _TRAILING_QUALIFIERS:
            break
        text = text[:match.start()].rstrip("，,。；;、 \t\n")
    return text


_RELATION_MODIFIERS = ("约", "近", "大", "小", "高", "低", "超", "至",
                       "多", "少", "逾", "几", "不", "未", "无", "非")


def _relation_supported(before: str) -> bool:
    """数值前的等值关系：为/是/等于，或指标名词/计量名词的隐式归属。

    高于/低于/超过/大于/小于/至少/至多/约 等比较关系不在白名单内；
    「约为/约等于」这类副词化等值也不认证（等值词前不得带修饰语）。
    """
    before = before.rstrip()
    if not before:
        return False
    for word in _RELATION_WORDS:
        if before.endswith(word):
            prefix = before[:-len(word)]
            if prefix and prefix[-1] in _RELATION_MODIFIERS:
                return False
            return True
    return any(before.endswith(noun) for noun in _METRIC_NOUNS)


def _value_assertions_affirmative(text: str) -> bool:
    """白名单模板：每个分句都要有带单位的数值，且最后一个数值必须收尾。

    数值之后只允许「（含税）」这类括号限定；任何附加谓语/分句（之外、
    除外、税款、税率、该档不适用…）都不在模板内，按证据不足处理。
    """
    saw_value = False
    for clause in re.split(r"[，。；\n！？、：:]", str(text)):
        if not clause.strip():
            continue
        values = _value_positions(clause)
        if not values:
            return False
        last = values[-1]
        if not _relation_supported(clause[:last["start"]]):
            return False
        suffix = clause[last["end"]:].lstrip()
        if suffix.startswith(last["unit"]):
            suffix = suffix[len(last["unit"]):]
        if _strip_trailing_qualifiers(suffix):
            return False
        saw_value = True
    return saw_value


def _has_value_number(text: str) -> bool:
    return bool(_value_positions(str(text)))


_METRIC_NAME_EXCLUSIONS = ("除外", "排除", "免", "之外", "以外")
_METRIC_NAME_NEGATIONS = _METRIC_NAME_EXCLUSIONS + _PREDICATE_NEGATION_MORPHEMES


def _metric_name_is_affirmative(name: str) -> bool:
    """指标名必须是名词短语，且整名不得含排除/否定语义。"""
    if not name:
        return False
    if any(token in name for token in _METRIC_NAME_NEGATIONS):
        return False
    stripped = name.strip()
    if re.fullmatch(r"[A-Za-z0-9_ .\-]+", stripped):
        lowered = re.sub(r"[\d_ .\-]+$", "", stripped.lower())
        return any(lowered.endswith(noun) for noun in _ASCII_METRIC_NOUNS)
    without_tail = re.sub(r"[\d_ .\-]+$", "", stripped)
    return any(without_tail.endswith(noun) for noun in _METRIC_NOUNS)


def _trailing_condition_of(prefix: str) -> str:
    """同页引文之前、且在最近一次主体小节声明之后的条件。"""
    clauses = re.split(r"[，。；\n！？、]", prefix)
    last_scope = -1
    for index, clause in enumerate(clauses):
        if _sets_subject_scope(clause):
            last_scope = index
    condition = ""
    for clause in clauses[last_scope + 1:]:
        value = _condition_of(clause)
        if value:
            condition = value
    return condition


_PAGE_CONTINUATION_TERMINALS = ("。", "！", "？", "；", "!", "?", ";", ".")


def _leading_contexts(pages: List[Dict[str, Any]]) -> Tuple[Dict[int, str],
                                                           Dict[int, str]]:
    """按物理页顺序传递跨页续段的主体与条件。

    上一页末尾无句末标点时视为句子被分页截断，把最后确定的主体/条件带到
    下一页；扫描页/空页会中断连续段，下一页记 ``unknown``（无法确认范围），
    不做猜测。
    """
    subjects: Dict[int, str] = {}
    conditions: Dict[int, str] = {}
    carried_subject = ""
    carried_condition = ""
    previous = ""
    interrupted = False
    for page in pages:
        number = int(page.get("page") or 0)
        page_text = str(page.get("text") or "")
        if not page_text.strip():
            interrupted = True
            previous = page_text
            continue
        if interrupted:
            subjects[number] = "unknown" if carried_subject else ""
            conditions[number] = "unknown" if carried_condition else ""
            interrupted = False
        else:
            previous_tail = previous.rstrip()
            continuation = (bool(previous_tail) and not previous_tail.endswith(
                _PAGE_CONTINUATION_TERMINALS))
            subjects[number] = carried_subject if continuation else ""
            conditions[number] = carried_condition if continuation else ""
        own_subject = _trailing_subject_of(page_text)
        own_condition = _trailing_condition_of(page_text)
        carried_subject = own_subject or carried_subject
        carried_condition = own_condition or carried_condition
        previous = page_text
    return subjects, conditions


def _clause_fact(clause: str) -> Optional[Dict[str, Any]]:
    """从一个短句抽出一条可核对事实：主体 + 期间 + 口径 + 数额 + 单位。"""
    clause = clause.strip()
    if not clause:
        return None
    period = _period_of(clause)
    caliber = _caliber_of(clause)
    subject = _subject_of(clause)
    numbers: List[Dict[str, Any]] = []
    for match in _NUMBER_RE.finditer(clause):
        try:
            value = Decimal(match.group(0).replace(",", ""))
        except InvalidOperation:
            continue
        numbers.append({"value": value, "start": match.start(),
                        "unit": _unit_after(clause, match.end())})
    if not numbers:
        return None
    candidates = numbers
    if caliber == "per_share":
        anchor = clause.find("每股")
        if anchor == -1:
            anchor = clause.find("元/股")
        after = [number for number in numbers
                 if anchor != -1 and number["start"] >= anchor]
        candidates = after or numbers
    elif caliber == "aggregate":
        positions = [clause.find(marker) for marker in _AGGREGATE_MARKERS
                     if clause.find(marker) != -1]
        anchor = min(positions) if positions else -1
        after = [number for number in numbers
                 if anchor != -1 and number["start"] >= anchor]
        candidates = after or numbers
    else:
        # 没有口径词时只认带单位（元/亿元/%/股…）的数额，避免把年份当金额。
        candidates = [number for number in numbers if number["unit"]]
        if not candidates:
            return None
    with_unit = [number for number in candidates if number["unit"]]
    chosen = with_unit[0] if with_unit else candidates[0]
    return {"subject": subject, "condition": _condition_of(clause),
            "period": period, "caliber": caliber,
            "value": chosen["value"], "unit": chosen["unit"], "text": clause}


def _text_facts(text: str, *, carry_subject: bool = False,
                default_subject: str = "", carry_condition: bool = False,
                default_condition: str = "") -> List[Dict[str, Any]]:
    """抽事实；长段落里主体与条件在节标题/条件句后按顺序继承。

    ``default_subject`` / ``default_condition`` 是引文位置已确定的小节范围
    （例如只截取 QFII 小节或跨页续段里的金额句）。
    """
    facts: List[Dict[str, Any]] = []
    current_subject = default_subject
    current_condition = default_condition
    for clause in re.split(r"[，。；\n！？、]", text):
        if _sets_subject_scope(clause):
            current_subject = _subject_of(clause)
            current_condition = ""  # 新小节不继承上一节的持股条件
        condition = _condition_of(clause)
        if condition:
            current_condition = condition
        fact = _clause_fact(clause)
        if fact is None:
            continue
        if not fact["subject"] and carry_subject:
            fact["subject"] = current_subject
        if not fact["condition"] and carry_condition:
            fact["condition"] = current_condition
        facts.append(fact)
    return facts


def _units_compatible(left: str, right: str) -> bool:
    return left == right or left.startswith(right) or right.startswith(left)


def _claim_fact_matches(claim: Dict[str, Any], fact: Dict[str, Any]) -> bool:
    if claim["value"] != fact["value"]:
        return False
    claim_subject = _subject_of(claim["text"])
    fact_subject = str(fact.get("subject") or "")
    if fact_subject == "unknown":
        return False
    if fact_subject:
        # 限定主体的证据只能支持同一主体；省略或扩大主体的结论不予认证。
        if claim_subject != fact_subject:
            return False
    elif claim_subject:
        # 结论声称了主体，但证据没有适用范围，无法确认。
        return False
    fact_condition = str(fact.get("condition") or "")
    if fact_condition == "unknown":
        return False
    if fact_condition and not _condition_exact_match(
            claim["text"], fact_condition):
        return False
    if claim["caliber"] and fact["caliber"] != claim["caliber"]:
        return False
    if claim["period"]:
        if fact["period"] and fact["period"] != claim["period"]:
            return False
        if not fact["period"] and claim["period"] != "current":
            return False
    if claim["unit"] and fact["unit"] and not _units_compatible(
            claim["unit"], fact["unit"]):
        return False
    for group in _KEYWORD_GROUPS:
        if any(member in claim["text"] for member in group) and not any(
                member in fact["text"] for member in group):
            return False
    return True


def _facts_support(text: str,
                   evidence: List[Dict[str, str]]) -> Tuple[bool, str]:
    """结论的每个数额都要在同期间/同口径/同主体的原文事实上有对应。"""
    claims = _text_facts(text)
    if not claims:
        return True, ""
    evidence_facts: List[Dict[str, Any]] = []
    for item in evidence:
        evidence_facts.extend(_text_facts(
            item["text"], carry_subject=True,
            default_subject=str(item.get("subject") or ""),
            carry_condition=True,
            default_condition=str(item.get("condition") or "")))

    if not evidence_facts:
        return True, ""
    for claim in claims:
        if not any(_claim_fact_matches(claim, fact) for fact in evidence_facts):
            return False, "结论中的数额「{0}{1}」没有同期间/同口径的原文依据".format(
                claim["value"], claim["unit"])
    return True, ""


def _metric_fact_candidates(metric: Dict[str, Any],
                            facts: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    name = metric["name"]
    period = _period_of(name) or _period_of(str(metric.get("period") or ""))
    caliber = _caliber_of(name)
    subject = _subject_of(name)
    groups = [group for group in _KEYWORD_GROUPS
              if any(member in name for member in group)]
    candidates: List[Dict[str, Any]] = []
    metric_text = name + " " + str(metric.get("period") or "")
    if not _metric_name_is_affirmative(name):
        return []
    if _has_value_number(metric_text) and not _value_assertions_affirmative(
            metric_text):
        return []
    if _predicate_negated(metric_text, require_number=False):
        return []
    for fact in facts:
        fact_subject = str(fact.get("subject") or "")
        if fact_subject == "unknown":
            continue
        if fact_subject:
            if subject != fact_subject:
                continue
        elif subject:
            # 指标声称主体，但引用没有适用范围；不能把限定证据当通用证据。
            continue
        fact_condition = str(fact.get("condition") or "")
        if fact_condition == "unknown":
            continue
        if fact_condition and not _condition_exact_match(
                metric_text, fact_condition):
            continue
        if caliber and fact["caliber"] != caliber:
            continue
        if period:
            if fact["period"] and fact["period"] != period:
                continue
            if not fact["period"] and period != "current":
                continue
        if groups and not all(any(member in fact["text"] for member in group)
                              for group in groups):
            continue
        if not _metric_unit_supported(metric.get("unit"), fact["text"]):
            continue
        candidates.append(fact)
    return candidates


def _verify_citations(raw_citations: List[Dict[str, Any]],
                      parsed: Dict[str, Any], filename: str) -> List[Dict[str, Any]]:
    verified: List[Dict[str, Any]] = []
    for citation in raw_citations:
        quote = citation["quote"]
        located = _locate_quote(quote, parsed)
        if located is None or len(_normalize_for_match(quote)[0]) < MIN_QUOTE_CHARS:
            verified.append({
                "id": citation["id"], "quote": quote, "document": filename,
                "verified": False, "status": "待核实", "locator": None,
                "source_text": None,
                "note": "引用未能在原文中逐字核对（或引文过短），请人工复核",
            })
            continue
        segment = located["segment"]
        locator = {"kind": segment["kind"], "number": segment["number"],
                   "label": _segment_label(segment)}
        if segment.get("text_incomplete"):
            verified.append({
                "id": citation["id"], "quote": quote, "document": filename,
                "verified": False, "status": "待核实",
                "locator": {**locator, "incomplete": True},
                "source_text": located["source_text"],
                "note": "引用所在页文本层含未映射字符，无法确认引文完整，不予认证",
            })
            continue
        # 引文自身的「（N）对于…」会在 _text_facts 内生效；这里记录
        # 引文起点之前（含跨页续段）已经确定的小节主体与条件，供短引文兜底。
        prefix = segment["text"][:located["start"]]
        prefix_subject = _trailing_subject_of(prefix)
        applicability = prefix_subject or segment.get("leading_subject") or ""
        if prefix_subject:
            applicability_condition = _trailing_condition_of(prefix)
        else:
            applicability_condition = (
                _trailing_condition_of(prefix)
                or segment.get("leading_condition") or "")
        verified.append({
            "id": citation["id"], "quote": quote, "document": filename,
            "verified": True, "status": "已核对",
            "locator": locator,
            "source_text": located["source_text"],
            "applicability_subject": applicability,
            "applicability_condition": applicability_condition,
            "char_start": located["start"], "char_end": located["end"],
        })
    return verified


def _attach_citations(items: List[Dict[str, Any]],
                      citations_by_id: Dict[str, Dict[str, Any]]) -> List[Dict[str, Any]]:
    resolved: List[Dict[str, Any]] = []
    for item in items:
        good = [citations_by_id[citation_id] for citation_id in item["citation_ids"]
                if citation_id in citations_by_id
                and citations_by_id[citation_id]["verified"]]
        note = ""
        if good:
            supported, note = _claim_supported(item["text"], [
                {"text": citation["source_text"],
                 "subject": citation.get("applicability_subject") or "",
                 "condition": citation.get("applicability_condition") or ""}
                for citation in good])
        else:
            supported = False
            note = "没有可回查的原文引用"
        if supported:
            grouped: Dict[str, List[str]] = {}
            for citation in good:
                grouped.setdefault(citation["document"], []).append(
                    citation["locator"]["label"])
            parts = ["{0} {1}".format(name, "、".join(labels))
                     for name, labels in grouped.items()]
            text = "{0}（出处：{1}）".format(item["text"], "；".join(parts))
            status = "已核对"
            citation_ids = [citation["id"] for citation in good]
        else:
            text = "{0}【待核实】".format(item["text"])
            status = "待核实"
            citation_ids = [citation["id"] for citation in good] or list(
                item["citation_ids"])
        resolved.append({"text": text, "status": status,
                         "citation_ids": citation_ids,
                         **({"note": note} if note else {})})
    return resolved


def _verified_metric_source(metric: Dict[str, Any], parsed: Dict[str, Any],
                            citations_by_id: Dict[str, Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    """确定指标的原文依据：优先自有 quote，其次引用的已核对 citation。"""
    if metric.get("quote"):
        located = _locate_quote(metric["quote"], parsed)
        if located is not None and not located["segment"].get("text_incomplete"):
            segment = located["segment"]
            prefix = segment["text"][:located["start"]]
            prefix_subject = _trailing_subject_of(prefix)
            applicability = prefix_subject or segment.get("leading_subject") or ""
            if prefix_subject:
                applicability_condition = _trailing_condition_of(prefix)
            else:
                applicability_condition = (
                    _trailing_condition_of(prefix)
                    or segment.get("leading_condition") or "")
            return {"source_text": located["source_text"],
                    "locator": {"kind": segment["kind"], "number": segment["number"],
                                "label": _segment_label(segment)},
                    "applicability_subject": applicability,
                    "applicability_condition": applicability_condition}
        return None
    for citation_id in metric.get("citation_ids") or []:
        citation = citations_by_id.get(citation_id)
        if citation and citation["verified"]:
            return {"source_text": citation["source_text"],
                    "locator": citation["locator"],
                    "applicability_subject": citation.get(
                        "applicability_subject") or "",
                    "applicability_condition": citation.get(
                        "applicability_condition") or ""}
    return None


def _stated_metric(metric: Dict[str, Any], parsed: Dict[str, Any],
                   citations_by_id: Dict[str, Dict[str, Any]]) -> Dict[str, Any]:
    base = {"name": metric["name"], "unit": metric["unit"],
            "period": metric["period"],
            "citation_ids": list(metric.get("citation_ids") or []),
            "source_quote": None, "locator": None}
    source = _verified_metric_source(metric, parsed, citations_by_id)
    if source is None:
        return {**base, "value": None, "verified": False, "status": "待核实",
                "note": "没有可在原文中核对的引用，数值保持 null"}
    source_text = source["source_text"]
    facts = _text_facts(source_text, carry_subject=True,
                        default_subject=source.get("applicability_subject") or "",
                        carry_condition=True,
                        default_condition=source.get(
                            "applicability_condition") or "")
    if facts:
        candidates = _metric_fact_candidates(metric, facts)
        if not candidates:
            return {**base, "value": None, "verified": False, "status": "待核实",
                    "source_quote": source_text, "locator": source["locator"],
                    "note": "引用中没有与该指标期间/口径匹配的数额，数值保持 null"}
        claimed = _claim_decimal(metric.get("claimed_value"))
        if claimed is not None:
            matching = [fact for fact in candidates if fact["value"] == claimed]
            if not matching:
                return {**base, "value": None, "verified": False,
                        "status": "待核实",
                        "source_quote": source_text,
                        "locator": source["locator"],
                        "note": "模型声明值与原文中该指标期间/口径的数额不一致，"
                                "数值保持 null"}
            value = claimed
            note = ""
        else:
            values = {fact["value"] for fact in candidates}
            if len(values) != 1:
                return {**base, "value": None, "verified": False,
                        "status": "待核实",
                        "source_quote": source_text,
                        "locator": source["locator"],
                        "note": "原文同期间/口径有多个数额，无法确定，数值保持 null"}
            value = next(iter(values))
            note = "原文中与指标名/期间对应的数额"
        fact = next(fact for fact in candidates if fact["value"] == value)
        return {**base, "value": float(value), "verified": True,
                "status": "已核对", "source_quote": source_text,
                "locator": source["locator"], "source_fact": fact["text"],
                **({"note": note} if note else {})}
    # 无结构化事实（例如英文原文、无单位金额）时才退回词锚点定位。
    anchor = _metric_anchor(source_text, metric["name"])
    if anchor is None:
        return {**base, "value": None, "verified": False, "status": "待核实",
                "source_quote": source_text, "locator": source["locator"],
                "note": "指标名未在引用原文中出现，不能把该引用当作它的证据"}
    nearest = _anchor_number(source_text, anchor)
    if nearest is None:
        return {**base, "value": None, "verified": False, "status": "待核实",
                "source_quote": source_text, "locator": source["locator"],
                "note": "引用中没有与该指标对应的数值"}
    claimed = _claim_decimal(metric.get("claimed_value"))
    if not _metric_unit_supported(metric.get("unit"), source_text):
        return {**base, "value": None, "verified": False, "status": "待核实",
                "source_quote": source_text, "locator": source["locator"],
                "note": "单位未在引用原文中出现，数值保持 null"}
    value = claimed if claimed is not None and claimed == nearest else nearest
    note = ""
    if claimed is not None and claimed != nearest:
        note = "模型声明值与原文数值不一致，采用原文解析值"
    elif claimed is None:
        note = "原文中该指标名后的最近数值"
    return {**base, "value": float(value), "verified": True, "status": "已核对",
            "source_quote": source_text, "locator": source["locator"],
            **({"note": note} if note else {})}


def _multiply_receipt(facts: List[Dict[str, Any]],
                      input_names: List[str]) -> Dict[str, Any]:
    """个人入口的乘法回执：仅支持「股数 × 每股金额 → 金额」。

    fact_calculators 的机构白名单不含乘法；这里只为个人分红总额做一条窄且
    可审计的 Decimal 计算，单位规则不满足时显式拒绝。
    """
    if len(facts) != 2:
        raise ValueError("multiply takes exactly two input facts")
    units = [str(fact.get("unit") or "") for fact in facts]
    if set(units) != {"股", "元/股"} and set(units) != {"股", "元"}:
        raise ValueError(
            "multiply inputs must be 股 and 元/股 (or 股 and 元), got {0}".format(
                sorted(units)))
    values = [Decimal(str(fact["value"])) for fact in facts]
    result = values[0] * values[1]
    rounded = result.quantize(Decimal("0.000001"))
    return {
        "operation": "multiply",
        "inputs": [
            {"fact_id": str(fact.get("fact_id") or ""),
             "value": fact.get("value"),
             "unit": str(fact.get("unit") or ""),
             "period": str(fact.get("period") or "")}
            for fact in facts
        ],
        "params": {},
        "result": {"value": float(rounded), "decimal_text": str(rounded),
                   "unit": "元"},
        "rounding": {"mode": "ROUND_HALF_UP", "places": 6},
        "computed_with": "decimal",
        "allow_mixed_periods": True,
        "input_periods": sorted({str(fact.get("period") or "")
                                 for fact in facts}),
        "input_names": list(input_names),
    }


def _computed_metric(metric: Dict[str, Any], stated: Dict[str, Dict[str, Any]],
                     parsed: Dict[str, Any],
                     citations_by_id: Dict[str, Dict[str, Any]]) -> Dict[str, Any]:
    base = {"name": metric["name"], "unit": metric["unit"],
            "period": metric["period"],
            "citation_ids": list(metric.get("citation_ids") or []),
            "source_quote": None, "locator": None}
    computation = metric.get("computation") or {}
    operation = str(computation.get("operation") or "").strip()
    input_names = [str(name).strip() for name in (computation.get("inputs") or [])
                   if str(name or "").strip()]
    if not operation or not input_names:
        return {**base, "value": None, "verified": False, "status": "待核实",
                "note": "派生指标缺少 operation/inputs，数值保持 null"}
    facts: List[Dict[str, Any]] = []
    for name in input_names:
        source = stated.get(name)
        if source is None or source.get("value") is None:
            return {**base, "value": None, "verified": False, "status": "待核实",
                    "note": "输入指标 {0} 没有已核实的数值，派生值保持 null".format(name)}
        facts.append({"fact_id": name, "value": source["value"],
                      "unit": source.get("unit") or "",
                      "period": source.get("period") or ""})
    cumulative = any(marker in str(metric["name"]) for marker in
                     ("累计", "合计", "总额", "全年", "年度合计"))
    period_spanning = (operation in _PERIOD_SPANNING_OPERATIONS
                       or operation == "multiply" or cumulative)
    try:
        if operation == "multiply":
            receipt = _multiply_receipt(facts, input_names)
        else:
            receipt = execute_operation(
                operation, inputs=facts,
                allow_mixed_periods=period_spanning)
    except (FactCalculationError, ValueError) as exc:
        return {**base, "value": None, "verified": False, "status": "待核实",
                "computation": {"operation": operation, "inputs": input_names},
                "note": "Python 计算被拒绝：{0}".format(exc)}
    result = receipt["result"]
    claimed = _claim_decimal(metric.get("claimed_value"))
    claim_verified: Optional[bool] = None
    note = ""
    if claimed is not None:
        if period_spanning:
            # fact_calculators 的 A29 规则要求跨期间显式授权（已写进 receipt），
            # facts_service 的严格校验默认拒绝跨期间；这里直接与 Decimal 回执比对。
            claim_verified = claimed == Decimal(str(result["decimal_text"]))
            if not claim_verified:
                note = "模型声明值与 Python 计算结果不一致（声明 {0}，重算 {1}）；采用 Python 结果".format(
                    claimed, result["decimal_text"])
        else:
            claim_fact = {
                "fact_id": metric["name"],
                "value": float(claimed),
                "unit": metric.get("unit") or result["unit"],
                "computation": {"operation": operation,
                                "input_fact_ids": input_names},
            }
            try:
                verdict = verify_computed_fact(
                    claim_fact, {fact["fact_id"]: fact for fact in facts})
                claim_verified = bool(verdict.get("verified"))
                if not claim_verified:
                    note = "模型声明值与 Python 计算结果不一致（声明 {0}，重算 {1}）；采用 Python 结果".format(
                        claimed, result["decimal_text"])
            except FactVerificationError as exc:
                claim_verified = False
                note = "模型声明无法按既有事实回执校验：{0}".format(exc)
    return {**base, "value": result["value"], "unit": result["unit"],
            "verified": True, "status": "已计算",
            "computation": {"operation": operation, "inputs": input_names},
            "receipt": receipt, "model_claimed_value": (
                float(claimed) if claimed is not None else None),
            "model_claim_verified": claim_verified,
            **({"note": note} if note else {})}


def _build_metrics(raw_metrics: List[Dict[str, Any]], parsed: Dict[str, Any],
                   citations_by_id: Dict[str, Dict[str, Any]]) -> List[Dict[str, Any]]:
    stated: Dict[str, Dict[str, Any]] = {}
    results: List[Dict[str, Any]] = []
    pending_computed: List[Dict[str, Any]] = []
    for metric in raw_metrics:
        if metric.get("computation"):
            pending_computed.append(metric)
            continue
        record = _stated_metric(metric, parsed, citations_by_id)
        stated.setdefault(record["name"], record)
        results.append(record)
    for metric in pending_computed:
        record = _computed_metric(metric, stated, parsed, citations_by_id)
        results.append(record)
    return results


def _result_payload(*, case_id: str, task_id: str, symbol: str, question: str,
                    document: Dict[str, Any], parsed: Dict[str, Any],
                    raw: Dict[str, Any], model_name: str) -> Dict[str, Any]:
    citations = _verify_citations(
        _normalize_citations(raw.get("citations")), parsed, document["filename"])
    citations_by_id = {citation["id"]: citation for citation in citations}
    analysis_items = _attach_citations(
        _normalize_text_items(raw.get("analysis"), field="analysis"),
        citations_by_id)
    counter_items = _attach_citations(
        _normalize_text_items(raw.get("counterevidence"), field="counterevidence"),
        citations_by_id)
    if not analysis_items and not counter_items:
        raise ModelOutputError("模型输出没有分析或反证内容")
    metrics = _build_metrics(
        _normalize_metrics(raw.get("metrics")), parsed, citations_by_id)
    pending = (
        sum(1 for citation in citations if not citation["verified"])
        + sum(1 for item in analysis_items + counter_items
              if item["status"] != "已核对")
        + sum(1 for metric in metrics if metric["status"] == "待核实")
    )
    return {
        "schema_version": SCHEMA_VERSION,
        "case_id": case_id,
        "task_id": task_id,
        "symbol": symbol,
        "question": question,
        "document": document,
        "analysis": [item["text"] for item in analysis_items],
        "counterevidence": [item["text"] for item in counter_items],
        "citations": citations,
        "metrics": metrics,
        "analysis_items": analysis_items,
        "counterevidence_items": counter_items,
        "pending_verification_count": pending,
        "model": {"name": model_name, "prompt_version": PROMPT_VERSION},
    }


# --------------------------------------------------------------------------- #
# 执行一个版本并把结果写回 TaskStore
# --------------------------------------------------------------------------- #

def _fail_version(store: TaskStore, *, case_id: str, task_id: str, worker_id: str,
                  fencing_token: int, error: str,
                  model_call: Dict[str, Any]) -> Dict[str, Any]:
    try:
        store.fail(task_id, worker_id=worker_id, fencing_token=fencing_token,
                   error=error, retryable=False, model_call=model_call)
    except TaskRuntimeError:
        # 任务已被并发取消/回收时保留可读错误，不再二次改写状态。
        pass
    return get_case(store, case_id=case_id)


def _run_version(store: TaskStore, config: Dict[str, Any], *, task: Dict[str, Any],
                 case_id: str, symbol: str, question: str,
                 document: Dict[str, Any], parsed: Dict[str, Any],
                 prior: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    options = _personal_options(config)
    llm = _llm_settings(config)
    task_id = task["task_id"]
    # create_task 已把任务建为 leased；这里只在同一租约内推进到 running。
    fencing_token = int(task["fencing_token"])
    store.mark_running(task_id, worker_id=PERSONAL_WORKER_ID,
                       fencing_token=fencing_token,
                       expected_version=int(task["version"]))
    model_call: Dict[str, Any] = {
        "mode": "live",
        "vendor": "openai-compatible",
        "model": llm["model"],
        "called": False,
        "prompt_version": PROMPT_VERSION,
        "timeout_seconds": options["model_timeout_seconds"],
        "daily_limit": options["daily_model_call_limit"],
        "duration_seconds": 0.0,
        "usage": {},
    }
    if options["model_client"] is None and not llm["configured"]:
        return _fail_version(
            store, case_id=case_id, task_id=task_id, worker_id=PERSONAL_WORKER_ID,
            fencing_token=fencing_token,
            model_call=model_call,
            error=("未配置模型：需要 llm_agent.enabled=true 且设置 LLM_API_KEY 或 "
                   "DEEPSEEK_API_KEY 环境变量；个人入口不会在未配置时发起调用"))
    reservation = store.reserve_model_attempt(
        task_id, worker_id=PERSONAL_WORKER_ID, fencing_token=fencing_token,
        attempt={"purpose": "personal_research", "prompt_version": PROMPT_VERSION,
                 "model": llm["model"],
                 "timeout_seconds": options["model_timeout_seconds"]},
        daily_limit=options["daily_model_call_limit"])
    if not reservation.get("reserved"):
        return _fail_version(
            store, case_id=case_id, task_id=task_id, worker_id=PERSONAL_WORKER_ID,
            fencing_token=fencing_token,
            model_call=model_call,
            error=("模型调用额度已用完（今日 {0}/{1} 次），本次未调用模型").format(
                reservation.get("calls_today", options["daily_model_call_limit"]),
                options["daily_model_call_limit"]))
    model_call["called"] = True
    started = time.monotonic()
    try:
        content, response_meta = _invoke_model(
            llm, options, system_prompt=SYSTEM_PROMPT,
            user_content=_build_user_prompt(
                symbol=symbol, question=question, parsed=parsed, prior=prior))
        model_call.update(response_meta)
        model_call["duration_seconds"] = round(time.monotonic() - started, 3)
        raw = _parse_model_payload(content)
        result = _result_payload(
            case_id=case_id, task_id=task_id, symbol=symbol, question=question,
            document=document, parsed=parsed, raw=raw, model_name=llm["model"])
    except ModelCallError as exc:
        model_call["duration_seconds"] = round(time.monotonic() - started, 3)
        return _fail_version(
            store, case_id=case_id, task_id=task_id, worker_id=PERSONAL_WORKER_ID,
            fencing_token=fencing_token, model_call=model_call, error=str(exc))
    except ModelOutputError as exc:
        model_call["duration_seconds"] = round(time.monotonic() - started, 3)
        return _fail_version(
            store, case_id=case_id, task_id=task_id, worker_id=PERSONAL_WORKER_ID,
            fencing_token=fencing_token, model_call=model_call,
            error="模型输出不符合约定：{0}".format(exc))
    except Exception as exc:  # 内部校验/解析异常：记录到版本并直接显示，不留下 running 任务
        model_call["duration_seconds"] = round(time.monotonic() - started, 3)
        return _fail_version(
            store, case_id=case_id, task_id=task_id, worker_id=PERSONAL_WORKER_ID,
            fencing_token=fencing_token, model_call=model_call,
            error="个人研究处理失败（{0}）：{1}".format(
                type(exc).__name__, str(exc)[:200]))
    store.complete(task_id, worker_id=PERSONAL_WORKER_ID,
                   fencing_token=fencing_token, output=result,
                   model_call=model_call)
    return get_case(store, case_id=case_id)


def _create_task(store: TaskStore, *, title: str, payload: Dict[str, Any],
                 parent_task_id: str = "", case_id: str = "",
                 self_case_id: bool = False) -> Dict[str, Any]:
    """每次提问都创建独立版本，并在同一 INSERT 事务里直接领取。

    ``lease_owner`` 让 store 建任务时就是 leased（role_id=personal_research），
    不存在 queued 窗口；通用 ``claim_next`` 与租约恢复都不会碰这类任务。
    """
    task, _duplicate = store.create_task(
        title=title[:120],
        input_payload=payload,
        case_id=case_id,
        role_id="personal_research",
        parent_task_id=parent_task_id,
        idempotency_key="personal::{0}".format(uuid.uuid4().hex),
        business_intent_id="personal::{0}".format(uuid.uuid4().hex),
        prompt_version=PROMPT_VERSION,
        execution_mode="live",
        actor="personal-research",
        lease_owner=PERSONAL_WORKER_ID,
        lease_ttl_seconds=LEASE_TTL_SECONDS,
        self_case_id=self_case_id,
    )
    if (str(task.get("status")) != "leased"
            or str(task.get("worker_id")) != PERSONAL_WORKER_ID):
        raise PersonalResearchError(
            "个人任务未按预期原子领取（status={0}），拒绝执行".format(
                task.get("status")))
    return task


def _version_sort_key(task: Dict[str, Any]) -> Tuple[int, str, str]:
    """版本从旧到新：显式 version_seq 优先，created_at 只有秒级精度。"""
    payload = task.get("input_payload") or {}
    try:
        sequence = int(payload.get("version_seq") or 0)
    except (TypeError, ValueError):
        sequence = 0
    return (sequence, str(task.get("created_at") or ""),
            str(task.get("task_id") or ""))


def _version_view(task: Dict[str, Any]) -> Dict[str, Any]:
    payload = task.get("input_payload") or {}
    output = task.get("output") or {}
    model_call = task.get("model_call") or {}
    try:
        version_number = int(payload.get("version_seq") or 0)
    except (TypeError, ValueError):
        version_number = 0
    return {
        "task_id": task["task_id"],
        "parent_task_id": str(task.get("parent_task_id")
                              or payload.get("parent_task_id") or ""),
        "version_number": version_number,
        "question": str(payload.get("research_question") or ""),
        "status": str(task.get("status") or ""),
        "created_at": str(task.get("created_at") or ""),
        "result": output if isinstance(output, dict) and output else None,
        "error": str(task.get("last_error") or ""),
        "model_call": {key: model_call[key] for key in
                       ("model", "called", "duration_seconds", "usage",
                        "prompt_version", "timeout_seconds", "daily_limit")
                       if key in model_call},
    }


def _is_personal_task(task: Dict[str, Any]) -> bool:
    payload = task.get("input_payload") or {}
    return payload.get("personal_research") is True


def _case_id_of(task: Dict[str, Any]) -> str:
    payload = task.get("input_payload") or {}
    explicit = str(task.get("case_id") or payload.get("case_id") or "").strip()
    if explicit:
        return explicit
    if payload.get("case_root") is True:
        return str(task["task_id"])
    return ""


def _personal_tasks(store: TaskStore) -> List[Dict[str, Any]]:
    return [task for task in store.list_tasks() if _is_personal_task(task)]


# --------------------------------------------------------------------------- #
# 四个 Python 边界
# --------------------------------------------------------------------------- #

def open_case(store: TaskStore, *, config: Optional[Dict[str, Any]] = None,
              symbol: str, question: str, filename: str,
              document: bytes) -> Dict[str, Any]:
    """建立个人研究案件：解析原件 → 锁定原件 → 首问成一个版本。"""
    if not isinstance(store, TaskStore):
        raise PersonalResearchError("store 必须是 TaskStore 实例")
    symbol = _require_symbol(symbol)
    question = _require_question(question)
    filename = _require_filename(filename)
    payload_bytes = _require_document(document)
    _personal_options(config or {})  # 先校验个人配置，避免建案后才发现配置错误
    _llm_settings(config or {})
    parsed = _parse_document(payload_bytes)
    document_meta = _store_document(store, payload_bytes, parsed=parsed,
                                    filename=filename)
    payload = {
        "data_classification": "public",
        "personal_research": True,
        "case_root": True,
        "case_id": "",
        "symbol": symbol,
        "research_question": question,
        "document": document_meta,
        "request_kind": "open_case",
        "version_seq": 1,
    }
    task = _create_task(store, title="个人研究 {0}：{1}".format(symbol, question),
                        payload=payload, self_case_id=True)
    # 首问的 task_id 就是稳定 case_id，由 create_task 在同一事务里写入 case_id 列。
    return _run_version(store, config or {}, task=task, case_id=task["task_id"],
                        symbol=symbol, question=question, document=document_meta,
                        parsed=parsed, prior=None)


def follow_up(store: TaskStore, *, config: Optional[Dict[str, Any]] = None,
              case_id: str, question: str,
              parent_task_id: Optional[str] = None) -> Dict[str, Any]:
    """对同一案件追问：新版本挂到所选父版本，原件与旧版本不覆盖。"""
    if not isinstance(store, TaskStore):
        raise PersonalResearchError("store 必须是 TaskStore 实例")
    case_id = _require_case_id(case_id)
    question = _require_question(question)
    _personal_options(config or {})
    _llm_settings(config or {})
    detail = get_case(store, case_id=case_id)
    versions = detail["versions"]
    version_ids = {version["task_id"] for version in versions}
    if parent_task_id is not None and str(parent_task_id).strip():
        parent_id = str(parent_task_id).strip()
        if parent_id not in version_ids:
            raise PersonalResearchError(
                "parent_task_id 不属于该案件：{0}".format(parent_id))
    else:
        parent_id = versions[-1]["task_id"]
    parent_task = store.get_task(parent_id)
    parent_payload = parent_task.get("input_payload") or {}
    prior = {
        "question": str(parent_payload.get("research_question") or ""),
        "analysis": list((parent_task.get("output") or {}).get("analysis") or []),
        "counterevidence": list(
            (parent_task.get("output") or {}).get("counterevidence") or []),
    }
    document_meta = detail["document"]
    document_bytes = _load_document(store, document_meta)
    parsed = _parse_document(document_bytes)
    payload = {
        "data_classification": "public",
        "personal_research": True,
        "case_root": False,
        "case_id": case_id,
        "parent_task_id": parent_id,
        "symbol": detail["symbol"],
        "research_question": question,
        "document": document_meta,
        "request_kind": "follow_up",
        "version_seq": len(versions) + 1,
    }
    task = _create_task(store, title="个人追问 {0}：{1}".format(detail["symbol"], question),
                        payload=payload, parent_task_id=parent_id, case_id=case_id)
    return _run_version(store, config or {}, task=task, case_id=case_id,
                        symbol=detail["symbol"], question=question,
                        document=document_meta, parsed=parsed, prior=prior)


def get_case(store: TaskStore, *, case_id: str) -> Dict[str, Any]:
    """案件详情：从旧到新的全部版本（每问一个版本），含原件与结果。"""
    if not isinstance(store, TaskStore):
        raise PersonalResearchError("store 必须是 TaskStore 实例")
    case_id = _require_case_id(case_id)
    tasks = [task for task in _personal_tasks(store)
             if _case_id_of(task) == case_id]
    if not tasks:
        raise PersonalResearchError("未知案件：{0}".format(case_id))
    tasks.sort(key=_version_sort_key)
    root = next((task for task in tasks if task["task_id"] == case_id), tasks[0])
    payload = root.get("input_payload") or {}
    document = payload.get("document") or {}
    versions = [_version_view(task) for task in tasks]
    updated_at = max((str(task.get("updated_at") or task.get("created_at") or "")
                      for task in tasks), default="")
    return {
        "case_id": case_id,
        "symbol": str(payload.get("symbol") or ""),
        "question": str(payload.get("research_question") or ""),
        "document": document,
        "versions": versions,
        "updated_at": updated_at,
    }


def list_cases(store: TaskStore) -> List[Dict[str, Any]]:
    """案件列表（按最近更新倒序），只读且不触发任何模型调用。"""
    if not isinstance(store, TaskStore):
        raise PersonalResearchError("store 必须是 TaskStore 实例")
    grouped: Dict[str, List[Dict[str, Any]]] = {}
    for task in _personal_tasks(store):
        case_id = _case_id_of(task)
        if case_id:
            grouped.setdefault(case_id, []).append(task)
    cases: List[Dict[str, Any]] = []
    for case_id, tasks in grouped.items():
        tasks.sort(key=_version_sort_key)
        root = next((task for task in tasks if task["task_id"] == case_id), tasks[0])
        payload = root.get("input_payload") or {}
        document = payload.get("document") or {}
        latest = tasks[-1]
        cases.append({
            "case_id": case_id,
            "symbol": str(payload.get("symbol") or ""),
            "question": str(payload.get("research_question") or ""),
            "updated_at": str(latest.get("updated_at") or latest.get("created_at") or ""),
            "version_count": len(tasks),
            "latest_status": str(latest.get("status") or ""),
            "document": {
                "filename": str(document.get("filename") or ""),
                "format": str(document.get("format") or ""),
                "sha256": str(document.get("sha256") or ""),
            },
        })
    cases.sort(key=lambda item: item["updated_at"], reverse=True)
    return cases
