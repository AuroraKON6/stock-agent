"""One governed Pi analysis node: research task in, schema-valid draft out.

First slice of plan W08, hardened per acceptance review 2026-09-21. The
worker claims nothing itself: it runs one already-leased task. EVERY attempt
re-runs the real egress governance (classification, secrets, personal data,
non-public terms, prompt injection, restrictions) over the CURRENT payload —
including patches that arrived through human ``provide_input`` — and the
outbound prompt is built from the governance-minimized safe payload. Denied
payloads are recorded as ``blocked`` with zero model calls. Model responses
are read through the ``response_metadata`` contract, awaited-human tasks
persist their full output, call audit, and every question before the handoff.
``execution_mode=replay`` skips the model call and is recorded as replay.
Every blocked record separates the field-permission fact (``governance``)
from the actual stop gate (``stop``) and states, per round, whether that
round reached the client (``dispatch``); a later-round stop keeps the
earlier rounds' dispatch evidence.
"""

from __future__ import annotations

import hashlib
import json
import re
import time
from pathlib import Path
from typing import Any, Dict, Optional, Tuple

from .agent_protocol import (
    IntentValidationError,
    ProtocolBroker,
    validate_model_output,
)
from .config import project_path
from .fact_bundle import FactBundleError
from .invocation_runtime import (
    ModelCallNotSent,
    ModelKnownFailure,
    ModelOutcomeUnknown,
    call_deadline_seconds,
    classify_exception,
    classify_to_exception,
    lease_heartbeat,
)
from .llm_agent import _get_llm_config, _is_auth_error, _parse_llm_json
from .models import AnalyzedSignal, now_iso
from .task_runtime import (
    STATUS_BLOCKED,
    STATUS_SUCCEEDED,
    TERMINAL_STATUSES,
    TaskRuntimeError,
    TaskStore,
)

WORKER_SCHEMA_VERSION = "1.0"
RESEARCH_PROMPT_VERSION = "research_note_v3_rounds_citation_contract"
# Plan budget suggestion (section 4.2): W10 single case, at most 4 model
# attempts including schema-repair retries; every intermediate round is one
# attempt, so the cap bounds the whole run, not just the final answer.
MAX_RESEARCH_ROUNDS = 4
# Read-only data intents whose results may feed the next round. Proposal,
# human-request and draft actions never produce round input.
QUERY_INTENT_ACTIONS = {
    "read_public_quote_snapshot",
    "read_public_news_cluster",
    "read_verified_evidence_summary",
    "calculate_approved_indicator",
}

_SYSTEM_PROMPT = (
    "You are a disciplined A-share research analyst. You receive one public research "
    "context and must answer with a single JSON object only, no prose outside the JSON. "
    "Required JSON fields: schema_version (\"1.0\"), task_id, summary (<=4000 chars), "
    "key_findings (list of strings, each tied to evidence), unknowns (list of strings "
    "for what the context does not establish), evidence_refs (list of context evidence "
    "ids you relied on; evidence_refs accepts ONLY the ids listed in "
    "citation_contract.allowed_evidence_refs of the user message — the keys of "
    "public_context.evidence_summaries; never a sha256 hash, a verified_facts "
    "fact_key, an excerpt id, a quote symbol, or any id you remember from an "
    "earlier task; when that list is empty return evidence_refs as an empty "
    "list), human_questions (list of "
    "{question, why_needed, options}) for decisions or evidence only a human can "
    "provide, model_self_assessed_confidence (0-1, self-assessed, not a probability of "
    "being right), and optionally requested_intents (list of intents for approved "
    "read-only actions). The task may run several rounds: if you need more data from "
    "the approved read-only actions, return requested_intents with a provisional "
    "summary and the next round will deliver the executed results; return your final "
    "note (no query intents) once the context is sufficient. Round budget is limited, "
    "so request only what you need. Do not invent prices, do not treat fund-flow "
    "statistics as confirmed trades, and mark anything unverified as an unknown."
)

_EXTERNAL_FORBIDDEN = (
    ("local path", ":\\"), ("local path", "\\"),
    ("local path", "/home/"), ("local path", "/Users/"),
    ("secret", "sk-abcdefgh12345678-placeholder"),
    ("secret env name", "DEEPSEEK_API_KEY"),
    ("restricted roster", "restriction_list"),
)


class ResearchWorkerError(RuntimeError):
    pass


class _BudgetExhausted(ResearchWorkerError):
    """The atomic budget reservation was denied; carries the decision dict."""

    def __init__(self, decision: Dict[str, Any]):
        super().__init__(str(decision.get("reason") or "budget exhausted"))
        self.decision = decision


class _DispatchCancelled(ResearchWorkerError):
    """A cancellation was committed before this round's budget reservation.

    Raised from inside the dispatch boundary, after the persistent
    cancellation state was re-read under the same cross-process lock that
    cancellation itself takes: the committed order is "cancelled first", so
    no reservation, invocation row or outbound request may follow."""

    def __init__(self, cancelled_id: str):
        super().__init__("cancelled before dispatch: {0}".format(cancelled_id))
        self.cancelled_id = str(cancelled_id)


class ExternalMinimizationRejected(ResearchWorkerError):
    """The local minimization gate refused the exact outbound text.

    ``label`` names the static needle class (``local path``, ``secret``, …),
    never the offending text; ``code`` is its stable machine-readable form.
    The gate runs AFTER the shared governance approved the fields, so the
    rejection must not be read as a field-permission denial.
    """

    def __init__(self, label: str):
        super().__init__("outbound payload failed the external minimization gate: {0}".format(label))
        self.label = str(label)
        self.code = re.sub(r"[^a-z0-9]+", "_", str(label).lower()).strip("_") or "unknown"


def assert_payload_external_safe(text: str) -> None:
    """Belt-and-braces minimization gate behind the real governance screen."""

    lowered = str(text or "").lower()
    for label, needle in _EXTERNAL_FORBIDDEN:
        if needle.lower() in lowered:
            raise ExternalMinimizationRejected(label)


def _egress_carrier(task: Dict[str, Any], config: Dict[str, Any]) -> AnalyzedSignal:
    from .task_supply import load_research_signals

    payload = dict(task.get("input_payload") or {})
    declared = payload.get("symbols")
    symbols = {s for s in declared if isinstance(s, str) and s} if isinstance(declared, list) else set()
    context = payload.get("public_context") or {}
    quotes = context.get("quote_snapshots") if isinstance(context, dict) else None
    if isinstance(quotes, dict):
        symbols.update(str(s) for s in quotes)
    # Resolve stored bindings independently of task-declared scope so an input
    # patch cannot hide a restricted instrument by removing/changing symbols.
    bound, _ = load_research_signals(config, signal_ids=payload.get("bound_signal_ids") or [])
    for signal in bound:
        symbols.update(signal["symbols"])
    return AnalyzedSignal(
        signal_id=str(task["task_id"]),
        source="task_runtime",
        source_type="research_task",
        title=str(task.get("title") or "research task"),
        summary=str(payload.get("research_question") or ""),
        url="",
        published_at=str(task.get("created_at") or now_iso()),
        collected_at=now_iso(),
        symbols=sorted(symbols),
        payload=payload,
    )


_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")


def _retained_vault_hashes(config: Dict[str, Any]) -> set:
    """SHA-256 set the vault ITSELF verified (chain, object bytes, size)."""

    from .evidence_context import verified_evidence_documents

    return set(verified_evidence_documents(config).keys())


