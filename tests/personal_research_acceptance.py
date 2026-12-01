"""阶段 1 个人研究入口的独立验收脚本（离线、可复跑）。

用法::

    python3.12 tests/personal_research_acceptance.py

脚本从临时 TaskStore 目录运行真实 Python 入口（``stock_agent.personal_research``），
用隔离的模型替身覆盖首问/追问/两个版本重开/原件找回，并分别产出 HTML 段落与
PDF 物理页两种原文引用样例。输出一篇 JSON 报告；任一检查失败时退出码为 1。
"""
from __future__ import annotations

import hashlib
import json
import os
import sys
import tempfile
import traceback
from pathlib import Path
from typing import Any, Dict, List

REPO_ROOT = Path(__file__).resolve().parents[1]
TESTS_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(REPO_ROOT))
sys.path.insert(0, str(TESTS_DIR))

from stock_agent.personal_research import (  # noqa: E402
    DEFAULT_DAILY_MODEL_CALL_LIMIT,
    DEFAULT_MODEL_TIMEOUT_SECONDS,
    follow_up,
    get_case,
    list_cases,
    open_case,
)
from stock_agent.task_runtime import TaskStore  # noqa: E402
import test_personal_research as fixtures  # noqa: E402

SECRET = fixtures.SECRET


def _check(checks: List[Dict[str, Any]], name: str, condition: bool,
           detail: str = "") -> None:
    checks.append({"name": name, "ok": bool(condition), "detail": detail})


def _result_samples(result: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "analysis": result["analysis"],
        "counterevidence": result["counterevidence"],
        "citations": [
            {"id": citation["id"], "document": citation["document"],
             "locator": citation["locator"], "verified": citation["verified"],
             "source_text": citation["source_text"]}
            for citation in result["citations"]
        ],
        "metrics": [
            {"name": metric["name"], "value": metric["value"],
             "unit": metric.get("unit"), "period": metric.get("period"),
             "status": metric["status"], "locator": metric.get("locator")}
            for metric in result["metrics"]
        ],
    }


def _html_case(checks: List[Dict[str, Any]]) -> Dict[str, Any]:
    with tempfile.TemporaryDirectory() as temporary:
        root = Path(temporary)
        store = TaskStore(root / "tasks.sqlite3")
        try:
            old_task, _ = store.create_task(
                title="预置的旧机构排队任务",
                input_payload={"data_classification": "public",
                               "research_question": "旧问题",
                               "symbols": ["600519"]},
                execution_mode="live")
            client = fixtures.FakeClient([fixtures.html_payload(), fixtures.html_payload(
                analysis=("收入增速需要结合去年基数理解",),
                counterevidence=("本次预告未经审计",))])
            config = {"llm_agent": {"enabled": True},
                      "personal_research": {"model_client": client,
                                            "daily_model_call_limit": 5,
                                            "model_timeout_seconds": 15}}
            detail = open_case(store, config=config, symbol="600000",
                               question="请点评这份 2025 年三季报业绩预告，关注收入与利润质量",
                               filename="600000-2025q3-preview.html",
                               document=fixtures.HTML_FIXTURE.encode("utf-8"))
            case_id = detail["case_id"]
            first_version = detail["versions"][0]
            _check(checks, "html_first_question_succeeded",
                   first_version["status"] == "succeeded" and
                   first_version["task_id"] == case_id,
                   "case_id == 首问 task_id，状态 {0}".format(first_version["status"]))
            first_result = json.loads(json.dumps(first_version["result"]))
            follow = follow_up(store, config=config, case_id=case_id,
                               question="净利润增长慢于收入说明什么？",
                               parent_task_id=case_id)
            _check(checks, "html_follow_up_second_version",
                   len(follow["versions"]) == 2 and
                   follow["versions"][1]["parent_task_id"] == case_id,
                   "版本数 {0}".format(len(follow["versions"])))
            _check(checks, "html_previous_version_not_overwritten",
                   follow["versions"][0]["result"] == first_result,
                   "首版结果在追问后保持不变")
            _check(checks, "html_second_model_call", len(client.requests) == 2,
                   "隔离替身收到 {0} 次调用".format(len(client.requests)))
            old_after = store.get_task(old_task["task_id"])
            _check(checks, "old_queued_task_untouched",
                   old_after["status"] == "queued" and old_after["attempt_count"] == 0,
                   "旧任务状态 {0}，attempt_count={1}".format(
                       old_after["status"], old_after["attempt_count"]))
            old_path = Path(detail["document"]["path"])
            old_sha = hashlib.sha256(old_path.read_bytes()).hexdigest()
            samples = _result_samples(first_result)
            _check(checks, "html_paragraph_locator",
                   samples["citations"][0]["locator"]["kind"] == "html_paragraph",
                   json.dumps(samples["citations"][0]["locator"], ensure_ascii=False))
            _check(checks, "html_metric_from_python",
                   samples["metrics"][0]["value"] == 120.5 and
                   samples["metrics"][0]["status"] == "已核对",
                   "营业收入={0}".format(samples["metrics"][0]["value"]))
        finally:
            store.close()
        reopened = TaskStore(root / "tasks.sqlite3")
        try:
            again = get_case(reopened, case_id=case_id)
            _check(checks, "html_two_versions_after_reopen",
                   len(again["versions"]) == 2 and
                   all(version["result"] for version in again["versions"]),
                   "重开库后版本数 {0}".format(len(again["versions"])))
            document = again["document"]
            path = Path(document["path"])
            _check(checks, "html_original_retrievable_after_reopen",
                   path.is_file() and hashlib.sha256(path.read_bytes()).hexdigest()
                   == document["sha256"] == old_sha,
                   "原件 {0} 字节，摘要一致".format(document["byte_size"]))
            cases = list_cases(reopened)
            _check(checks, "html_case_listing",
                   len(cases) == 1 and cases[0]["version_count"] == 2,
                   json.dumps(cases, ensure_ascii=False))
        finally:
            reopened.close()
        return {"case_id": case_id, "versions": [
            {"task_id": version["task_id"],
             "parent_task_id": version["parent_task_id"],
             "status": version["status"],
             "question": version["question"]}
            for version in follow["versions"]],
            "sample": samples}


