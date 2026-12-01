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
- 个人任务只按 ``task_id`` 领取（见 ``_lease_specific_task``），**绝不调用**
  ``TaskStore.claim_next`` —— 后者会领取全库最早的排队任务，个人快手请求
  不得抢走机构排队工作。
- 数值优先由 Python 决定：引用先在解析出的原文段落/物理页中逐字核对，
  指标数值从核对到的原文片段里重新解析（模型给的值只作为待比对声明）；
  可声明的派生指标由 :mod:`stock_agent.fact_calculators` 以 Decimal 重算，
  并用 :mod:`stock_agent.facts_service` 核对模型声明。原文里找不到、
  或引用对不上原文的结论一律标注「待核实」，缺值保持 ``null``。
- 模型入口沿用本地 ``llm_agent`` 配置（OpenAI-compatible ``base_url`` / ``model``，
  密钥只从 ``LLM_API_KEY`` / ``DEEPSEEK_API_KEY`` 环境变量读取），每日次数与
  单次超时使用个人入口自己的有限默认值（``personal_research`` 配置节），
  计数复用 ``research_attempt_started`` 事件账本（``reserve_model_attempt``）。
  未显式配置模型时只记录失败版本，不会发起调用；错误信息不含凭据。
- 原件按 sha256 内容寻址保存在 TaskStore 同目录的 ``personal_documents/``，
  案件详情给出路径与摘要，重开数据库后仍可回查；引用带文件名、物理页/段落
  编号与原文片段。文本层 PDF 优先走机构冻结的 ``pdf-text-v1``；遇到中文公告
  常见的 CID/Type0 + ToUnicode 字体时，由 :mod:`stock_agent.personal_pdf`
  按物理页解码（扫描件仍显式报错，不做 OCR）。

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
from datetime import datetime, timedelta
from html.parser import HTMLParser
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

from .evidence_parsing import _BLOCK_TAGS, _DROP_CONTENT_TAGS, extract_body
from .fact_calculators import FactCalculationError, execute_operation
from .facts_service import FactVerificationError, verify_computed_fact
from .llm_agent import _read_json_response_with_deadline, _select_api_key
from .personal_pdf import extract_pdf_text_personal
from .task_runtime import TaskStore
from .task_runtime.store import STATUS_LEASED, STATUS_QUEUED, TaskRuntimeError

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
            fallback = extract_pdf_text_personal(document)
            if str(fallback.get("status") or "") == "ok":
                parsed = fallback
                status = "ok"
            else:
                raise PersonalResearchError(_parse_failure_message(fallback))
        else:
            raise PersonalResearchError(_parse_failure_message(parsed))
    fmt = str(parsed.get("detected_format") or "text")
    if fmt == "pdf":
        pages = parsed.get("pages") or []
        segments: List[Dict[str, Any]] = []
        for page in pages:
            text = str(page.get("text") or "")
            if not text.strip():
                continue
            number = int(page.get("page") or (len(segments) + 1))
            segments.append({"kind": "pdf_page", "number": number, "text": text})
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
            "segment_kind": segment_kind, "segments": segments}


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
# 任务领取：只领取指定 task_id（绝不调用 claim_next 抢全库最早排队任务）
# --------------------------------------------------------------------------- #