def _quote_governance_verdicts(quotes: Dict[str, Any], config: Dict[str, Any], now=None) -> Dict[str, Dict[str, Any]]:
    """Run the REAL market-data-governance gate over candidate snapshots.

    Each snapshot becomes a price signal carrier and goes through
    ``assess_market_signals`` — the same verdict the signal pipeline uses.
    Freshness, future times, missing/unknown timestamps, provider
    authorization, and cross-source consensus are decided there, not by any
    weaker local rule. Returns {symbol: gate}.
    """

    from .market_data_governance import assess_market_signals
    from .models import RawSignal

    carriers = []
    for symbol, snapshot in quotes.items():
        if not isinstance(snapshot, dict):
            continue
        provider = str(snapshot.get("provider") or "unknown")
        observed_at = str(snapshot.get("observed_at") or now_iso())
        payload = {
            "code": str(symbol),
            "latest": snapshot.get("price"),
            "pct_change": snapshot.get("pct_change"),
            "quote_timestamp": snapshot.get("source_time"),
            "observed_at": observed_at,
            "market_resilience": {"provider": provider, "fetched_at": observed_at},
        }
        carriers.append(RawSignal(
            source=provider,
            source_type="price",
            title="{0} {1} quote".format(provider, symbol),
            summary="",
            url="",
            published_at=observed_at,
            payload=payload,
        ))
    assessed, _summary = assess_market_signals(carriers, config or {}, now=now)
    verdicts: Dict[str, Dict[str, Any]] = {}
    for signal in assessed:
        gate = (signal.payload or {}).get("market_data_governance") or {}
        verdicts[str((signal.payload or {}).get("code") or "")] = gate
    return verdicts


def build_safe_research_context(payload: Dict[str, Any], config: Optional[Dict[str, Any]] = None, *,
                                now=None, evidence_views: Optional[list] = None) -> Tuple[Dict[str, Any], Dict[str, Any]]:
    """Build the research-task-specific minimized context for external egress.

    Facts are verified by the SAME authorities the pipelines use: quotes must
    pass the market-data-governance assessment (llm_eligible), evidence must
    be verified-and-retained by the official vault (fail-closed on any
    missing/tampered object). The delivery record states exactly what reached
    the model so an empty context can never masquerade as an evidence-based
    analysis.

    ``evidence_views``: the task's trusted namespace views (base vault plus
    the recorded input owner's personal namespace) — a personal document
    verifies against its owner's vault without any hand-passed config."""
    context = payload.get("public_context") if isinstance(payload.get("public_context"), dict) else {}
    quotes = context.get("quote_snapshots") if isinstance(context.get("quote_snapshots"), dict) else {}
    evidence = context.get("evidence_summaries") if isinstance(context.get("evidence_summaries"), dict) else {}
    verdicts = _quote_governance_verdicts(quotes, config or {}, now=now)
    from .evidence_context import verified_evidence_documents

    # Retained documents across the task's trusted namespaces; the first
    # namespace (institutional) wins on shadowing — admission outranks
    # personal retention for the same content.
    retained_documents: Dict[str, Dict[str, Any]] = {}
    view_by_document: Dict[str, Dict[str, Any]] = {}
    namespace_by_document: Dict[str, str] = {}
    for position, view in enumerate(evidence_views if evidence_views is not None else [config or {}]):
        for sha, document in verified_evidence_documents(view).items():
            if sha in retained_documents:
                continue
            retained_documents[sha] = document
            document_id = str(document.get("document_id") or "")
            view_by_document[document_id] = view
            # R20: the namespace that AUTHORIZED this document at delivery
            # time is part of the report's record — a later copy of the same
            # bytes in another vault never rewrites which one the report cites.
            namespace_by_document[document_id] = "personal" if position else "shared"
    safe_quotes: Dict[str, Any] = {}
    dropped_quotes: list = []
    for symbol, snapshot in quotes.items():
        if not isinstance(snapshot, dict):
            continue
        gate = verdicts.get(str(symbol)) or {}
        if gate.get("llm_eligible") is not True:
            reasons = ";".join(str(item) for item in gate.get("reason_codes") or []) or str(gate.get("status") or "no_verdict")
            dropped_quotes.append("{0}:market_governance[{1}]".format(symbol, reasons))
            continue
        safe_quotes[str(symbol)] = {
            "price": snapshot.get("price"),
            "pct_change": snapshot.get("pct_change"),
            "provider": str(snapshot.get("provider") or "")[:64],
            "source_time": str(snapshot.get("source_time"))[:64],
            "governance_status": str(gate.get("status") or "PASS"),
        }
    safe_evidence: Dict[str, Any] = {}
    dropped_evidence: list = []
    local_excerpts: Dict[str, Any] = {}
    # Revalidate claimed bindings against the signal store at execution time.
    # Document hashes or a task's own public label cannot authorize a binding.
    # The delivered SUMMARY always
    # comes from the vault projection itself; any user-supplied summary text
    # is preserved separately as an explicitly-unverified human note.
    from .task_supply import load_research_signals

    symbols = payload.get("symbols")
    if symbols is not None and (not isinstance(symbols, list) or any(not isinstance(s, str) for s in symbols)):
        symbols = []
    lookback = payload.get("signal_lookback_hours")
    bound_signals, binding_status = load_research_signals(
        config, symbols=symbols, signal_ids=payload.get("bound_signal_ids") or [], lookback_hours=lookback)
    task_signal_ids = {item["signal_id"] for item in bound_signals}
    for ref, item in evidence.items():
        if not isinstance(item, dict):
            continue
        sha = str(item.get("sha256") or "")
        input_summary = str(item.get("summary") or "").strip()
        if not _SHA256_RE.fullmatch(sha) or not input_summary:
            dropped_evidence.append("{0}:invalid_contract".format(ref))
            continue
        document = retained_documents.get(sha)
        if document is None:
            dropped_evidence.append("{0}:not_verified_in_vault".format(ref))
            continue
        if str(ref) != str(document.get("document_id") or ""):
            dropped_evidence.append("{0}:ref_document_id_mismatch".format(ref))
            continue
        document_signals = {str(item) for item in (document.get("signal_ids") or [])}
        if not (document_signals & task_signal_ids):
            dropped_evidence.append("{0}:not_associated_with_task".format(ref))
            continue
        if "source_selection" in item:
            from .evidence_excerpts import EvidenceExcerptError, verify_excerpt_selection

            try:
                excerpt = verify_excerpt_selection(
                    view_by_document.get(str(ref)) or (config or {}),
                    item["source_selection"])
                if excerpt["document_id"] != ref:
                    raise EvidenceExcerptError("excerpt belongs to another document")
            except EvidenceExcerptError:
                dropped_evidence.append("{0}:invalid_source_selection".format(ref))
                continue
            # Retain the local review record only; raw source excerpts are not
            # added to the minimized model context or sent to external models.
            local_excerpts[str(ref)] = excerpt
        vault_summary = str(document.get("title") or "").strip() or "vault document"
        vault_summary = vault_summary[:1000]
        entry: Dict[str, Any] = {
            "summary": vault_summary,
            "summary_source": "vault_projection",
            "summary_scope": "title_metadata_only_not_body_analysis",
            "summary_sha256": hashlib.sha256(vault_summary.encode("utf-8")).hexdigest(),
            "sha256": sha,
            "document_id": str(document.get("document_id") or ""),
            "vault_verified": True,
        }
        if input_summary and input_summary != vault_summary:
            entry["human_note"] = input_summary[:1000]
            entry["human_note_status"] = "unverified_human_judgment_not_official_fact"
        safe_evidence[str(ref)] = entry
    safe_context = {
        "quote_snapshots": safe_quotes,
        "evidence_summaries": safe_evidence,
        "context_notes": {
            "delivered_quotes": sorted(safe_quotes.keys()),
            "dropped_quotes": sorted(dropped_quotes),
            "dropped_evidence": sorted(dropped_evidence),
        },
    }
    delivery = {
        "local_excerpt_records": local_excerpts,
        "signal_binding": dict(binding_status, verified_signal_ids=sorted(task_signal_ids)),
        "delivered_quotes": sorted(safe_quotes.keys()),
        "dropped_quotes": sorted(dropped_quotes),
        "delivered_evidence": sorted(safe_evidence.keys()),
        "evidence_namespaces": {ref: namespace_by_document.get(ref, "unrecorded")
                                for ref in sorted(safe_evidence.keys())},
        "dropped_evidence": sorted(dropped_evidence),
        "outbound_sha256": hashlib.sha256(
            json.dumps(safe_context, ensure_ascii=False, sort_keys=True, default=str).encode("utf-8")
        ).hexdigest(),
    }
    return safe_context, delivery