def _pdf_case(checks: List[Dict[str, Any]]) -> Dict[str, Any]:
    pdf = fixtures.build_pdf([
        ["2025 Q3 results: revenue 120.5 CNY100M",
         "net profit 15.3 CNY100M"],
        ["Page two: risk notice - figures unaudited"],
    ])
    payload = {
        "analysis": [{"text": "revenue grew to 120.5", "citation_ids": ["p1"]},
                     {"text": "figures are unaudited", "citation_ids": ["p2"]}],
        "counterevidence": [{"text": "unaudited preliminary figures", "citation_ids": ["p2"]}],
        "citations": [
            {"id": "p1", "quote": "revenue 120.5 CNY100M"},
            {"id": "p2", "quote": "Page two: risk notice - figures unaudited"},
        ],
        "metrics": [{"name": "revenue", "value": 120.5, "unit": "CNY100M",
                     "period": "2025Q3", "citation_id": "p1"}],
    }
    with tempfile.TemporaryDirectory() as temporary:
        store = TaskStore(Path(temporary) / "tasks.sqlite3")
        try:
            detail = open_case(
                store, config={"llm_agent": {"enabled": True},
                               "personal_research": {
                                   "model_client": fixtures.FakeClient([payload]),
                                   "daily_model_call_limit": 5,
                                   "model_timeout_seconds": 15}},
                symbol="600000", question="Summarise the PDF results",
                filename="600000-2025q3-results.pdf", document=pdf)
            result = detail["versions"][0]["result"]
            samples = _result_samples(result)
            page_locators = [citation["locator"] for citation in samples["citations"]]
            _check(checks, "pdf_physical_page_locator",
                   [locator["number"] for locator in page_locators] == [1, 2] and
                   all(locator["kind"] == "pdf_page" for locator in page_locators),
                   json.dumps(page_locators, ensure_ascii=False))
            _check(checks, "pdf_metric_from_python",
                   samples["metrics"][0]["value"] == 120.5,
                   "revenue={0}".format(samples["metrics"][0]["value"]))
            return {"case_id": detail["case_id"],
                    "physical_pages": [locator["number"] for locator in page_locators],
                    "sample": samples}
        finally:
            store.close()


