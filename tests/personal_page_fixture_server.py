"""Serve the personal research page against the fixed-seam stub.

Browser-walkthrough helper only: the stub keeps cases in memory, performs no
model call and parses no document. ``--real-entry`` instead uses the real
``stock_agent.personal_research`` boundary with a local fake model client, so
the page can be exercised against the exact production result shape without a
network call.

Usage:

    python tests/personal_page_fixture_server.py --port 8769 [--xss] [--pending-polls 1] [--race]
    python tests/personal_page_fixture_server.py --port 8769 --real-entry

The printed ``url:`` line is the page to open. Stop with Ctrl-C.
"""

from __future__ import annotations

import argparse
import json
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from personal_page_fixture import StubPersonalResearch  # noqa: E402
from stock_agent.task_board import create_task_board_server  # noqa: E402
from stock_agent.task_runtime import TaskStore  # noqa: E402


def _fake_model_client(request):
    """Deterministic OpenAI-compatible stand-in for the real entry."""

    time.sleep(0.8)  # keep the browser's 处理中 state observable
    follow_up = "应收账款上升的原因" in str(request.get("user_content") or "")
    if follow_up:
        analysis = "应收账款上升主要来自客户账期调整。"
        citation_ids = ["c3"]
    else:
        analysis = "营业收入同比增长 12.3%，现金流为正。"
        citation_ids = ["c1", "c2"]
    return {"content": json.dumps({
        "analysis": [{"text": analysis, "citation_ids": citation_ids}],
        "counterevidence": [{
            "text": "应收账款的回款速度需要持续跟踪。",
            "citation_ids": [],
        }],
        "citations": [
            {"id": "c1", "quote": "营业收入同比增长 12.3%"},
            {"id": "c2", "quote": "经营活动现金流量净额为 8.5 亿元"},
            {"id": "c3", "quote": "应收账款增加主要系客户账期调整所致"},
        ],
        "metrics": [
            {"name": "营业收入同比", "value": 12.3, "unit": "%",
             "period": "2026H1", "citation_ids": ["c1"]},
            {"name": "净利率", "value": None, "unit": "%",
             "period": "2026H1", "citation_ids": []},
        ],
    }, ensure_ascii=False)}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, default=8769)
    parser.add_argument("--state-dir", default="")
    parser.add_argument("--xss", action="store_true",
                        help="include HTML-looking payloads in stub results")
    parser.add_argument("--pending-polls", type=int, default=0,
                        help="return running once, then complete on the first poll")
    parser.add_argument("--real-entry", action="store_true",
                        help="use stock_agent.personal_research with a local fake model client")
    parser.add_argument("--race", action="store_true",
                        help="delay the 600519 detail response to exercise stale-click handling")
    args = parser.parse_args()
    state = Path(args.state_dir) if args.state_dir else Path(
        tempfile.mkdtemp(prefix="personal-page-fixture-")
    )
    state.mkdir(parents=True, exist_ok=True)
    store = TaskStore(state / "tasks.sqlite3")
    config = {
        "personal_page": {"enabled": True},
        "personal_research": {
            "daily_model_call_limit": 20,
            "model_timeout_seconds": 60,
        },
    }
    if args.real_entry:
        from stock_agent import personal_research as module

        config["personal_research"]["model_client"] = _fake_model_client
        if args.race:
            original_get_case = module.get_case

            def delayed_get_case(store, *, case_id):
                detail = original_get_case(store, case_id=case_id)
                if str(detail.get("symbol") or "") == "600519":
                    time.sleep(1.2)
                return detail

            module.get_case = delayed_get_case
    else:
        module = StubPersonalResearch(
            xss=args.xss, document_dir=state / "documents"
        )
        module.pending_polls = max(0, int(args.pending_polls))
        if args.race:
            module.slow_symbols = {"600519"}
            module.slow_seconds = 1.2
    server = create_task_board_server(
        store,
        host="127.0.0.1",
        port=args.port,
        config=config,
        personal_research_module=module,
    )
    print("url: http://127.0.0.1:{0}/".format(server.server_address[1]), flush=True)
    print("state: {0}".format(state), flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
        store.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