# Stable reasons recorded when the approved projection cannot carry a question.
PROJECTION_REFUSALS = {
    "approved_question_projection_missing": "approved question projection is missing",
    "research_question_missing": "research question is missing from the approved projection",
}


def govern_egress(task: Dict[str, Any], config: Dict[str, Any], *,
                  require_enforced: bool = False) -> Tuple[bool, str, Dict[str, Any], Dict[str, Any]]:
    """Run the shared LLM governance over the task's CURRENT payload.

    Returns ``(allowed, reason, governance_record, safe_payload)``. The safe
    payload is the minimized, approved projection the outbound prompt must be
    built from; it is empty when denied. The projection is the ONLY source of
    the outbound research question: when governance is enabled an approved
    decision without this task's projection, or with a blank question in it,
    blocks before any dispatch. Nothing falls back to the task's own input.
    ``require_enforced`` (external live dispatch) additionally refuses a
    disabled or monitor-only governance before anything is screened.
    """

    payload = dict(task.get("input_payload") or {})
    classification = str(payload.get("data_classification") or "").lower()
    if classification != "public":
        return False, "task input classification is not public", {
            "gate": "classification", "classification": classification, "decision": "denied",
        }, {}
    from .llm_governance import governance_config, prepare_llm_batch

    governance_cfg = governance_config(config)
    if require_enforced and not (governance_cfg["enabled"] and governance_cfg["enforce"]):
        # External LIVE dispatch needs a screened, enforced projection. A
        # disabled or monitor-only (audit without enforcement) governance
        # never admits a live request, whatever the task payload says.
        return False, "external live dispatch requires enabled and enforced llm governance", {
            "gate": "llm_governance_mode", "decision": "denied",
            "reason": "live_requires_enforced_governance",
        }, {}
    carrier = _egress_carrier(task, config)
    approved, safe_payloads, stats = prepare_llm_batch([carrier], config, "research_task")
    if not approved:
        decision = carrier.llm_governance.get("research_task") or {}
        reasons = decision.get("reasons") or ["governance denied external egress"]
        return False, "; ".join(str(item) for item in reasons), {
            "gate": "llm_governance",
            "decision": decision.get("decision", "denied"),
            "reasons": reasons,
            "audit_id": decision.get("audit_id", ""),
        }, {}
    audit_id = str((carrier.llm_governance.get("research_task") or {}).get("audit_id") or "")

    def _refused(reason: str) -> Tuple[bool, str, Dict[str, Any], Dict[str, Any]]:
        return False, PROJECTION_REFUSALS[reason], {
            "gate": "question_projection", "decision": "denied",
            "reason": reason, "audit_id": audit_id,
        }, {}

    if not governance_cfg["enabled"]:
        # Governance disabled (replay only reaches this far): no projection was screened. Only the question
        # itself is passed on; the raw payload is never the safe payload.
        safe = {"summary": payload.get("research_question") or ""}
    else:
        safe = safe_payloads.get(str(task["task_id"]))
        if safe is None:
            return _refused("approved_question_projection_missing")
    if not str(safe.get("summary") or "").strip():
        return _refused("research_question_missing")
    return True, "", {"gate": "llm_governance", "decision": "approved"}, safe


def allowed_evidence_refs(safe_context: Dict[str, Any]) -> list:
    """The ONLY ids a report may cite: the documents delivered in THIS
    request's ``public_context.evidence_summaries``. Both the citation
    contract written into the prompt and the two ``validate_model_output``
    calls read this one function, so the advertised set and the enforced set
    cannot drift apart."""

    return sorted((safe_context.get("evidence_summaries") or {}).keys())


def build_citation_contract(safe_context: Dict[str, Any]) -> Dict[str, Any]:
    """Tell the model, per request, which originals it may cite.

    Derived solely from the round's own context: nothing case-specific lives
    here. Each delivered fact points at its source document's citable id, so
    a fact is cited through the document rather than through its own key."""

    evidence = safe_context.get("evidence_summaries") or {}
    document_by_sha = {str(item.get("sha256") or ""): str(ref) for ref, item in evidence.items()}
    fact_citations = [
        {"fact_key": str(fact.get("fact_key") or ""),
         "evidence_ref": document_by_sha[str(fact.get("document_sha256") or "")]}
        for fact in (safe_context.get("verified_facts") or [])
        if isinstance(fact, dict) and document_by_sha.get(str(fact.get("document_sha256") or ""))]
    return {
        "allowed_evidence_refs": allowed_evidence_refs(safe_context),
        "rule": ("evidence_refs must be a subset of allowed_evidence_refs: copy ids "
                 "character for character, do not shorten, reformat or invent them. "
                 "Values appearing elsewhere in the context (sha256, fact_key, "
                 "excerpt ids, quote symbols) are not citable evidence ids. "
                 "Cite a verified_fact through its evidence_ref from fact_citations. "
                 "If allowed_evidence_refs is empty, return evidence_refs as []."),
        "fact_citations": fact_citations,
    }


def build_user_prompt(task: Dict[str, Any], safe_payload: Dict[str, Any], safe_context: Dict[str, Any],
                      prior_rounds: Optional[list] = None) -> str:
    prompt = {
        "schema_version": WORKER_SCHEMA_VERSION,
        "task_id": task["task_id"],
        "input_version": task["input_version"],
        # The question comes from the approved projection alone (govern_egress
        # has already refused a projection without one).
        "research_question": str(safe_payload.get("summary") or ""),
        "citation_contract": build_citation_contract(safe_context),
        "public_context": safe_context,
    }
    if prior_rounds:
        prompt["prior_rounds"] = prior_rounds
    return json.dumps(prompt, ensure_ascii=False, default=str)


def _task_input_owner(store: TaskStore, task_id: str) -> str:
    """Trusted owner of the task's input, ONLY for tasks the personal entry
    created: the SERVER-SIDE binding row the entry wrote inside the create
    transaction (the session-verified principal, bound by calling-code
    authority). The v1 snapshot proves payload content stayed unchanged —
    never that an origin field was issued by the personal session, which is
    exactly why ownership lives in a record business input cannot write.
    Normal/pipeline/historical tasks have no binding → shared view only."""
    from .personal_evidence import PERSONAL_ORIGIN_VIA

    binding = store.input_owner_binding(task_id)
    if binding and str(binding.get("via") or "") == PERSONAL_ORIGIN_VIA:
        return str(binding.get("owner") or "").strip()
    return ""


