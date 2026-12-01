"""Stage-1 personal page: HTTP surface, upload validation and error projection.

All research calls go through ``tests/personal_page_fixture.StubPersonalResearch``,
which has the same four-function signature as the shared boundary. No model
request and no document parsing happens here.
"""

from __future__ import annotations

import http.client
import json
import sys
import tempfile
import threading
import unittest
from pathlib import Path

from stock_agent.task_board import create_task_board_server
from stock_agent.task_runtime import TaskStore

sys.path.insert(0, str(Path(__file__).resolve().parent))
from personal_page_fixture import StubPersonalResearch

BOUNDARY = "----personal-page-test-boundary"


def _multipart(fields, *, filename=None, content=b"", field_name="file",
               content_type="text/html") -> bytes:
    chunks = []
    for key, value in fields.items():
        chunks.append(("--{0}\r\n".format(BOUNDARY)).encode("ascii"))
        chunks.append(
            'Content-Disposition: form-data; name="{0}"\r\n\r\n'.format(key).encode("utf-8")
        )
        chunks.append(str(value).encode("utf-8") + b"\r\n")
    if filename is not None:
        chunks.append(("--{0}\r\n".format(BOUNDARY)).encode("ascii"))
        chunks.append(
            'Content-Disposition: form-data; name="{0}"; filename="{1}"\r\n'.format(
                field_name, filename
            ).encode("utf-8")
        )
        chunks.append(("Content-Type: {0}\r\n\r\n".format(content_type)).encode("ascii"))
        chunks.append(content + b"\r\n")
    chunks.append(("--{0}--\r\n".format(BOUNDARY)).encode("ascii"))
    return b"".join(chunks)


HTML_DOCUMENT = (
    "<html><body><p>2026 年半年度报告：营业收入同比增长 12.3%。</p></body></html>"
).encode("utf-8")


class PersonalPageTestBase(unittest.TestCase):
    config = {
        "personal_page": {"enabled": True},
        "personal_research": {
            "daily_model_call_limit": 7,
            "model_timeout_seconds": 45,
        },
        "llm_agent": {"api_key": "sk-test-must-not-leak"},
    }

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.store = TaskStore(self.root / "tasks.sqlite3")
        self.addCleanup(self.store.close)
        self.documents_dir = self.root / "documents"
        self.stub = StubPersonalResearch(document_dir=self.documents_dir)
        self.server, self.port = self._serve(self.config, self.stub)

    def _serve(self, config, stub, store=None):
        server = create_task_board_server(
            store or self.store,
            host="127.0.0.1",
            port=0,
            config=config,
            personal_research_module=stub,
        )
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()

        def stop():
            server.shutdown()
            server.server_close()

        self.addCleanup(stop)
        return server, server.server_address[1]

    def _request(self, method, path, body=None, *, headers=None, csrf=False):
        connection = http.client.HTTPConnection("127.0.0.1", self.port, timeout=20)
        try:
            request_headers = {"Host": "127.0.0.1:{0}".format(self.port)}
            if headers:
                request_headers.update(headers)
            if csrf:
                request_headers["X-Task-Board-CSRF"] = str(self.server.csrf_token)
            payload = body
            if isinstance(body, (dict, list)):
                payload = json.dumps(body)
                request_headers.setdefault("Content-Type", "application/json")
            connection.request(method, path, payload, request_headers)
            response = connection.getresponse()
            raw = response.read()
            return response.status, dict(response.getheaders()), raw
        finally:
            connection.close()

    def _json(self, method, path, body=None, *, headers=None, csrf=False):
        status, response_headers, raw = self._request(
            method, path, body, headers=headers, csrf=csrf
        )
        try:
            parsed = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            parsed = {"raw": raw.decode("utf-8", "replace")}
        return status, response_headers, parsed

    def _create(self, *, symbol="600519", question="这份公告对经营和现金流意味着什么？",
                filename="公告 2026.html", content=HTML_DOCUMENT,
                content_type="text/html", csrf=False):
        body = _multipart(
            {"symbol": symbol, "question": question},
            filename=filename,
            content=content,
            content_type=content_type,
        )
        return self._json(
            "POST",
            "/api/v1/personal/cases",
            body,
            headers={"Content-Type": "multipart/form-data; boundary={0}".format(BOUNDARY)},
            csrf=csrf,
        )