def _lease_specific_task(store: TaskStore, task_id: str, *, worker_id: str,
                         case_id: str) -> Dict[str, Any]:
    """只领取刚创建的个人任务。

    ``TaskStore`` 只暴露 ``claim_next``（领取全库最早的 queued 任务）；个人入口
    必须按指定案件执行，且验收要求预置的旧排队任务不被抢走，所以这里按
    ``claim_next`` 的同一写事务纪律（BEGIN IMMEDIATE、版本号、fencing token、
    outbox 事件）单独领取一个 task_id。除此之外不触碰队列顺序。
    """
    expires = (datetime.now().astimezone()
               + timedelta(seconds=LEASE_TTL_SECONDS)).isoformat(timespec="seconds")
    store._begin()
    try:
        row = store._task_row(task_id)
        if str(row["status"]) != STATUS_QUEUED:
            raise PersonalResearchError(
                "个人任务状态不是 queued（当前 {0}），拒绝执行".format(row["status"]))
        token = int(row["fencing_token"]) + 1
        store._touch(task_id, case_id=case_id, status=STATUS_LEASED,
                     worker_id=worker_id, lease_expires_at=expires,
                     fencing_token=token,
                     attempt_count=int(row["attempt_count"]) + 1)
        store._emit(task_id, "task_claimed", actor=worker_id,
                    payload={"lease_expires_at": expires, "case_id": case_id,
                             "fencing_token": token, "source": "personal_research"})
        store._commit()
    except BaseException:
        store._rollback()
        raise
    return store.get_task(task_id)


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
        '{"computation":{"operation":"sum|difference|ratio|yoy_growth|convert_unit",'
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
    """折叠空白为单个空格，返回规范化文本及每个字符在原串中的下标。"""
    chars: List[str] = []
    mapping: List[int] = []
    previous_space = False
    for index, char in enumerate(text):
        if char.isspace():
            if chars and not previous_space:
                chars.append(" ")
                mapping.append(index)
                previous_space = True
            continue
        chars.append(char)
        mapping.append(index)
        previous_space = False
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
        verified.append({
            "id": citation["id"], "quote": quote, "document": filename,
            "verified": True, "status": "已核对",
            "locator": {"kind": segment["kind"], "number": segment["number"],
                        "label": _segment_label(segment)},
            "source_text": located["source_text"],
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
        if good:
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
            citation_ids = list(item["citation_ids"])
        resolved.append({"text": text, "status": status,
                         "citation_ids": citation_ids})
    return resolved


def _verified_metric_source(metric: Dict[str, Any], parsed: Dict[str, Any],
                            citations_by_id: Dict[str, Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    """确定指标的原文依据：优先自有 quote，其次引用的已核对 citation。"""
    if metric.get("quote"):
        located = _locate_quote(metric["quote"], parsed)
        if located is not None:
            segment = located["segment"]
            return {"source_text": located["source_text"],
                    "locator": {"kind": segment["kind"], "number": segment["number"],
                                "label": _segment_label(segment)}}
        return None
    for citation_id in metric.get("citation_ids") or []:
        citation = citations_by_id.get(citation_id)
        if citation and citation["verified"]:
            return {"source_text": citation["source_text"],
                    "locator": citation["locator"]}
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
    numbers = _numbers_in(source["source_text"])
    claimed = _claim_decimal(metric.get("claimed_value"))
    chosen: Optional[Decimal] = None
    if claimed is not None and claimed in numbers:
        chosen = claimed
    elif len(numbers) == 1:
        chosen = numbers[0]
    note = ""
    if chosen is None:
        if not numbers:
            note = "引用片段中没有可确证的数值"
        else:
            note = "引用片段含多个数值且无法确定模型所指，数值保持 null"
        return {**base, "value": None, "verified": False, "status": "待核实",
                "source_quote": source["source_text"],
                "locator": source["locator"], "note": note}
    if claimed is not None and claimed != chosen:
        note = "模型声明值与原文数值不一致，采用原文解析值"
    if metric.get("unit") and source["source_text"].find(str(metric["unit"])) == -1:
        note = (note + "；" if note else "") + "单位未在引用片段中出现"
    return {**base, "value": float(chosen), "verified": True, "status": "已核对",
            "source_quote": source["source_text"], "locator": source["locator"],
            **({"note": note} if note else {})}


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
    period_spanning = operation in _PERIOD_SPANNING_OPERATIONS
    try:
        receipt = execute_operation(
            operation, inputs=facts,
            allow_mixed_periods=period_spanning)
    except FactCalculationError as exc:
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
    leased = _lease_specific_task(store, task_id, worker_id=PERSONAL_WORKER_ID,
                                  case_id=case_id)
    fencing_token = int(leased["fencing_token"])
    store.mark_running(task_id, worker_id=PERSONAL_WORKER_ID,
                       fencing_token=fencing_token,
                       expected_version=int(leased["version"]))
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
                 parent_task_id: str = "", case_id: str = "") -> Dict[str, Any]:
    """每次提问都创建独立版本（不依赖内容去重，重复提问也是新版本）。"""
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
    )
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
                        payload=payload)
    # 首问的 task_id 就是稳定 case_id；领取时把它绑定到 case_id 列。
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