def freeze_approved_fact_bundle(task: Dict[str, Any], config: Dict[str, Any],
                                safe_context: Dict[str, Any],
                                delivery: Dict[str, Any],
                                evidence_views: Optional[list] = None) -> Tuple[Dict[str, Any], Dict[str, Any], Optional[Dict[str, Any]]]:
    """R13: freeze the attempt's fact bundle over an ASSEMBLED safe context.

    Payload-declared facts with no host-policy basis and registry-denied
    sources are excluded with recorded reasons (A60/A61); only still-
    deliverable bundle facts enter the minimized model context. The bundle
    records the EXACT outbound payload hash (A63) with the SAME canonical
    digest the delivery record shows. Returns the (possibly extended)
    context, the (possibly extended) delivery record, and the bound bundle
    (None when the payload declares no facts). Every caller re-runs this
    over the CURRENT payload/context — a rebuild that forgets it would let
    the delivery record claim facts a later round never carried.

    ``evidence_views``: the task's trusted namespace views for selector
    verification. The excerpt's source document must ALSO pass the same
    task-association rule the safe-context assembly applies to evidence
    summaries — a fact never rides the request while its source document is
    honestly reported as not delivered."""
    payload = task.get("input_payload") or {}
    payload_facts = payload.get("approved_facts") or []
    fact_selectors = [item for item in payload_facts
                      if isinstance(item, dict) and "excerpt_sha256" in item]
    fact_records = [item for item in payload_facts
                    if isinstance(item, dict) and "excerpt_sha256" not in item]
    if not fact_selectors and not fact_records:
        return safe_context, delivery, None
    from .fact_bundle import bind_outbound_payload, build_research_fact_bundle, payload_digest
    from .task_supply import load_research_signals

    symbols = payload.get("symbols")
    if symbols is not None and (not isinstance(symbols, list) or any(not isinstance(s, str) for s in symbols)):
        symbols = []
    bound_signals, _binding = load_research_signals(
        config, symbols=symbols, signal_ids=payload.get("bound_signal_ids") or [],
        lookback_hours=payload.get("signal_lookback_hours"))
    bundle = build_research_fact_bundle(
        config, task, fact_selectors=fact_selectors,
        extra_facts=fact_records, evidence_views=evidence_views,
        association_signal_ids={item["signal_id"] for item in bound_signals})
    # Only STILL-DELIVERABLE bundle facts enter the minimized model context;
    # exclusions live in the audit, never in the prompt.
    delivered_facts = [dict(fact, content=str(fact.get("content") or "")[:1000])
                       for fact in bundle.get("facts") or []]
    if delivered_facts:
        safe_context = dict(safe_context)
        safe_context["verified_facts"] = delivered_facts
    # A63: bind the payload hash AFTER the final context is assembled, with
    # the SAME canonical digest the delivery record shows.
    outbound_hash = payload_digest(safe_context)
    bundle = bind_outbound_payload(bundle, safe_context)
    delivery = dict(delivery, fact_bundle_id=bundle["bundle_id"],
                    outbound_sha256=outbound_hash)
    return safe_context, delivery, bundle


def _link_context_attempt(model_call: Dict[str, Any], exc: BaseException) -> None:
    """Bind this round's prepared context to the attempt the typed error names.

    The invocation row is the structured delivery credential; the review must
    never pair a context with an attempt from a previous run. A typed failure
    carries its ``attempt_id``; the fallback in the projection uses the
    round's ``prepared_at`` window."""
    attempt_id = str(getattr(exc, "attempt_id", "") or "")
    records = model_call.get("context_rounds")
    if attempt_id and isinstance(records, list) and records:
        records[-1]["attempt_id"] = attempt_id