class PersonalModeRoutingTests(PersonalPageTestBase):
    def test_mode_off_keeps_classic_board_and_hides_personal_routes(self):
        store = TaskStore(self.root / "off.sqlite3")
        self.addCleanup(store.close)
        stub = StubPersonalResearch()
        _server, port = self._serve({}, stub, store=store)
        connection = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
        try:
            connection.request("GET", "/")
            response = connection.getresponse()
            page = response.read().decode("utf-8")
            self.assertEqual(response.status, 200)
            self.assertIn("Research Task Board", page)
            connection.request("GET", "/personal")
            self.assertEqual(connection.getresponse().status, 404)
            connection.request("GET", "/api/v1/personal/cases")
            self.assertEqual(connection.getresponse().status, 404)
            connection.request("GET", "/api/v1/tasks")
            self.assertEqual(connection.getresponse().status, 200)
        finally:
            connection.close()

    def test_mode_on_root_is_personal_and_board_alias_is_preserved(self):
        status, headers, raw = self._request("GET", "/")
        page = raw.decode("utf-8")
        self.assertEqual(status, 200)
        self.assertIn("个人研究", page)
        self.assertIn("新建研究", page)
        self.assertIn("研究历史", page)
        self.assertIn("content-security-policy", {key.lower() for key in headers})
        self.assertEqual(headers.get("X-Content-Type-Options"), "nosniff")
        status, _headers, raw = self._request("GET", "/board")
        self.assertEqual(status, 200)
        self.assertIn("Research Task Board", raw.decode("utf-8"))
        status, _headers, snapshot = self._json("GET", "/api/v1/tasks")
        self.assertEqual(status, 200)
        self.assertIn("tasks", snapshot)
        status, _headers, health = self._json("GET", "/health")
        self.assertEqual(status, 200)
        self.assertEqual(health.get("board_version"), "1.0")

    def test_personal_paths_skip_origin_check_but_classic_routes_keep_it(self):
        body = _multipart(
            {"symbol": "600519", "question": "来源检查"},
            filename="公告.html",
            content=HTML_DOCUMENT,
        )
        status, _headers, created = self._json(
            "POST",
            "/api/v1/personal/cases",
            body,
            headers={
                "Content-Type": "multipart/form-data; boundary={0}".format(BOUNDARY),
                "Origin": "http://evil.example",
            },
        )
        self.assertEqual(status, 200, created)
        case_id = created["case"]["case_id"]
        status, _headers, _payload = self._request(
            "GET",
            "/api/v1/personal/cases/{0}".format(case_id),
            headers={"Origin": "http://evil.example"},
        )
        self.assertEqual(status, 200)
        status, _headers, _raw = self._request(
            "GET", "/", headers={"Origin": "http://evil.example"}
        )
        self.assertEqual(status, 200)
        # The classic board and existing write routes keep the Origin check.
        status, _headers, _raw = self._request(
            "GET", "/board", headers={"Origin": "http://evil.example"}
        )
        self.assertEqual(status, 403)
        status, _headers, _payload = self._json(
            "POST",
            "/api/v1/human-responses",
            {"task_id": "missing", "decision": "acknowledge",
             "actor": "a", "expected_version": 1},
            headers={"Origin": "http://evil.example"},
            csrf=True,
        )
        self.assertEqual(status, 403)

    def test_limits_are_rendered_without_credentials(self):
        status, _headers, raw = self._request("GET", "/")
        page = raw.decode("utf-8")
        self.assertEqual(status, 200)
        self.assertIn('"daily_limit": 7', page)
        self.assertIn('"timeout_seconds": 45', page)
        self.assertNotIn("sk-test-must-not-leak", page)
        status, _headers, listing = self._json("GET", "/api/v1/personal/cases")
        self.assertEqual(status, 200)
        self.assertEqual(listing["limits"]["daily_limit"], 7)
        self.assertNotIn("sk-test-must-not-leak", json.dumps(listing, ensure_ascii=False))


