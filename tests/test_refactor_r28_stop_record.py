"""R28 (KONM-164): the persisted record separates three facts about a stop.

Before this change a blocked research task persisted ``status=blocked``,
``called=false``, ``governance=llm_governance/approved`` and a prose error:
the field-permission fact said the shared governance approved the fields,
but nothing machine-readable said which local gate actually stopped the
run, nor whether the stopped round had been dispatched. This suite drives
the NORMAL entry (``TaskStore.create_task`` -> ``claim_next`` ->
``run_research_task``) with the REAL Pi precheck and the REAL hash-chained
Pi audit; only the OS process spawn (``stock_agent.pi_runtime._run_process``)
is replaced, behind a network guard. It then RE-READS the task from a new
store handle over the same SQLite file and judges, from the stored record
alone:

1. field permission            -> ``model_call.governance``
2. actual stop gate            -> ``model_call.stop``
3. this round's dispatch state -> ``model_call.dispatch``

Ledger counters (budget events, invocation rows) and the Pi audit are read
separately, so the record is checked against the evidence rather than
against itself. The multi-round case proves an earlier dispatched round
stays in the record when a later round is stopped before dispatch.
"""
import atexit
import contextlib
import copy
import hashlib
import json
import os
import socket
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

from stock_agent.config import project_path, project_path_override
from stock_agent.evidence_context import verified_evidence_documents
from stock_agent.evidence_excerpts import create_excerpt, excerpt_selector
from stock_agent.task_detail import task_detail
from stock_agent.task_runtime import TaskRuntimeError, TaskStore
from stock_agent.task_supply import build_task_spec

import sys
sys.path.insert(0, str(Path(__file__).resolve().parent))
from _vault_fixture import import_document, vault_config

ROOT = Path(__file__).resolve().parents[1]
NOW = datetime.now(timezone.utc)
SEVEN_QUESTIONS = " ".join(
    "合成七问{0}：{1}".format(index, item) for index, item in enumerate(
        ["披露日期是否落在观察窗口内", "公告类型属于哪一类", "是否涉及经营数据", "数据与上一期相比如何",
         "是否提及风险因素", "是否提及后续安排", "是否有需要人工核对的事项"], start=1))
MULTILINE_QUESTION = "第一行合成问题\n第二行合成问题"
BODY = "\ufeff标题\n合成事实：营业收入为 150.0 亿元。\n研发费用为（300.00）万元。"
QUOTE_INTENT = {"schema_version": "1.0", "action": "read_public_quote_snapshot",
                "parameters": {"symbol": "600519"}, "reason_summary": "需要已批准行情快照"}
RECORDS = []


def _sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


if os.environ.get("R28_STOP_EVIDENCE_PATH"):
    def _dump():
        Path(os.environ["R28_STOP_EVIDENCE_PATH"]).write_text(
            json.dumps(RECORDS, ensure_ascii=False, indent=1, sort_keys=True), encoding="utf-8")
    atexit.register(_dump)


def _guard(*args, **kwargs):
    raise AssertionError("offline probe: real network reached")


def _output(*, summary="合成最终结论", intents=None):
    output = {"schema_version": "1.0", "task_id": "placeholder", "summary": summary,
              "key_findings": [], "unknowns": [], "evidence_refs": [],
              "human_questions": [], "model_self_assessed_confidence": 0.5}
    if intents is not None:
        output["requested_intents"] = intents
    return output


class _UnhealthyLeaseHeartbeat:
    """Stand-in for the call-time heartbeat that reports a failed renewal."""

    healthy = False
    beats = 0

    def __enter__(self):
        return self

    def __exit__(self, *exc_info):
        return False


class StopRecordTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.enterContext(project_path_override(lambda value: self.root / value))
        self.config = vault_config(self.root, {})
        market = self.config.setdefault("market_data_governance", {})
        market.update({"approved_internal_research_providers": ["eastmoney"],
                       "use_production_pilot_provider_registry": False,
                       "require_consensus_for_llm": False,
                       "allow_degraded_offhours_llm": True})
        # Fake Pi executable: never executed (the spawn is substituted), but
        # resolve_pi_command requires the configured path to exist. The real
        # preflight, system-prompt materialisation and Pi audit stay in play.
        fake = self.root / "fake-pi"
        fake.write_text("#!/bin/sh\nexit 99\n", encoding="utf-8")
        fake.chmod(0o700)
        (self.root / "pi_home").mkdir(parents=True)
        (self.root / "pi_home" / "settings.json").write_text("{}", encoding="utf-8")
        self.audit_dir = self.root / "pi_logs"
        self.config["pi_agent"] = {
            "enabled": True, "binary": str(fake), "agent_home": str(self.root / "pi_home"),
            "workspace": str(self.root / "pi_workspace"),
            "audit_dir": str(self.audit_dir), "timeout": 30}
        self.config["llm_agent"] = {
            "enabled": True, "runtime": "pi", "model": "fake-model", "timeout": 30,
            "providers": [{"name": "r28_stop_provider", "runtime": "pi",
                           "pi_provider": "deepseek", "model": "fake-model",
                           "api_key_env": "R28_STOP_KEY", "timeout": 30}]}
        os.environ["R28_STOP_KEY"] = "offline-not-a-real-key"
        self.addCleanup(os.environ.pop, "R28_STOP_KEY", None)
        self.doc_id, self.sha = import_document(
            self.config, self.root, content=BODY, title="合成公司 2024 年年度报告")
        text = project_path(verified_evidence_documents(self.config)[self.sha]["object_path"]) \
            .read_bytes().decode("utf-8-sig")
        start = text.index("营业收入")
        self.excerpt = create_excerpt(self.config, self.doc_id, start,
                                      text.index("。", start) + 1)
        self.selector = excerpt_selector(self.excerpt)
        self.enterContext(patch.object(socket.socket, "connect", side_effect=_guard))
        self.enterContext(patch.object(socket.socket, "connect_ex", side_effect=_guard))

    def _governance(self) -> dict:
        example = json.loads((ROOT / "config" / "watchlist.example.json").read_text(encoding="utf-8"))
        block = copy.deepcopy(example["llm_governance"])
        block["enabled"] = True
        block["enforce"] = True
        # Absolute paths keep the governance audit inside the temp root.
        block["audit_path"] = str(self.root / "llm_governance" / "audit")
        block["exception_path"] = str(self.root / "llm_governance" / "exceptions")
        block["report_path"] = str(self.root / "llm_governance" / "reports")
        return block

    def spec(self, question=SEVEN_QUESTIONS, **extra):
        spec = build_task_spec(research_question=question, symbols=["600519"],
                               execution_mode="live", config=self.config)
        spec["bound_signal_ids"] = ["sig-test-0001"]
        spec["public_context"]["evidence_summaries"] = {
            self.doc_id: {"sha256": self.sha, "summary": "合成公司 2024 年年度报告"}}
        spec["public_context"]["quote_snapshots"] = {"600519": {
            "price": 1500.0, "pct_change": 2.5, "provider": "eastmoney",
            "source_time": (NOW - timedelta(minutes=2)).isoformat(),
            "observed_at": (NOW - timedelta(minutes=1)).isoformat()}}
        spec["public_context"]["news_clusters"] = {}
        spec["approved_facts"] = [self.selector]
        spec.update(extra)
        return spec

    def _read_pi_audits(self):
        rows = []
        if self.audit_dir.exists():
            for path in sorted(self.audit_dir.glob("calls_*.jsonl")):
                for line in path.read_text(encoding="utf-8").splitlines():
                    if line.strip():
                        rows.append(json.loads(line))
        return rows

    def drive(self, name, spec, outputs, *, renew_failure=False, unhealthy_heartbeat=False):
        """Lease one task, run the normal worker, then RE-READ it from storage."""
        config = dict(self.config, llm_governance=self._governance())
        calls = []

        def fake_run_process(cmd_args, cwd=None, env=None, stdin_text="", timeout=None):
            user_content = str(stdin_text)
            calls.append({"user_content": user_content, "args": list(cmd_args)})
            prompt = json.loads(user_content)
            reply = outputs[len(calls) - 1] if len(calls) - 1 < len(outputs) else outputs[-1]
            reply = dict(reply, task_id=prompt["task_id"])
            events = [
                {"type": "session", "id": "sess-r28-stop-{0}".format(len(calls))},
                {"type": "message_end",
                 "message": {"role": "assistant",
                             "content": [{"type": "text",
                                          "text": json.dumps(reply, ensure_ascii=False)}],
                             "provider": "fake", "responseModel": "fake-model",
                             "responseId": "req-r28-stop-{0}".format(len(calls)),
                             "stopReason": "stop", "usage": {}}},
            ]
            return 0, "\n".join(json.dumps(event, ensure_ascii=False) for event in events), ""

        path = self.root / ("tasks-{0}.sqlite3".format(name))
        store = TaskStore(path)
        try:
            task, _ = store.create_task(title="R28 停止记录", input_payload=spec,
                                        execution_mode="live")
            claimed = store.claim_next("w-r28-stop")
            self.assertEqual(claimed["task_id"], task["task_id"])
            from stock_agent.research_worker import run_research_task

            patches = [patch("stock_agent.pi_runtime._run_process", side_effect=fake_run_process)]
            if renew_failure:
                # The pre-dispatch renewal of round 1 fails: no reservation,
                # no invocation row, no client call and no Pi audit may follow.
                patches.append(patch.object(
                    TaskStore, "renew_lease",
                    side_effect=TaskRuntimeError("synthetic pre-dispatch lease renewal failure")))
            if unhealthy_heartbeat:
                # The call-time heartbeat reports a failed renewal: the next
                # round must be stopped before dispatch.
                patches.append(patch("stock_agent.research_worker.lease_heartbeat",
                                     return_value=_UnhealthyLeaseHeartbeat()))
            with contextlib.ExitStack() as stack:
                for extra in patches:
                    stack.enter_context(extra)
                result = run_research_task(store, task["task_id"], worker_id="w-r28-stop",
                                           config=config)
        finally:
            store.close()
        # The record a later reader sees comes from a FRESH handle.
        reopened = TaskStore(path)
        try:
            stored = reopened.get_task(task["task_id"])
            events = reopened.events(task["task_id"])
            invocations = sorted(reopened.invocation_attempts(task["task_id"]),
                                 key=lambda row: row["round_index"])
            # The normal read-only projection (CLI task-detail / board detail
            # API) must expose the same three facts from the persisted row.
            detail = task_detail(reopened, task["task_id"], config=config)
        finally:
            reopened.close()
        audits = self._read_pi_audits()
        model_call = stored.get("model_call") or {}
        rounds = model_call.get("rounds") or []
        contexts = model_call.get("context_rounds") or []
        received = []
        for index, call in enumerate(calls):
            digest = _sha256(call["user_content"])
            invocation = invocations[index] if index < len(invocations) else {}
            received.append({
                "round": index + 1,
                "user_text_sha256": digest,
                "invocation_prompt_sha256": invocation.get("prompt_sha256"),
                "round_record_prompt_sha256": (rounds[index].get("prompt_sha256")
                                               if index < len(rounds) else None),
                "context_round_user_prompt_sha256": (contexts[index].get("user_prompt_sha256")
                                                     if index < len(contexts) else None),
                "pi_audit_input_sha256": next((audit.get("input_sha256") for audit in audits
                                               if audit.get("input_sha256") == digest), None),
                "attempt_id": invocation.get("attempt_id"),
            })
        RECORDS.append({
            "case": name,
            "status": stored.get("status"),
            "field_permission": model_call.get("governance"),
            "stop": model_call.get("stop"),
            "dispatch": model_call.get("dispatch"),
            "called": model_call.get("called"),
            "error": model_call.get("error"),
            "budget_attempt_events": len(
                [event for event in events if event["event_type"] == "research_attempt_started"]),
            "invocation_attempts": len(invocations),
            "client_calls": len(calls),
            "pi_audit_records": len(audits),
            "round_records": len(rounds),
            "context_round_records": len(contexts),
            "stored_model_call_keys": sorted(model_call.keys()),
            "detail_model_call": {key: (detail.get("model_call") or {}).get(key)
                                  for key in ("governance", "stop", "dispatch", "called", "error")},
            "received": received,
        })
        return {
            "result": result,
            "stored": stored,
            "detail": detail,
            "model_call": stored.get("model_call") or {},
            "calls": calls,
            "budget_events": [event for event in events
                              if event["event_type"] == "research_attempt_started"],
            "invocations": invocations,
            "pi_audits": audits,
        }

    # ---- the regression this issue reports ----

    def test_multiline_block_records_permission_stop_and_zero_dispatch(self):
        observed = self.drive("multiline", self.spec(question=MULTILINE_QUESTION),
                              [_output()])
        stored = observed["stored"]
        model_call = observed["model_call"]
        self.assertEqual(stored["status"], "blocked")
        # 1. The field-permission fact is preserved; the local gate did not
        #    overwrite it with a denial of its own.
        self.assertEqual(model_call["governance"],
                         {"gate": "llm_governance", "decision": "approved"})
        # 2. The actual stop gate is machine-readable and names the round.
        self.assertEqual(model_call["stop"], {
            "gate": "external_minimization", "decision": "denied",
            "reason": "local_path", "round": 1})
        # 3. This round provably did not dispatch.
        self.assertEqual(model_call["dispatch"], {
            "round": 1, "state": "not_dispatched",
            "rounds": [{"round": 1, "state": "not_dispatched",
                        "reserved": False, "attempt_id": ""}]})
        # Independent counters: nothing was reserved, dispatched, called or audited.
        self.assertEqual(observed["calls"], [])
        self.assertEqual(observed["budget_events"], [])
        self.assertEqual(observed["invocations"], [])
        self.assertEqual(observed["pi_audits"], [])
        # Existing readers keep their facts.
        self.assertIs(model_call["called"], False)
        self.assertIn("external minimization gate", model_call["error"])
        # The structured stop carries no refused text and no private path.
        encoded = json.dumps(model_call["stop"], ensure_ascii=False)
        for leaked in ("第一行", "第二行", MULTILINE_QUESTION, "\\n", "/Users/", "/private/"):
            self.assertNotIn(leaked, encoded)
        # The normal read-only projection exposes the same three facts from
        # the persisted task (CLI task-detail and the board detail API reuse it).
        projected = observed["detail"]["model_call"]
        self.assertEqual(projected["governance"], model_call["governance"])
        self.assertEqual(projected["stop"], model_call["stop"])
        self.assertEqual(projected["dispatch"], model_call["dispatch"])
        self.assertIs(projected["called"], False)
        self.assertEqual(projected["error"], model_call["error"])

    def test_pre_dispatch_renewal_failure_persists_not_dispatched(self):
        # The round passed the minimization gate but its lease renewal failed
        # before any reservation: the persisted failure record must say this
        # round was not dispatched, not leave it pending.
        observed = self.drive("renew-failure", self.spec(), [_output()],
                              renew_failure=True)
        stored = observed["stored"]
        model_call = observed["model_call"]
        # Existing retry rule preserved: a retryable failure with attempts
        # left requeues the task for a fresh lease.
        self.assertEqual(stored["status"], "queued")
        self.assertEqual(model_call["error"],
                         "lease renewal failed: synthetic pre-dispatch lease renewal failure")
        self.assertIs(model_call["called"], False)
        self.assertNotIn("stop", model_call)
        self.assertEqual(model_call["dispatch"], {
            "round": 1, "state": "not_dispatched",
            "rounds": [{"round": 1, "state": "not_dispatched",
                        "reserved": False, "attempt_id": ""}]})
        # Independent counters: nothing was reserved, dispatched, called or audited.
        self.assertEqual(observed["calls"], [])
        self.assertEqual(observed["budget_events"], [])
        self.assertEqual(observed["invocations"], [])
        self.assertEqual(observed["pi_audits"], [])
        projected = observed["detail"]["model_call"]
        self.assertEqual(projected["dispatch"], model_call["dispatch"])
        self.assertEqual(projected["stop"], {})

    def test_heartbeat_failure_before_next_round_records_that_round_not_dispatched(self):
        # Round 1 dispatches and asks for more data; the call-time heartbeat
        # reports a failed renewal, so round 2 is stopped before dispatch.
        # The record must keep round 1's dispatch evidence AND name round 2
        # as not_dispatched instead of leaving the previous round as the
        # current dispatch state.
        round1 = _output(summary="第一轮中间结论", intents=[QUOTE_INTENT])
        observed = self.drive("heartbeat-failure", self.spec(), [round1],
                              unhealthy_heartbeat=True)
        stored = observed["stored"]
        model_call = observed["model_call"]
        # Existing retry rule preserved: the task requeues for a fresh lease.
        self.assertEqual(stored["status"], "queued")
        self.assertEqual(model_call["error"],
                         "lease heartbeat failed during a model call; no new outbound permitted")
        dispatch = model_call["dispatch"]
        self.assertEqual(dispatch["round"], 2)
        self.assertEqual(dispatch["state"], "not_dispatched")
        self.assertEqual([entry["round"] for entry in dispatch["rounds"]], [1, 2])
        self.assertEqual(dispatch["rounds"][0]["state"], "dispatched")
        self.assertTrue(dispatch["rounds"][0]["attempt_id"])
        self.assertIs(dispatch["rounds"][0]["reserved"], True)
        self.assertEqual(dispatch["rounds"][1], {
            "round": 2, "state": "not_dispatched", "reserved": False, "attempt_id": ""})
        # Round 1's dispatch, attempt and context evidence is preserved.
        self.assertEqual(len(model_call["rounds"]), 1)
        self.assertIs(model_call["rounds"][0]["final"], False)
        self.assertEqual(model_call["rounds"][0]["attempt_id"],
                         dispatch["rounds"][0]["attempt_id"])
        self.assertEqual(len(model_call["context_rounds"]), 1)
        self.assertEqual(model_call["context_rounds"][0]["attempt_id"],
                         dispatch["rounds"][0]["attempt_id"])
        # Counters stay at round 1 only; round 2 reserved/dispatched nothing.
        self.assertEqual(len(observed["calls"]), 1)
        self.assertEqual(len(observed["budget_events"]), 1)
        self.assertEqual(len(observed["invocations"]), 1)
        self.assertEqual(len(observed["pi_audits"]), 1)
        projected = observed["detail"]["model_call"]
        self.assertEqual(projected["dispatch"], dispatch)

    # ---- same-version positive: the received text is bound to the ledger ----

    def test_single_line_positive_binds_received_text_to_ledger_and_pi_audit(self):
        observed = self.drive("positive", self.spec(), [_output()])
        stored = observed["stored"]
        model_call = observed["model_call"]
        self.assertEqual(stored["status"], "succeeded", model_call.get("error"))
        self.assertEqual(len(observed["calls"]), 1)
        self.assertEqual(len(observed["pi_audits"]), 1)
        user_text = observed["calls"][0]["user_content"]
        digest = _sha256(user_text)
        invocation = observed["invocations"][0]
        round_record = model_call["rounds"][0]
        context_round = model_call["context_rounds"][0]
        audit = observed["pi_audits"][0]
        # The SAME attempt: one invocation row, one round record, one prepared
        # context, one Pi audit, all over the identical UTF-8 user text.
        self.assertEqual(audit["input_sha256"], digest)
        self.assertEqual(invocation["prompt_sha256"], digest)
        self.assertEqual(round_record["prompt_sha256"], digest)
        self.assertEqual(context_round["user_prompt_sha256"], digest)
        self.assertEqual(round_record["attempt_id"], invocation["attempt_id"])
        self.assertEqual(context_round["attempt_id"], invocation["attempt_id"])
        self.assertIs(audit["success"], True)
        # The system prompt is a different object with its own digest.
        self.assertTrue(audit["system_prompt_sha256"])
        self.assertNotEqual(audit["system_prompt_sha256"], digest)
        # A delivered run records dispatch evidence and no stop gate. (The
        # field-permission fact is written by the block path in the existing
        # schema; a successful record never had one.)
        self.assertNotIn("stop", model_call)
        self.assertEqual(model_call["dispatch"]["state"], "dispatched")
        self.assertEqual(model_call["dispatch"]["rounds"][0]["attempt_id"],
                         invocation["attempt_id"])
        projected = observed["detail"]["model_call"]
        self.assertEqual(projected["stop"], {})
        self.assertEqual(projected["dispatch"], model_call["dispatch"])

    # ---- a later round stops: earlier dispatch evidence must survive ----

    def test_later_round_block_keeps_dispatched_round_and_marks_current_not_dispatched(self):
        round1 = _output(summary="第一轮\n中间结论", intents=[QUOTE_INTENT])
        observed = self.drive("later-round", self.spec(), [round1])
        stored = observed["stored"]
        model_call = observed["model_call"]
        self.assertEqual(stored["status"], "blocked")
        self.assertEqual(model_call["governance"],
                         {"gate": "llm_governance", "decision": "approved"})
        self.assertEqual(model_call["stop"], {
            "gate": "external_minimization", "decision": "denied",
            "reason": "local_path", "round": 2})
        dispatch = model_call["dispatch"]
        self.assertEqual(dispatch["round"], 2)
        self.assertEqual(dispatch["state"], "not_dispatched")
        self.assertEqual([entry["round"] for entry in dispatch["rounds"]], [1, 2])
        self.assertEqual(dispatch["rounds"][0]["state"], "dispatched")
        self.assertTrue(dispatch["rounds"][0]["attempt_id"])
        self.assertIs(dispatch["rounds"][0]["reserved"], True)
        self.assertEqual(dispatch["rounds"][1], {
            "round": 2, "state": "not_dispatched", "reserved": False, "attempt_id": ""})
        # The earlier round's dispatch evidence is still in the record.
        self.assertEqual(len(model_call["rounds"]), 1)
        self.assertIs(model_call["rounds"][0]["final"], False)
        self.assertEqual(model_call["rounds"][0]["attempt_id"],
                         dispatch["rounds"][0]["attempt_id"])
        self.assertEqual(len(model_call["context_rounds"]), 1)
        self.assertEqual(model_call["context_rounds"][0]["attempt_id"],
                         dispatch["rounds"][0]["attempt_id"])
        # Only round one spent or produced anything.
        self.assertEqual(len(observed["calls"]), 1)
        self.assertEqual(len(observed["budget_events"]), 1)
        self.assertEqual(len(observed["invocations"]), 1)
        self.assertEqual(observed["invocations"][0]["sent"], "yes")
        self.assertEqual(len(observed["pi_audits"]), 1)
        projected = observed["detail"]["model_call"]
        self.assertEqual(projected["stop"], model_call["stop"])
        self.assertEqual([entry["state"] for entry in projected["dispatch"]["rounds"]],
                         ["dispatched", "not_dispatched"])
        self.assertEqual(projected["dispatch"]["rounds"][0]["attempt_id"],
                         dispatch["rounds"][0]["attempt_id"])

    # ---- old records stay readable; the new facts are additive ----

    def test_legacy_blocked_record_without_new_fields_still_reads(self):
        legacy = {
            "mode": "live", "called": False, "rounds": [], "context_rounds": [],
            "governance": {"gate": "llm_governance", "decision": "approved"},
            "error": "outbound payload failed the external minimization gate: local path",
        }
        path = self.root / "tasks-legacy.sqlite3"
        store = TaskStore(path)
        try:
            task, _ = store.create_task(title="R28 旧记录", input_payload=self.spec(),
                                        execution_mode="live")
            store.claim_next("w-legacy")
            store.mark_blocked(task["task_id"], worker_id="w-legacy",
                               fencing_token=store.get_task(task["task_id"])["fencing_token"],
                               error=legacy["error"], model_call=legacy)
        finally:
            store.close()
        reopened = TaskStore(path)
        try:
            stored = reopened.get_task(task["task_id"])
            detail = task_detail(reopened, task["task_id"])
        finally:
            reopened.close()
        model_call = stored["model_call"]
        self.assertEqual(stored["status"], "blocked")
        self.assertEqual(model_call["governance"], legacy["governance"])
        self.assertIs(model_call["called"], False)
        # A reader that needs the new facts sees them absent — never raises.
        self.assertIsNone(model_call.get("stop"))
        self.assertIsNone(model_call.get("dispatch"))
        # The normal projection stays readable on the old record: the facts it
        # always had are unchanged and the new ones degrade to {}.
        projected = detail["model_call"]
        self.assertEqual(projected["governance"], legacy["governance"])
        self.assertEqual(projected["stop"], {})
        self.assertEqual(projected["dispatch"], {})
        self.assertIs(projected["called"], False)


if __name__ == "__main__":
    unittest.main()