def _stop_for_cancelled_ancestor(store: TaskStore, task: Dict[str, Any],
                                 worker_id: str,
                                 model_call: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """Refuse to spend a model call when an ancestor is cancelled.

    A partial cancellation can commit the ROOT while the descendant pass has
    not yet recorded the request on this child (the child may even still be
    leased to us). The child must not become a live payer in that window: the
    persistent ``cancel_requested`` flag is written here, at the worker's own
    checkpoint, and no outbound request or invocation row is created. An
    already-terminal child keeps its result untouched."""
    from .subtask_graph import cancelled_ancestor  # no module cycle

    ancestor = cancelled_ancestor(store, task)
    if ancestor is None:
        return None
    task_id = str(task["task_id"])
    current = store.get_task(task_id)
    if current["status"] not in TERMINAL_STATUSES and not current.get("cancel_requested"):
        try:
            store.request_cancel(task_id, actor=str(worker_id),
                                 reason="ancestor {0} was cancelled".format(ancestor),
                                 expected_version=int(current["version"]))
        except TaskRuntimeError:
            # The row moved between the read and the write (or is already
            # terminal): the cancellation itself is still enforced below.
            pass
    try:
        # The worker's own checkpoint lands the terminal state in THIS lease,
        # exactly like the normal per-round cancellation point. A stale
        # fencing token means someone else owns the row now; still no dispatch.
        store.cancel_if_requested(task_id, worker_id=worker_id,
                                  fencing_token=task["fencing_token"])
    except TaskRuntimeError:
        pass
    model_call["cancelled_by_ancestor"] = str(ancestor)
    model_call["error"] = "ancestor {0} cancellation; no outbound permitted".format(ancestor)
    return {"status": "cancelled", "model_call": model_call,
            "cancelled_by_ancestor": str(ancestor)}


def run_research_task(
    store: TaskStore,
    task_id: str,
    *,
    worker_id: str,
    config: Optional[Dict[str, Any]] = None,
    ttl_seconds: int = 120,
    max_rounds: int = MAX_RESEARCH_ROUNDS,
    approved_role_prompt_sha256: str = "",
    prior_role_results: Optional[list] = None,
) -> Dict[str, Any]:
    """Normal worker entry: the research run plus its one observability record.

    R23 sampling hooks the NORMAL run, not a side channel: whatever path the
    task takes (terminal, blocked, awaiting-human, exception) exactly one
    structured line is offered to :func:`emit_observability_log`, carrying
    identifiers and a stable error code only. With sampling off (the
    default) that call returns None and writes nothing, so the research run
    and its audit rows are exactly what they were before this wrapper.
    """
    try:
        return _run_research_task(
            store, task_id, worker_id=worker_id, config=config, ttl_seconds=ttl_seconds,
            max_rounds=max_rounds, approved_role_prompt_sha256=approved_role_prompt_sha256,
            prior_role_results=prior_role_results)
    finally:
        _emit_task_record(store, task_id, worker_id, config)


def _emit_task_record(store: TaskStore, task_id: str, worker_id: str,
                      config: Optional[Dict[str, Any]]) -> None:
    """Best effort: an observability record must never change the run."""
    try:
        from .observability import emit_observability_log, error_code, observability_settings

        if not isinstance(config, dict) or not observability_settings(config)["sampling_enabled"]:
            return  # sampling off: no read, no output
        task = None
        try:
            task = store.get_task(task_id)
        except Exception:  # noqa: BLE001 — the record then carries no state
            task = None
        state = str((task or {}).get("status") or "")
        record = {"task_id": str(task_id), "worker_id": worker_id, "status": state,
                  "event_type": "research_task_finished",
                  "count": int((task or {}).get("attempt_count") or 0)}
        if state == "blocked" or state == "failed":
            record["error_code"] = error_code((task or {}).get("last_error"))
        emit_observability_log("research_task_finished", record, config=config)
    except Exception:  # noqa: BLE001 — never let observation break the run
        return


def _run_research_task(
    store: TaskStore,
    task_id: str,
    *,
    worker_id: str,
    config: Optional[Dict[str, Any]] = None,
    ttl_seconds: int = 120,
    max_rounds: int = MAX_RESEARCH_ROUNDS,
    approved_role_prompt_sha256: str = "",
    prior_role_results: Optional[list] = None,
) -> Dict[str, Any]:
    """Run one leased task to a terminal, blocked, or awaiting-human state.

    Live tasks step in bounded rounds: the model either returns its final
    note or requests data through whitelisted read-only intents; executed
    results are fed back and the next round re-runs the full governance and
    context verification. The round budget bounds total model attempts.
    Replay tasks stay single-shot (a recorded final answer).
    """

    config = config or {}
    max_rounds = max(1, int(max_rounds))
    runtime_cfg = config.get("task_runtime") or {}
    # Plan budget 4.2: a case's total wall-clock time is bounded (default 10
    # minutes); retries live inside the same budget and never extend it.
    try:
        case_time_limit = max(60, int(runtime_cfg.get("case_time_limit_seconds") or 600))
    except (TypeError, ValueError):
        case_time_limit = 600
    task = store.get_task(task_id)
    # R17/A76 (defense in depth): a task bound to a role flow belongs to the
    # role orchestrator alone — the Python full chain must not advance it.
    # The primary protection is the claim-path exclusion; this entry check
    # keeps a misrouted hand-off from spending even one attempt.
    payload = task.get("input_payload") or {}
    role_step = payload.get("role_step") or {}
    role_owned = task.get("parent_task_id") and store.is_role_owned(task_id)
    if payload.get("role_flow") or ((role_step or role_owned) and not approved_role_prompt_sha256):
        return {
            "status": "refused_role_flow",
            "model_call": {"mode": str(task.get("execution_mode") or "replay"),
                           "called": False, "rounds": [], "steps": []},
            "error": "role_flow_not_owned_by_full_chain",
        }
    system_prompt = _SYSTEM_PROMPT
    if approved_role_prompt_sha256:
        role_text = str(payload.get("role_prompt") or "")
        if (not role_owned or role_step.get("role_id") != task.get("role_id")
                or role_step.get("role_prompt_sha256") != approved_role_prompt_sha256
                or hashlib.sha256(role_text.encode("utf-8")).hexdigest() != approved_role_prompt_sha256):
            raise ResearchWorkerError("role step prompt does not match the approved artifact")
        system_prompt += "\n\nRole instructions:\n" + role_text
    store.mark_running(task_id, worker_id=worker_id, fencing_token=task["fencing_token"], expected_version=task["version"])
    task = store.get_task(task_id)
    # The task's trusted evidence namespaces: the base vault plus the input
    # owner's personal namespace when one exists. The owner comes from the
    # store's own v1 snapshot record — never from the payload — so shared
    # sources keep verifying while personal evidence resolves WITHOUT a
    # hand-passed config (the production claim path passes only the app
    # config).
    from .personal_evidence import task_evidence_views

    evidence_views = task_evidence_views(config, _task_input_owner(store, task_id))
    started = time.perf_counter()

    model_call: Dict[str, Any] = {
        "mode": str(task.get("execution_mode") or "live"),
        "provider": "",
        "model": "",
        "request_model": "",
        "called": False,
        "usage": {},
        "duration_seconds": 0.0,
        "prompt_version": RESEARCH_PROMPT_VERSION,
        "rounds": [],
        # One entry per dispatched round: the EXACT outbound context prepared
        # for that round (refs + drop reasons) and its hashes. A reviewer binds
        # each context summary to the invocation attempt of the SAME round
        # instead of inferring delivery from the global ``called`` flag.
        "context_rounds": [],
    }
    # R28/KONM-164: each persisted record states, per round, whether that
    # round actually reached the client boundary. This is separate from the
    # field-permission fact in ``governance`` (which may stay ``approved``
    # while the local minimization gate refuses the assembled text) and from
    # the free-text ``error``. Earlier dispatched rounds stay listed when a
    # later round is stopped before dispatch.
    dispatch: Dict[str, Any] = {"round": 0, "state": "not_started", "rounds": []}
    model_call["dispatch"] = dispatch
    if approved_role_prompt_sha256:
        model_call["role_prompt_sha256"] = approved_role_prompt_sha256
    # A cancelled/partially-cancelled ancestor forbids ANY outbound work here,
    # even while this child is still leased to us: dispatch now would spend
    # budget and create an invocation row inside the cancellation's recovery
    # window. Checked before egress and before the first round.
    ancestor_stop = _stop_for_cancelled_ancestor(store, task, worker_id, model_call)
    if ancestor_stop is not None:
        return ancestor_stop
    # R02/F04: a lease renewal failure during ANY call revokes this worker's
    # right to start NEW outbound requests, even if the between-rounds renewal
    # would happen to succeed afterwards.
    heartbeat_state: Dict[str, Any] = {"healthy": True, "beats": 0}

    def _renew_or_fail() -> Optional[Dict[str, Any]]:
        """Renew the lease; on failure record it and return the PERSISTED result.

        Returns None when the renewal succeeded. The returned status comes from
        the store (the failure may have requeued or cancelled the task, not
        necessarily terminated it) — never a guessed terminal label.
        """

        try:
            store.renew_lease(task_id, worker_id=worker_id, fencing_token=task["fencing_token"], ttl_seconds=ttl_seconds)
            return None
        except TaskRuntimeError as exc:
            model_call["error"] = "lease renewal failed: {0}".format(exc)
            fresh = store.fail(task_id, worker_id=worker_id, fencing_token=task["fencing_token"],
                               error=str(model_call["error"]), retryable=True, model_call=model_call)
            return {"status": str(fresh.get("status") or "failed"), "model_call": model_call,
                    "error": str(model_call["error"])}

    def _start_round(round_index: int) -> None:
        """Open this round's dispatch entry before any gate can stop it."""

        dispatch["round"] = int(round_index)
        dispatch["state"] = "pending"
        dispatch["rounds"].append({"round": int(round_index), "state": "pending",
                                   "reserved": False, "attempt_id": ""})

    def _mark_dispatch(round_index: int, *, reserved: bool = False,
                       attempt_id: str = "") -> None:
        """Record what THIS round reached: reservation and/or dispatched row."""

        if not dispatch["rounds"] or dispatch["rounds"][-1].get("round") != int(round_index):
            return
        entry = dispatch["rounds"][-1]
        if reserved:
            entry["reserved"] = True
        if attempt_id:
            entry["state"] = "dispatched"
            entry["attempt_id"] = str(attempt_id)
            dispatch["state"] = "dispatched"

    def _finalize_dispatch() -> None:
        """A stop before dispatch records the current round as not_dispatched."""

        if dispatch["state"] == "pending":
            dispatch["state"] = "not_dispatched"
            if dispatch["rounds"]:
                dispatch["rounds"][-1]["state"] = "not_dispatched"
        elif dispatch["state"] == "not_started":
            dispatch["state"] = "not_dispatched"

    def _fail(error: str, *, retryable: bool) -> Dict[str, Any]:
        _finalize_dispatch()
        model_call["duration_seconds"] = round(time.perf_counter() - started, 3)
        fresh = store.fail(task_id, worker_id=worker_id, fencing_token=task["fencing_token"],
                           error=error, retryable=retryable, model_call=model_call)
        # R01/F05: report what the store actually persisted. A retryable
        # failure with attempts left REQUEUES (queued) and a cancel that
        # landed mid-run CANCELS; "failed" is only one of the outcomes.
        return {"status": str(fresh.get("status") or "failed"), "model_call": model_call, "error": error}

    def _blocked(reason: str, governance: Dict[str, Any], *,
                 stop: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        _finalize_dispatch()
        model_call["governance"] = governance
        model_call["error"] = reason
        # Machine-readable stop gate, kept separate from the field-permission
        # fact above: governance may say ``approved`` while the assembled text
        # is refused locally, and readers must be able to tell those apart
        # without parsing the prose error. Only stable codes/labels go here —
        # never the refused text or a private path.
        record = dict(stop or {})
        if not record:
            record = {"gate": str(governance.get("gate") or "unknown"),
                      "decision": str(governance.get("decision") or "denied")}
            # Only a stable code is copied; prose denial reasons may quote the
            # payload or a restricted entity, so they stay in ``error``/the
            # governance record instead of the structured stop.
            stable_reason = str(governance.get("reason") or "")
            if re.fullmatch(r"[a-z0-9_]+", stable_reason):
                record["reason"] = stable_reason
        if dispatch["round"]:
            record.setdefault("round", int(dispatch["round"]))
        model_call["stop"] = record
        model_call["duration_seconds"] = round(time.perf_counter() - started, 3)
        fresh = store.mark_blocked(task_id, worker_id=worker_id, fencing_token=task["fencing_token"],
                                   error=reason, model_call=model_call)
        return {"status": str(fresh.get("status") or STATUS_BLOCKED), "model_call": model_call, "error": reason}

    def _invoke_model(user_prompt: str, round_index: int) -> Tuple[str, Dict[str, Any]]:
        """One model attempt; returns (raw_text, per_round_record_without_results).

        R02: every call walks the outbound attempt chain — the budget is
        reserved (existing atomic reservation), the attempt row is written
        (prepared) and marked dispatched BEFORE the request can leave, the
        lease is heartbeated on a separate connection during the call, and the
        terminal attempt record captures whether the request provably never
        left (sent=no), reached the provider (sent=yes), or may have been sent
        with no answer (outcome_unknown — never auto-retried).
        """
        from .pi_runtime import call_pi_agent
        from .model_operations import response_metadata

        llm_cfg = _get_llm_config(config)
        provider = {}
        for candidate in llm_cfg.get("providers", []):
            provider = candidate
            break
        provider_name = str(provider.get("name") or "deepseek_primary")
        request_model = str(provider.get("model") or llm_cfg.get("model") or "")
        if not model_call["provider"]:
            model_call["provider"] = provider_name
        if not model_call["request_model"]:
            model_call["request_model"] = request_model
        attempt = {
            "round": round_index,
            "provider": provider_name,
            "request_model": request_model,
            "prompt_sha256": hashlib.sha256(user_prompt.encode("utf-8")).hexdigest(),
            "started_at": now_iso(),
        }
        # Atomic budget reservation: today's attempt events are counted and
        # this attempt recorded in ONE transaction, so concurrent workers can
        # never both spend the last slot. The recorded event is the audit
        # trail even when the outcome stays unknown.
        #
        # Cancellation takes the SAME cross-process graph lock, so the pair
        # (persistent cancellation state, reservation + dispatch decision) has
        # one committed order: either the cancellation committed first and is
        # re-read here (refused, nothing reserved), or this round's
        # reservation/dispatch precedes it and the call was legitimately in
        # flight (the next checkpoint stops the task). A prompt checkpoint that
        # commits a cancellation between the between-rounds check and this
        # point therefore cannot let a payer start.
        from .budget_guard import reserve_model_attempt
        from .subtask_graph import cancelled_ancestor, dispatch_boundary

        with dispatch_boundary(store):
            fresh = store.get_task(task_id)
            cancelled_in = cancelled_ancestor(store, fresh)
            if cancelled_in is not None:
                raise _DispatchCancelled(cancelled_in)
            reservation = reserve_model_attempt(
                store, config, task_id, worker_id=worker_id,
                fencing_token=task["fencing_token"], attempt=attempt)
            if not reservation.get("reserved"):
                raise _BudgetExhausted(reservation)
            _mark_dispatch(round_index, reserved=True)
            from .task_runtime.store import ATTEMPT_FAILED_KNOWN, ATTEMPT_OUTCOME_UNKNOWN, ATTEMPT_SUCCEEDED

            provider_timeout = int(provider.get("timeout") or llm_cfg.get("timeout") or 60)
            deadline = call_deadline_seconds(
                provider_timeout=provider_timeout, case_time_limit=case_time_limit,
                elapsed_seconds=time.perf_counter() - started)
            if deadline <= 0:
                # The case budget is exhausted before dispatch: provably not
                # sent, so this is a safe retryable failure, not an unknown
                # outcome.
                raise ModelCallNotSent(
                    RuntimeError("case deadline exhausted before model dispatch"),
                    "sent=no stage=preflight")
            invocation = store.prepare_invocation_attempt(
                task_id, worker_id=worker_id, fencing_token=task["fencing_token"],
                round_index=round_index, provider=provider_name,
                request_model=request_model, prompt_sha256=attempt["prompt_sha256"],
                budget_event_id=str(reservation.get("event_id") or ""),
                deadline_seconds=deadline)
            attempt_id = str(invocation["attempt_id"])
            store.mark_invocation_dispatched(attempt_id, worker_id=worker_id,
                                             fencing_token=task["fencing_token"])
            _mark_dispatch(round_index, attempt_id=attempt_id)
        round_started = time.perf_counter()
        runner = None
        try:
            with lease_heartbeat(store.db_path, task_id, worker_id=worker_id,
                                 fencing_token=task["fencing_token"],
                                 ttl_seconds=ttl_seconds) as heartbeat:
                runner = heartbeat
                response = call_pi_agent(
                    system_prompt=system_prompt,
                    user_content=user_prompt,
                    provider=provider,
                    config=config,
                    role_id=str(task.get("role_id") or "research_analyst"),
                    timeout=deadline,
                )
        except BaseException as exc:
            sent, stage = classify_exception(exc)
            error_text = "{0}: {1}".format(type(exc).__name__, str(exc)[:500])
            if runner is not None:
                heartbeat_state["healthy"] = runner.healthy
                heartbeat_state["beats"] = runner.beats
            try:
                store.complete_invocation_attempt(
                    attempt_id, worker_id=worker_id, fencing_token=task["fencing_token"],
                    state=(ATTEMPT_OUTCOME_UNKNOWN if sent == "unknown" else ATTEMPT_FAILED_KNOWN),
                    sent=sent, error=error_text,
                    heartbeat_beats=(runner.beats if runner else 0),
                    heartbeat_healthy=(runner.healthy if runner else True))
            except TaskRuntimeError:
                # The lease was lost during the call: the attempt row stays
                # dispatched and crash recovery will classify it; the typed
                # exception below still drives the task-level outcome (whose
                # own store write may then fail with fencing, as before).
                pass
            typed = classify_to_exception(exc)
            typed.attempt_id = attempt_id
            raise typed from exc
        heartbeat_state["healthy"] = runner.healthy if runner else True
        heartbeat_state["beats"] = (runner.beats if runner else 0)
        store.complete_invocation_attempt(
            attempt_id, worker_id=worker_id, fencing_token=task["fencing_token"],
            state=ATTEMPT_SUCCEEDED, sent="yes",
            heartbeat_beats=(runner.beats if runner else 0),
            heartbeat_healthy=(runner.healthy if runner else True))
        meta = response_metadata(response)
        record = {
            **attempt,
            "attempt_id": attempt_id,
            "actual_model": str(meta.get("model") or "unknown"),
            "request_id": str(meta.get("request_id") or ""),
            "usage": dict(meta.get("usage") or {}),
            "duration_seconds": round(time.perf_counter() - round_started, 3),
            "ended_at": now_iso(),
            "budget_reservation": {
                "calls_today": reservation.get("calls_today"),
                "limit": reservation.get("limit"),
            },
        }
        return str(response), record

    # --- Egress gate: re-run on EVERY attempt over the current payload. ---
    # Runs for replay too: a recorded answer still must not enter the task
    # from a denied payload, and the delivery record must exist for all modes.
    live_egress = model_call["mode"] != "replay"
    allowed, reason, governance, safe_payload = govern_egress(task, config, require_enforced=live_egress)
    if not allowed:
        return _blocked(reason, governance)
    safe_context, delivery = build_safe_research_context(task.get("input_payload") or {}, config=config,
                                                          evidence_views=evidence_views)
    model_call["context_delivery"] = delivery
    model_call["outbound_context"] = safe_context
    # R13: freeze the attempt's fact bundle and bind the EXACT outbound
    # payload hash (A63) — the model context is provably the approved
    # payload. Payload-declared facts with no host-policy basis and
    # registry-denied sources are excluded here with recorded reasons
    # (A60/A61); the bundle snapshot rides the model_call audit.
    try:
        safe_context, delivery, bundle = freeze_approved_fact_bundle(
            task, config, safe_context, delivery, evidence_views=evidence_views)
        model_call["context_delivery"] = delivery
        model_call["outbound_context"] = safe_context
        if bundle is not None:
            model_call["fact_bundle"] = bundle
    except FactBundleError as exc:
        model_call["fact_bundle_error"] = str(exc)[:300]

    if model_call["mode"] == "replay":
        # Single recorded final answer; no rounds, no model entry.
        try:
            payload = task.get("input_payload") or {}
            replay = payload.get("replay_response")
            if not isinstance(replay, dict):
                raise ResearchWorkerError("replay task has no recorded replay_response")
            raw_text = json.dumps(replay, ensure_ascii=False)
            model_call["replay_source"] = "task_input_payload"
        except Exception as exc:
            model_call["error"] = "{0}: {1}".format(type(exc).__name__, str(exc)[:500])
            return _fail(model_call["error"], retryable=True)
    else:
        # ---- bounded multi-round live loop ----
        prior_rounds: list = []
        final_output: Optional[Dict[str, Any]] = None
        for round_index in range(1, max_rounds + 1):
            current = store.cancel_if_requested(task_id, worker_id=worker_id, fencing_token=task["fencing_token"])
            if current["status"] == "cancelled":
                return {"status": "cancelled", "model_call": model_call}
            ancestor_stop = _stop_for_cancelled_ancestor(store, current, worker_id, model_call)
            if ancestor_stop is not None:
                return ancestor_stop
            elapsed = time.perf_counter() - started
            if elapsed > case_time_limit:
                return _fail(
                    "case time limit exceeded after {0:.0f}s (limit {1}s); no further model rounds".format(
                        elapsed, case_time_limit),
                    retryable=False)
            if not heartbeat_state.get("healthy", True):
                # F04: a heartbeat renewal failed during a previous call. The
                # in-flight outcome was already recorded; this worker must not
                # dispatch anything new. The task requeues for a fresh lease.
                model_call["error"] = "lease heartbeat failed during a model call; no new outbound permitted"
                model_call["lease_heartbeat"] = dict(heartbeat_state)
                fresh = store.fail(task_id, worker_id=worker_id,
                                   fencing_token=task["fencing_token"],
                                   error=str(model_call["error"]), retryable=True,
                                   model_call=model_call)
                return {"status": str(fresh.get("status") or "failed"),
                        "model_call": model_call, "error": str(model_call["error"])}

            # This round now has an explicit dispatch entry: whatever stops
            # it later, the record says whether THIS round reached a client.
            _start_round(round_index)
            if round_index > 1:
                # Governance and context verification re-run on every round
                # over the current payload — never only once at task start.
                allowed, reason, governance, safe_payload = govern_egress(
                    task, config, require_enforced=live_egress)
                if not allowed:
                    return _blocked(reason, governance)
                safe_context, delivery = build_safe_research_context(task.get("input_payload") or {}, config=config,
                                                                      evidence_views=evidence_views)
                # The fact bundle re-freezes per round (A62: selectors
                # re-verify against the CURRENT vault), so a later round's
                # prompt carries the same approved facts — a rebuild without
                # this would silently drop them after round one.
                try:
                    safe_context, delivery, bundle = freeze_approved_fact_bundle(
                        task, config, safe_context, delivery, evidence_views=evidence_views)
                    if bundle is not None:
                        model_call["fact_bundle"] = bundle
                except FactBundleError as exc:
                    model_call["fact_bundle_error"] = str(exc)[:300]
                model_call["context_delivery"] = delivery
                model_call["outbound_context"] = safe_context

            if prior_role_results:
                allowed_refs = safe_context.get("evidence_summaries") or {}
                safe_context = dict(safe_context, prior_role_drafts=[
                    {**result, "evidence_refs": [ref for ref in result["evidence_refs"] if ref in allowed_refs]}
                    for result in prior_role_results
                ])
            user_prompt = build_user_prompt(task, safe_payload, safe_context, prior_rounds=prior_rounds)
            try:
                assert_payload_external_safe(user_prompt)
            except ExternalMinimizationRejected as exc:
                # Field permission stays whatever the shared governance said
                # (normally ``approved``); the local gate is the actual stop.
                return _blocked(str(exc), governance,
                                stop={"gate": "external_minimization", "decision": "denied",
                                      "reason": exc.code})
            except ResearchWorkerError as exc:
                return _blocked(str(exc), governance)
            renewal_failure = _renew_or_fail()
            if renewal_failure is not None:
                return renewal_failure
            # Bind THIS round's outbound context to the invocation attempt the
            # same round is about to write. The context is what actually left
            # with this prompt; an earlier round's context must never be read
            # as evidence of a later (failed) send, and a prepared context with
            # no attempt row is not a delivery at all.
            model_call["context_rounds"].append({
                "round": round_index,
                "prepared_at": now_iso(),
                # Lease identity of THIS attempt: the review pairs the context
                # with an invocation row only when worker + fencing token
                # match, so a retry after requeue (same round, same second)
                # can never borrow the previous lease's sending credential.
                "worker_id": str(worker_id),
                "fencing_token": int(task.get("fencing_token") or 0),
                "delivery": delivery,
                "outbound_context_sha256": hashlib.sha256(
                    json.dumps(safe_context, ensure_ascii=False, sort_keys=True,
                               separators=(",", ":"), default=str).encode("utf-8")).hexdigest(),
                "user_prompt_sha256": hashlib.sha256(user_prompt.encode("utf-8")).hexdigest(),
            })
            try:
                raw_text, round_record = _invoke_model(user_prompt, round_index)
                # Exact link from this round's prepared context to the attempt
                # row the call wrote (the review reads `sent` from it).
                model_call["context_rounds"][-1]["attempt_id"] = str(round_record["attempt_id"])
                model_call["called"] = True
                model_call["model"] = round_record["actual_model"]
                model_call["budget"] = dict(round_record.get("budget_reservation") or {})
                if round_record.get("request_id"):
                    model_call["request_id"] = round_record["request_id"]
                # Top-level usage aggregates every round; per-round detail stays
                # in the round records.
                for key, value in (round_record.get("usage") or {}).items():
                    current = model_call["usage"].get(key)
                    if isinstance(value, (int, float)) and isinstance(current, (int, float)):
                        model_call["usage"][key] = current + value
                    elif key not in model_call["usage"]:
                        model_call["usage"][key] = value
            except _DispatchCancelled as exc:
                # The cancellation was committed before this round reserved or
                # dispatched anything. Land this worker's own terminal state and
                # report it as cancelled — never as a retryable failure.
                stop = _stop_for_cancelled_ancestor(store, store.get_task(task_id),
                                                    worker_id, model_call)
                if stop is not None:
                    return stop
                model_call["cancelled_by_ancestor"] = str(exc.cancelled_id)
                model_call["error"] = "task cancelled before dispatch; no outbound permitted"
                return {"status": "cancelled", "model_call": model_call,
                        "cancelled_by_ancestor": str(exc.cancelled_id)}
            except _BudgetExhausted as exc:
                model_call["budget"] = dict(exc.decision)
                return _blocked(exc.decision.get("reason") or "budget exhausted",
                                {"gate": "budget", "decision": "denied",
                                 "budget": dict(exc.decision)})
            except ModelCallNotSent as exc:
                # A06: the request provably never left this machine (pre-send
                # failure). A bounded retry is safe; the attempt chain already
                # records sent=no.
                _link_context_attempt(model_call, exc)
                model_call["error"] = "{0}: {1}".format(type(exc.original).__name__, str(exc.original)[:500])
                model_call["lease_heartbeat"] = dict(heartbeat_state)
                return _fail(model_call["error"], retryable=True)
            except ModelOutcomeUnknown as exc:
                # A07/A08: the request may have reached the provider with no
                # usable answer. Budget stays held, the attempt enters
                # reconciliation, and the task blocks — NO auto re-dispatch.
                _link_context_attempt(model_call, exc)
                model_call["error"] = "{0}: {1}".format(type(exc.original).__name__, str(exc.original)[:500])
                model_call["lease_heartbeat"] = dict(heartbeat_state)
                return _blocked(
                    "model invocation outcome unknown (attempt {0}); manual reconciliation required before any retry".format(
                        getattr(exc, "attempt_id", "")),
                    {"gate": "invocation_outcome_unknown", "decision": "denied",
                     "attempt_id": getattr(exc, "attempt_id", ""),
                     "sent": "unknown"})
            except ModelKnownFailure as exc:
                # The provider answered definitively (auth/quota/rejection or
                # an unusable response). The charge outcome is the provider's
                # statement; retrying is a deliberate decision above this
                # layer, so the task does not auto-requeue.
                _link_context_attempt(model_call, exc)
                model_call["error"] = "{0}: {1}".format(type(exc.original).__name__, str(exc.original)[:500])
                model_call["lease_heartbeat"] = dict(heartbeat_state)
                return _fail(model_call["error"], retryable=False)
            except Exception as exc:
                model_call["error"] = "{0}: {1}".format(type(exc).__name__, str(exc)[:500])
                return _fail(model_call["error"], retryable=not _is_auth_error(exc))

            try:
                parsed = _parse_llm_json(raw_text)
                output = parsed[0] if isinstance(parsed, list) and parsed else parsed
                allowed_refs = allowed_evidence_refs(safe_context)
                output = validate_model_output(output, allowed_evidence_refs=allowed_refs)
                claimed_task_id = str(output.get("task_id") or task_id)
                if claimed_task_id != task_id:
                    raise IntentValidationError("model output task_id does not match this task")
                output["task_id"] = task_id
            except Exception as exc:
                return _fail("model output failed validation: {0}: {1}".format(
                    type(exc).__name__, str(exc)[:400]), retryable=True)

            query_intents = [intent for intent in (output.get("requested_intents") or [])
                             if str(intent.get("action") or "") in QUERY_INTENT_ACTIONS]
            if query_intents and round_index < max_rounds:
                broker = ProtocolBroker(public_context=safe_context)
                intent_results: list = []
                for intent in query_intents:
                    try:
                        intent_results.append(broker.execute_intent(intent))
                    except IntentValidationError as exc:
                        intent_results.append({
                            "status": "rejected", "action": str(intent.get("action") or ""),
                            "error": str(exc)[:300],
                        })
                round_record = {**round_record, "final": False,
                                "provisional_summary": str(output.get("summary") or "")[:500],
                                "intent_results": intent_results}
                model_call["rounds"].append(round_record)
                store.record_research_round(task_id, worker_id=worker_id,
                                            fencing_token=task["fencing_token"], record=round_record)
                prior_rounds = prior_rounds + [{
                    "round": round_index,
                    "provisional_summary": round_record["provisional_summary"],
                    "intent_results": intent_results,
                }]
                continue
            model_call["rounds"].append({**round_record, "final": True})
            if query_intents:
                # The last round still requested data it never received: the
                # provisional note must not masquerade as a final answer.
                return _fail(
                    "round budget exhausted after {0} rounds; unfulfilled data requests remain".format(max_rounds),
                    retryable=False)
            final_output = output
            break
        if final_output is None:
            return _fail(
                "round budget exhausted after {0} rounds; no final note produced".format(max_rounds),
                retryable=False)
        output = final_output
        raw_text = ""  # final note already parsed and validated per round

    if model_call["mode"] != "replay":
        model_call["duration_seconds"] = round(time.perf_counter() - started, 3)

    if model_call["mode"] == "replay":
        # Replay parsing/validation mirrors the live contract.
        model_call["duration_seconds"] = round(time.perf_counter() - started, 3)
        try:
            parsed = _parse_llm_json(raw_text)
            output = parsed[0] if isinstance(parsed, list) and parsed else parsed
            safe_context, delivery = build_safe_research_context(task.get("input_payload") or {}, config=config,
                                                                  evidence_views=evidence_views)
            # The re-verified context must include the SAME frozen facts the
            # delivery record reports, or the quality gate below would judge
            # the report against a context that dropped them.
            try:
                safe_context, delivery, bundle = freeze_approved_fact_bundle(
                    task, config, safe_context, delivery, evidence_views=evidence_views)
                model_call["context_delivery"] = delivery
                model_call["outbound_context"] = safe_context
                if bundle is not None:
                    model_call["fact_bundle"] = bundle
            except FactBundleError as exc:
                model_call["fact_bundle_error"] = str(exc)[:300]
            allowed_refs = allowed_evidence_refs(safe_context)
            output = validate_model_output(output, allowed_evidence_refs=allowed_refs)
            claimed_task_id = str(output.get("task_id") or task_id)
            if claimed_task_id != task_id and claimed_task_id != "placeholder":
                raise IntentValidationError("model output task_id does not match this task")
            output["task_id"] = task_id
        except Exception as exc:
            return _fail("model output failed validation: {0}: {1}".format(
                type(exc).__name__, str(exc)[:400]), retryable=True)

    # ---- R06 quality gate: specific claims must be cited (A30/A31/A32) ----
    # Runs for BOTH modes on the validated output. A specific (numeric) claim
    # with no citations cannot complete the research: the draft is preserved
    # as an evidence gap on the blocked record. Uncited GAP statements are
    # fine — unknowns assert nothing. Cited numbers missing from the delivered
    # context are flagged for review (A32), not silently trusted.
    from .research_quality import assess_draft, context_text_for_quality

    quality = assess_draft(output, context_text=context_text_for_quality(safe_context or {}))
    output["quality"] = quality
    if quality["verdict"] == "insufficient_evidence":
        model_call["quality"] = quality
        model_call["evidence_gap_draft"] = output
        return _blocked(
            "specific findings carry numbers without any citation; the draft is "
            "saved as an evidence gap, not a completed analysis",
            {"gate": "evidence_quality", "decision": "denied",
             "unsupported_specific": [str(item.get("text") or "")[:200]
                                      for item in quality["unsupported_specific_claims"]],
             "quality_score": quality["score"]})

    broker_results: list = []
    for intent in output.get("requested_intents") or []:
        try:
            safe_context = model_call.get("outbound_context") or {}
            broker = ProtocolBroker(public_context=safe_context)
            broker_results.append(broker.execute_intent(intent))
        except IntentValidationError as exc:
            broker_results.append({"status": "rejected", "error": str(exc)[:300]})
    if broker_results:
        output["broker_results"] = broker_results

    questions = output.get("human_questions") or []
    if questions:
        first = questions[0]
        stored = store.request_awaiting_human(
            task_id,
            worker_id=worker_id,
            fencing_token=task["fencing_token"],
            human_request={
                "question": str(first.get("question") or ""),
                "why_needed": str(first.get("why_needed") or ""),
                "options": [str(option) for option in (first.get("options") or [])][:5],
                "questions": [
                    {
                        "question": str(item.get("question") or ""),
                        "why_needed": str(item.get("why_needed") or ""),
                        "options": [str(option) for option in (item.get("options") or [])][:5],
                    }
                    for item in questions
                ],
            },
            output=output,
            model_call=model_call,
        )
        # R01/F05: the persisted status decides — a cancellation that landed
        # before the handoff is 'cancelled', never 'awaiting_human'.
        return {"status": str(stored.get("status") or "awaiting_human"),
                "model_call": model_call, "output": output}

    stored = store.complete(task_id, worker_id=worker_id, fencing_token=task["fencing_token"], output=output, model_call=model_call)
    # R01/F05: complete() itself may persist 'cancelled' when the user cancelled
    # during the run; the worker must report that, not assume success.
    return {"status": str(stored.get("status") or STATUS_SUCCEEDED), "model_call": model_call, "output": output}