class PersonalCaseHttpTests(PersonalPageTestBase):
    def test_first_question_upload_with_chinese_filename(self):
        status, _headers, payload = self._create()
        self.assertEqual(status, 200, payload)
        self.assertEqual(payload["status"], "ok")
        case = payload["case"]
        self.assertEqual(case["symbol"], "600519")
        self.assertEqual(len(case["versions"]), 1)
        version = case["versions"][0]
        self.assertEqual(version["status"], "succeeded")
        self.assertEqual(version["parent_task_id"], "")
        self.assertEqual(version["document_name"], "公告 2026.html")
        result = version["result"]
        self.assertIn("analysis", result)
        self.assertIn("counterevidence", result)
        self.assertIn("citations", result)
        self.assertIn("metrics", result)
        self.assertIsNone(result["metrics"]["net_margin"])
        self.assertTrue(any("公告 2026.html" in str(c.get("document", ""))
                            for c in result["citations"]))
        call = self.stub.calls[0]
        self.assertEqual(call["action"], "open_case")
        self.assertEqual(call["filename"], "公告 2026.html")
        self.assertEqual(call["document"], HTML_DOCUMENT)
        self.assertEqual(call["symbol"], "600519")
        status, _headers, listing = self._json("GET", "/api/v1/personal/cases")
        self.assertEqual(status, 200)
        self.assertEqual(len(listing["cases"]), 1)
        self.assertEqual(listing["cases"][0]["case_id"], case["case_id"])
        self.assertEqual(listing["cases"][0]["symbol"], "600519")
        self.assertNotIn("sk-test", json.dumps(listing, ensure_ascii=False))

    def test_gbk_html_is_accepted(self):
        document = "<html><body><p>营业收入增长 12.3%。</p></body></html>".encode("gb18030")
        status, _headers, payload = self._create(content=document)
        self.assertEqual(status, 200, payload)
        self.assertEqual(self.stub.calls[0]["document"], document)

    def test_pdf_upload_is_passed_through_as_bytes(self):
        document = b"%PDF-1.4\n1 0 obj\n<<>>\nendobj\n%%EOF\n"
        status, _headers, payload = self._create(
            filename="公告 2026.pdf", content=document, content_type="application/pdf"
        )
        self.assertEqual(status, 200, payload)
        self.assertEqual(self.stub.calls[0]["filename"], "公告 2026.pdf")
        self.assertEqual(self.stub.calls[0]["document"], document)

    def test_follow_up_links_selected_parent_and_reopen_sees_versions(self):
        status, _headers, created = self._create()
        self.assertEqual(status, 200)
        case = created["case"]
        case_id = case["case_id"]
        first_task = case["versions"][0]["task_id"]
        status, _headers, followed = self._json(
            "POST",
            "/api/v1/personal/cases/{0}/followup".format(case_id),
            {"question": "应收账款上升的原因是什么？", "parent_task_id": first_task},
            csrf=False,
        )
        self.assertEqual(status, 200, followed)
        versions = followed["case"]["versions"]
        self.assertEqual(len(versions), 2)
        self.assertEqual(versions[1]["parent_task_id"], first_task)
        self.assertEqual(versions[1]["question"], "应收账款上升的原因是什么？")
        self.assertEqual(versions[0]["task_id"], first_task)
        status, _headers, reopened = self._json(
            "GET", "/api/v1/personal/cases/{0}".format(case_id)
        )
        self.assertEqual(status, 200)
        self.assertEqual(len(reopened["case"]["versions"]), 2)
        status, _headers, listing = self._json("GET", "/api/v1/personal/cases")
        self.assertEqual(listing["cases"][0]["version_count"], 2)

    def test_original_document_is_served_as_safe_text(self):
        status, _headers, created = self._create()
        self.assertEqual(status, 200)
        case_id = created["case"]["case_id"]
        status, headers, raw = self._request(
            "GET", "/api/v1/personal/cases/{0}/document".format(case_id)
        )
        self.assertEqual(status, 200)
        self.assertEqual(raw, HTML_DOCUMENT)
        self.assertTrue(headers.get("Content-Type", "").startswith("text/plain"))
        self.assertIn("filename*=UTF-8''%E5%85%AC%E5%91%8A%202026.html",
                      headers.get("Content-Disposition", ""))
        self.assertEqual(headers.get("X-Content-Type-Options"), "nosniff")
        status, _headers, detail = self._json(
            "GET", "/api/v1/personal/cases/{0}".format(case_id)
        )
        self.assertTrue(detail["case"]["document_available"])
        # The same content-addressed file is reachable after a follow-up and reopen.
        status, _headers, followed = self._json(
            "POST",
            "/api/v1/personal/cases/{0}/followup".format(case_id),
            {"question": "再问一次"},
            csrf=False,
        )
        self.assertEqual(status, 200, followed)
        status, headers, raw = self._request(
            "GET", "/api/v1/personal/cases/{0}/document".format(case_id)
        )
        self.assertEqual(status, 200)
        self.assertEqual(raw, HTML_DOCUMENT)

    def test_pdf_original_is_served_as_pdf(self):
        document = b"%PDF-1.4\n1 0 obj\n<<>>\nendobj\n%%EOF\n"
        status, _headers, created = self._create(
            filename="公告 2026.pdf", content=document, content_type="application/pdf"
        )
        self.assertEqual(status, 200)
        case_id = created["case"]["case_id"]
        status, headers, raw = self._request(
            "GET", "/api/v1/personal/cases/{0}/document".format(case_id)
        )
        self.assertEqual(status, 200)
        self.assertEqual(raw, document)
        self.assertTrue(headers.get("Content-Type", "").startswith("application/pdf"))
        stored = list(self.documents_dir.iterdir())
        self.assertEqual(len(stored), 1)
        self.assertEqual(stored[0].suffix, "")

    def test_pdf_original_survives_store_relocation(self):
        pdf = b"%PDF-1.4\n1 0 obj\n<<>>\nendobj\n%%EOF\n"
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory)
            before = base / "before"
            before.mkdir()
            store = TaskStore(before / "tasks.sqlite3")
            stub = StubPersonalResearch(document_dir=before / "documents")
            config = dict(self.config)
            server = create_task_board_server(
                store, host="127.0.0.1", port=0, config=config,
                personal_research_module=stub,
            )
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()

            def request(port, method, path, body=None, headers=None):
                connection = http.client.HTTPConnection("127.0.0.1", port, timeout=20)
                try:
                    connection.request(method, path, body, headers or {})
                    response = connection.getresponse()
                    return response.status, dict(response.getheaders()), response.read()
                finally:
                    connection.close()

            try:
                port = server.server_address[1]
                body = _multipart(
                    {"symbol": "600900", "question": "PDF 原件回查"},
                    filename="长江电力-2026-027.pdf", content=pdf,
                    content_type="application/pdf",
                )
                status, _headers, raw = request(
                    port, "POST", "/api/v1/personal/cases", body,
                    {"Content-Type": "multipart/form-data; boundary={0}".format(BOUNDARY)},
                )
                self.assertEqual(status, 200)
                created = json.loads(raw.decode("utf-8"))["case"]
                case_id = created["case_id"]
                task_id = created["versions"][0]["task_id"]
                status, _headers, raw = request(
                    port, "POST", "/api/v1/personal/cases/{0}/followup".format(case_id),
                    json.dumps({"question": "何时登记？", "parent_task_id": task_id}),
                    {"Content-Type": "application/json"},
                )
                self.assertEqual(status, 200)
                status, headers, downloaded = request(
                    port, "GET", "/api/v1/personal/cases/{0}/document".format(case_id),
                )
                self.assertEqual(status, 200)
                self.assertTrue(headers.get("Content-Type", "").startswith("application/pdf"))
                self.assertEqual(downloaded, pdf)
            finally:
                server.shutdown()
                thread.join()
                server.server_close()
                store.close()

            after = base / "after"
            before.rename(after)
            store = TaskStore(after / "tasks.sqlite3")
            server = create_task_board_server(
                store, host="127.0.0.1", port=0, config=config,
                personal_research_module=stub,
            )
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                port = server.server_address[1]
                status, _headers, raw = request(
                    port, "GET", "/api/v1/personal/cases/{0}".format(case_id),
                )
                self.assertEqual(status, 200)
                reopened = json.loads(raw.decode("utf-8"))["case"]
                self.assertEqual(len(reopened["versions"]), 2)
                self.assertEqual(reopened["versions"][1]["parent_task_id"], task_id)
                self.assertTrue(reopened["document_available"])
                status, headers, downloaded = request(
                    port, "GET", "/api/v1/personal/cases/{0}/document".format(case_id),
                )
                self.assertEqual(status, 200)
                self.assertTrue(headers.get("Content-Type", "").startswith("application/pdf"))
                self.assertEqual(downloaded, pdf)
            finally:
                server.shutdown()
                thread.join()
                server.server_close()
                store.close()

    def test_original_missing_metadata_is_rejected(self):
        self.stub.document_dir = None
        status, _headers, created = self._create()
        self.assertEqual(status, 200)
        case_id = created["case"]["case_id"]
        status, _headers, payload = self._json(
            "GET", "/api/v1/personal/cases/{0}/document".format(case_id)
        )
        self.assertEqual(status, 409)
        self.assertEqual(payload["error"]["code"], "file_validation")

    def test_missing_digest_never_returns_original(self):
        self.stub.omit_document_sha = True
        status, _headers, created = self._create()
        self.assertEqual(status, 200)
        case_id = created["case"]["case_id"]
        status, _headers, payload = self._json(
            "GET", "/api/v1/personal/cases/{0}/document".format(case_id)
        )
        self.assertEqual(status, 409)
        self.assertEqual(payload["error"]["code"], "file_validation")
        self.assertNotIn("营业收入", json.dumps(payload, ensure_ascii=False))

    def test_oversized_stored_original_is_rejected(self):
        status, _headers, created = self._create()
        self.assertEqual(status, 200)
        case_id = created["case"]["case_id"]
        stored = list(self.documents_dir.iterdir())[0]
        stored.write_bytes(b"x" * (2 * 1024 * 1024 + 1))
        status, _headers, payload = self._json(
            "GET", "/api/v1/personal/cases/{0}/document".format(case_id)
        )
        self.assertEqual(status, 413)
        self.assertEqual(payload["error"]["code"], "file_validation")

    def test_read_is_capped_when_file_grows_after_stat(self):
        from unittest.mock import patch

        self.server.board_config = {
            **self.server.board_config,
            "personal_page": {"enabled": True, "max_upload_bytes": 512},
        }
        status, _headers, created = self._create()
        self.assertEqual(status, 200)
        case_id = created["case"]["case_id"]
        stored = next(self.documents_dir.iterdir()).resolve()
        self.assertLess(stored.stat().st_size, 512)
        original_open = Path.open
        reads = []

        class TracedHandle:
            def __init__(self, handle):
                self.handle = handle

            def __enter__(self):
                self.handle.__enter__()
                return self

            def __exit__(self, *args):
                return self.handle.__exit__(*args)

            def read(self, size=-1):
                data = self.handle.read(size)
                reads.append((size, len(data)))
                return data

        def tracked_open(path, mode="r", *args, **kwargs):
            if path == stored and mode == "rb":
                # Grow after the handler's stat check passed.
                with original_open(path, "wb") as handle:
                    handle.write(b"a" * 1536)
                return TracedHandle(original_open(path, "rb"))
            return original_open(path, mode, *args, **kwargs)

        with patch.object(Path, "open", tracked_open):
            status, _headers, payload = self._json(
                "GET", "/api/v1/personal/cases/{0}/document".format(case_id)
            )
        self.assertEqual(status, 413)
        self.assertEqual(payload["error"]["code"], "file_validation")
        self.assertTrue(reads)
        self.assertTrue(all(size <= 513 and count <= 513 for size, count in reads),
                        reads)

    def test_tampered_original_is_rejected(self):
        status, _headers, created = self._create()
        self.assertEqual(status, 200)
        case_id = created["case"]["case_id"]
        stored = list(self.documents_dir.iterdir())
        self.assertEqual(len(stored), 1)
        stored[0].write_bytes(b"tampered original")
        status, _headers, payload = self._json(
            "GET", "/api/v1/personal/cases/{0}/document".format(case_id)
        )
        self.assertEqual(status, 409)
        self.assertEqual(payload["error"]["code"], "file_validation")

    def test_follow_up_without_parent_uses_latest_version(self):
        _status, _headers, created = self._create()
        case_id = created["case"]["case_id"]
        status, _headers, followed = self._json(
            "POST",
            "/api/v1/personal/cases/{0}/followup".format(case_id),
            {"question": "第二个问题"},
            csrf=False,
        )
        self.assertEqual(status, 200, followed)
        self.assertEqual(len(followed["case"]["versions"]), 2)
        self.assertEqual(
            followed["case"]["versions"][1]["parent_task_id"],
            followed["case"]["versions"][0]["task_id"],
        )

    def test_unknown_case_is_404(self):
        status, _headers, payload = self._json(
            "GET", "/api/v1/personal/cases/task_missing"
        )
        self.assertEqual(status, 404)
        self.assertEqual(payload["error"]["code"], "not_found")
        status, _headers, payload = self._json(
            "POST",
            "/api/v1/personal/cases/task_missing/followup",
            {"question": "还有吗？"},
            csrf=False,
        )
        self.assertEqual(status, 404)
        self.assertEqual(payload["error"]["code"], "not_found")

    def test_personal_posts_accept_no_csrf_token(self):
        # Plan §2.2 drops CSRF/Origin forgery defenses for the local personal
        # page; the loopback binding remains the outer boundary.
        status, _headers, created = self._create(csrf=False)
        self.assertEqual(status, 200, created)
        case_id = created["case"]["case_id"]
        status, _headers, followed = self._json(
            "POST",
            "/api/v1/personal/cases/{0}/followup".format(case_id),
            {"question": "没有 token 的追问"},
            csrf=False,
        )
        self.assertEqual(status, 200, followed)
        self.assertEqual(len(followed["case"]["versions"]), 2)