def _cid_pdf_case(checks: List[Dict[str, Any]]) -> Dict[str, Any]:
    """CID/Type0 + ToUnicode 文本层 PDF：真实中文公告的字体形态。"""
    cid_pdf = fixtures.build_cid_pdf([
        "每股现金红利0.79元（含税）",
        "第二页风险提示：数据未经审计",
    ])
    payload = {
        "analysis": [{"text": "每股分红 0.79 元", "citation_ids": ["c1"]},
                     {"text": "数据未经审计", "citation_ids": ["c2"]}],
        "counterevidence": [{"text": "预告数据未经审计", "citation_ids": ["c2"]}],
        "citations": [
            {"id": "c1", "quote": "每股现金红利0.79元（含税）"},
            {"id": "c2", "quote": "第二页风险提示：数据未经审计"},
        ],
        "metrics": [{"name": "每股现金红利", "value": 0.79, "unit": "元",
                     "period": "2025年年度", "citation_id": "c1"}],
    }
    with tempfile.TemporaryDirectory() as temporary:
        store = TaskStore(Path(temporary) / "tasks.sqlite3")
        try:
            detail = open_case(
                store, config={"llm_agent": {"enabled": True},
                               "personal_research": {
                                   "model_client": fixtures.FakeClient([payload]),
                                   "daily_model_call_limit": 5,
                                   "model_timeout_seconds": 15}},
                symbol="600900", question="每股分红多少",
                filename="cid-announcement.pdf", document=cid_pdf)
            result = detail["versions"][0]["result"]
            samples = _result_samples(result)
            locators = [citation["locator"] for citation in samples["citations"]]
            _check(checks, "cid_pdf_tounicode_parser",
                   result["document"]["parser_version"] == "personal-pdf-text-v1",
                   result["document"]["parser_version"])
            _check(checks, "cid_pdf_physical_pages",
                   [locator["number"] for locator in locators] == [1, 2],
                   json.dumps(locators, ensure_ascii=False))
            _check(checks, "cid_pdf_chinese_text",
                   "每股现金红利0.79元（含税）" in
                   (samples["citations"][0]["source_text"] or "") and
                   "（出处：cid-announcement.pdf 第1页）" in samples["analysis"][0],
                   samples["analysis"][0])
            return {"case_id": detail["case_id"],
                    "physical_pages": [locator["number"] for locator in locators],
                    "sample": samples}
        finally:
            store.close()


def _real_pdf_case(checks: List[Dict[str, Any]], path: Path) -> Dict[str, Any]:
    """长江电力 2026-027 真实公告（4 页，132,408 字节）的复跑验收。"""
    data = path.read_bytes()
    digest = hashlib.sha256(data).hexdigest()
    _check(checks, "real_pdf_sha256",
           digest == "e313badb273b2e50b3a3c24d71103829d36e84b386b1dba8a504a57cd6e9830f",
           digest)
    payload = {
        "analysis": [
            {"text": "公司每股派发现金红利 0.79 元（含税）", "citation_ids": ["c1"]},
            {"text": "沪股通投资者税后每股 0.711 元", "citation_ids": ["c2"]},
        ],
        "counterevidence": [
            {"text": "差异化分红送转：否", "citation_ids": ["c3"]},
        ],
        "citations": [
            {"id": "c1", "quote": "A股每股现金红利0.79元（含税）"},
            {"id": "c2", "quote": (
                "（4）对于香港联交所投资者（包括企业和个人）投资上海证券交易所"
                "本公司普通股股票（“沪股通”），其现金红利由本公司通过中国结算"
                "上海分公司按股票名义持有人账户以人民币派发，扣税根据财政部、"
                "国家税务总局、证监会《关于沪港股票市场交易互联互通机制试点"
                "有关税收政策的通知》（财税[2014]81号）执行，按照10%的税率代扣"
                "所得税，税后每股实际派发现金红利0.711元。")},
            {"id": "c3", "quote": "差异化分红送转： 否"},
        ],
        "metrics": [
            {"name": "每股现金红利", "value": 0.79, "unit": "元",
             "period": "2025年年度", "citation_id": "c1"},
            {"name": "沪股通税后每股红利", "value": 0.711, "unit": "元",
             "period": "2025年年度", "citation_id": "c2"},
        ],
    }
    with tempfile.TemporaryDirectory() as temporary:
        store = TaskStore(Path(temporary) / "tasks.sqlite3")
        try:
            detail = open_case(
                store, config={"llm_agent": {"enabled": True},
                               "personal_research": {
                                   "model_client": fixtures.FakeClient([payload]),
                                   "daily_model_call_limit": 5,
                                   "model_timeout_seconds": 20}},
                symbol="600900",
                question="这份权益分派公告的每股分红是多少？",
                filename="600900-2026-027-权益分派实施公告.PDF", document=data)
            version = detail["versions"][0]
            _check(checks, "real_pdf_case_succeeded",
                   version["status"] == "succeeded", version["error"])
            result = version["result"]
            citations = {citation["id"]: citation
                         for citation in result["citations"]}
            _check(checks, "real_pdf_page1_amount",
                   citations["c1"]["verified"] and
                   citations["c1"]["locator"]["number"] == 1,
                   json.dumps(citations["c1"]["locator"], ensure_ascii=False))
            source_text = citations["c2"]["source_text"] or ""
            _check(checks, "real_pdf_page3_stock_connect",
                   citations["c2"]["verified"] and
                   citations["c2"]["locator"]["number"] == 3 and
                   "香港联交所" in source_text and "沪股通" in source_text,
                   json.dumps({"locator": citations["c2"]["locator"],
                               "source_text": source_text},
                              ensure_ascii=False))
            _check(checks, "real_pdf_metric_from_python",
                   result["metrics"][0]["value"] == 0.79,
                   "每股现金红利={0}".format(result["metrics"][0]["value"]))
            stock_connect_metric = result["metrics"][1]
            _check(checks, "real_pdf_stock_connect_metric",
                   stock_connect_metric["name"] == "沪股通税后每股红利" and
                   stock_connect_metric["value"] == 0.711 and
                   stock_connect_metric["verified"],
                   json.dumps(stock_connect_metric, ensure_ascii=False, default=str))
            return {"path": str(path), "sha256": digest,
                    "page_count": result["document"]["segment_count"],
                    "sample": _result_samples(result)}
        finally:
            store.close()


