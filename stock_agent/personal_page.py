"""Personal research page for the local 8768 workbench (web/HTTP only).

This module owns the page shell, multipart parsing, upload validation and the
readable error projection used by the task-board routes. It deliberately does
not implement model calls, document parsing or persistence: every request is
delegated to the shared four-function boundary in
``stock_agent.personal_research`` (``open_case`` / ``follow_up`` /
``get_case`` / ``list_cases``). That module is owned by the research-entry
branch; tests here inject a same-signature stub, so the page can be verified
without the entry or a real model call.

Personal mode is explicit opt-in (``personal_page.enabled`` in config or
``--personal`` on the module entry point). With the mode off, ``/`` and every
existing route keep their old behavior; the classic board stays available at
``/board`` in both modes.
"""

from __future__ import annotations

import json
import os
import re
from email import policy as email_policy
from email.parser import BytesParser
from typing import Any, Dict, List, Optional, Tuple

PERSONAL_PAGE_VERSION = "1.0"
# These defaults mirror stock_agent.personal_research (KONM-203). When that
# module is present its constants win, so the page and the entry cannot
# disagree about the accepted document size or question length.
DEFAULT_MAX_UPLOAD_BYTES = 2 * 1024 * 1024
DEFAULT_DAILY_MODEL_CALL_LIMIT = 20
DEFAULT_MODEL_TIMEOUT_SECONDS = 90
MAX_UPLOAD_BYTES = DEFAULT_MAX_UPLOAD_BYTES
MAX_MULTIPART_OVERHEAD = 1 * 1024 * 1024
MAX_QUESTION_CHARS = 2000
MAX_SYMBOL_CHARS = 32
MAX_FILENAME_CHARS = 200

_HTML_EXTENSIONS = {".html", ".htm", ".xhtml"}
_HTML_TYPES = {"text/html", "application/xhtml+xml"}
_PDF_TYPES = {"application/pdf", "application/x-pdf"}

# code -> (http status, retryable). The page maps these to its feedback
# states: processing / limit / timeout / credentials / file_validation.
_ERROR_CODES = {
    "limit": (429, True),
    "timeout": (504, True),
    "credentials": (503, False),
    "file_validation": (422, False),
    "not_found": (404, False),
    "conflict": (409, True),
    "invalid_request": (400, False),
    "unavailable": (503, True),
    "error": (500, True),
}

_SENSITIVE_KEYS = {
    "api_key",
    "apikey",
    "api-key",
    "access_key",
    "accesskey",
    "secret",
    "client_secret",
    "token",
    "access_token",
    "refresh_token",
    "password",
    "passwd",
    "credential",
    "credentials",
    "authorization",
    "cookie",
}

_SECRET_PATTERNS = (
    re.compile(r"sk-[A-Za-z0-9][A-Za-z0-9_\-]{4,}"),
    re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._\-]{8,}"),
    re.compile(
        r"(?i)\b[A-Z0-9_]*(?:API[_-]?KEY|ACCESS[_-]?KEY|CLIENT[_-]?SECRET|SECRET|TOKEN|"
        r"PASSWORD|PASSWD|AUTHORIZATION)[A-Z0-9_]*\b\s*[:=]\s*[^\s,;]+"
    ),
    re.compile(r"(?i)([?&](?:api[_-]?key|key|token|secret|password)=)[^&\s]+"),
)

# The page never needs the service configuration; dropping it wholesale also
# guarantees a future entry implementation cannot echo credentials by accident.
_DROPPED_KEYS = {"config", "client_config", "model_config"}


class PersonalPageError(ValueError):
    """A page-level error whose ``code`` drives the browser feedback state."""

    def __init__(
        self,
        message: str,
        *,
        code: str = "invalid_request",
        http_status: Optional[int] = None,
        retryable: Optional[bool] = None,
    ) -> None:
        super().__init__(message)
        self.message = str(message)
        self.code = code if code in _ERROR_CODES else "error"
        status, default_retryable = _ERROR_CODES.get(self.code, (500, True))
        self.http_status = int(http_status if http_status is not None else status)
        self.retryable = bool(default_retryable if retryable is None else retryable)


def personal_mode_enabled(config: Optional[Dict[str, Any]]) -> bool:
    """Explicit opt-in only: no config key means the old board behavior.

    The flag lives in its own ``personal_page`` section (or the top-level
    ``personal_mode`` bool). It deliberately does NOT read
    ``personal_research.enabled``: that section is validated by the research
    entry, which rejects unknown fields such as ``enabled``.
    """

    if not isinstance(config, dict):
        return False
    section = config.get("personal_page")
    if isinstance(section, dict) and "enabled" in section:
        return bool(section.get("enabled"))
    if isinstance(config.get("personal_mode"), bool):
        return bool(config.get("personal_mode"))
    return False


def _entry_limits() -> Dict[str, int]:
    """Read the research entry's own defaults/size cap when it is present."""

    try:
        from . import personal_research as entry

        return {
            "daily_limit": int(getattr(
                entry, "DEFAULT_DAILY_MODEL_CALL_LIMIT", DEFAULT_DAILY_MODEL_CALL_LIMIT)),
            "timeout_seconds": int(getattr(
                entry, "DEFAULT_MODEL_TIMEOUT_SECONDS", DEFAULT_MODEL_TIMEOUT_SECONDS)),
            "max_upload_bytes": int(getattr(
                entry, "MAX_DOCUMENT_BYTES", DEFAULT_MAX_UPLOAD_BYTES)),
            "max_question_chars": int(getattr(
                entry, "MAX_QUESTION_CHARS", MAX_QUESTION_CHARS)),
        }
    except Exception:
        return {
            "daily_limit": DEFAULT_DAILY_MODEL_CALL_LIMIT,
            "timeout_seconds": DEFAULT_MODEL_TIMEOUT_SECONDS,
            "max_upload_bytes": DEFAULT_MAX_UPLOAD_BYTES,
            "max_question_chars": MAX_QUESTION_CHARS,
        }