class PersonalUploadValidationTests(PersonalPageTestBase):
    def test_missing_file_is_file_validation(self):
        status, _headers, payload = self._create(filename=None)
        self.assertEqual(status, 422)
        self.assertEqual(payload["error"]["code"], "file_validation")

    def test_unsupported_extension_is_file_validation(self):
        status, _headers, payload = self._create(
            filename="公告.txt", content=b"<html>x</html>"
        )
        self.assertEqual(status, 422)
        self.assertEqual(payload["error"]["code"], "file_validation")

    def test_pdf_without_magic_is_rejected(self):
        status, _headers, payload = self._create(
            filename="公告.pdf", content=b"not a pdf", content_type="application/pdf"
        )
        self.assertEqual(status, 422)
        self.assertEqual(payload["error"]["code"], "file_validation")

    def test_empty_html_is_rejected(self):
        status, _headers, payload = self._create(filename="空.html", content=b"")
        self.assertEqual(status, 422)
        self.assertEqual(payload["error"]["code"], "file_validation")

    def test_binary_html_is_rejected(self):
        status, _headers, payload = self._create(
            filename="二进制.html", content=b"<html>\x00</html>"
        )
        self.assertEqual(status, 422)
        self.assertEqual(payload["error"]["code"], "file_validation")

    def test_path_components_are_stripped_from_filename(self):
        status, _headers, payload = self._create(
            filename="../../private/公告.html"
        )
        self.assertEqual(status, 200, payload)
        self.assertEqual(self.stub.calls[0]["filename"], "公告.html")

    def test_rfc2231_filename_is_decoded(self):
        from stock_agent.personal_page import parse_multipart_form

        body = (
            "--X\r\n"
            'Content-Disposition: form-data; name="symbol"\r\n\r\n600519\r\n'
            "--X\r\n"
            "Content-Disposition: form-data; name=\"file\"; "
            "filename*=UTF-8''%E5%85%AC%E5%91%8A.html\r\n"
            "Content-Type: text/html\r\n\r\n<html>x</html>\r\n"
            "--X--\r\n"
        ).encode("latin-1")
        fields, upload = parse_multipart_form(
            "multipart/form-data; boundary=X", body
        )
        self.assertEqual(fields["symbol"], "600519")
        self.assertIsNotNone(upload)
        self.assertEqual(upload[1], "公告.html")