def _quota_case(checks: List[Dict[str, Any]]) -> Dict[str, Any]:
    with tempfile.TemporaryDirectory() as temporary:
        store = TaskStore(Path(temporary) / "tasks.sqlite3")
        try:
            client = fixtures.FakeClient([fixtures.html_payload()])
            config = {"llm_agent": {"enabled": True},
                      "personal_research": {"model_client": client,
                                            "daily_model_call_limit": 1,
                                            "model_timeout_seconds": 15}}
            detail = open_case(store, config=config, symbol="600000",
                               question="首问", filename="announcement.html",
                               document=fixtures.HTML_FIXTURE.encode("utf-8"))
            follow = follow_up(store, config=config, case_id=detail["case_id"],
                               question="第二次追问")
            failed = follow["versions"][-1]
            attempts = [event for event in store.events(limit=1000)
                        if event["event_type"] == "research_attempt_started"]
            _check(checks, "quota_client_called_once", len(client.requests) == 1,
                   "客户端调用 {0} 次".format(len(client.requests)))
            _check(checks, "quota_second_request_rejected",
                   failed["status"] == "failed" and "额度已用完" in failed["error"],
                   failed["error"])
            _check(checks, "quota_counter_reused", len(attempts) == 1,
                   "research_attempt_started={0}".format(len(attempts)))
            return {"client_calls": len(client.requests),
                    "second_status": failed["status"], "error": failed["error"]}
        finally:
            store.close()


def _timeout_case(checks: List[Dict[str, Any]]) -> Dict[str, Any]:
    with tempfile.TemporaryDirectory() as temporary:
        store = TaskStore(Path(temporary) / "tasks.sqlite3")
        try:
            client = fixtures.FakeClient([TimeoutError("timed out")])
            detail = open_case(
                store, config={"llm_agent": {"enabled": True},
                               "personal_research": {"model_client": client,
                                                     "daily_model_call_limit": 5,
                                                     "model_timeout_seconds": 5}},
                symbol="600000", question="首问", filename="announcement.html",
                document=fixtures.HTML_FIXTURE.encode("utf-8"))
            version = detail["versions"][0]
            blob = json.dumps(detail, ensure_ascii=False)
            _check(checks, "timeout_readable",
                   version["status"] == "failed" and "超时" in version["error"],
                   version["error"])
            _check(checks, "timeout_no_credentials_in_result",
                   SECRET not in blob and "Bearer" not in blob,
                   "结果 JSON 不含密钥/请求头")
            return {"status": version["status"], "error": version["error"]}
        finally:
            store.close()


def main() -> int:
    import argparse

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--real-pdf", type=Path, default=None,
                        help="长江电力 2026-027 官方 PDF 路径（可选，复跑真实原件）")
    arguments = parser.parse_args()
    os.environ.setdefault("LLM_API_KEY", SECRET)
    checks: List[Dict[str, Any]] = []
    report: Dict[str, Any] = {
        "acceptance": "KONM-203 personal research entry (stage 1)",
        "environment": {"python": sys.version.split()[0],
                        "store": "temporary TaskStore sqlite",
                        "model": "isolated stub (no external network)"},
        "limits": {
            "default_daily_model_call_limit": DEFAULT_DAILY_MODEL_CALL_LIMIT,
            "default_model_timeout_seconds": DEFAULT_MODEL_TIMEOUT_SECONDS,
            "env_vars": ["LLM_BASE_URL", "LLM_MODEL", "LLM_API_KEY",
                         "DEEPSEEK_API_KEY"],
            "zero_means_unlimited": False,
        },
    }
    try:
        report["html_case"] = _html_case(checks)
        report["pdf_case"] = _pdf_case(checks)
        report["cid_pdf_case"] = _cid_pdf_case(checks)
        if arguments.real_pdf is not None:
            report["real_pdf_case"] = _real_pdf_case(checks, arguments.real_pdf)
        report["quota"] = _quota_case(checks)
        report["timeout"] = _timeout_case(checks)
    except Exception as exc:  # 验收脚本本身出错也要给出可读报告
        checks.append({"name": "acceptance_script", "ok": False,
                       "detail": "{0}: {1}".format(type(exc).__name__, exc),
                       "traceback": traceback.format_exc()})
    report["checks"] = checks
    report["ok"] = all(check["ok"] for check in checks)
    print(json.dumps(report, ensure_ascii=False, indent=2, default=str))
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