def personal_limits(config: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """Public page numbers only (never credentials, model URLs or keys).

    ``personal_research`` uses exactly ``daily_model_call_limit`` and
    ``model_timeout_seconds``; the research entry rejects any other field, so
    web-only knobs live under ``personal_page`` instead.
    """

    page_section = (config or {}).get("personal_page") if isinstance(config, dict) else {}
    page_section = page_section if isinstance(page_section, dict) else {}
    entry_section = (config or {}).get("personal_research") if isinstance(config, dict) else {}
    entry_section = entry_section if isinstance(entry_section, dict) else {}
    defaults = _entry_limits()

    def _positive_int(value: Any) -> Optional[int]:
        if isinstance(value, bool):
            return None
        if isinstance(value, (int, float)) and value > 0:
            return int(value)
        return None

    limits: Dict[str, Any] = {
        "daily_limit": _positive_int(entry_section.get("daily_model_call_limit"))
        or defaults["daily_limit"],
        "timeout_seconds": _positive_int(entry_section.get("model_timeout_seconds"))
        or defaults["timeout_seconds"],
        "max_upload_bytes": _positive_int(page_section.get("max_upload_bytes"))
        or defaults["max_upload_bytes"],
        "max_question_chars": defaults["max_question_chars"],
    }
    limits["max_upload_mb"] = round(limits["max_upload_bytes"] / (1024.0 * 1024.0), 1)
    return limits


def repair_filename(name: Any) -> str:
    """Undo latin-1 mojibake for browsers that send raw UTF-8 filenames."""

    value = str(name or "")
    if not value:
        return ""
    try:
        repaired = value.encode("latin-1").decode("utf-8")
    except (UnicodeEncodeError, UnicodeDecodeError):
        return value
    return repaired or value


def sanitize_filename(name: Any) -> str:
    value = repair_filename(name)
    # Some clients send Windows paths; keep only the final component.
    value = value.replace("\\", "/").split("/")[-1]
    value = "".join(ch for ch in value if ord(ch) >= 32 and ord(ch) != 127)
    value = re.sub(r"\s+", " ", value).strip()
    if len(value) > MAX_FILENAME_CHARS:
        stem, extension = os.path.splitext(value)
        keep = max(1, MAX_FILENAME_CHARS - len(extension))
        value = stem[:keep] + extension
    return value


def parse_multipart_form(
    content_type: str, body: bytes
) -> Tuple[Dict[str, str], Optional[Tuple[str, str, str, bytes]]]:
    """Parse one multipart/form-data body with stdlib email.

    Returns ``(fields, upload)`` where upload is ``(field, filename,
    content_type, bytes)`` or ``None``. Chinese filenames arrive both as raw
    UTF-8 and as RFC 2231 ``filename*``; the stdlib parser handles the latter
    and :func:`repair_filename` covers the former.
    """

    lowered = str(content_type or "").lower()
    if not lowered.startswith("multipart/form-data"):
        raise PersonalPageError(
            "请求必须是 multipart/form-data 文件上传。", code="invalid_request"
        )
    header = (
        "Content-Type: " + str(content_type) + "\r\nMIME-Version: 1.0\r\n\r\n"
    ).encode("latin-1", "replace")
    try:
        message = BytesParser(policy=email_policy.default).parsebytes(header + body)
        parts = list(message.iter_parts())
    except Exception:
        raise PersonalPageError("上传内容无法解析，请重新选择文件。", code="invalid_request")
    if not parts:
        raise PersonalPageError("上传内容为空，请重新选择文件。", code="file_validation")
    fields: Dict[str, str] = {}
    uploads: List[Tuple[str, str, str, bytes]] = []
    for part in parts:
        name = str(part.get_param("name", header="content-disposition") or "")
        filename = part.get_filename()
        payload = part.get_payload(decode=True) or b""
        if filename:
            uploads.append(
                (name, repair_filename(filename), str(part.get_content_type() or ""), payload)
            )
            continue
        charset = part.get_content_charset() or "utf-8"
        try:
            text = payload.decode(charset)
        except (LookupError, UnicodeDecodeError):
            text = payload.decode("utf-8", "replace")
        fields[name] = text
    preferred = [
        item for item in uploads if item[0] in {"file", "document", "announcement", "upload"}
    ]
    upload = (preferred or uploads or [None])[0]
    return fields, upload


def validate_document(
    filename: str,
    content_type: str,
    document: bytes,
    *,
    max_bytes: Optional[int] = None,
) -> str:
    """Structural upload check; content parsing stays with personal_research."""

    limit = int(max_bytes or MAX_UPLOAD_BYTES)
    if not filename:
        raise PersonalPageError("未提供文件名，请重新选择公告原件。", code="file_validation")
    if not document:
        raise PersonalPageError("文件为空，请重新选择公告原件。", code="file_validation")
    if len(document) > limit:
        raise PersonalPageError(
            "文件超过 {0} MB 上限，请选择更小的公告原件。".format(
                round(limit / (1024.0 * 1024.0), 1)
            ),
            code="file_validation",
        )
    extension = os.path.splitext(filename)[1].lower()
    media_type = str(content_type or "").split(";")[0].strip().lower()
    if extension:
        # The extension is authoritative; a generic browser content type must
        # not smuggle an unsupported file past the upload check.
        if extension == ".pdf":
            kind = "pdf"
        elif extension in _HTML_EXTENSIONS:
            kind = "html"
        else:
            raise PersonalPageError(
                "仅支持 HTML（.html/.htm）或含文本层的 PDF 公告，无法识别「{0}」。".format(
                    extension
                ),
                code="file_validation",
            )
    elif media_type in _PDF_TYPES:
        kind = "pdf"
    elif media_type in _HTML_TYPES:
        kind = "html"
    else:
        raise PersonalPageError(
            "仅支持 HTML（.html/.htm）或含文本层的 PDF 公告，无法识别文件类型。",
            code="file_validation",
        )
    if kind == "pdf":
        if b"%PDF-" not in document[:1024]:
            raise PersonalPageError(
                "文件扩展名是 PDF，但内容不是有效的 PDF，请重新导出后再上传。",
                code="file_validation",
            )
        return kind
    if b"%PDF-" in document[:1024]:
        raise PersonalPageError(
            "文件扩展名是 HTML，但内容是 PDF，请按实际格式重新命名或导出。",
            code="file_validation",
        )
    if b"\x00" in document:
        raise PersonalPageError(
            "HTML 文件包含二进制内容，无法作为公告文本读取。", code="file_validation"
        )
    # Text encoding/HTML body extraction stays with personal_research; the page
    # only rejects binary-looking uploads before anything is persisted.
    return kind


def scrub_text(value: Any) -> str:
    """Strip credential-looking fragments before anything reaches the page."""

    text = str(value if value is not None else "")
    for pattern in _SECRET_PATTERNS:
        text = pattern.sub("[已隐藏]", text)
    text = re.sub(r"\s+", " ", text).strip()
    if len(text) > 500:
        text = text[:497] + "..."
    return text


def _scrub_error_fields(value: Any) -> Any:
    if isinstance(value, dict):
        cleaned: Dict[str, Any] = {}
        for key, item in value.items():
            lowered = str(key).lower()
            if lowered in {"error", "last_error", "message", "detail", "reason"}:
                if isinstance(item, str):
                    cleaned[key] = scrub_text(item)
                elif isinstance(item, (dict, list)):
                    cleaned[key] = _scrub_error_fields(item)
                else:
                    cleaned[key] = item
            else:
                cleaned[key] = _scrub_error_fields(item)
        return cleaned
    if isinstance(value, list):
        return [_scrub_error_fields(item) for item in value]
    return value


def _strip_sensitive(value: Any) -> Any:
    if isinstance(value, dict):
        cleaned: Dict[str, Any] = {}
        for key, item in value.items():
            lowered = str(key).lower()
            if lowered in _SENSITIVE_KEYS or lowered in _DROPPED_KEYS:
                continue
            if isinstance(item, (bytes, bytearray)):
                # Raw document bytes must never ride into a JSON response.
                continue
            cleaned[key] = _strip_sensitive(item)
        return cleaned
    if isinstance(value, list):
        return [
            _strip_sensitive(item)
            for item in value
            if not isinstance(item, (bytes, bytearray))
        ]
    return value


_DOCUMENT_LABEL_KEYS = ("filename", "document_name", "name", "title")


def _document_label(value: Any) -> str:
    """Extract only a display filename from an entry's document metadata."""

    if isinstance(value, str):
        label = value
    elif isinstance(value, dict):
        label = ""
        for key in _DOCUMENT_LABEL_KEYS:
            candidate = value.get(key)
            if isinstance(candidate, str) and candidate.strip():
                label = candidate
                break
    else:
        return ""
    label = "".join(ch for ch in label if ord(ch) >= 32 and ord(ch) != 127).strip()
    return label[:300]


def _normalize_result(result: Any) -> Any:
    if not isinstance(result, dict):
        return result
    return _scrub_error_fields(_strip_sensitive(result))


def normalize_case_detail(payload: Any) -> Optional[Dict[str, Any]]:
    """Project the shared detail contract into the page's stable shape."""

    if payload is None:
        return None
    if not isinstance(payload, dict):
        raise PersonalPageError(
            "研究入口返回了无效的案件数据。", code="unavailable"
        )
    detail = _strip_sensitive(payload)
    case_document = detail.get("document")
    document_available = bool(
        isinstance(case_document, dict)
        and (case_document.get("path") or case_document.get("relative_path"))
    )
    case_document_label = (
        _document_label(case_document)
        or _document_label(detail.get("original"))
        or _document_label(detail.get("source"))
        or _document_label(detail.get("filename"))
        or _document_label(detail.get("document_name"))
    )
    for raw_key in ("document", "original", "source", "filename", "document_name"):
        detail.pop(raw_key, None)
    if case_document_label:
        detail["document_name"] = case_document_label
    detail["document_available"] = document_available
    versions = detail.get("versions")
    normalized: List[Dict[str, Any]] = []
    if isinstance(versions, list):
        for version in versions:
            if not isinstance(version, dict):
                continue
            item: Dict[str, Any] = {
                "task_id": str(version.get("task_id") or ""),
                "parent_task_id": str(version.get("parent_task_id") or ""),
                "question": str(version.get("question") or ""),
                "status": str(version.get("status") or "unknown"),
                "created_at": str(version.get("created_at") or ""),
                "result": _normalize_result(version.get("result")),
            }
            for error_key in ("error", "last_error"):
                if version.get(error_key):
                    item[error_key] = scrub_text(version.get(error_key))
            label = (
                _document_label(version.get("filename"))
                or _document_label(version.get("document_name"))
                or _document_label(version.get("document"))
                or _document_label(version.get("original"))
                or _document_label(version.get("source"))
            )
            result = item.get("result")
            if isinstance(result, dict):
                result_label = (
                    _document_label(result.get("document"))
                    or _document_label(result.get("original"))
                    or _document_label(result.get("source"))
                )
                for raw_key in ("document", "original", "source"):
                    result.pop(raw_key, None)
                if not label:
                    label = result_label
            if not label:
                label = case_document_label
            if label:
                item["document_name"] = label
            normalized.append(item)
    detail["case_id"] = str(detail.get("case_id") or "")
    detail["symbol"] = str(detail.get("symbol") or "")
    detail["versions"] = normalized
    if not detail.get("question"):
        detail["question"] = normalized[0]["question"] if normalized else ""
    if not detail.get("updated_at"):
        detail["updated_at"] = normalized[-1]["created_at"] if normalized else ""
    return detail


def normalize_case_list(payload: Any) -> List[Dict[str, Any]]:
    items = payload.get("cases") if isinstance(payload, dict) else payload
    if not isinstance(items, list):
        return []
    cases: List[Dict[str, Any]] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        case_id = str(item.get("case_id") or "")
        if not case_id:
            continue
        entry: Dict[str, Any] = {
            "case_id": case_id,
            "symbol": str(item.get("symbol") or ""),
            "question": str(item.get("question") or ""),
            "updated_at": str(item.get("updated_at") or ""),
        }
        version_count = item.get("version_count")
        if isinstance(version_count, int) and not isinstance(version_count, bool):
            entry["version_count"] = version_count
        status = item.get("status") or item.get("latest_status")
        if isinstance(status, str) and status:
            entry["status"] = status
        cases.append(entry)
    cases.sort(key=lambda entry: entry.get("updated_at") or "", reverse=True)
    return cases


def classify_error(exc: BaseException) -> Tuple[str, int, str, bool]:
    """Map an entry/storage exception to ``(code, status, message, retryable)``.

    The message is scrubbed: an upstream provider error that echoes a key can
    never reach the browser or a response log.
    """

    if isinstance(exc, PersonalPageError):
        return exc.code, exc.http_status, scrub_text(exc.message), exc.retryable
    raw = scrub_text(exc)
    name = type(exc).__name__.lower()
    code = str(getattr(exc, "code", "") or getattr(exc, "reason", "") or "").strip().lower()
    if code not in _ERROR_CODES:
        code = ""
    haystack = (name + " " + str(exc)).lower()
    if not code:
        if any(token in haystack for token in ("timeout", "timed out", "deadline exceeded", "超时")):
            code = "timeout"
        elif any(
            token in haystack
            for token in (
                "budget",
                "daily limit",
                "quota",
                "rate limit",
                "too many calls",
                "exhausted",
                "上限",
                "次数已满",
                "call limit",
                "额度已用完",
                "模型调用额度",
            )
        ):
            code = "limit"
        elif any(
            token in haystack
            for token in (
                "credential",
                "api key",
                "api_key",
                "missing key",
                "unauthorized",
                "401",
                "not configured",
                "缺少凭据",
                "未配置密钥",
                "未配置模型",
                "密钥",
            )
        ):
            code = "credentials"
        elif any(
            token in haystack
            for token in (
                "pdf",
                "text layer",
                "文本层",
                "file validation",
                "invalid file",
                "unsupported file",
                "unrecognized file",
                "document too",
                "document 超过",
                "document 为空",
                "没有可读正文",
                "没有可用文字",
                "utf-8",
                "原件",
                "文件",
            )
        ):
            code = "file_validation"
        elif any(
            token in haystack
            for token in (
                "unknown case",
                "not found",
                "no such case",
                "unknown task",
                "不存在",
                "未知案件",
                "未知任务",
            )
        ):
            code = "not_found"
        elif any(
            token in haystack
            for token in ("conflict", "version mismatch", "already exists", "duplicate")
        ):
            code = "conflict"
        elif name in ("typeerror", "attributeerror", "modulenotfounderror", "importerror"):
            code = "unavailable"
        else:
            code = "error"
    status, retryable = _ERROR_CODES.get(code, (500, True))
    return code, status, raw or "请求未完成，请稍后重试。", retryable


def render_personal_page(config: Optional[Dict[str, Any]] = None) -> str:
    limits = personal_limits(config)
    return _PAGE_TEMPLATE.replace(
        "__LIMITS_JSON__", json.dumps(limits, ensure_ascii=False)
    )


_PAGE_TEMPLATE = """<!doctype html><html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>个人研究 · 8768</title>
<style>
:root{color-scheme:dark}
*{box-sizing:border-box}
body{font-family:system-ui,-apple-system,"PingFang SC","Microsoft YaHei",sans-serif;margin:0;background:#111;color:#eee}
header{display:flex;align-items:center;gap:.7rem;flex-wrap:wrap;padding:.9rem 1.5rem;border-bottom:1px solid #333}
h1{font-size:1.15rem;margin:0}
header a{color:#9fd0ff;font-size:.8rem;margin-left:auto;text-decoration:none}
header a:hover{text-decoration:underline}
.tag{font-size:.72rem;border:1px solid #444;border-radius:.6rem;padding:.12rem .5rem;color:#9fd0ff;background:#141a20}
main{display:grid;grid-template-columns:minmax(0,1.15fr) minmax(0,.85fr);gap:1rem;padding:1rem 1.5rem 3rem;max-width:1320px;margin:0 auto}
@media(max-width:900px){main{grid-template-columns:1fr}}
.panel{background:#161616;border:1px solid #333;border-radius:.5rem;padding:1rem}
.panel.wide{grid-column:1/-1}
.panel h2{font-size:.95rem;margin:0 0 .7rem;color:#ffc861}
.panel h3{font-size:.85rem;margin:1rem 0 .4rem;color:#ffc861}
label{display:block;font-size:.8rem;color:#bbb;margin:.55rem 0 .2rem}
input,textarea,select,button{background:#222;color:#eee;border:1px solid #555;border-radius:.35rem;padding:.4rem .5rem;font:inherit}
input[type=file]{padding:.3rem;width:100%}
textarea{width:100%;min-height:4.5rem;resize:vertical}
button{cursor:pointer;background:#26384a;border-color:#4a6a8a}
button:hover:not(:disabled){background:#30465c}
button:disabled{opacity:.55;cursor:wait}
.hint{color:#888;font-size:.75rem;line-height:1.5}
#status{min-height:1.5rem;margin:.7rem 1.5rem 0;padding:.45rem .7rem;border-radius:.4rem;font-size:.85rem;border:1px solid transparent}
#status:empty{display:none}
#status.processing{color:#7fb4ff;border-color:#2a4a6a;background:#101a24}
#status.limit{color:#ffd27a;border-color:#6a5a2a;background:#241e10}
#status.timeout,#status.credentials,#status.file_validation,#status.error,#status.invalid_request{color:#ff9d9d;border-color:#6a2a2a;background:#241010}
#status.ok{color:#8fe08f;border-color:#2a5a2a;background:#102410}
.cases{list-style:none;margin:0;padding:0;max-height:22rem;overflow-y:auto}
.cases li{border-top:1px solid #2c2c2c;padding:.45rem .1rem}
.cases li:first-child{border-top:0}
.case-link{display:block;width:100%;text-align:left;background:none;border:0;padding:.15rem 0;color:#eee;font-size:.82rem;cursor:pointer}
.case-link:hover{color:#9fd0ff;background:none}
.case-link .csym{color:#ffc861;font-weight:600;margin-right:.4rem}
.case-link .cwhen{display:block;color:#777;font-size:.72rem;margin-top:.15rem}
.case-link.selected{color:#9fd0ff}
#case-panel h2{margin-bottom:.3rem}
#case-meta{display:flex;gap:.6rem;flex-wrap:wrap;align-items:baseline;margin-bottom:.5rem}
#case-meta .pill{background:#1e1e1e;border:1px solid #3a3a3a;border-radius:.6rem;padding:.1rem .5rem;font-size:.72rem;color:#bbb}
.version-tabs{display:flex;gap:.4rem;flex-wrap:wrap;margin:.4rem 0 .7rem;border-bottom:1px solid #333;padding-bottom:.6rem}
.version-tab{display:flex;flex-direction:column;align-items:flex-start;gap:.1rem;font-size:.75rem;padding:.3rem .55rem;min-width:6.5rem}
.version-tab .vstatus{font-size:.68rem;color:#999}
.version-tab.selected{border-color:#ffc861;box-shadow:0 0 0 1px #ffc861 inset;background:#2a2415}
.version-tab.selected .vstatus{color:#ffd27a}
.version-head{font-size:.78rem;color:#bbb;margin:.2rem 0 .4rem}
.version-head b{color:#ffc861}
.version-question{font-size:.88rem;margin:.2rem 0 .5rem;white-space:pre-wrap}
.version-orig{font-size:.76rem;color:#9fd0ff;margin:.2rem 0 .7rem;word-break:break-all}
.version-orig a{color:#9fd0ff}
.result-section{margin:.75rem 0}
.result-section h4{font-size:.8rem;margin:0 0 .35rem;color:#cfcfcf}
.claim{border-left:2px solid #444;padding:.15rem .55rem;margin:.35rem 0;font-size:.84rem}
.claim-text{white-space:pre-wrap;word-break:break-word}
.badge{display:inline-block;font-size:.68rem;border-radius:.5rem;padding:.05rem .4rem;margin-left:.35rem;vertical-align:baseline}
.badge.verify{background:#3a2d10;color:#ffd27a;border:1px solid #6a5a2a}
.badge.ok{background:#14240f;color:#8fe08f;border:1px solid #2a5a2a}
.claim-cites{margin:.25rem 0 .1rem}
.citation{border-top:1px dashed #333;padding:.35rem 0;font-size:.78rem}
.citation:first-child{border-top:0}
.cite-head{color:#9fd0ff;word-break:break-all}
.snippet{white-space:pre-wrap;word-break:break-word;background:#101010;border:1px solid #2c2c2c;border-radius:.3rem;padding:.35rem .45rem;margin:.25rem 0 0;font-size:.76rem;color:#d8d8d8;max-height:12rem;overflow:auto}
.missing{color:#ff9d9d;font-style:italic}
.muted{color:#888}
.metrics{width:100%;border-collapse:collapse;font-size:.8rem}
.metrics th,.metrics td{border:1px solid #333;padding:.25rem .45rem;text-align:left;vertical-align:top}
.metrics th{color:#bbb;font-weight:500;width:auto}
.task-id{color:#777;font-size:.7rem;word-break:break-all}
.followup{margin-top:1rem;border-top:1px solid #333;padding-top:.6rem}
#followup-parent{font-size:.75rem;color:#ffc861}
.empty{color:#888;font-size:.82rem}
.error-box{border:1px solid #6a2a2a;background:#241010;color:#ff9d9d;border-radius:.4rem;padding:.5rem .6rem;font-size:.8rem;white-space:pre-wrap}
</style></head><body>
<header>
  <h1>个人研究</h1>
  <span class="tag">本机 · 免登录</span>
  <span id="limits" class="tag" hidden></span>
  <a href="/board">Board 工作台</a>
</header>
<div id="status" role="status" aria-live="polite"></div>
<main>
  <section class="panel">
    <h2>新建研究</h2>
    <form id="new-form" autocomplete="off">
      <label for="symbol">股票代码</label>
      <input id="symbol" name="symbol" required maxlength="32" placeholder="例如 600519">
      <label for="question">问题</label>
      <textarea id="question" name="question" required maxlength="4000" placeholder="例如：这份公告对公司的经营和现金流意味着什么？"></textarea>
      <label for="file">公告原件（HTML 或含文本层的 PDF）</label>
      <input id="file" name="file" type="file" accept=".html,.htm,.pdf,text/html,application/pdf" required>
      <p class="hint">支持中文文件名。上传的 HTML/PDF 只作为案件数据保存和引用，本页不会把原文当作网页执行；模型凭据只在服务端读取。</p>
      <button id="new-submit" type="submit">开始研究</button>
    </form>
  </section>
  <section class="panel">
    <h2>研究历史</h2>
    <ul id="case-list" class="cases"></ul>
    <p id="cases-empty" class="hint">还没有案件。完成首问后会出现在这里。</p>
  </section>
  <section class="panel wide" id="case-panel" hidden>
    <h2 id="case-title"></h2>
    <div id="case-meta"></div>
    <div id="versions" class="version-tabs" role="tablist" aria-label="案件版本"></div>
    <div id="version-view"></div>
    <form id="followup-form" class="followup" autocomplete="off">
      <h3>追问</h3>
      <p class="hint">将基于当前选中的版本追问：<span id="followup-parent">尚未选择版本</span></p>
      <label for="followup-question">追问内容</label>
      <textarea id="followup-question" required maxlength="4000" placeholder="例如：上面提到的应收账款风险，公告里有没有解释？"></textarea>
      <button id="followup-submit" type="submit">提交追问</button>
    </form>
  </section>
</main>
<script>
(function () {
  "use strict";
  var LIMITS = __LIMITS_JSON__;

  var statusEl = document.getElementById("status");
  var newForm = document.getElementById("new-form");
  var newSubmit = document.getElementById("new-submit");
  var caseList = document.getElementById("case-list");
  var casesEmpty = document.getElementById("cases-empty");
  var casePanel = document.getElementById("case-panel");
  var caseTitle = document.getElementById("case-title");
  var caseMeta = document.getElementById("case-meta");
  var versionsEl = document.getElementById("versions");
  var versionView = document.getElementById("version-view");
  var followupForm = document.getElementById("followup-form");
  var followupSubmit = document.getElementById("followup-submit");
  var followupQuestion = document.getElementById("followup-question");
  var followupParent = document.getElementById("followup-parent");

  var currentCase = null;
  var selectedTaskId = "";
  var openCaseSeq = 0;
  var caseLoading = false;
  var followupBusy = false;
  var pollSeq = 0;
  var pollInFlight = false;
  var pollTimer = null;
  var pollCaseId = "";
  var pollStartedAt = 0;
  var POLL_INTERVAL_MS = 1500;
  var POLL_LIMIT_MS = 10 * 60 * 1000;

  var STATUS_LABELS = {
    limit: "今日调用已达上限",
    timeout: "模型调用超时",
    credentials: "缺少模型凭据（请只在服务端本地配置）",
    file_validation: "文件校验失败",
    not_found: "案件不存在",
    conflict: "版本冲突，请刷新后重试",
    unavailable: "研究入口暂不可用",
    invalid_request: "上传内容不完整",
    error: "请求失败"
  };

  function setStatus(kind, message) {
    statusEl.className = kind || "";
    statusEl.textContent = message || "";
  }

  function errorKind(code) {
    if (code === "limit" || code === "timeout" || code === "credentials" ||
        code === "file_validation") {
      return code;
    }
    return "error";
  }

  function showError(err) {
    var code = (err && err.code) ? String(err.code) : "error";
    var label = STATUS_LABELS[code] || STATUS_LABELS.error;
    var detail = (err && err.message) ? String(err.message) : "";
    setStatus(errorKind(code), detail ? label + "：" + detail : label);
  }

  function api(path, options) {
    return fetch(path, options || {}).then(function (response) {
      return response.text().then(function (text) {
        var data = {};
        if (text) {
          try { data = JSON.parse(text); }
          catch (e) { throw { code: "error", message: "服务返回了无法解析的响应" }; }
        }
        if (!response.ok || data.status === "error") {
          var error = data.error || {};
          throw {
            code: error.code || "error",
            message: error.message || ("HTTP " + response.status)
          };
        }
        return data;
      });
    });
  }

  function el(tag, className, text) {
    var node = document.createElement(tag);
    if (className) node.className = className;
    if (text !== undefined && text !== null) node.textContent = String(text);
    return node;
  }

  function isProcessing(status) {
    var value = String(status || "").toLowerCase();
    if (["queued", "leased", "running", "processing", "pending", "in_progress", "started"].indexOf(value) >= 0) {
      return true;
    }
    return /处理中|排队中|运行中|生成中/.test(String(status || ""));
  }

  function latestVersion(detail) {
    var versions = detail && detail.versions;
    return (versions && versions.length) ? versions[versions.length - 1] : null;
  }

  function versionIndex(detail, taskId) {
    var versions = (detail && detail.versions) || [];
    for (var i = 0; i < versions.length; i += 1) {
      if (versions[i].task_id === taskId) return i;
    }
    return -1;
  }

  function selectedVersion(detail) {
    var index = versionIndex(detail, selectedTaskId);
    return index >= 0 ? detail.versions[index] : latestVersion(detail);
  }

  function displayText(item) {
    if (item === null || item === undefined) return "null（缺失）";
    if (typeof item === "string" || typeof item === "number" || typeof item === "boolean") {
      return String(item);
    }
    if (typeof item === "object") {
      var keys = ["text", "claim", "statement", "conclusion", "summary", "content"];
      for (var i = 0; i < keys.length; i += 1) {
        if (item[keys[i]] !== undefined && item[keys[i]] !== null) return displayText(item[keys[i]]);
      }
      try { return JSON.stringify(item); } catch (e) { return String(item); }
    }
    return String(item);
  }

  function objectLabel(value) {
    if (!value) return "";
    if (typeof value === "string") return value;
    if (typeof value === "object") {
      return String(value.filename || value.name || value.document_name || value.title || "");
    }
    return String(value);
  }

  function citationsOf(result) {
    var list = result && (result.citations || result.references || result.sources);
    return Array.isArray(list) ? list : [];
  }

  function citationDocument(citation) {
    if (!citation || typeof citation !== "object") return "";
    return objectLabel(
      citation.document || citation.filename || citation.file || citation.source ||
      citation.original_name || citation.document_name
    );
  }

  function citationPlace(citation) {
    if (!citation || typeof citation !== "object") return "";
    var locator = citation.locator;
    if (locator && typeof locator === "object") {
      if (locator.label) return String(locator.label);
      if (locator.number !== undefined && locator.number !== null && locator.number !== "") {
        var kind = String(locator.kind || "");
        if (kind === "pdf_page") return "第 " + locator.number + " 页";
        return "第 " + locator.number + " 段";
      }
    }
    var page = citation.page !== undefined ? citation.page : citation.physical_page;
    if (page !== undefined && page !== null && page !== "") return "第 " + page + " 页";
    if (citation.paragraph !== undefined && citation.paragraph !== null && citation.paragraph !== "") {
      return "段落 " + citation.paragraph;
    }
    if (citation.section) return "章节 " + citation.section;
    if (citation.anchor) return "锚点 " + citation.anchor;
    return "";
  }

  function citationSnippet(citation) {
    if (!citation || typeof citation !== "object") return "";
    // source_text is the verified original passage; quote is the model's
    // proposed fragment and is useful when verification failed.
    var value = citation.source_text !== undefined ? citation.source_text
      : (citation.snippet !== undefined ? citation.snippet
        : (citation.quote !== undefined ? citation.quote
          : (citation.text !== undefined ? citation.text : citation.excerpt)));
    return value === undefined || value === null ? "" : String(value);
  }

  function citationClaimIndex(citation) {
    if (!citation || typeof citation !== "object") return null;
    var value = citation.analysis_index;
    if (value === undefined) value = citation.claim_index;
    if (value === undefined) value = citation.target_index;
    if (typeof value === "number" && isFinite(value)) return value;
    if (typeof value === "string" && /^[0-9]+$/.test(value)) return parseInt(value, 10);
    return null;
  }

  function originalName(detail, version, result) {
    var candidates = [
      version && version.filename,
      version && version.document_name,
      version && version.document,
      version && version.original,
      version && version.source,
      result && result.document,
      result && result.original,
      result && result.source,
      detail && detail.document,
      detail && detail.original
    ];
    for (var i = 0; i < candidates.length; i += 1) {
      var label = objectLabel(candidates[i]);
      if (label) return label;
    }
    var citations = citationsOf(result);
    for (var j = 0; j < citations.length; j += 1) {
      label = citationDocument(citations[j]);
      if (label) return label;
    }
    return "";
  }

  function citationNode(citation) {
    var node = el("div", "citation");
    var head = [citationDocument(citation), citationPlace(citation)].filter(Boolean).join(" · ");
    node.appendChild(el("div", "cite-head", head || "原文出处"));
    var snippet = citationSnippet(citation);
    if (snippet) node.appendChild(el("pre", "snippet", snippet));
    else node.appendChild(el("div", "hint", "（原件中未给出可回查片段）"));
    return node;
  }

  function itemHasOwnCitations(item) {
    if (!item || typeof item !== "object") return false;
    var list = item.citations || item.sources || item.evidence;
    return Array.isArray(list) && list.length > 0;
  }

  function itemExplicitlyUnverified(item) {
    if (!item || typeof item !== "object") return false;
    if (item.needs_verification === true || item.verified === false) return true;
    var status = String(item.verification || item.status || "");
    if (/待核实|pending|unverified|needs_verification/i.test(status)) return true;
    return String(item.text || "").indexOf("【待核实】") >= 0;
  }

  function claimText(item, unverified) {
    var text = displayText(item);
    if (unverified) text = text.replace(/\s*【待核实】\s*$/, "").trim();
    return text;
  }

  function claimsWithCitations(result, key) {
    var itemsKey = key + "_items";
    var value = result && Array.isArray(result[itemsKey]) ? result[itemsKey] : null;
    if (!value) value = result ? result[key] : null;
    if (!Array.isArray(value)) return [];
    var citations = citationsOf(result);
    var byId = {};
    citations.forEach(function (citation) {
      if (citation && citation.id !== undefined && citation.id !== null) {
        byId[String(citation.id)] = citation;
      }
    });
    var hasMapping = false;
    for (var i = 0; i < citations.length; i += 1) {
      if (citationClaimIndex(citations[i]) !== null) { hasMapping = true; break; }
    }
    return value.map(function (item, index) {
      var own = [];
      var mapped = [];
      if (item && typeof item === "object") {
        var inline = item.citations || item.sources || item.evidence;
        if (Array.isArray(inline)) own = inline;
        var ids = item.citation_ids || item.citationIds;
        if (Array.isArray(ids)) {
          ids.forEach(function (id) { if (byId[String(id)]) mapped.push(byId[String(id)]); });
        }
      }
      if (!mapped.length) {
        for (var j = 0; j < citations.length; j += 1) {
          if (citationClaimIndex(citations[j]) === index) mapped.push(citations[j]);
        }
      }
      var unverified = itemExplicitlyUnverified(item);
      if (!unverified && !own.length && !mapped.length) {
        if (hasMapping) unverified = true;
        else if (!citations.length) unverified = true;
      }
      return { item: item, index: index, citations: own.concat(mapped), unverified: unverified };
    });
  }

  function renderClaimSection(title, result, key) {
    var section = el("div", "result-section");
    section.appendChild(el("h4", null, title));
    if (!result || !(key in result)) {
      section.appendChild(el("div", "empty", "（未提供）"));
      return section;
    }
    var value = result[key];
    if (value === null) {
      section.appendChild(el("div", "missing", "null（缺失）"));
      return section;
    }
    if (!Array.isArray(value)) {
      section.appendChild(el("div", "empty", displayText(value)));
      return section;
    }
    if (!value.length) {
      section.appendChild(el("div", "empty", "（空）"));
      return section;
    }
    claimsWithCitations(result, key).forEach(function (entry) {
      var block = el("div", "claim");
      var text = el("div", "claim-text", claimText(entry.item, entry.unverified));
      if (entry.unverified) text.appendChild(el("span", "badge verify", "待核实"));
      block.appendChild(text);
      if (entry.citations.length) {
        var cites = el("div", "claim-cites");
        entry.citations.forEach(function (citation) { cites.appendChild(citationNode(citation)); });
        block.appendChild(cites);
      } else if (entry.unverified) {
        block.appendChild(el("div", "hint", "原件中未找到可回查出处，标记为「待核实」。"));
      }
      section.appendChild(block);
    });
    return section;
  }

  function pendingList(result) {
    var keys = ["pending_verification", "verification_pending", "unverified", "needs_verification"];
    for (var i = 0; i < keys.length; i += 1) {
      var value = result ? result[keys[i]] : null;
      if (Array.isArray(value) && value.length) return value;
    }
    return [];
  }

  function pendingItems(result) {
    var out = [];
    var seen = {};
    function add(kind, text) {
      text = String(text === undefined || text === null ? "" : text).trim();
      if (!text || seen[text]) return;
      seen[text] = true;
      out.push({ kind: kind, text: text });
    }
    pendingList(result).forEach(function (entry) {
      var text = typeof entry === "object" && entry !== null
        ? displayText(entry.text || entry.claim || entry.reason || entry)
        : displayText(entry);
      add("待核实项", text);
    });
    ["analysis", "counterevidence"].forEach(function (key) {
      claimsWithCitations(result, key).forEach(function (entry) {
        if (entry.unverified) add("结论", claimText(entry.item, true));
      });
    });
    citationsOf(result).forEach(function (citation) {
      if (citation && (citation.verified === false ||
          /待核实/.test(String(citation.status || "")))) {
        var snippet = citationSnippet(citation) || (citation && citation.quote) || "";
        add("引用", snippet + (citation && citation.note ? " — " + citation.note : ""));
      }
    });
    var metrics = result && Array.isArray(result.metrics) ? result.metrics : [];
    metrics.forEach(function (metric) {
      if (metric && (metric.verified === false ||
          /待核实/.test(String(metric.status || "")))) {
        add("指标", (metric.name || "指标") +
          (metric.note ? "：" + metric.note : "（数值保持 null）"));
      }
    });
    return out;
  }

  function renderPendingSection(result) {
    var section = el("div", "result-section");
    section.appendChild(el("h4", null, "待核实"));
    var pending = pendingItems(result);
    if (pending.length) {
      pending.forEach(function (entry) {
        var row = el("div", "claim");
        var label = el("div", "claim-text", entry.text);
        label.appendChild(el("span", "badge verify", "待核实"));
        row.appendChild(label);
        section.appendChild(row);
      });
      return section;
    }
    var count = result && result.pending_verification_count;
    if (typeof count === "number" && count > 0) {
      section.appendChild(el("div", "hint", "共 " + count + " 项待核实。"));
    } else {
      section.appendChild(el("div", "empty", "（无待核实项）"));
    }
    return section;
  }

  function renderCitationsSection(result) {
    var section = el("div", "result-section");
    section.appendChild(el("h4", null, "逐条出处"));
    var citations = citationsOf(result);
    if (!result || (!("citations" in result) && !citations.length)) {
      section.appendChild(el("div", "empty", "（未提供）"));
      return section;
    }
    if (result && result.citations === null) {
      section.appendChild(el("div", "missing", "null（缺失）"));
      return section;
    }
    if (!citations.length) {
      section.appendChild(el("div", "missing", "（无出处，相关结论已标记「待核实」）"));
      return section;
    }
    citations.forEach(function (citation) { section.appendChild(citationNode(citation)); });
    return section;
  }

  function metricValue(value) {
    if (value === null || value === undefined) return el("span", "missing", "null（缺失）");
    if (typeof value === "object") return el("span", null, JSON.stringify(value));
    return el("span", null, String(value));
  }

  function renderMetricsSection(result) {
    var section = el("div", "result-section");
    section.appendChild(el("h4", null, "指标"));
    if (!result || !("metrics" in result)) {
      section.appendChild(el("div", "empty", "（未提供）"));
      return section;
    }
    var metrics = result.metrics;
    if (metrics === null) {
      section.appendChild(el("div", "missing", "null（缺失）"));
      return section;
    }
    if (Array.isArray(metrics)) {
      if (!metrics.length) {
        section.appendChild(el("div", "empty", "（空）"));
        return section;
      }
      var grid = el("table", "metrics");
      var header = el("tr");
      ["指标", "数值", "单位", "状态", "出处"].forEach(function (label) {
        header.appendChild(el("th", null, label));
      });
      grid.appendChild(header);
      metrics.forEach(function (metric) {
        if (!metric || typeof metric !== "object") {
          var raw = el("tr");
          raw.appendChild(el("td", null, displayText(metric)));
          grid.appendChild(raw);
          return;
        }
        var row = el("tr");
        row.appendChild(el("th", null, metric.name || "（未命名指标）"));
        var valueCell = el("td");
        valueCell.appendChild(metricValue(metric.value));
        row.appendChild(valueCell);
        row.appendChild(el("td", null, metric.unit || "—"));
        var unverified = metric.verified === false ||
          /待核实/.test(String(metric.status || ""));
        var statusCell = el("td");
        statusCell.appendChild(el("span", unverified ? "badge verify" : "badge ok",
          unverified ? "待核实" : "已核对"));
        row.appendChild(statusCell);
        var sourceCell = el("td");
        if (metric.locator) {
          sourceCell.appendChild(el("div", "cite-head",
            citationPlace({ locator: metric.locator })));
        }
        if (metric.source_quote) {
          sourceCell.appendChild(el("pre", "snippet", metric.source_quote));
        }
        if (metric.note) sourceCell.appendChild(el("div", "hint", metric.note));
        row.appendChild(sourceCell);
        grid.appendChild(row);
      });
      section.appendChild(grid);
      return section;
    }
    if (typeof metrics !== "object") {
      section.appendChild(el("div", "empty", displayText(metrics)));
      return section;
    }
    var keys = Object.keys(metrics);
    if (!keys.length) {
      section.appendChild(el("div", "empty", "（空）"));
      return section;
    }
    var table = el("table", "metrics");
    keys.forEach(function (key) {
      var row = el("tr");
      row.appendChild(el("th", null, key));
      var cell = el("td");
      cell.appendChild(metricValue(metrics[key]));
      row.appendChild(cell);
      table.appendChild(row);
    });
    section.appendChild(table);
    return section;
  }

  function renderResult(version) {
    var container = el("div");
    var result = version ? version.result : null;
    if (version && version.error) {
      container.appendChild(el("div", "error-box", scrubError(version.error)));
    }
    if (!result) {
      if (version && isProcessing(version.status)) {
        container.appendChild(el("p", "hint", "处理中，结果返回后会自动刷新。"));
      } else {
        container.appendChild(el(
          "p", "empty",
          "该版本未返回结果（" + ((version && version.status) || "unknown") + "）。"
        ));
      }
      return container;
    }
    if (result.error) {
      container.appendChild(el("div", "error-box", scrubError(result.error)));
    }
    container.appendChild(renderClaimSection("分析", result, "analysis"));
    container.appendChild(renderClaimSection("反证", result, "counterevidence"));
    container.appendChild(renderMetricsSection(result));
    container.appendChild(renderPendingSection(result));
    container.appendChild(renderCitationsSection(result));
    return container;
  }

  function scrubError(value) {
    if (!value) return "";
    if (typeof value === "string") return value;
    if (typeof value === "object") {
      return String(value.message || value.detail || value.reason || JSON.stringify(value));
    }
    return String(value);
  }

  function renderVersion(detail) {
    var version = selectedVersion(detail);
    var container = el("div");
    versionView.textContent = "";
    if (!version) {
      versionView.appendChild(el("p", "empty", "案件还没有版本。"));
      return;
    }
    selectedTaskId = version.task_id;
    var index = versionIndex(detail, version.task_id);
    var head = el("div", "version-head");
    head.appendChild(el("b", null, "当前查看：第 " + (index + 1) + " 版"));
    head.appendChild(el("span", null, " · " + (version.status || "unknown") +
      (version.created_at ? " · " + version.created_at : "")));
    container.appendChild(head);
    container.appendChild(el("div", "version-question", version.question || "（无问题文本）"));
    var original = originalName(detail, version, version.result);
    var origLine = el(
      "div", "version-orig",
      original ? "原件：" + original : "原件：随案件保存（结果中暂未返回文件名）"
    );
    if (detail.document_available && detail.case_id) {
      var origLink = el("a", "orig-link", "查看原件");
      origLink.href = "/api/v1/personal/cases/" + encodeURIComponent(detail.case_id) + "/document";
      origLink.target = "_blank";
      origLink.rel = "noopener";
      origLine.appendChild(document.createTextNode(" · "));
      origLine.appendChild(origLink);
    }
    container.appendChild(origLine);
    var versionTask = el("div", "task-id", "task_id：" + (version.task_id || ""));
    if (version.parent_task_id) versionTask.textContent += " · parent：" + version.parent_task_id;
    container.appendChild(versionTask);
    container.appendChild(renderResult(version));
    versionView.appendChild(container);
    followupParent.textContent = version.task_id
      ? "第 " + (index + 1) + " 版（" + version.task_id + "）"
      : "尚未选择版本";
  }

  function renderVersions(detail) {
    versionsEl.textContent = "";
    versionsEl.setAttribute("role", "tablist");
    var versions = (detail && detail.versions) || [];
    if (!versions.length) {
      versionsEl.appendChild(el("span", "hint", "还没有版本。"));
      return;
    }
    versions.forEach(function (version, index) {
      var tab = el("button", "version-tab" + (version.task_id === selectedTaskId ? " selected" : ""));
      tab.type = "button";
      tab.setAttribute("role", "tab");
      tab.setAttribute("aria-selected", version.task_id === selectedTaskId ? "true" : "false");
      tab.setAttribute("data-task-id", version.task_id || "");
      tab.appendChild(el("span", null, "第 " + (index + 1) + " 版"));
      tab.appendChild(el("span", "vstatus", (version.status || "unknown") +
        (isProcessing(version.status) ? " · 处理中" : "")));
      tab.addEventListener("click", function () {
        selectedTaskId = version.task_id;
        renderVersions(detail);
        renderVersion(detail);
      });
      versionsEl.appendChild(tab);
    });
  }

  function classifyVersionError(text) {
    var value = String(text || "");
    if (/未配置模型|密钥|API[_ ]?KEY|credential/i.test(value)) return "credentials";
    if (/额度|上限|次数|quota|daily[ _-]?limit|rate limit/i.test(value)) return "limit";
    if (/超时|timeout|timed out|deadline/i.test(value)) return "timeout";
    if (/PDF|HTML|原件|文件|文本层|编码|上传|document/i.test(value)) return "file_validation";
    return "error";
  }

  function maybeShowVersionError(detail) {
    var latest = latestVersion(detail);
    if (!latest || isProcessing(latest.status)) return false;
    var text = latest.error || (latest.result && latest.result.error) || "";
    if (!text) return false;
    var code = classifyVersionError(text);
    setStatus(errorKind(code),
      (STATUS_LABELS[code] || STATUS_LABELS.error) + "：" + String(text));
    return true;
  }

  function markSelectedCase() {
    Array.prototype.forEach.call(caseList.querySelectorAll('.case-link'), function (button) {
      var selected = currentCase && button.getAttribute('data-case-id') === currentCase.case_id;
      button.classList.toggle('selected', !!selected);
    });
  }

  function refreshFollowupButton() {
    followupSubmit.disabled = !!caseLoading || !!followupBusy || !currentCase;
  }

  function renderCase(detail, message, scroll) {
    currentCase = detail;
    markSelectedCase();
    refreshFollowupButton();
    casePanel.hidden = false;
    caseTitle.textContent = (detail.symbol || "（未知标的）") + " 的个案";
    caseMeta.textContent = "";
    caseMeta.appendChild(el("span", "pill", "case_id：" + (detail.case_id || "")));
    if (detail.updated_at) caseMeta.appendChild(el("span", "pill", "更新：" + detail.updated_at));
    caseTitle.setAttribute("data-case-id", detail.case_id || "");
    var versions = detail.versions || [];
    if (!selectedTaskId || versionIndex(detail, selectedTaskId) < 0) {
      var latest = latestVersion(detail);
      selectedTaskId = latest ? latest.task_id : "";
    }
    renderVersions(detail);
    renderVersion(detail);
    if (scroll !== false) casePanel.scrollIntoView({ block: "start", behavior: "smooth" });
    var latest = latestVersion(detail);
    if (message && latest && (latest.status === "succeeded" || !latest.status)) {
      setStatus("ok", message);
    }
    maybeShowVersionError(detail);
    maybePoll(detail);
  }

  function stopPoll() {
    pollSeq += 1;  // invalidate every callback from a previous open
    if (pollTimer) {
      clearTimeout(pollTimer);
      pollTimer = null;
    }
    pollCaseId = "";
    pollStartedAt = 0;
    pollInFlight = false;
  }

  function maybePoll(detail) {
    var latest = latestVersion(detail);
    var caseId = detail && detail.case_id ? detail.case_id : "";
    if (!latest || !isProcessing(latest.status)) {
      if (pollCaseId && pollCaseId === caseId) {
        stopPoll();
        if (!maybeShowVersionError(detail)) setStatus("ok", "处理完成。");
      }
      return;
    }
    if (pollCaseId !== caseId) {
      stopPoll();
      pollCaseId = caseId;
      pollStartedAt = Date.now();
    }
    if (pollTimer || pollInFlight) return;
    if (Date.now() - pollStartedAt > POLL_LIMIT_MS) {
      setStatus("processing", "案件仍在后台处理，可稍后从「研究历史」重新打开查看。");
      stopPoll();
      return;
    }
    setStatus("processing", "处理中…（" + (latest.status || "processing") + "）");
    var token = pollSeq;
    pollTimer = setTimeout(function () {
      pollTimer = null;
      if (token !== pollSeq || pollCaseId !== caseId) return;
      var requestToken = pollSeq;
      pollInFlight = true;
      api("/api/v1/personal/cases/" + encodeURIComponent(caseId))
        .then(function (out) {
          if (requestToken !== pollSeq || pollCaseId !== caseId) return;
          pollInFlight = false;
          if (!out.case) throw { code: "error", message: "案件数据为空" };
          renderCase(out.case, "", false);
        })
        .catch(function (err) {
          if (requestToken !== pollSeq || pollCaseId !== caseId) return;
          pollInFlight = false;
          stopPoll();
          showError(err);
        });
    }, POLL_INTERVAL_MS);
  }

  function openCase(caseId, message) {
    var seq = ++openCaseSeq;
    stopPoll();
    caseLoading = true;
    refreshFollowupButton();
    setStatus("processing", "正在打开案件…");
    return api("/api/v1/personal/cases/" + encodeURIComponent(caseId))
      .then(function (out) {
        if (seq !== openCaseSeq) return null;  // stale click response
        caseLoading = false;
        refreshFollowupButton();
        if (!out.case) throw { code: "not_found", message: "案件不存在" };
        selectedTaskId = "";
        setStatus("", "");
        renderCase(out.case, message);
        return out.case;
      })
      .catch(function (err) {
        if (seq !== openCaseSeq) return;
        caseLoading = false;
        refreshFollowupButton();
        showError(err);
      });
  }

  function renderCaseList(cases) {
    caseList.textContent = "";
    casesEmpty.hidden = !!cases.length;
    cases.forEach(function (entry) {
      var item = el("li");
      var button = el("button", "case-link" + (currentCase && currentCase.case_id === entry.case_id ? " selected" : ""));
      button.type = "button";
      button.setAttribute("data-case-id", entry.case_id || "");
      var symbol = el("span", "csym", entry.symbol || "（未知标的）");
      button.appendChild(symbol);
      button.appendChild(document.createTextNode(entry.question || "（无问题文本）"));
      var when = el("span", "cwhen", entry.updated_at || "");
      if (entry.version_count) when.textContent += " · " + entry.version_count + " 个版本";
      button.appendChild(when);
      button.addEventListener("click", function () { openCase(entry.case_id); });
      item.appendChild(button);
      caseList.appendChild(item);
    });
  }

  function loadCases() {
    return api("/api/v1/personal/cases").then(function (out) {
      renderCaseList(Array.isArray(out.cases) ? out.cases : []);
    }).catch(function (err) {
      showError(err);
    });
  }

  function setBusy(button, busy) {
    button.disabled = !!busy;
  }

  newForm.addEventListener("submit", function (event) {
    event.preventDefault();
    var fileInput = document.getElementById("file");
    if (!fileInput.files || !fileInput.files.length) {
      setStatus("file_validation", "文件校验失败：请选择 HTML 或 PDF 公告原件。");
      return;
    }
    var formData = new FormData(newForm);
    setBusy(newSubmit, true);
    setStatus("processing", "正在上传并研究，模型返回前请稍候…");
    api("/api/v1/personal/cases", {
      method: "POST",
      body: formData
    }).then(function (out) {
      if (!out.case) throw { code: "error", message: "案件数据为空" };
      newForm.reset();
      selectedTaskId = "";
      renderCase(out.case, "研究完成，已生成第 " + ((out.case.versions || []).length) + " 版。");
      loadCases();
    }).catch(showError).then(function () { setBusy(newSubmit, false); });
  });

  followupForm.addEventListener("submit", function (event) {
    event.preventDefault();
    if (caseLoading || followupBusy) return;  // selection/another submit pending
    var question = followupQuestion.value.trim();
    if (!question) {
      setStatus("invalid_request", "请填写追问内容。");
      return;
    }
    if (!currentCase || !selectedTaskId) {
      setStatus("invalid_request", "请先在上方选择一个案件版本。");
      return;
    }
    var requestCaseId = currentCase.case_id;
    var requestTaskId = selectedTaskId;
    var requestSeq = openCaseSeq;
    followupBusy = true;
    refreshFollowupButton();
    setStatus("processing", "正在基于选中的版本追问，模型返回前请稍候…");
    api("/api/v1/personal/cases/" + encodeURIComponent(requestCaseId) + "/followup", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ question: question, parent_task_id: requestTaskId })
    }).then(function (out) {
      if (requestSeq !== openCaseSeq || !currentCase || currentCase.case_id !== requestCaseId) {
        loadCases();  // saved in its own case; only refresh history here
        return;
      }
      if (!out.case) throw { code: "error", message: "案件数据为空" };
      followupQuestion.value = "";
      selectedTaskId = "";
      renderCase(out.case, "追问完成，已生成第 " + ((out.case.versions || []).length) + " 版。");
      loadCases();
    }).catch(function (err) {
      if (requestSeq !== openCaseSeq) return;
      showError(err);
    }).then(function () {
      followupBusy = false;
      refreshFollowupButton();
    });
  });

  (function initLimits() {
    var parts = [];
    if (LIMITS.daily_limit) parts.push("每日上限 " + LIMITS.daily_limit + " 次");
    if (LIMITS.timeout_seconds) parts.push("单次超时 " + LIMITS.timeout_seconds + " 秒");
    if (LIMITS.max_upload_mb) parts.push("上传上限 " + LIMITS.max_upload_mb + " MB");
    var limitsEl = document.getElementById("limits");
    if (parts.length) {
      limitsEl.textContent = parts.join(" · ");
      limitsEl.hidden = false;
    }
  })();

  // Read-only hooks for automated browser verification.
  window.__personalPageState = function () {
    var detail = currentCase || {};
    var index = versionIndex(detail, selectedTaskId);
    return {
      case_id: detail.case_id || "",
      symbol: detail.symbol || "",
      versions: ((detail.versions || []).map(function (version) {
        return { task_id: version.task_id, parent_task_id: version.parent_task_id, status: version.status };
      })),
      selected_task_id: selectedTaskId,
      selected_index: index,
      status_text: statusEl.textContent,
      status_class: statusEl.className
    };
  };
  window.__personalPageOpenCase = openCase;

  refreshFollowupButton();
  loadCases();
  var initial = /(?:^|[#&])case=([^&]+)/.exec(window.location.hash || "");
  if (initial) {
    openCase(decodeURIComponent(initial[1]));
  }
})();
</script></body></html>"""