class PersonalErrorProjectionTests(PersonalPageTestBase):
    def _expect_error(self, exc, code, status_code):
        self.stub.fail_next = exc
        status, _headers, payload = self._create()
        self.assertEqual(status, status_code, payload)
        self.assertEqual(payload["error"]["code"], code)
        body = json.dumps(payload, ensure_ascii=False)
        self.assertNotIn("sk-live", body)
        self.assertNotIn("sk-test-must-not-leak", body)

    def test_limit_state(self):
        self._expect_error(RuntimeError("daily limit reached: 7/7"), "limit", 429)

    def test_timeout_state(self):
        self._expect_error(TimeoutError("model call timed out after 45s"), "timeout", 504)

    def test_missing_credentials_state_and_scrubbing(self):
        self._expect_error(
            RuntimeError("missing credentials: OPENAI_API_KEY=sk-live-abc123456"),
            "credentials",
            503,
        )

    def test_env_assignment_without_sk_prefix_is_scrubbed(self):
        self.stub.fail_next = RuntimeError("missing credentials: OPENAI_API_KEY=abc123456")
        status, _headers, payload = self._create()
        self.assertEqual(status, 503)
        self.assertEqual(payload["error"]["code"], "credentials")
        self.assertNotIn("abc123456", json.dumps(payload, ensure_ascii=False))

    def test_config_and_sensitive_keys_are_never_projected(self):
        from stock_agent.personal_page import normalize_case_detail

        detail = normalize_case_detail({
            "case_id": "task_x",
            "symbol": "600519",
            "config": {"api_key": "sk-config-secret"},
            "versions": [{
                "task_id": "task_x_v1",
                "result": {"api_key": "sk-result-secret", "analysis": ["ok"]},
            }],
        })
        text = json.dumps(detail, ensure_ascii=False)
        self.assertNotIn("sk-config-secret", text)
        self.assertNotIn("sk-result-secret", text)
        self.assertNotIn('"config"', text)

    def test_raw_document_bytes_never_reach_the_page(self):
        from stock_agent.personal_page import normalize_case_detail

        detail = normalize_case_detail({
            "case_id": "task_y",
            "symbol": "600519",
            "versions": [{
                "task_id": "task_y_v1",
                "filename": "公告.html",
                "document": b"%PDF-secret-bytes",
                "result": {
                    "document": b"%PDF-secret-bytes",
                    "analysis": ["ok"],
                },
            }],
        })
        text = json.dumps(detail, ensure_ascii=False)
        self.assertNotIn("PDF-secret-bytes", text)
        self.assertEqual(detail["versions"][0]["document_name"], "公告.html")

    def test_file_validation_state_from_entry(self):
        self._expect_error(RuntimeError("PDF has no text layer"), "file_validation", 422)

    def test_generic_error_state(self):
        self._expect_error(RuntimeError("boom"), "error", 500)

    def test_result_error_is_scrubbed(self):
        self.stub.result_error = "upstream 401 api_key=sk-result-secret-123456"
        status, _headers, created = self._create()
        self.assertEqual(status, 200, created)
        case_id = created["case"]["case_id"]
        status, _headers, reopened = self._json(
            "GET", "/api/v1/personal/cases/{0}".format(case_id)
        )
        self.assertEqual(status, 200)
        text = json.dumps(reopened, ensure_ascii=False)
        self.assertNotIn("sk-result-secret", text)
        self.assertIn("[已隐藏]", text)
        # The raw stub keeps its own payload; only the page projection is scrubbed.
        self.assertIn("sk-result-secret", json.dumps(
            self.stub.get_case(None, case_id=case_id), ensure_ascii=False
        ))


