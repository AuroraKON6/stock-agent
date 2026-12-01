"""Fixed-seam stand-in for ``stock_agent.personal_research``.

The four functions use the exact shared boundary signatures so the personal
page can be verified before the research-entry branch lands. Cases are kept in
memory and results are deterministic; no model request, document parsing or
persistence is performed. This module is test support only and is never
imported by production code.
"""

from __future__ import annotations

import copy
import hashlib
import itertools
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional


def _now() -> str:
    return datetime.now().astimezone().isoformat(timespec="milliseconds")


class StubPersonalResearch:
    def __init__(self, *, xss: bool = False, result_error: str = "",
                 document_dir: Optional[Path] = None,
                 omit_document_sha: bool = False) -> None:
        self._lock = threading.Lock()
        self.document_dir = Path(document_dir) if document_dir else None
        self.omit_document_sha = omit_document_sha
        self._counter = itertools.count(1)
        self._cases: Dict[str, Dict[str, Any]] = {}
        self.calls: List[Dict[str, Any]] = []
        self.fail_next: Optional[BaseException] = None
        self.pending_polls = 0
        self.slow_symbols = set()
        self.slow_seconds = 0.0
        self.xss = xss
        self.result_error = result_error

    # ---- shared boundary -------------------------------------------------
    def open_case(self, store: Any, *, config: Any, symbol: str, question: str,
                  filename: str, document: bytes) -> Dict[str, Any]:
        with self._lock:
            self.calls.append({
                "action": "open_case",
                "symbol": symbol,
                "question": question,
                "filename": filename,
                "document": document,
                "document_len": len(document),
                "config": config,
            })
            self._raise_if_configured()
            case_id = "task_case_{0:04d}".format(next(self._counter))
            task_id = case_id + "_v1"
            document_meta: Dict[str, Any] = {"filename": filename}
            if self.document_dir is not None and document:
                sha = hashlib.sha256(document).hexdigest()
                document_format = (
                    "pdf" if Path(filename).suffix.lower() == ".pdf" else "html"
                )
                self.document_dir.mkdir(parents=True, exist_ok=True)
                # KONM-203 stores the content-addressed file under its bare
                # digest; the format lives in metadata, not the path suffix.
                path = self.document_dir / sha
                path.write_bytes(document)
                document_meta.update({
                    "sha256": sha, "format": document_format, "path": str(path),
                })
                if self.omit_document_sha:
                    document_meta.pop("sha256", None)
                try:
                    relative = path.resolve().relative_to(
                        Path(store.db_path).resolve().parent)
                    document_meta["relative_path"] = str(relative).replace("\\", "/")
                except (ValueError, AttributeError, OSError):
                    pass
            case = {
                "case_id": case_id,
                "symbol": symbol,
                "question": question,
                "document": document_meta,
                "versions": [],
                "pending": int(self.pending_polls),
                "filenames": {task_id: filename},
            }
            self._cases[case_id] = case
            self._append_version(case, task_id=task_id, parent_task_id="",
                                 question=question, filename=filename,
                                 number=1)
            return self._detail(case)

    def follow_up(self, store: Any, *, config: Any, case_id: str, question: str,
                  parent_task_id: Optional[str] = None) -> Dict[str, Any]:
        with self._lock:
            self.calls.append({
                "action": "follow_up",
                "case_id": case_id,
                "question": question,
                "parent_task_id": parent_task_id,
                "config": config,
            })
            self._raise_if_configured()
            case = self._cases.get(case_id)
            if case is None:
                raise KeyError("unknown case: {0}".format(case_id))
            parent = str(parent_task_id or "")
            if not parent:
                parent = case["versions"][-1]["task_id"]
            if not any(version["task_id"] == parent for version in case["versions"]):
                raise ValueError("unknown parent_task_id: {0}".format(parent))
            task_id = "{0}_v{1}".format(case_id, len(case["versions"]) + 1)
            filename = case["filenames"].get(parent, "")
            case["filenames"][task_id] = filename
            self._append_version(case, task_id=task_id, parent_task_id=parent,
                                 question=question, filename=filename,
                                 number=len(case["versions"]) + 1)
            return self._detail(case)

    def get_case(self, store: Any, *, case_id: str) -> Dict[str, Any]:
        with self._lock:
            self.calls.append({"action": "get_case", "case_id": case_id})
            case = self._cases.get(case_id)
            if case is None:
                raise KeyError("unknown case: {0}".format(case_id))
            if case.get("pending", 0) > 0:
                case["pending"] -= 1
                if case["pending"] == 0:
                    self._complete_case(case)
            snapshot = self._detail(case)
            delay = self.slow_seconds if case["symbol"] in self.slow_symbols else 0.0
        # Sleep outside the lock so another case can be served while this
        # response is in flight (the stale-history regression).
        if delay:
            time.sleep(delay)
        return snapshot

    def list_cases(self, store: Any) -> List[Dict[str, Any]]:
        with self._lock:
            self.calls.append({"action": "list_cases"})
            listing = []
            for case in self._cases.values():
                latest = case["versions"][-1]
                listing.append({
                    "case_id": case["case_id"],
                    "symbol": case["symbol"],
                    "question": latest["question"],
                    "updated_at": latest["created_at"],
                    "version_count": len(case["versions"]),
                    "status": latest["status"],
                })
            return listing

    # ---- fixture behaviour ----------------------------------------------
    def _raise_if_configured(self) -> None:
        if self.fail_next is not None:
            exc = self.fail_next
            self.fail_next = None
            raise exc

    def _append_version(self, case: Dict[str, Any], *, task_id: str,
                        parent_task_id: str, question: str, filename: str,
                        number: int) -> None:
        version = {
            "task_id": task_id,
            "parent_task_id": parent_task_id,
            "question": question,
            "status": "succeeded",
            "created_at": _now(),
            "result": self._result(filename, number),
            "filename": filename,
        }
        if case.get("pending", 0) > 0:
            version["status"] = "running"
            version["result"] = None
        case["versions"].append(version)

    def _complete_case(self, case: Dict[str, Any]) -> None:
        for version in case["versions"]:
            if version["status"] == "running":
                version["status"] = "succeeded"
                version["result"] = self._result(
                    version.get("filename", ""), len(case["versions"])
                )

    def _result(self, filename: str, number: int) -> Dict[str, Any]:
        analysis = [
            "公告披露营收同比增长 12.3%。",
            "经营活动现金流为正，回款质量需要结合应收账款一起看。",
        ]
        if number > 1:
            analysis.append("公司解释应收账款上升主要来自账期调整，并未改变坏账准备政策。")
        citations = [
            {
                "document": filename,
                "physical_page": 2,
                "snippet": "本报告期内，公司实现营业收入同比增长 12.3%。",
                "analysis_index": 0,
            },
            {
                "document": filename,
                "paragraph": "第 3 段",
                "snippet": "经营活动产生的现金流量净额为正值。",
                "analysis_index": 1,
            },
        ]
        if number > 1:
            citations.append({
                "document": filename,
                "physical_page": 7,
                "snippet": "应收账款增加主要系客户账期调整所致。",
                "analysis_index": 2,
            })
        if self.xss:
            citations.append({
                "document": filename,
                "physical_page": 9,
                "snippet": "<img src=x onerror=window.__stubPwned=1>",
                "analysis_index": 0,
            })
        result: Dict[str, Any] = {
            "analysis": analysis,
            "counterevidence": ["应收账款周转天数由 45 天升至 52 天，回款速度下降。"],
            "citations": citations,
            "metrics": {
                "revenue_yoy": 12.3,
                "net_margin": None,
                "debt_ratio": "42.1%",
            },
            "pending_verification": ["毛利率变动的具体原因未能从原件直接核实。"],
            "document": {"filename": filename},
        }
        if self.xss:
            result["analysis"] = analysis + ["<script>window.__stubPwned=1</script>"]
        if self.result_error:
            result["error"] = self.result_error
        return result

    def _detail(self, case: Dict[str, Any]) -> Dict[str, Any]:
        return copy.deepcopy({
            "case_id": case["case_id"],
            "symbol": case["symbol"],
            "question": case["question"],
            "updated_at": case["versions"][-1]["created_at"],
            "document": case.get("document"),
            "versions": case["versions"],
        })
