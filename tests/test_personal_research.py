"""阶段 1 个人研究直通入口：四接口、版本、配额、超时与原文引用的离线验收。"""
from __future__ import annotations

import hashlib
import io
import json
import os
import re
import sys
import tempfile
import threading
import time
import unittest
import zlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

from stock_agent.personal_research import (
    PersonalResearchError,
    follow_up,
    get_case,
    list_cases,
    open_case,
)
from stock_agent.task_runtime import TaskStore

SECRET = "sk-personal-test-secret-do-not-leak"

HTML_FIXTURE = """<!doctype html>
<html><head><title>示例科技业绩预告</title><style>.x{color:red}</style></head>
<body>
<h1>示例科技 2025 年第三季度业绩预告</h1>
<p>公司预计 2025 年前三季度实现营业收入 120.5 亿元，同比增长 18.2%。</p>
<p>2025 年前三季度归属于上市公司股东的净利润预计为 15.3 亿元，同比增长 12.4%。</p>
<div>风险提示：上述数据为初步测算，未经审计。</div>
<script>var secret = "不要引用这段脚本";</script>
</body></html>"""

HTML_WITH_PRIOR_YEAR = """<!doctype html>
<html><body>
<p>2025 年前三季度营业收入为 120.5 亿元。</p>
<p>2024 年前三季度营业收入为 100 亿元。</p>
</body></html>"""


def build_pdf(pages):
    """构造仅使用简单字体/经典对象布局的文本层 PDF（pdf-text-v1 子集）。"""
    objects = [b"<< /Type /Pages /Kids [" + b" ".join(
        "{0} 0 R".format(index + 2).encode() for index in range(len(pages)))
        + "] /Count {0} >>".format(len(pages)).encode()]
    for index in range(len(pages)):
        contents_id = len(pages) + 2 + index
        objects.append(
            "<< /Type /Page /Parent 1 0 R /Contents {0} 0 R "
            "/MediaBox [0 0 612 792] >>".format(contents_id).encode())
    for lines in pages:
        stream = ("BT /F1 12 Tf 72 720 Td " + " ".join(
            "({0}) Tj 0 -16 Td".format(line) for line in lines) + " ET").encode("latin-1")
        objects.append(b"<< /Length " + str(len(stream)).encode()
                       + b" >>\nstream\n" + stream + b"\nendstream")
    out = bytearray(b"%PDF-1.4\n")
    for number, body in enumerate(objects, start=1):
        out += "{0} 0 obj\n".format(number).encode() + body + b"\nendobj\n"
    out += b"trailer\n<< /Root 1 0 R >>\n%%EOF\n"
    return bytes(out)


def build_cid_pdf(pages):
    """构造真实公告常见的 Identity-H + ToUnicode 文本层 PDF。

    每个中文字符是一个 2 字节 CID，ToUnicode 的 bfchar 把它映射回 Unicode；
    冻结的 ``pdf-text-v1`` 会因 /Type0 拒绝，个人入口的 CID 解码层负责解析。
    """
    characters = []
    for text in pages:
        for char in text:
            if char not in characters:
                characters.append(char)
    codes = {char: index + 1 for index, char in enumerate(characters)}
    cmap_lines = ["/CIDInit /ProcSet findresource begin",
                  "12 dict begin", "begincmap",
                  "/CIDSystemInfo << /Registry (Adobe) /Ordering (UCS) "
                  "/Supplement 0 >> def",
                  "/CMapName /Adobe-Identity-UCS def",
                  "/CMapType 2 def",
                  "/WMode 0 def",
                  "1 begincodespacerange", "<0000> <FFFF>", "endcodespacerange",
                  "{0} beginbfchar".format(len(characters))]
    for char in characters:
        cmap_lines.append("<{0:04X}> <{1}>".format(
            codes[char], char.encode("utf-16-be").hex().upper()))
    cmap_lines += ["endbfchar", "endcmap",
                   "CMapName currentdict /CMap defineresource pop", "end", "end"]
    cmap_stream = ("\n".join(cmap_lines)).encode("latin-1")

    page_count = len(pages)
    font_id = 2 + page_count * 2
    cid_font_id = font_id + 1
    cmap_id = font_id + 2
    objects = [b"<< /Type /Pages /Kids [" + b" ".join(
        "{0} 0 R".format(index + 2).encode() for index in range(page_count))
        + "] /Count {0} >>".format(page_count).encode()]
    for index in range(page_count):
        contents_id = page_count + 2 + index
        objects.append(
            ("<< /Type /Page /Parent 1 0 R /Resources << /Font << /F1 {0} 0 R >> >> "
             "/Contents {1} 0 R /MediaBox [0 0 612 792] >>").format(
                 font_id, contents_id).encode())
    for text in pages:
        hex_codes = "".join("{0:04X}".format(codes[char]) for char in text)
        stream = ("BT /F1 12 Tf 72 720 Td <{0}> Tj ET".format(hex_codes)).encode()
        objects.append(b"<< /Length " + str(len(stream)).encode()
                       + b" >>\nstream\n" + stream + b"\nendstream")
    objects.append(
        ("<< /Type /Font /Subtype /Type0 /BaseFont /TestCJK /Encoding /Identity-H "
         "/DescendantFonts [{0} 0 R] /ToUnicode {1} 0 R >>").format(
             cid_font_id, cmap_id).encode())
    objects.append(
        (b"<< /Type /Font /Subtype /CIDFontType2 /BaseFont /TestCJK "
         b"/CIDSystemInfo << /Registry (Adobe) /Ordering (Identity) /Supplement 0 >> "
         b"/DW 1000 >>"))
    objects.append(b"<< /Length " + str(len(cmap_stream)).encode()
                   + b" >>\nstream\n" + cmap_stream + b"\nendstream")
    out = bytearray(b"%PDF-1.7\n")
    for number, body in enumerate(objects, start=1):
        out += "{0} 0 obj\n".format(number).encode() + body + b"\nendobj\n"
    out += b"trailer\n<< /Root 1 0 R >>\n%%EOF\n"
    return bytes(out)


