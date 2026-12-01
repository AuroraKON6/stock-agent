"""Serve the personal research page against the fixed-seam stub.

Browser-walkthrough helper only: the stub keeps cases in memory, performs no
model call and parses no document. Usage:

    python tests/personal_page_fixture_server.py --port 8769 [--xss] [--pending-polls 1]

The printed ``url:`` line is the page to open. Stop with Ctrl-C.
"""

from __future__ import annotations

import argparse
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from personal_page_fixture import StubPersonalResearch  # noqa: E402
from stock_agent.task_board import create_task_board_server  # noqa: E402
from stock_agent.task_runtime import TaskStore  # noqa: E402


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, default=8769)
    parser.add_argument("--state-dir", default="")
    parser.add_argument("--xss", action="store_true",
                        help="include HTML-looking payloads in results")
    parser.add_argument("--pending-polls", type=int, default=0,
                        help="return running once, then complete on the first poll")
    args = parser.parse_args()
    state = Path(args.state_dir) if args.state_dir else Path(
        tempfile.mkdtemp(prefix="personal-page-fixture-")
    )
    state.mkdir(parents=True, exist_ok=True)
    store = TaskStore(state / "tasks.sqlite3")
    stub = StubPersonalResearch(xss=args.xss)
    stub.pending_polls = max(0, int(args.pending_polls))
    config = {
        "personal_research": {
            "enabled": True,
            "daily_limit": 20,
            "timeout_seconds": 60,
        }
    }
    server = create_task_board_server(
        store,
        host="127.0.0.1",
        port=args.port,
        config=config,
        personal_research_module=stub,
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