class PersonalContractAlignmentTests(unittest.TestCase):
    """Guards the KONM-203 entry contract the page must not break."""

    def test_mode_flag_is_separate_from_entry_config(self):
        from stock_agent.personal_page import personal_mode_enabled

        self.assertTrue(personal_mode_enabled({"personal_page": {"enabled": True}}))
        self.assertTrue(personal_mode_enabled({"personal_mode": True}))
        # The entry rejects unknown personal_research fields, so this key must
        # never be the page switch.
        self.assertFalse(personal_mode_enabled(
            {"personal_research": {"enabled": True}}
        ))
        self.assertFalse(personal_mode_enabled({}))

    def test_limits_use_entry_keys_and_defaults(self):
        from stock_agent.personal_page import personal_limits

        limits = personal_limits({
            "personal_page": {"max_upload_bytes": 1024},
            "personal_research": {
                "daily_model_call_limit": 3,
                "model_timeout_seconds": 7,
            },
        })
        self.assertEqual(limits["daily_limit"], 3)
        self.assertEqual(limits["timeout_seconds"], 7)
        self.assertEqual(limits["max_upload_bytes"], 1024)
        self.assertEqual(limits["max_upload_mb"], 0.0)
        defaults = personal_limits({})
        self.assertGreaterEqual(defaults["daily_limit"], 1)
        self.assertGreaterEqual(defaults["timeout_seconds"], 1)
        self.assertGreaterEqual(defaults["max_upload_bytes"], 1)
        self.assertGreaterEqual(defaults["max_question_chars"], 1)

    def test_real_entry_shape_projection_keeps_locators_and_hides_path(self):
        from stock_agent.personal_page import normalize_case_detail

        detail = normalize_case_detail({
            "case_id": "case_1",
            "symbol": "600519",
            "document": {
                "filename": "公告 2026.html",
                "path": "/private/personal_documents/obj",
                "sha256": "a" * 64,
                "format": "html",
            },
            "versions": [{
                "task_id": "task_1",
                "status": "succeeded",
                "result": {
                    "analysis": ["营收增长（出处：公告 2026.html 第1段）"],
                    "analysis_items": [{
                        "text": "营收增长（出处：公告 2026.html 第1段）",
                        "status": "已核对",
                        "citation_ids": ["c1"],
                    }],
                    "citations": [{
                        "id": "c1",
                        "quote": "营业收入同比增长 12.3%",
                        "document": "公告 2026.html",
                        "verified": True,
                        "status": "已核对",
                        "locator": {"kind": "html_paragraph", "number": 1, "label": "第1段"},
                        "source_text": "营业收入同比增长 12.3%。",
                    }],
                    "metrics": [{
                        "name": "营收同比",
                        "value": 12.3,
                        "unit": "%",
                        "status": "已核对",
                        "verified": True,
                        "locator": {"kind": "html_paragraph", "number": 1, "label": "第1段"},
                        "source_quote": "营业收入同比增长 12.3%。",
                    }],
                    "pending_verification_count": 0,
                },
            }],
        })
        text = json.dumps(detail, ensure_ascii=False)
        self.assertEqual(detail["document_name"], "公告 2026.html")
        self.assertEqual(detail["versions"][0]["document_name"], "公告 2026.html")
        self.assertNotIn("/private/personal_documents", text)
        result = detail["versions"][0]["result"]
        self.assertEqual(result["citations"][0]["locator"]["label"], "第1段")
        self.assertEqual(result["citations"][0]["source_text"], "营业收入同比增长 12.3%。")
        self.assertEqual(result["metrics"][0]["value"], 12.3)

    def test_case_list_latest_status_is_projected(self):
        from stock_agent.personal_page import normalize_case_list

        cases = normalize_case_list([{
            "case_id": "case_1",
            "symbol": "600519",
            "question": "问题",
            "updated_at": "2026-12-02T00:00:00+08:00",
            "version_count": 2,
            "latest_status": "succeeded",
        }])
        self.assertEqual(cases[0]["status"], "succeeded")
        self.assertEqual(cases[0]["version_count"], 2)

    def test_real_entry_error_messages_map_to_page_states(self):
        from stock_agent.personal_page import classify_error

        cases = {
            "未知案件：task_missing": "not_found",
            "未配置模型：需要 llm_agent.enabled=true 且设置 LLM_API_KEY": "credentials",
            "模型调用额度已用完（今日 20/20 次），本次未调用模型": "limit",
            "模型调用超时（90 秒）": "timeout",
            "原件文件缺失，无法追问：公告.html": "file_validation",
            "HTML 原件不是有效 UTF-8": "file_validation",
            "PDF 文本层没有可用文字": "file_validation",
        }
        for message, expected in cases.items():
            self.assertEqual(classify_error(RuntimeError(message))[0], expected, message)


if __name__ == "__main__":
    unittest.main()