def build_objstm_pdf():
    """构造页对象放进压缩对象流的 PDF（个人 stdlib 子集外，pypdf 可读）。"""
    pdf = bytearray(b"%PDF-1.5\n%\xe2\xe3\xcf\xd3\n")
    offsets = {}

    def obj(number, content):
        offsets[number] = len(pdf)
        pdf.extend("{0} 0 obj\n".format(number).encode() + content
                   + b"\nendobj\n")

    def stream(properties, content):
        return (b"<< " + properties + " /Length {0} >>\nstream\n".format(
            len(content)).encode() + content + b"\nendstream")

    obj(1, b"<< /Type /Catalog /Pages 2 0 R >>")
    contents = [
        b"<< /Type /Pages /Kids [3 0 R 4 0 R] /Count 2 >>",
        b"<< /Type /Page /Parent 2 0 R /Resources << /Font << /F1 7 0 R >> >> "
        b"/Contents 5 0 R /MediaBox [0 0 612 792] >>",
        b"<< /Type /Page /Parent 2 0 R /Resources << /Font << /F1 7 0 R >> >> "
        b"/Contents 6 0 R /MediaBox [0 0 612 792] >>",
    ]
    body = bytearray()
    index = bytearray()
    for number, content in enumerate(contents, 2):
        index.extend("{0} {1} ".format(number, len(body)).encode())
        body.extend(content + b" ")
    obj(5, stream(b"", b"BT /F1 12 Tf 72 720 Td (Revenue is 12 yuan.) Tj ET"))
    obj(6, stream(b"", b"BT /F1 12 Tf 72 720 Td (Cash dividend is 3 yuan.) Tj ET"))
    obj(7, b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>")
    obj(8, stream(b"/Type /ObjStm /N 3 /First " + str(len(index)).encode()
                  + b" /Filter /FlateDecode",
                  zlib.compress(index + body)))
    offsets[9] = len(pdf)
    entries = [(0, 0, 65535), (1, offsets[1], 0)]
    entries.extend((2, 8, index_number) for index_number in range(3))
    entries.extend((1, offsets[number], 0) for number in (5, 6, 7, 8, 9))
    xref = b"".join(bytes([kind]) + field2.to_bytes(4, "big")
                    + field3.to_bytes(2, "big")
                    for kind, field2, field3 in entries)
    obj(9, stream(b"/Type /XRef /Size 10 /Root 1 0 R /W [1 4 2]", xref))
    pdf.extend("startxref\n{0}\n%%EOF\n".format(offsets[9]).encode())
    return bytes(pdf)


def _pypdf_available():
    try:
        import pypdf  # noqa: F401
        return True
    except ImportError:
        return False


def html_payload(analysis=("收入保持增长", "净利润保持增长"),
                 counterevidence=("数据未经审计",),
                 quotes=None, metrics=None):
    quotes = quotes or {
        "c1": "公司预计 2025 年前三季度实现营业收入 120.5 亿元，同比增长 18.2%。",
        "c2": "2025 年前三季度归属于上市公司股东的净利润预计为 15.3 亿元",
        "c3": "风险提示：上述数据为初步测算，未经审计。",
    }
    metrics = metrics if metrics is not None else [
        {"name": "营业收入", "value": 120.5, "unit": "亿元",
         "period": "2025前三季度", "citation_id": "c1"},
        {"name": "净利润", "value": 15.3, "unit": "亿元",
         "period": "2025前三季度", "citation_id": "c2"},
    ]
    return {
        "analysis": [{"text": text, "citation_ids": [["c1", "c2"][index % 2]]}
                     for index, text in enumerate(analysis)],
        "counterevidence": [{"text": text, "citation_ids": ["c3"]}
                            for text in counterevidence],
        "citations": [{"id": key, "quote": value} for key, value in quotes.items()],
        "metrics": metrics,
    }


class FakeClient:
    """隔离的模型替身：记录请求次数并返回固定 JSON。"""

    def __init__(self, payloads):
        self.payloads = list(payloads)
        self.requests = []

    def __call__(self, request):
        self.requests.append(request)
        if len(self.payloads) == 1:
            payload = self.payloads[0]
        else:
            payload = self.payloads.pop(0)
        if isinstance(payload, Exception):
            raise payload
        if callable(payload):
            return payload(request)
        return json.dumps(payload, ensure_ascii=False)


class PersonalResearchCaseTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.store = TaskStore(self.root / "tasks.sqlite3")
        self.addCleanup(self.store.close)
        env_patch = patch.dict(os.environ, {"LLM_API_KEY": SECRET}, clear=False)
        env_patch.start()
        self.addCleanup(env_patch.stop)

    def config(self, client, *, limit=10, timeout=10, **extra):
        base = {"llm_agent": {"enabled": True},
                "personal_research": {"model_client": client,
                                      "daily_model_call_limit": limit,
                                      "model_timeout_seconds": timeout}}
        base["personal_research"].update(extra)
        return base

    def make_old_queued_task(self):
        task, _ = self.store.create_task(
            title="旧机构排队任务",
            input_payload={"data_classification": "public",
                           "research_question": "旧问题", "symbols": ["600519"]},
            execution_mode="live")
        self.assertEqual(task["status"], "queued")
        return task

    # ------------------------------------------------------------------ #
    def test_open_follow_up_versions_and_reopen(self):
        client = FakeClient([html_payload(), html_payload(
            analysis=("毛利率需要进一步核对",), counterevidence=("预告未经审计",))])
        config = self.config(client)
        detail = open_case(self.store, config=config, symbol="600000",
                           question="点评这份业绩预告",
                           filename="announcement.html",
                           document=HTML_FIXTURE.encode("utf-8"))
        case_id = detail["case_id"]
        self.assertEqual(len(detail["versions"]), 1)
        self.assertEqual(detail["versions"][0]["task_id"], case_id,
                         "首问 task_id 必须是稳定 case_id")
        first = detail["versions"][0]
        self.assertEqual(first["status"], "succeeded")
        result = first["result"]
        self.assertEqual(result["case_id"], case_id)
        self.assertTrue(result["analysis"])
        self.assertTrue(all("（出处：announcement.html 第" in text
                            for text in result["analysis"]))
        self.assertEqual(result["analysis"][0],
                         "收入保持增长（出处：announcement.html 第2段）")
        self.assertEqual(result["analysis"][1],
                         "净利润保持增长（出处：announcement.html 第3段）")
        citation = result["citations"][0]
        self.assertTrue(citation["verified"])
        self.assertEqual(citation["locator"]["kind"], "html_paragraph")
        self.assertIn("source_text", citation)
        metrics = {metric["name"]: metric for metric in result["metrics"]}
        self.assertEqual(metrics["营业收入"]["value"], 120.5)
        self.assertEqual(metrics["营业收入"]["locator"]["number"], 2)
        self.assertTrue(metrics["营业收入"]["verified"])
        # script 内容不在可见正文里，不能成为可核对引用
        self.assertNotIn("不要引用这段脚本", json.dumps(result, ensure_ascii=False))

        first_result_before = json.loads(json.dumps(first["result"]))
        follow = follow_up(self.store, config=config, case_id=case_id,
                           question="毛利率和现金流有什么值得注意的？",
                           parent_task_id=case_id)
        self.assertEqual(len(follow["versions"]), 2)
        self.assertEqual(follow["versions"][1]["parent_task_id"], case_id)
        self.assertEqual(follow["versions"][0]["result"], first_result_before,
                         "追加版本不得覆盖旧版本结果")
        self.assertEqual(len(client.requests), 2)
        # 追问提示里带上一版结论，且仍包含原文
        self.assertIn("收入保持增长", client.requests[1]["user_content"])
        self.assertIn("120.5", client.requests[1]["user_content"])
        self.assertEqual(client.requests[1]["timeout_seconds"], 10)

        self.store.close()
        reopened = TaskStore(self.root / "tasks.sqlite3")
        self.addCleanup(reopened.close)
        again = get_case(reopened, case_id=case_id)
        self.assertEqual([version["task_id"] for version in again["versions"]],
                         [version["task_id"] for version in follow["versions"]])
        self.assertTrue(again["versions"][0]["result"]["analysis"])
        self.assertTrue(again["versions"][1]["result"]["analysis"])
        document = again["document"]
        original_path = Path(document["path"])
        self.assertTrue(original_path.is_file(), "重开数据库后原件必须可找回")
        self.assertEqual(hashlib.sha256(original_path.read_bytes()).hexdigest(),
                         document["sha256"])
        cases = list_cases(reopened)
        self.assertEqual(len(cases), 1)
        self.assertEqual(cases[0]["case_id"], case_id)
        self.assertEqual(cases[0]["version_count"], 2)
        self.assertEqual(cases[0]["document"]["filename"], "announcement.html")

    def test_personal_entry_does_not_steal_old_queued_task(self):
        old = self.make_old_queued_task()
        client = FakeClient([html_payload(), html_payload()])
        config = self.config(client)
        detail = open_case(self.store, config=config, symbol="600000",
                           question="首问", filename="announcement.html",
                           document=HTML_FIXTURE.encode("utf-8"))
        follow_up(self.store, config=config, case_id=detail["case_id"],
                  question="追问")
        old_after = self.store.get_task(old["task_id"])
        self.assertEqual(old_after["status"], "queued",
                         "个人首问/追问不得领取全库最早的排队任务")
        self.assertEqual(old_after["attempt_count"], 0)
        self.assertEqual(old_after["worker_id"], "")
        self.assertEqual(old_after["fencing_token"], 0)
        # 旧任务不在个人案件列表里
        self.assertEqual([case["case_id"] for case in list_cases(self.store)],
                         [detail["case_id"]])

    def test_pdf_citations_use_physical_pages(self):
        pdf = build_pdf([
            ["2025 Q3 results: revenue 120.5 CNY100M",
             "net profit 15.3 CNY100M"],
            ["Page two: risk notice - figures unaudited"],
        ])
        payload = {
            "analysis": [{"text": "收入增长", "citation_ids": ["p1"]},
                         {"text": "风险提示未审计", "citation_ids": ["p2"]}],
            "counterevidence": [{"text": "数据未经审计", "citation_ids": ["p2"]}],
            "citations": [
                {"id": "p1", "quote": "revenue 120.5 CNY100M"},
                {"id": "p2", "quote": "Page two: risk notice - figures unaudited"},
            ],
            "metrics": [{"name": "revenue", "value": 120.5, "unit": "CNY100M",
                         "period": "2025Q3", "citation_id": "p1"}],
        }
        client = FakeClient([payload])
        detail = open_case(self.store, config=self.config(client), symbol="600000",
                           question="点评 PDF 业绩公告", filename="results.pdf",
                           document=pdf)
        result = detail["versions"][0]["result"]
        citations = {citation["id"]: citation for citation in result["citations"]}
        self.assertTrue(citations["p1"]["verified"])
        self.assertEqual(citations["p1"]["locator"]["kind"], "pdf_page")
        self.assertEqual(citations["p1"]["locator"]["number"], 1)
        self.assertEqual(citations["p2"]["locator"]["number"], 2)
        self.assertEqual(citations["p2"]["locator"]["label"], "第2页")
        self.assertIn("（出处：results.pdf 第2页）", result["analysis"][1])
        self.assertEqual(result["metrics"][0]["value"], 120.5)
        self.assertEqual(result["metrics"][0]["locator"]["kind"], "pdf_page")

    def test_personal_task_is_created_leased_without_claim_window(self):
        old = self.make_old_queued_task()
        claimed = {}

        def probing_client(request):
            # 模拟旧 worker 在 create_task 之后、个人入口完成之前尝试领取。
            claimed["task"] = self.store.claim_next("old-worker")
            return json.dumps(html_payload(), ensure_ascii=False)

        detail = open_case(self.store, config=self.config(probing_client),
                           symbol="600000", question="首问",
                           filename="announcement.html",
                           document=HTML_FIXTURE.encode("utf-8"))
        self.assertEqual(detail["versions"][0]["status"], "succeeded")
        self.assertEqual(claimed["task"]["task_id"], old["task_id"],
                         "旧 worker 只能领到旧任务，个人任务没有 queued 窗口")
        personal = self.store.get_task(detail["case_id"])
        self.assertEqual(personal["role_id"], "personal_research")
        self.assertEqual(personal["case_id"], detail["case_id"])
        self.assertEqual(personal["status"], "succeeded")

    def test_recovered_personal_version_never_returns_to_shared_queue(self):
        old = self.make_old_queued_task()
        task, _ = self.store.create_task(
            title="个人中断版本",
            input_payload={"data_classification": "public",
                           "personal_research": True,
                           "research_question": "中断"},
            role_id="personal_research",
            lease_owner="personal-research-entry",
            lease_ttl_seconds=60,
            self_case_id=True,
        )
        self.assertEqual(task["status"], "leased")
        self.assertEqual(task["worker_id"], "personal-research-entry")
        self.assertEqual(task["case_id"], task["task_id"])
        self.assertEqual(task["fencing_token"], 1)
        self.assertEqual(task["attempt_count"], 1)
        # 测试专用：把租约改成已过期，触发旧 worker 的恢复流程。
        self.store._conn.execute(
            "UPDATE research_tasks SET lease_expires_at = ? WHERE task_id = ?",
            ("2000-01-01T00:00:00+08:00", task["task_id"]))
        self.store._conn.commit()
        recovered = self.store.recover_abandoned()
        fresh = self.store.get_task(task["task_id"])
        self.assertEqual(fresh["status"], "failed")
        self.assertIn("个人入口中断", fresh["last_error"])
        self.assertIn(fresh["task_id"], [item["task_id"] for item in recovered])
        claimed = self.store.claim_next("old-worker")
        self.assertEqual(claimed["task_id"], old["task_id"],
                         "个人版本恢复后不得进入旧队列")

    def test_relation_qualifier_and_ascii_whitelists(self):
        from stock_agent.personal_research import (
            _metric_name_is_affirmative, _value_assertions_affirmative)

        self.assertTrue(_value_assertions_affirmative("实际税负为10%"))
        self.assertTrue(_value_assertions_affirmative(
            "公司每股派发现金红利 0.79 元（含税）"))
        for text in ("实际税负高于10%", "实际税负低于10%",
                     "实际税负超过10%", "实际税负至少10%",
                     "实际税负至多10%", "实际税负约为10%",
                     "实际税负为10%（除外）"):
            self.assertFalse(_value_assertions_affirmative(text), text)
        self.assertTrue(_metric_name_is_affirmative("实际税负"))
        self.assertTrue(_metric_name_is_affirmative("revenue"))
        self.assertTrue(_metric_name_is_affirmative("dividend"))
        self.assertFalse(_metric_name_is_affirmative("税负除外"))
        self.assertFalse(_metric_name_is_affirmative("税负 excluded"))

    def test_value_assertion_whitelist_and_metric_nouns(self):
        from stock_agent.personal_research import (
            _metric_name_is_affirmative, _value_assertions_affirmative)

        self.assertTrue(_value_assertions_affirmative("实际税负为10%"))
        self.assertTrue(_value_assertions_affirmative(
            "本次每股0.79元（含税）"))
        self.assertTrue(_value_assertions_affirmative(
            "本次每股0.79元，全年每股1.00元"))
        for text in (
            "持股期限在1个月以上至1年（含1年）的境内个人投资者排除在10%税率之外",
            "持股期限在1个月以上至1年（含1年）的境内个人投资者在10%税率之外",
            "持股期限在1个月以上至1年（含1年）的境内个人投资者实际税负为10%，该档不适用",
            "持股期限在1个月以上至1年（含1年）的境内个人投资者免缴10%税款",
            "持股期限在1个月以上至1年（含1年）的境内个人投资者拒绝10%税率",
            "持股期限在1个月以上至1年（含1年）的境内个人投资者否认10%的适用",
        ):
            self.assertFalse(_value_assertions_affirmative(text), text)
        self.assertTrue(_metric_name_is_affirmative(
            "持股期限在1个月以上至1年（含1年）的境内个人投资者实际税负"))
        self.assertFalse(_metric_name_is_affirmative(
            "持股期限在1个月以上至1年（含1年）的境内个人投资者除外"))
        self.assertFalse(_metric_name_is_affirmative(
            "持股期限在1个月以上至1年（含1年）的境内个人投资者排除在外"))
        # 排除/豁免语义出现在指标名中段、名词之前或名词之后时，整名不可采信。
        for name in (
            "持股期限在1个月以上至1年（含1年）的境内个人投资者除外税负",
            "持股期限在1个月以上至1年（含1年）的境内个人投资者排除税负",
            "持股期限在1个月以上至1年（含1年）的境内个人投资者免税负",
            "持股期限在1个月以上至1年（含1年）的境内个人投资者税负除外",
            "持股期限在1个月以上至1年（含1年）的境内个人投资者税负 excluded",
            "持股期限在1个月以上至1年（含1年）的境内个人投资者实际税负之外",
            "持股期限在1个月以上至1年（含1年）的境内个人投资者实际税负以外",
            "持股期限在1个月以上至1年（含1年）的境内个人投资者不适用税负",
            "持股期限在1个月以上至1年（含1年）的境内个人投资者未确认税负",
            "持股期限在1个月以上至1年（含1年）的境内个人投资者无适用税负",
            "持股期限在1个月以上至1年（含1年）的境内个人投资者非适用税负",
            "持股期限在1个月以上至1年（含1年）的境内个人投资者勿按税负",
            "持股期限在1个月以上至1年（含1年）的境内个人投资者别计税负",
        ):
            self.assertFalse(_metric_name_is_affirmative(name), name)
        self.assertTrue(_metric_name_is_affirmative("total revenue"))
        self.assertTrue(_metric_name_is_affirmative("net profit"))
        self.assertTrue(_metric_name_is_affirmative("每股现金红利"))
        self.assertTrue(_metric_name_is_affirmative("沪股通税后每股红利"))
        self.assertFalse(_metric_name_is_affirmative("excluded"))

    def test_predicate_negation_scan_blocks_numeric_claims(self):
        from stock_agent.personal_research import _predicate_negated

        for text in ("实际税负并非10%", "实际税负不是10%", "无需按10%缴税",
                     "不适用该10%税率", "未达到10%", "10%的税率不适用"):
            self.assertTrue(_predicate_negated(text), text)
        self.assertFalse(_predicate_negated("实际税负为10%"))
        self.assertFalse(_predicate_negated("本次每股0.79元，全年每股1.00元"))
        # 无数值的定性结论（如「数据未经审计」）不由数值谓词扫描处理。
        self.assertFalse(_predicate_negated("数据未经审计"))

    def test_condition_exact_match_is_structural(self):
        from stock_agent.personal_research import _condition_exact_match

        base = "持股期限在1个月以上至1年（含1年）"
        self.assertTrue(_condition_exact_match(base, base))
        self.assertTrue(_condition_exact_match(
            base + "的境内个人投资者实际税负", base))
        for text in (
            base + "之外的境内个人投资者实际税负",
            base + "以外的境内个人投资者实际税负",
            base + "并非适用的境内个人投资者实际税负",
            base + "不再适用的境内个人投资者实际税负",
            base + "被排除在外的境内个人投资者实际税负",
            "不满足" + base + "条件的境内个人投资者实际税负",
            "仅" + base + "（不含1年）的境内个人投资者实际税负",
            "持股期限在1个月以上至1年的境内个人投资者实际税负",
            "持股期限在1个月以上至2年（含2年）的境内个人投资者实际税负",
            "持股期限满1年（含1年）的境内个人投资者实际税负",
            "境内个人投资者" + base + "的实际税负",
        ):
            self.assertFalse(_condition_exact_match(text, base), text)

    def test_whitespace_normalization_keeps_numeric_gaps(self):
        from stock_agent.personal_research import _normalize_for_match

        # 中文换行拼接不产生差异，但数字之间的空白绝不能被抹成另一个金额。
        self.assertEqual(_normalize_for_match("本\n公司")[0], "本公司")
        self.assertNotEqual(_normalize_for_match("0 79")[0], "079")
        self.assertNotEqual(_normalize_for_match("0\t79")[0], "079")

    def test_partial_tounicode_text_is_not_certified(self):
        """缺少小数点映射时保留缺口，引用与指标都不能被认证。"""
        from stock_agent.personal_research import _parse_document

        full = build_cid_pdf(["A股每股现金红利0.79元（含税）"])
        partial, count = re.subn(
            rb"(?m)^<[0-9A-F]{4}> <002E>$",
            lambda match: b" " * len(match.group()), full)
        self.assertEqual(count, 1, "测试夹具必须包含小数点映射")
        parsed = _parse_document(partial)
        self.assertIn("0\ufffd79", parsed["segments"][0]["text"])
        self.assertEqual(parsed["incomplete_pages"], [1])
        stub = {
            "analysis": [{"text": "每股现金红利079元", "citation_ids": ["c1"]}],
            "counterevidence": [],
            "citations": [{"id": "c1", "quote": "A股每股现金红利079元"}],
            "metrics": [{"name": "每股现金红利", "value": 79, "unit": "元",
                         "citation_id": "c1"}],
        }
        detail = open_case(self.store, config=self.config(FakeClient([stub])),
                           symbol="600900", question="分红金额",
                           filename="partial.pdf", document=partial)
        result = detail["versions"][0]["result"]
        self.assertEqual(result["document"]["incomplete_pages"], [1])
        self.assertTrue(result["analysis"][0].endswith("【待核实】"))
        self.assertFalse(result["citations"][0]["verified"])
        self.assertIsNone(result["metrics"][0]["value"])
        self.assertFalse(result["metrics"][0]["verified"])
        # 完整映射的同一夹具仍然可认证。
        complete = open_case(self.store, config=self.config(FakeClient([{
            "analysis": [{"text": "每股现金红利0.79元", "citation_ids": ["c1"]}],
            "counterevidence": [],
            "citations": [{"id": "c1", "quote": "A股每股现金红利0.79元（含税）"}],
            "metrics": [{"name": "每股现金红利", "value": 0.79, "unit": "元",
                         "citation_id": "c1"}],
        }])), symbol="600900", question="分红金额",
            filename="complete.pdf", document=full)
        complete_result = complete["versions"][0]["result"]
        self.assertTrue(complete_result["citations"][0]["verified"])
        self.assertEqual(complete_result["metrics"][0]["value"], 0.79)

    def test_cumulative_dividend_metrics_are_computed(self):
        fixture = """<!doctype html><html><body>
<p>公司已派发2025年度中期现金红利每股0.21元（含税），2025年全年现金红利为每股1.00元（含税）。</p>
<p>本次利润分配以公司总股本100股为基数，每股派发现金红利0.79元（含税），共计派发现金红利79元（含税）。</p>
</body></html>""".encode("utf-8")
        payload = {
            "analysis": [{"text": "本次每股0.79元，全年每股1.00元，本次总额79元。",
                          "citation_ids": ["c1", "c2"]}],
            "counterevidence": [],
            "citations": [
                {"id": "c1", "quote": "公司已派发2025年度中期现金红利每股0.21元（含税），2025年全年现金红利为每股1.00元（含税）。"},
                {"id": "c2", "quote": "本次利润分配以公司总股本100股为基数，每股派发现金红利0.79元（含税），共计派发现金红利79元（含税）。"},
            ],
            "metrics": [
                {"name": "中期每股派发金额", "value": 0.21, "unit": "元",
                 "period": "2025中期", "citation_id": "c1"},
                {"name": "本次每股派发金额", "value": 0.79, "unit": "元",
                 "period": "本次", "citation_id": "c2"},
                {"name": "公司总股本", "value": 100, "unit": "股",
                 "period": "2025年年度", "citation_id": "c2"},
                {"name": "2025年全年每股累计金额", "value": 1.00, "unit": "元",
                 "period": "2025年",
                 "computation": {"operation": "sum",
                                 "inputs": ["本次每股派发金额", "中期每股派发金额"]}},
                {"name": "本次现金红利总额", "value": 79, "unit": "元",
                 "period": "本次",
                 "computation": {"operation": "multiply",
                                 "inputs": ["公司总股本", "本次每股派发金额"]}},
            ],
        }
        detail = open_case(self.store, config=self.config(FakeClient([payload])),
                           symbol="600900", question="累计与总额",
                           filename="dividends.html", document=fixture)
        result = detail["versions"][0]["result"]
        metrics = {metric["name"]: metric for metric in result["metrics"]}
        self.assertEqual(metrics["2025年全年每股累计金额"]["value"], 1.0)
        self.assertEqual(metrics["2025年全年每股累计金额"]["status"], "已计算")
        self.assertEqual(metrics["2025年全年每股累计金额"]["receipt"]
                         ["computed_with"], "decimal")
        self.assertEqual(metrics["本次现金红利总额"]["value"], 79.0)
        self.assertEqual(metrics["本次现金红利总额"]["status"], "已计算")
        self.assertEqual(metrics["本次现金红利总额"]["receipt"]["result"]["unit"],
                         "元")
        self.assertIn("（出处：dividends.html 第1段、第2段）", result["analysis"][0])

    def test_mixed_pdf_surfaces_image_only_physical_page(self):
        if not _pypdf_available():
            self.skipTest("pypdf 6.21.4 is not installed in this interpreter")
        from pypdf import PdfReader, PdfWriter
        from pypdf.generic import DecodedStreamObject, NameObject

        reader = PdfReader(io.BytesIO(build_objstm_pdf()), strict=True)
        writer = PdfWriter()
        writer.add_page(reader.pages[0])
        scan = writer.add_blank_page(width=595, height=842)
        contents = DecodedStreamObject()
        contents.set_data(b"q 200 0 0 200 50 50 cm BI /W 1 /H 1 /BPC 8 "
                          b"/CS /G /F /AHx ID 00> EI Q")
        scan[NameObject("/Contents")] = writer._add_object(contents)
        writer.add_page(reader.pages[1])
        output = io.BytesIO()
        writer.write(output)
        mixed = output.getvalue()
        payload = {
            "analysis": [{"text": "Revenue is 12 yuan.", "citation_ids": ["p1"]},
                         {"text": "Cash dividend is 3 yuan.", "citation_ids": ["p3"]}],
            "counterevidence": [],
            "citations": [
                {"id": "p1", "quote": "Revenue is 12 yuan."},
                {"id": "p3", "quote": "Cash dividend is 3 yuan."},
            ],
            "metrics": [{"name": "dividend", "value": 3, "unit": "yuan",
                         "citation_id": "p3"}],
        }
        detail = open_case(self.store, config=self.config(FakeClient([payload])),
                           symbol="600900", question="混合扫描页",
                           filename="mixed.pdf", document=mixed)
        detail_document = detail["document"]
        self.assertEqual(detail_document["page_count"], 3)
        self.assertEqual(detail_document["segment_count"], 2)
        self.assertEqual(detail_document["unreadable_pages"], [2])
        self.assertEqual(detail_document["incomplete_pages"], [])
        result = detail["versions"][0]["result"]
        citations = {citation["id"]: citation for citation in result["citations"]}
        self.assertEqual(citations["p1"]["locator"]["number"], 1)
        self.assertEqual(citations["p3"]["locator"]["number"], 3)
        self.assertTrue(citations["p1"]["verified"])
        self.assertTrue(citations["p3"]["verified"])
        self.assertEqual(result["metrics"][0]["value"], 3.0)

    def test_object_stream_pdf_is_read_with_pypdf(self):
        if not _pypdf_available():
            self.skipTest("pypdf 6.21.4 is not installed in this interpreter")
        data = build_objstm_pdf()
        payload = {
            "analysis": [{"text": "Revenue is 12 yuan.", "citation_ids": ["p1"]},
                         {"text": "Cash dividend is 3 yuan.", "citation_ids": ["p2"]}],
            "counterevidence": [],
            "citations": [
                {"id": "p1", "quote": "Revenue is 12 yuan."},
                {"id": "p2", "quote": "Cash dividend is 3 yuan."},
            ],
            "metrics": [{"name": "dividend", "value": 3, "unit": "yuan",
                         "citation_id": "p2"}],
        }
        detail = open_case(self.store, config=self.config(FakeClient([payload])),
                           symbol="600900", question="逐页读取",
                           filename="object-stream.pdf", document=data)
        version = detail["versions"][0]
        self.assertEqual(version["status"], "succeeded", version["error"])
        result = version["result"]
        self.assertTrue(result["document"]["parser_version"].startswith("pypdf-"))
        citations = {citation["id"]: citation for citation in result["citations"]}
        self.assertEqual(citations["p1"]["locator"]["number"], 1)
        self.assertEqual(citations["p2"]["locator"]["number"], 2)
        self.assertTrue(citations["p1"]["verified"])
        self.assertIn("（出处：object-stream.pdf 第2页）", result["analysis"][1])
        self.assertEqual(result["metrics"][0]["value"], 3.0)

    def test_object_stream_pdf_without_pypdf_reports_dependency(self):
        data = build_objstm_pdf()
        with patch.dict(sys.modules, {"pypdf": None}):
            with self.assertRaises(PersonalResearchError) as caught:
                open_case(self.store, config=self.config(FakeClient([html_payload()])),
                          symbol="600900", question="逐页读取",
                          filename="object-stream.pdf", document=data)
        self.assertIn("pypdf", str(caught.exception))

    def test_cid_type0_pdf_is_parsed_with_physical_pages(self):
        cid_pdf = build_cid_pdf([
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
        detail = open_case(self.store, config=self.config(FakeClient([payload])),
                           symbol="600900", question="每股分红多少",
                           filename="cid-announcement.pdf", document=cid_pdf)
        version = detail["versions"][0]
        self.assertEqual(version["status"], "succeeded", version["error"])
        result = version["result"]
        self.assertEqual(result["document"]["parser_version"],
                         "personal-pdf-text-v1")
        citations = {citation["id"]: citation for citation in result["citations"]}
        self.assertTrue(citations["c1"]["verified"])
        self.assertEqual(citations["c1"]["locator"]["number"], 1)
        self.assertEqual(citations["c2"]["locator"]["number"], 2)
        self.assertIn("（出处：cid-announcement.pdf 第1页）", result["analysis"][0])
        self.assertEqual(result["metrics"][0]["value"], 0.79)

    def test_pdf_without_text_layer_is_rejected(self):
        scanned = (b"%PDF-1.7\n1 0 obj\n<</Type/XObject/Subtype/Image"
                   b"/Width 1/Height 1>>\nendobj\ntrailer\n<<>>")
        with self.assertRaises(PersonalResearchError) as caught:
            open_case(self.store, config=self.config(FakeClient([html_payload()])),
                      symbol="600900", question="扫描件",
                      filename="scanned.pdf", document=scanned)
        self.assertIn("OCR", str(caught.exception))

    @unittest.skipUnless(os.environ.get("PERSONAL_RESEARCH_REAL_PDF"),
                         "set PERSONAL_RESEARCH_REAL_PDF to the official annoucement")
    def test_real_cid_announcement_when_available(self):
        from stock_agent.personal_research import _parse_document

        data = Path(os.environ["PERSONAL_RESEARCH_REAL_PDF"]).read_bytes()
        self.assertEqual(
            hashlib.sha256(data).hexdigest(),
            "e313badb273b2e50b3a3c24d71103829d36e84b386b1dba8a504a57cd6e9830f")
        parsed = _parse_document(data)
        self.assertEqual(parsed["format"], "pdf")
        self.assertIn(parsed["parser_version"],
                      ("personal-pdf-text-v1", "pypdf-6.21.4"),
                      "装有 pypdf 时由它解析；无 pypdf 时退回内置 CID 层")
        self.assertEqual([segment["number"] for segment in parsed["segments"]],
                         [1, 2, 3, 4])
        page1 = parsed["segments"][0]["text"]
        page3 = parsed["segments"][2]["text"]
        self.assertIn("每股现金红利0.79元（含税）", page1)
        self.assertIn("税后每股实际派发现金红利为0.711元", page3)
        payload = {
            "analysis": [{"text": "每股派现 0.79 元", "citation_ids": ["c1"]},
                         {"text": "境外投资者税后 0.711 元", "citation_ids": ["c2"]}],
            "counterevidence": [{"text": "差异化分红送转：否", "citation_ids": ["c3"]}],
            "citations": [
                {"id": "c1", "quote": "A股每股现金红利0.79元（含税）"},
                {"id": "c2", "quote": "税后每股实际派发现金红利为0.711元"},
                {"id": "c3", "quote": "差异化分红送转： 否"},
            ],
            "metrics": [{"name": "每股现金红利", "value": 0.79, "unit": "元",
                         "period": "2025年年度", "citation_id": "c1"}],
        }
        detail = open_case(self.store, config=self.config(FakeClient([payload])),
                           symbol="600900", question="分红方案",
                           filename="600900-2026-027.PDF", document=data)
        version = detail["versions"][0]
        self.assertEqual(version["status"], "succeeded", version["error"])
        citations = {citation["id"]: citation
                     for citation in version["result"]["citations"]}
        self.assertEqual(citations["c1"]["locator"]["number"], 1)
        self.assertEqual(citations["c2"]["locator"]["number"], 3)
        self.assertTrue(citations["c3"]["verified"])
        # 同页多笔金额：给足本段原文时，本次/全年/总额都能按口径核对。
        page1 = parsed["segments"][0]["text"]
        positive_payload = {
            "analysis": [{"text": "本次每股0.79元，全年每股1.00元，"
                                  "本次现金红利总额19,329,891,995.64元。",
                          "citation_ids": ["c1"]}],
            "counterevidence": [],
            "citations": [{"id": "c1", "quote": page1}],
            "metrics": [
                {"name": "本次每股派发金额", "value": 0.79, "unit": "元",
                 "citation_id": "c1"},
                {"name": "2025年全年每股累计金额", "value": 1.00, "unit": "元",
                 "citation_id": "c1"},
                {"name": "本次现金红利总额", "value": 19329891995.64,
                 "unit": "元", "citation_id": "c1"},
            ],
        }
        positive = open_case(
            self.store, config=self.config(FakeClient([positive_payload])),
            symbol="600900", question="本次、全年与总额",
            filename="600900-2026-027-full.PDF", document=data)
        positive_result = positive["versions"][0]["result"]
        self.assertIn("（出处：600900-2026-027-full.PDF 第1页）",
                      positive_result["analysis"][0])
        positive_metrics = {metric["name"]: metric
                            for metric in positive_result["metrics"]}
        self.assertEqual(positive_metrics["2025年全年每股累计金额"]["value"], 1.0)
        self.assertTrue(positive_metrics["2025年全年每股累计金额"]["verified"])
        self.assertEqual(positive_metrics["本次现金红利总额"]["value"],
                         19329891995.64)
        self.assertTrue(positive_metrics["本次现金红利总额"]["verified"])
        # 适用主体：QFII 与沪股通各自的正例通过，跨主体引用与指标必须待核实。
        page3 = parsed["segments"][2]["text"]
        qfii_start = page3.index("（3）对于")
        connect_start = page3.index("（4）对于")
        gdr_start = page3.index("（5）对于")
        qfii_quote = page3[qfii_start:connect_start]
        qfii_quote = qfii_quote[:qfii_quote.index("0.711元") + len("0.711元")]
        connect_quote = page3[connect_start:gdr_start]
        connect_quote = connect_quote[:connect_quote.index("0.711元") + len("0.711元")]
        subject_payload = {
            "analysis": [
                {"text": "QFII股东税后每股现金红利为0.711元",
                 "citation_ids": ["qfii"]},
                {"text": "沪股通投资者税后每股现金红利为0.711元",
                 "citation_ids": ["connect"]},
                {"text": "沪股通投资者税后每股现金红利为0.711元",
                 "citation_ids": ["qfii"]},
            ],
            "counterevidence": [
                {"text": "境内个人投资者税后每股现金红利为0.711元",
                 "citation_ids": ["qfii"]},
            ],
            "citations": [{"id": "qfii", "quote": qfii_quote},
                          {"id": "connect", "quote": connect_quote}],
            "metrics": [
                {"name": name, "value": 0.711, "unit": "元", "citation_id": key}
                for name, key in (
                    ("QFII股东税后每股现金红利", "qfii"),
                    ("沪股通投资者税后每股现金红利", "connect"),
                    ("沪股通投资者税后每股现金红利", "qfii"),
                    ("境内个人投资者税后每股现金红利", "qfii"),
                )
            ],
        }
        subject_case = open_case(
            self.store, config=self.config(FakeClient([subject_payload])),
            symbol="600900", question="区分 QFII 与沪股通",
            filename="600900-2026-027-subject.PDF", document=data)
        subject_result = subject_case["versions"][0]["result"]
        self.assertTrue(subject_result["analysis"][0].endswith("（出处："
                        "600900-2026-027-subject.PDF 第3页）"))
        self.assertTrue(subject_result["analysis"][1].endswith("（出处："
                        "600900-2026-027-subject.PDF 第3页）"))
        self.assertTrue(subject_result["analysis"][2].endswith("【待核实】"))
        self.assertTrue(subject_result["counterevidence"][0].endswith("【待核实】"))
        subject_metrics = subject_result["metrics"]
        self.assertEqual(subject_metrics[0]["value"], 0.711)
        self.assertTrue(subject_metrics[0]["verified"])
        self.assertEqual(subject_metrics[1]["value"], 0.711)
        self.assertTrue(subject_metrics[1]["verified"])
        self.assertIsNone(subject_metrics[2]["value"])
        self.assertFalse(subject_metrics[2]["verified"])
        self.assertIsNone(subject_metrics[3]["value"])
        self.assertFalse(subject_metrics[3]["verified"])
        # 限定主体（QFII）的引文不能支持「所有股东」的泛化结论。
        contexts = ["QFII股东", "所有股东", "所有投资者", "股东"]
        scope_payload = {
            "analysis": [
                {"text": "{0}税后每股现金红利为0.711元".format(context),
                 "citation_ids": ["qfii"]}
                for context in contexts
            ],
            "counterevidence": [
                {"text": "{0}税后每股现金红利为0.711元".format(context),
                 "citation_ids": ["qfii"]}
                for context in contexts[2:]
            ],
            "citations": [{"id": "qfii", "quote": qfii_quote}],
            "metrics": [
                {"name": "{0}税后每股现金红利".format(context),
                 "value": 0.711, "unit": "元", "citation_id": "qfii"}
                for context in contexts
            ],
        }
        scope_case = open_case(
            self.store, config=self.config(FakeClient([scope_payload])),
            symbol="600900", question="股东范围",
            filename="600900-2026-027-scope.PDF", document=data)
        scope_result = scope_case["versions"][0]["result"]
        self.assertTrue(scope_result["analysis"][0].endswith(
            "（出处：600900-2026-027-scope.PDF 第3页）"))
        for item in scope_result["analysis"][1:]:
            self.assertTrue(item.endswith("【待核实】"), item)
        for item in scope_result["counterevidence"]:
            self.assertTrue(item.endswith("【待核实】"), item)
        self.assertEqual(scope_result["metrics"][0]["value"], 0.711)
        self.assertTrue(scope_result["metrics"][0]["verified"])
        for metric in scope_result["metrics"][1:]:
            self.assertIsNone(metric["value"], metric)
            self.assertFalse(metric["verified"], metric)
        # 只截取 QFII 小节的金额短句时，适用范围必须由引文在原文中的位置保留。
        short = "税后每股实际派发现金红利为0.711元"
        self.assertEqual(page3.count(short), 1)
        short_contexts = ["QFII股东", "股东", "所有投资者"]
        short_payload = {
            "analysis": [
                {"text": "{0}税后每股现金红利为0.711元".format(context),
                 "citation_ids": ["short"]}
                for context in short_contexts
            ],
            "counterevidence": [
                {"text": "{0}税后每股现金红利为0.711元".format(context),
                 "citation_ids": ["short"]}
                for context in short_contexts[1:]
            ],
            "citations": [{"id": "short", "quote": short}],
            "metrics": [
                {"name": "{0}税后每股现金红利".format(context),
                 "value": 0.711, "unit": "元", "citation_id": "short"}
                for context in short_contexts
            ],
        }
        short_case = open_case(
            self.store, config=self.config(FakeClient([short_payload])),
            symbol="600900", question="短引文的适用股东",
            filename="600900-2026-027-short.PDF", document=data)
        short_result = short_case["versions"][0]["result"]
        self.assertTrue(short_result["analysis"][0].endswith(
            "（出处：600900-2026-027-short.PDF 第3页）"))
        for item in short_result["analysis"][1:]:
            self.assertTrue(item.endswith("【待核实】"), item)
        for item in short_result["counterevidence"]:
            self.assertTrue(item.endswith("【待核实】"), item)
        self.assertEqual(short_result["metrics"][0]["value"], 0.711)
        self.assertTrue(short_result["metrics"][0]["verified"])
        for metric in short_result["metrics"][1:]:
            self.assertIsNone(metric["value"], metric)
            self.assertFalse(metric["verified"], metric)
        # 第 2 页的自然人股东小节在页末续到第 3 页；第 3 页的 10% 税负
        # 必须继承该小节主体，跨主体的泛化结论与指标不能认证。
        page2 = parsed["segments"][1]["text"]
        self.assertIn("（2）对于持有本公司股票的自然人股东和证券投资基金", page2)
        self.assertIn("持股期限在1个月以上至1年（含1年）的", page2)
        self.assertEqual(page3.count("实际税负为10%"), 1)
        self.assertLess(page3.index("实际税负为10%"), page3.index("（3）对于"))
        cross_payload = {
            "analysis": [{"text": "所有投资者实际税负为10%",
                          "citation_ids": ["scope"]}],
            "counterevidence": [{"text": "实际税负为10%",
                                 "citation_ids": ["scope"]}],
            "citations": [{"id": "scope", "quote": "实际税负为10%"}],
            "metrics": [
                {"name": "所有投资者实际税负", "value": 10, "unit": "%",
                 "citation_id": "scope"},
                {"name": "实际税负", "value": 10, "unit": "%",
                 "quote": "实际税负为10%"},
            ],
        }
        cross_case = open_case(
            self.store, config=self.config(FakeClient([cross_payload])),
            symbol="600900", question="跨页税负",
            filename="600900-2026-027-cross.PDF", document=data)
        cross_result = cross_case["versions"][0]["result"]
        cross_citation = cross_result["citations"][0]
        self.assertEqual(cross_citation["locator"]["number"], 3)
        self.assertEqual(cross_citation["applicability_subject"],
                         "domestic_individual")
        self.assertTrue(cross_result["analysis"][0].endswith("【待核实】"))
        self.assertTrue(cross_result["counterevidence"][0].endswith("【待核实】"))
        for metric in cross_result["metrics"]:
            self.assertIsNone(metric["value"], metric)
            self.assertFalse(metric["verified"], metric)
        # 同一条 10% 事实：带足持股期限条件的正例通过，缺条件仍是待核实。
        condition_payload = {
            "analysis": [
                {"text": "持股期限在1个月以上至1年（含1年）的境内个人投资者"
                         "实际税负为10%", "citation_ids": ["scope"]},
                {"text": "境内个人投资者实际税负为10%",
                 "citation_ids": ["scope"]},
                {"text": "仅持股期限在1个月以上至1年（不含1年）的境内个人"
                         "投资者实际税负为10%", "citation_ids": ["scope"]},
                {"text": "不满足持股期限在1个月以上至1年（含1年）条件的"
                         "境内个人投资者实际税负为10%", "citation_ids": ["scope"]},
            ],
            "counterevidence": [
                {"text": "境内个人投资者实际税负为10%",
                 "citation_ids": ["scope"]},
                {"text": "仅持股期限在1个月以上至1年（不含1年）的境内个人"
                         "投资者实际税负为10%", "citation_ids": ["scope"]},
                {"text": "不满足持股期限在1个月以上至1年（含1年）条件的"
                         "境内个人投资者实际税负为10%", "citation_ids": ["scope"]},
            ],
            "citations": [{"id": "scope", "quote": "实际税负为10%"}],
            "metrics": [
                {"name": "持股期限在1个月以上至1年（含1年）的境内个人"
                         "投资者实际税负", "value": 10, "unit": "%",
                 "citation_id": "scope"},
                {"name": "境内个人投资者实际税负", "value": 10, "unit": "%",
                 "citation_id": "scope"},
                {"name": "仅持股期限在1个月以上至1年（不含1年）的境内个人"
                         "投资者实际税负", "value": 10, "unit": "%",
                 "citation_id": "scope"},
                {"name": "不满足持股期限在1个月以上至1年（含1年）条件的境内"
                         "个人投资者实际税负", "value": 10, "unit": "%",
                 "quote": "实际税负为10%"},
            ],
        }
        condition_case = open_case(
            self.store, config=self.config(FakeClient([condition_payload])),
            symbol="600900", question="持股期限条件",
            filename="600900-2026-027-condition.PDF", document=data)
        condition_result = condition_case["versions"][0]["result"]
        self.assertTrue(condition_result["analysis"][0].endswith(
            "（出处：600900-2026-027-condition.PDF 第3页）"))
        for item in condition_result["analysis"][1:]:
            self.assertTrue(item.endswith("【待核实】"), item)
        for item in condition_result["counterevidence"]:
            self.assertTrue(item.endswith("【待核实】"), item)
        self.assertEqual(condition_result["metrics"][0]["value"], 10.0)
        self.assertTrue(condition_result["metrics"][0]["verified"])
        for metric in condition_result["metrics"][1:]:
            self.assertIsNone(metric["value"], metric)
            self.assertFalse(metric["verified"], metric)
        # 谓词层否定：条件前缀精确但谓语否定/排除时不得认证。
        predicate_negative = ("持股期限在1个月以上至1年（含1年）的境内个人"
                              "投资者不适用该10%税率")
        predicate_positive = ("持股期限在1个月以上至1年（含1年）的境内个人"
                              "投资者实际税负")
        predicate_variants = [
            predicate_negative,
            "持股期限在1个月以上至1年（含1年）的境内个人投资者实际税负并非10%",
            "持股期限在1个月以上至1年（含1年）的境内个人投资者实际税负不是10%",
            "持股期限在1个月以上至1年（含1年）的境内个人投资者无需按10%缴税",
        ]
        predicate_payload = {
            "analysis": [
                {"text": predicate_negative, "citation_ids": ["scope"]},
                {"text": predicate_positive + "为10%",
                 "citation_ids": ["scope"]},
            ],
            "counterevidence": [
                {"text": predicate_negative, "citation_ids": ["scope"]},
            ],
            "citations": [{"id": "scope", "quote": "实际税负为10%"}],
            "metrics": [
                {"name": predicate_variants[0], "value": 10, "unit": "%",
                 "citation_id": "scope"},
                {"name": predicate_variants[1], "value": 10, "unit": "%",
                 "quote": "实际税负为10%"},
                {"name": predicate_variants[2], "value": 10, "unit": "%",
                 "quote": "实际税负为10%"},
                {"name": predicate_variants[3], "value": 10, "unit": "%",
                 "quote": "实际税负为10%"},
                {"name": predicate_positive, "value": 10, "unit": "%",
                 "citation_id": "scope"},
            ],
        }
        predicate_case = open_case(
            self.store, config=self.config(FakeClient([predicate_payload])),
            symbol="600900", question="谓词否定",
            filename="600900-2026-027-predicate.PDF", document=data)
        predicate_result = predicate_case["versions"][0]["result"]
        self.assertTrue(predicate_result["analysis"][0].endswith("【待核实】"))
        self.assertTrue(predicate_result["analysis"][1].endswith(
            "（出处：600900-2026-027-predicate.PDF 第3页）"))
        self.assertTrue(predicate_result["counterevidence"][0].endswith(
            "【待核实】"))
        for metric in predicate_result["metrics"][:4]:
            self.assertIsNone(metric["value"], metric)
            self.assertFalse(metric["verified"], metric)
        self.assertEqual(predicate_result["metrics"][4]["value"], 10.0)
        self.assertTrue(predicate_result["metrics"][4]["verified"])
        # 扫描页隔断第 2→3 页续段时，适用范围不再可靠：保留物理页与提示，
        # 但引用按证据不足处理。
        if _pypdf_available():
            from pypdf import PdfReader, PdfWriter
            from pypdf.generic import DecodedStreamObject, NameObject

            reader = PdfReader(io.BytesIO(data), strict=True)
            writer = PdfWriter()
            for index in range(2):
                writer.add_page(reader.pages[index])
            scan = writer.add_blank_page(width=595, height=842)
            contents = DecodedStreamObject()
            contents.set_data(b"q 200 0 0 200 50 50 cm BI /W 1 /H 1 /BPC 8 "
                              b"/CS /G /F /AHx ID 00> EI Q")
            scan[NameObject("/Contents")] = writer._add_object(contents)
            for index in range(2, len(reader.pages)):
                writer.add_page(reader.pages[index])
            output = io.BytesIO()
            writer.write(output)
            interrupted = output.getvalue()
            interrupted_case = open_case(
                self.store, config=self.config(FakeClient([cross_payload])),
                symbol="600900", question="扫描页隔断",
                filename="inserted-scan.pdf", document=interrupted)
            interrupted_document = interrupted_case["document"]
            self.assertEqual(interrupted_document["unreadable_pages"], [3])
            interrupted_result = interrupted_case["versions"][0]["result"]
            interrupted_citation = interrupted_result["citations"][0]
            self.assertEqual(interrupted_citation["locator"]["number"], 4)
            self.assertEqual(interrupted_citation["applicability_subject"],
                             "unknown")
            self.assertTrue(interrupted_result["analysis"][0].endswith("【待核实】"))
            self.assertTrue(interrupted_result["counterevidence"][0].endswith(
                "【待核实】"))
            for metric in interrupted_result["metrics"]:
                self.assertIsNone(metric["value"], metric)
                self.assertFalse(metric["verified"], metric)

    def test_quota_rejects_second_call_and_client_is_called_once(self):
        client = FakeClient([html_payload()])
        config = self.config(client, limit=1)
        detail = open_case(self.store, config=config, symbol="600000",
                           question="首问", filename="announcement.html",
                           document=HTML_FIXTURE.encode("utf-8"))
        self.assertEqual(detail["versions"][0]["status"], "succeeded")
        follow = follow_up(self.store, config=config, case_id=detail["case_id"],
                           question="第二步追问")
        failed = follow["versions"][-1]
        self.assertEqual(failed["status"], "failed")
        self.assertIn("额度已用完", failed["error"])
        self.assertEqual(len(client.requests), 1, "超额后不得再调用客户端")
        self.assertEqual(failed["model_call"]["called"], False)
        attempts = [event for event in self.store.events(limit=1000)
                    if event["event_type"] == "research_attempt_started"]
        self.assertEqual(len(attempts), 1)
        # 换一个案件也共享同一每日计数
        second = open_case(self.store, config=config, symbol="000001",
                           question="另一个案件", filename="announcement.html",
                           document=HTML_FIXTURE.encode("utf-8"))
        self.assertEqual(second["versions"][0]["status"], "failed")
        self.assertEqual(len(client.requests), 1)

    def test_zero_daily_limit_is_rejected(self):
        client = FakeClient([html_payload()])
        with self.assertRaises(PersonalResearchError) as caught:
            open_case(self.store, config=self.config(client, limit=0),
                      symbol="600000", question="首问",
                      filename="announcement.html",
                      document=HTML_FIXTURE.encode("utf-8"))
        self.assertIn("daily_model_call_limit", str(caught.exception))
        self.assertEqual(self.store.list_tasks(), [])

    def test_timeout_is_readable_and_secret_free(self):
        client = FakeClient([TimeoutError("timed out")])
        detail = open_case(self.store, config=self.config(client, timeout=5),
                           symbol="600000", question="首问",
                           filename="announcement.html",
                           document=HTML_FIXTURE.encode("utf-8"))
        version = detail["versions"][0]
        self.assertEqual(version["status"], "failed")
        self.assertIn("超时", version["error"])
        self.assertEqual(version["model_call"]["called"], True)
        blob = json.dumps(detail, ensure_ascii=False)
        self.assertNotIn(SECRET, blob)
        self.assertNotIn("Bearer", blob)

    def test_wrong_amount_and_audit_polarity_are_marked_pending(self):
        """结论引用真实片段，但金额/限定语不被该片段支持时必须标「待核实」。"""
        fixture = """<!doctype html><html><body>
<p>本期营业收入12亿元。</p>
<p>数据未经审计。</p>
<p>公告日期为2026年。</p>
</body></html>""".encode("utf-8")
        payload = {
            "analysis": [
                {"text": "本期营业收入90亿元", "citation_ids": ["c1"]},
                {"text": "本期营业收入12亿元", "citation_ids": ["c1"]},
                {"text": "数据已经审计", "citation_ids": ["c2"]},
                {"text": "数据未经审计", "citation_ids": ["c2"]},
                {"text": "净利润为1亿元", "citation_ids": ["c3"]},
            ],
            "counterevidence": [
                {"text": "公告显示已经审计", "citation_ids": ["c2"]},
                {"text": "数据未经审计，存在不确定性", "citation_ids": ["c2"]},
            ],
            "citations": [
                {"id": "c1", "quote": "本期营业收入12亿元"},
                {"id": "c2", "quote": "数据未经审计"},
                {"id": "c3", "quote": "公告日期为2026年"},
            ],
            "metrics": [
                {"name": "净利润", "value": 2026.0, "unit": "亿元",
                 "citation_id": "c3"},
                {"name": "营业收入", "value": 12.0, "unit": "亿元",
                 "citation_id": "c1"},
            ],
        }
        detail = open_case(self.store, config=self.config(FakeClient([payload])),
                           symbol="600900", question="核对金额与审计状态",
                           filename="probe.html", document=fixture)
        result = detail["versions"][0]["result"]
        self.assertTrue(result["analysis"][0].endswith("【待核实】"),
                        "90 亿元不在引用原文里，不能背书")
        self.assertIn("（出处：probe.html 第1段）", result["analysis"][1])
        self.assertTrue(result["analysis"][2].endswith("【待核实】"),
                        "「已经审计」与「未经审计」方向相反")
        self.assertIn("（出处：probe.html 第2段）", result["analysis"][3])
        self.assertTrue(result["analysis"][4].endswith("【待核实】"),
                        "日期引用不能支持净利润")
        self.assertTrue(result["counterevidence"][0].endswith("【待核实】"))
        self.assertIn("（出处：probe.html 第2段）", result["counterevidence"][1])
        metrics = {metric["name"]: metric for metric in result["metrics"]}
        self.assertIsNone(metrics["净利润"]["value"])
        self.assertEqual(metrics["净利润"]["status"], "待核实")
        self.assertEqual(metrics["营业收入"]["value"], 12.0)
        self.assertTrue(metrics["营业收入"]["verified"])
        self.assertGreater(result["pending_verification_count"], 0)

    def test_unverified_quote_and_missing_metric_are_marked(self):
        payload = html_payload(
            analysis=("这是一条没有出处的结论",),
            counterevidence=("模型编造的反证",),
            quotes={"c1": "这句话在原文中根本不存在，完全由模型虚构。",
                    "c2": "另一个不存在的引用。",
                    "c3": "第三个不存在的引用。"},
            metrics=[{"name": "营业收入", "value": 999.9, "unit": "亿元",
                      "period": "2025", "citation_id": "c1"}])
        client = FakeClient([payload])
        detail = open_case(self.store, config=self.config(client), symbol="600000",
                           question="首问", filename="announcement.html",
                           document=HTML_FIXTURE.encode("utf-8"))
        result = detail["versions"][0]["result"]
        self.assertEqual(detail["versions"][0]["status"], "succeeded")
        self.assertTrue(result["analysis"][0].endswith("【待核实】"))
        self.assertTrue(all(not citation["verified"]
                            for citation in result["citations"]))
        self.assertEqual(result["metrics"][0]["value"], None,
                         "无法核实的数值必须保持 null")
        self.assertEqual(result["metrics"][0]["status"], "待核实")
        self.assertGreater(result["pending_verification_count"], 0)

    def test_metric_claim_mismatch_stays_null(self):
        payload = html_payload(
            quotes={"c1": "2025 年前三季度实现营业收入 120.5 亿元，",
                    "c2": "2025 年前三季度归属于上市公司股东的净利润预计为 15.3 亿元",
                    "c3": "风险提示：上述数据为初步测算，未经审计。"},
            metrics=[
                {"name": "营业收入", "value": 999.9, "unit": "亿元",
                 "period": "2025前三季度", "citation_id": "c1"}])
        client = FakeClient([payload])
        detail = open_case(self.store, config=self.config(client), symbol="600000",
                           question="首问", filename="announcement.html",
                           document=HTML_FIXTURE.encode("utf-8"))
        metric = detail["versions"][0]["result"]["metrics"][0]
        self.assertIsNone(metric["value"])
        self.assertFalse(metric["verified"])
        self.assertIn("不一致", metric["note"])

    def test_derived_metric_is_recomputed_by_python(self):
        payload = html_payload(
            analysis=("收入同比增长约 20.5%",),
            counterevidence=("仅比较两个期间",),
            quotes={"c1": "2025 年前三季度营业收入为 120.5 亿元。",
                    "c2": "2024 年前三季度营业收入为 100 亿元。",
                    "c3": "2025 年前三季度营业收入为 120.5 亿元。"},
            metrics=[
                {"name": "营业收入_2025", "value": 120.5, "unit": "亿元",
                 "period": "2025前三季度", "citation_id": "c1"},
                {"name": "营业收入_2024", "value": 100, "unit": "亿元",
                 "period": "2024前三季度", "citation_id": "c2"},
                {"name": "营业收入同比", "value": 0.3, "unit": "growth_factor",
                 "period": "2025前三季度",
                 "computation": {"operation": "yoy_growth",
                                 "inputs": ["营业收入_2025", "营业收入_2024"]}},
            ])
        client = FakeClient([payload])
        detail = open_case(self.store, config=self.config(client), symbol="600000",
                           question="收入同比是多少", filename="announcement.html",
                           document=HTML_WITH_PRIOR_YEAR.encode("utf-8"))
        result = detail["versions"][0]["result"]
        derived = [metric for metric in result["metrics"]
                   if metric["name"] == "营业收入同比"][0]
        self.assertEqual(derived["status"], "已计算")
        self.assertAlmostEqual(derived["value"], 0.205, places=6)
        self.assertEqual(derived["receipt"]["computed_with"], "decimal")
        self.assertFalse(derived["model_claim_verified"],
                         "模型声明 0.3 与 Python 计算的 0.205 不一致必须记录")
        self.assertIn("不一致", derived["note"])

    def test_ratio_claim_is_verified_through_facts_service(self):
        payload = html_payload(
            analysis=("净利率约 12.7%",),
            metrics=[
                {"name": "营业收入", "value": 120.5, "unit": "亿元",
                 "period": "2025前三季度", "citation_id": "c1"},
                {"name": "净利润", "value": 15.3, "unit": "亿元",
                 "period": "2025前三季度", "citation_id": "c2"},
                {"name": "净利率", "value": 0.126971, "unit": "ratio",
                 "period": "2025前三季度",
                 "computation": {"operation": "ratio",
                                 "inputs": ["净利润", "营业收入"]}},
            ])
        client = FakeClient([payload])
        detail = open_case(self.store, config=self.config(client), symbol="600000",
                           question="净利率", filename="announcement.html",
                           document=HTML_FIXTURE.encode("utf-8"))
        derived = [metric for metric in detail["versions"][0]["result"]["metrics"]
                   if metric["name"] == "净利率"][0]
        self.assertEqual(derived["status"], "已计算")
        self.assertTrue(derived["model_claim_verified"],
                        "facts_service 应确认模型声明与 Decimal 回执一致")
        self.assertEqual(derived["receipt"]["result"]["decimal_text"], "0.126971")
        self.assertFalse(derived["receipt"]["allow_mixed_periods"])

    def test_invalid_model_json_marks_version_failed(self):
        client = FakeClient(["这不是 JSON"])
        detail = open_case(self.store, config=self.config(client), symbol="600000",
                           question="首问", filename="announcement.html",
                           document=HTML_FIXTURE.encode("utf-8"))
        version = detail["versions"][0]
        self.assertEqual(version["status"], "failed")
        self.assertIn("模型输出", version["error"])
        self.assertIsNone(version["result"])

    def test_unconfigured_model_does_not_call_or_consume_budget(self):
        config = {"llm_agent": {"enabled": False},
                  "personal_research": {"daily_model_call_limit": 5,
                                        "model_timeout_seconds": 5}}
        detail = open_case(self.store, config=config, symbol="600000",
                           question="首问", filename="announcement.html",
                           document=HTML_FIXTURE.encode("utf-8"))
        version = detail["versions"][0]
        self.assertEqual(version["status"], "failed")
        self.assertIn("未配置模型", version["error"])
        attempts = [event for event in self.store.events(limit=1000)
                    if event["event_type"] == "research_attempt_started"]
        self.assertEqual(attempts, [])

    def test_follow_up_validates_case_and_parent(self):
        client = FakeClient([html_payload()])
        config = self.config(client)
        with self.assertRaises(PersonalResearchError):
            follow_up(self.store, config=config, case_id="task_missing",
                      question="追问")
        detail = open_case(self.store, config=config, symbol="600000",
                           question="首问", filename="announcement.html",
                           document=HTML_FIXTURE.encode("utf-8"))
        with self.assertRaises(PersonalResearchError) as caught:
            follow_up(self.store, config=config, case_id=detail["case_id"],
                      question="追问", parent_task_id="task_not_in_case")
        self.assertIn("parent_task_id", str(caught.exception))

    def test_default_finite_limits_are_documented_values(self):
        from stock_agent.personal_research import (
            DEFAULT_DAILY_MODEL_CALL_LIMIT, DEFAULT_MODEL_TIMEOUT_SECONDS)
        self.assertEqual(DEFAULT_DAILY_MODEL_CALL_LIMIT, 20)
        self.assertEqual(DEFAULT_MODEL_TIMEOUT_SECONDS, 90)


class _CaptureHandler(BaseHTTPRequestHandler):
    records = []
    response_payload = {}
    delay_seconds = 0.0

    def do_POST(self):  # noqa: N802 - http.server 约定
        length = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(length)
        _CaptureHandler.records.append({
            "path": self.path,
            "headers": {key.lower(): value for key, value in self.headers.items()},
            "body": body,
        })
        if _CaptureHandler.delay_seconds:
            time.sleep(_CaptureHandler.delay_seconds)
        content = json.dumps(_CaptureHandler.response_payload, ensure_ascii=False)
        try:
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(content.encode("utf-8"))))
            self.end_headers()
            self.wfile.write(content.encode("utf-8"))
        except (BrokenPipeError, ConnectionResetError):
            pass

    def log_message(self, format, *args):  # noqa: A003 - 静默测试服务
        pass


class RealClientBoundaryTests(unittest.TestCase):
    """隔离的本地 HTTP 端点验证真实 OpenAI-compatible 客户端请求边界。"""

    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.store = TaskStore(self.root / "tasks.sqlite3")
        self.addCleanup(self.store.close)
        env_patch = patch.dict(os.environ, {"LLM_API_KEY": SECRET}, clear=False)
        env_patch.start()
        self.addCleanup(env_patch.stop)
        _CaptureHandler.records = []
        _CaptureHandler.response_payload = {
            "id": "local-request-1",
            "model": "local-test-model",
            "choices": [{
                "message": {"content": json.dumps(html_payload(), ensure_ascii=False)},
                "finish_reason": "stop",
            }],
            "usage": {"prompt_tokens": 100, "completion_tokens": 50},
        }
        _CaptureHandler.delay_seconds = 0.0
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), _CaptureHandler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.addCleanup(self.stop_server)
        self.base_url = "http://127.0.0.1:{0}".format(self.server.server_address[1])

    def stop_server(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=5)

    def config(self, *, timeout=5, reasoning_effort=None):
        llm = {"enabled": True, "base_url": self.base_url,
               "model": "local-test-model"}
        if reasoning_effort is not None:
            llm["reasoning_effort"] = reasoning_effort
        return {"llm_agent": llm,
                "personal_research": {"daily_model_call_limit": 3,
                                      "model_timeout_seconds": timeout}}

    def test_real_client_request_shape_and_no_secret_in_detail(self):
        detail = open_case(self.store,
                           config=self.config(reasoning_effort="none"),
                           symbol="600000",
                           question="首问", filename="announcement.html",
                           document=HTML_FIXTURE.encode("utf-8"))
        self.assertEqual(detail["versions"][0]["status"], "succeeded")
        self.assertEqual(len(_CaptureHandler.records), 1)
        record = _CaptureHandler.records[0]
        self.assertEqual(record["path"], "/chat/completions")
        self.assertEqual(record["headers"]["authorization"], "Bearer " + SECRET)
        request_body = json.loads(record["body"].decode("utf-8"))
        self.assertEqual(request_body["model"], "local-test-model")
        self.assertEqual(request_body["response_format"], {"type": "json_object"})
        self.assertEqual(request_body["reasoning_effort"], "none")
        self.assertEqual(request_body["messages"][0]["role"], "system")
        self.assertEqual(request_body["messages"][1]["role"], "user")
        self.assertIn("120.5", request_body["messages"][1]["content"])
        model_call = detail["versions"][0]["model_call"]
        self.assertEqual(model_call["model"], "local-test-model")
        self.assertEqual(model_call["usage"]["prompt_tokens"], 100)
        blob = json.dumps(detail, ensure_ascii=False)
        self.assertNotIn(SECRET, blob)
        self.assertNotIn("Bearer", blob)

    def test_reasoning_effort_is_omitted_when_not_configured(self):
        detail = open_case(self.store, config=self.config(), symbol="600000",
                           question="首问", filename="announcement.html",
                           document=HTML_FIXTURE.encode("utf-8"))
        self.assertEqual(detail["versions"][0]["status"], "succeeded")
        request_body = json.loads(_CaptureHandler.records[0]["body"].decode("utf-8"))
        self.assertNotIn("reasoning_effort", request_body)

    def test_real_client_timeout_is_readable_and_secret_free(self):
        _CaptureHandler.delay_seconds = 2.5
        detail = open_case(self.store, config=self.config(timeout=1),
                           symbol="600000", question="首问",
                           filename="announcement.html",
                           document=HTML_FIXTURE.encode("utf-8"))
        version = detail["versions"][0]
        self.assertEqual(version["status"], "failed")
        self.assertIn("超时", version["error"])
        blob = json.dumps(detail, ensure_ascii=False)
        self.assertNotIn(SECRET, blob)
        self.assertNotIn("Bearer", blob)


if __name__ == "__main__":
    unittest.main()
