"""Read-only research task board with one governed human-feedback endpoint.

First slice of plan W09 (read-only skeleton, stdlib only). GET routes render
task status, replay/live mode and model-call facts; the single POST route
records a human response through the task runtime with actor, expected
version and idempotency. A personal acknowledgement is stored as a personal
research acknowledgement only — it is never an institutional approval and
never touches the governance JSONL ledgers.
"""

from __future__ import annotations

import argparse
import hashlib
import hmac
import json
import secrets
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Dict, Optional
from urllib.parse import quote, urlparse

from .config import project_path
from .models import now_iso
from .task_runtime import (
    STATUS_AWAITING_HUMAN,
    HUMAN_DECISIONS,
    TaskRuntimeError,
    TaskStore,
    TaskVersionConflictError,
    TaskIdempotencyConflictError,
)

_BOARD_VERSION = "1.0"
SSE_MAX_SECONDS = 300
SSE_POLL_SECONDS = 1.0
SSE_KEEPALIVE_SECONDS = 15.0


def _board_state(store: TaskStore, config: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    from .summary_review import review_state

    tasks = store.list_tasks()
    for task in tasks:
        task["is_replay"] = str(task.get("execution_mode") or "live") == "replay"
        task["summary_review"] = review_state(store, task["task_id"], config=config or {})
    return {
        "schema_version": _BOARD_VERSION,
        "generated_at": now_iso(),
        "summary": store.summary(),
        "tasks": tasks,
    }


def _render_html(state: Dict[str, Any], csrf_token: str) -> str:
    rows = []
    for task in state.get("tasks", []):
        mode = "REPLAY" if task.get("is_replay") else "LIVE"
        task_id = _esc(str(task.get("task_id") or ""))
        version = _esc(str(task.get("version") or ""))
        # SSR rows carry the SAME task keys the client renderer uses so the
        # first client render recognizes them instead of duplicating rows.
        row = '<tr data-task="{7}" data-version="{5}"><td>{0}</td><td>{1}</td><td class=\'status-{2}\'>{2}</td><td>{3}</td><td>v{4}</td><td>#{5}</td><td>{6}</td></tr>'.format(
            _esc(str(task.get("task_id") or "")),
            _esc(mode),
            _esc(str(task.get("status") or "")),
            _esc(str(task.get("title") or "")) + '<small class="summary-state">Summary: ' + _esc(str((task.get("summary_review") or {}).get("status") or "not_submitted")) + '</small>',
            _esc(str(task.get("input_version") or "")),
            version,
            _esc(str((task.get("model_call") or {}).get("error") or (task.get("last_error") or ""))[:120]),
            task_id,
        )
        human_request = task.get("human_request") or {}
        if task.get("status") == STATUS_AWAITING_HUMAN and human_request.get("question"):
            row += (
                '<tr data-taskform="{0}"><td colspan="7"><div class="feedback"><em>{1}</em>'
                '<form data-task="{0}" data-version="{2}">'
                '<input name="actor" placeholder="actor" required>'
                '<select name="decision"><option>acknowledge</option><option>reject</option><option>provide_input</option></select>'
                '<input name="input_patch" placeholder="JSON patch (provide_input)">'
                '<input name="notes" placeholder="notes"><button type="submit">Submit</button></form></div></td></tr>'
            ).format(task_id, _esc(str(human_request.get("question") or "")), version)
        rows.append(row)
    page = _PAGE_TEMPLATE.replace("__ROWS__", "".join(rows)).replace("__CSRF_JSON__", json.dumps(str(csrf_token)))
    return page


_PAGE_TEMPLATE = """<!doctype html><html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Research Task Board</title>
<style>
body{font-family:system-ui,sans-serif;margin:1.5rem;background:#111;color:#eee}
table{border-collapse:collapse;width:100%;min-width:760px;font-size:0.9rem}
.table-wrap{max-width:100%;overflow-x:auto}
td,th{border:1px solid #444;padding:0.4rem 0.6rem;text-align:left;vertical-align:top}
.status-succeeded{color:#5fd35f}.status-failed,.status-expired{color:#ff6b6b}
.status-awaiting_human{color:#ffc861}.status-running,.status-leased{color:#7fb4ff}
.status-queued{color:#bbb}.status-blocked{color:#e0a1e0}.status-cancelled{color:#888}
.replay{color:#ff9d5c;font-weight:bold}
.feedback{margin:.25rem 0 .75rem;padding:.4rem;border-left:3px solid #ffc861;background:#1c1c1c}
form{display:flex;gap:.35rem;flex-wrap:wrap;margin-top:.3rem}
input,select,button{background:#222;color:#eee;border:1px solid #555;padding:.25rem}
h1{font-size:1.2rem;display:flex;align-items:center;gap:.6rem}
#conn{font-size:.75rem;padding:.15rem .5rem;border-radius:.6rem;border:1px solid #555}
#conn.live{color:#5fd35f;border-color:#5fd35f}#conn.down{color:#ff6b6b;border-color:#ff6b6b}
p.note{color:#999;font-size:.8rem}
#msg{font-size:.8rem;color:#ffc861;min-height:1em}
.summary-state{display:block;color:#b5c6b8;font-size:.75rem;margin-top:.3rem}
#detail{position:fixed;top:0;right:0;bottom:0;width:min(480px,92vw);background:#161616;
border-left:1px solid #555;box-shadow:-4px 0 18px rgba(0,0,0,.5);padding:1rem 1.1rem;
overflow-y:auto;z-index:30}
#detail[hidden]{display:none}
#detail h2{font-size:.95rem;margin:.2rem 0 .6rem;display:flex;gap:.5rem;align-items:center;flex-wrap:wrap}
#detail .close{margin-left:auto;cursor:pointer}
#detail dl{margin:.4rem 0;display:grid;grid-template-columns:auto 1fr;gap:.2rem .6rem;font-size:.82rem}
#detail dt{color:#9a9a9a}#detail dd{margin:0;word-break:break-all}
#detail .sec{margin:.8rem 0 .2rem;font-size:.78rem;color:#ffc861;border-top:1px solid #333;padding-top:.5rem}
#detail .round{border-left:2px solid #444;padding:.15rem .5rem;margin:.25rem 0;font-size:.78rem}
#detail .scope{margin-top:1rem;color:#888;font-size:.72rem}
tr[data-task]{cursor:pointer}
.ovbar{display:flex;flex-wrap:wrap;gap:.4rem;margin:.4rem 0 .8rem;font-size:.78rem}
.ovbar .chip{border:1px solid #444;border-radius:.6rem;padding:.15rem .55rem;background:#1a1a1a}
.ovbar .chip b{color:#ffc861;font-weight:600}
.ovbar .chip .bad{color:#ff6b6b}
.ovbar .chip .ok{color:#5fd35f}
.evsec{border:1px solid #3a3a3a;border-radius:.4rem;margin:.2rem 0 .8rem;background:#141414}
.evsec summary{cursor:pointer;padding:.4rem .6rem;font-size:.85rem;color:#cfcfcf}
.evsec .ev{border-top:1px solid #2c2c2c;padding:.4rem .6rem;font-size:.8rem;display:flex;gap:.5rem;flex-wrap:wrap;align-items:baseline}
.evsec .ev .t{font-weight:600;max-width:46ch;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.evsec .rev{background:#5a2d2d;color:#ffb3b3;border-radius:.4rem;padding:0 .35rem;font-size:.72rem}
.evsec .src{background:#222;border-radius:.4rem;padding:0 .35rem;font-size:.72rem;color:#9fd0ff}
.evsec .tl{cursor:pointer;border-radius:.4rem;padding:0 .35rem;font-size:.72rem;border:1px solid #444}
.evsec .tl.succeeded{color:#5fd35f}.evsec .tl.queued{color:#bbb}
.evsec .tl.awaiting_human{color:#ffc861}.evsec .tl.failed,.evsec .tl.blocked{color:#ff6b6b}
.evsec .when{color:#777;font-size:.72rem;margin-left:auto}
.evsec .age{background:#3a2d10;color:#ffd27a;border-radius:.4rem;padding:0 .35rem;font-size:.72rem}
.evsec .why{color:#999;font-size:.72rem}
.evsec .blk{color:#ff9d9d}
.evsec .muted{color:#777}
.evsec .stale{color:#ffd27a}
</style></head><body>
<h1>Research Task Board <span id="conn" class="down">CONNECTING</span></h1>
<p class="note">REPLAY rows used recorded model responses, not live calls.
Personal acknowledgement is a personal research acknowledgement, not institutional approval.</p>
<p id="msg"></p>
<div id="overview" class="ovbar" hidden aria-label="Workbench overview"></div>
<details id="todo" class="evsec" open>
  <summary>待办<span id="todocount"></span></summary>
  <div id="todolist"></div>
</details>
<details id="events" class="evsec" open>
  <summary>事件（去重，72h）<span id="evcount"></span></summary>
  <div id="evlist"></div>
</details>
<details id="queries" class="evsec">
  <summary>数据查询（Kimi 账本，只读）<span id="kqcount"></span></summary>
  <div id="kqlist"></div>
</details>
<details id="ops" class="evsec">
  <summary>运行（引擎/预算/登记/投影）</summary>
  <div id="opslist"></div>
</details>
<div class="table-wrap" role="region" aria-label="Research tasks" tabindex="0"><table><thead><tr><th>task_id</th><th>mode</th><th>status</th><th>title</th><th>input_v</th><th>row_v</th><th>last error</th></tr></thead>
<tbody id="tasks">__ROWS__
</tbody></table></div>
<aside id="detail" hidden aria-label="Task detail"></aside>
<script>
(function() {
  var CSRF = __CSRF_JSON__;
  var tbody = document.getElementById('tasks');
  var conn = document.getElementById('conn');
  var msg = document.getElementById('msg');
  function esc(s) {
    return String(s == null ? '' : s).replace(/[&<>"']/g, function(c) {
      return {'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c];
    });
  }
  function rowHtml(t) {
    var mode = t.is_replay ? 'REPLAY' : 'LIVE';
    var err = ((t.model_call || {}).error || t.last_error || '').slice(0, 120);
    var base = '<tr data-task="' + esc(t.task_id) + '" data-version="' + esc(t.version) + '"><td>' + esc(t.task_id) + '</td><td>' + esc(mode) + '</td>' +
      '<td class="status-' + esc(t.status) + '">' + esc(t.status) + '</td><td>' + esc(t.title) +
      '<small class="summary-state">Summary: ' + esc((t.summary_review || {}).status || 'not_submitted') + '</small></td>' +
      '<td>v' + esc(t.input_version) + '</td><td>#' + esc(t.version) + '</td><td>' + esc(err) + '</td></tr>';
    if (t.status === 'awaiting_human' && t.human_request && t.human_request.question) {
      base += '<tr data-taskform="' + esc(t.task_id) + '"><td colspan="7"><div class="feedback"><em>' + esc(t.human_request.question) + '</em>' +
        '<form data-task="' + esc(t.task_id) + '" data-version="' + esc(t.version) + '">' +
        '<input name="actor" placeholder="actor" required>' +
        '<select name="decision"><option>acknowledge</option><option>reject</option><option>provide_input</option></select>' +
        '<input name="input_patch" placeholder="JSON patch (provide_input)">' +
        '<input name="notes" placeholder="notes"><button type="submit">Submit</button></form></div></td></tr>';
    }
    return base;
  }
  var applySeq = 0;
  var lastApplied = 0;
  function groupNodes(tid) {
    var tr = tbody.querySelector('tr[data-task="' + tid + '"]');
    if (!tr) return null;
    var formTr = tbody.querySelector('tr[data-taskform="' + tid + '"]');
    return { tr: tr, formTr: formTr };
  }
  function appendGroup(t) { tbody.insertAdjacentHTML('beforeend', rowHtml(t)); }
  function replaceGroup(t) {
    var g = groupNodes(t.task_id);
    // Focus continuity for CLEAN groups: record the focused input (name +
    // selection) and restore it inside the rebuilt form, so a post-submit
    // refresh updates the status while focus/selection survive.
    var focusInfo = null;
    if (g && document.activeElement && (g.tr.contains(document.activeElement) || (g.formTr && g.formTr.contains(document.activeElement)))) {
      var ae = document.activeElement;
      focusInfo = { name: ae.name || '', selStart: ae.selectionStart, selEnd: ae.selectionEnd };
    }
    var holder = document.createElement('tbody');
    holder.innerHTML = rowHtml(t);
    var anchor = g ? g.tr : null;
    // SNAPSHOT the node list first: moving children out of the live
    // NodeList while iterating skips every second node (which is how the
    // feedback form row used to disappear on version updates).
    var nodes = Array.prototype.slice.call(holder.childNodes);
    nodes.forEach(function(node) { tbody.insertBefore(node, anchor); });
    if (g) {
      if (g.tr) tbody.removeChild(g.tr);
      if (g.formTr) tbody.removeChild(g.formTr);
    }
    if (focusInfo && focusInfo.name) {
      var restored = tbody.querySelector('tr[data-taskform="' + t.task_id + '"] [name="' + focusInfo.name + '"]');
      if (restored) {
        restored.focus();
        try { restored.setSelectionRange(focusInfo.selStart, focusInfo.selEnd); } catch (e) { }
      }
    }
  }
  function containsActiveElement(node) {
    return node && document.activeElement && node.contains(document.activeElement);
  }
  function render(state) {
    // TRUE preservation: dirty form groups are never re-rendered, so the
    // live DOM nodes keep their .value; a version change keeps the form but
    // flags a conflict instead of binding old input to a new version. Clean
    // groups are rebuilt; vanished tasks are removed. Reordering only moves
    // groups that are actually misplaced AND never moves the group holding
    // the focus, so typing through a refresh keeps focus and selection.
    var byId = {};
    (state.tasks || []).forEach(function(t) { byId[t.task_id] = t; });
    Object.keys(byId).forEach(function(tid) {
      var g = groupNodes(tid);
      if (!g) { appendGroup(byId[tid]); return; }
      var summaryBadge = g.tr.querySelector('.summary-state');
      if (summaryBadge) summaryBadge.textContent = 'Summary: ' + ((byId[tid].summary_review || {}).status || 'not_submitted');
      var form = g.formTr && g.formTr.querySelector('form');
      var dirty = form && form.dataset.dirty === '1';
      if (dirty) {
        if (g.tr.getAttribute('data-version') !== String(byId[tid].version)) {
          g.formTr.className = 'stale-form';
          msg.textContent = 'conflict: task ' + tid + ' updated; your unsent input targets the old version';
        }
        return;  // keep the live nodes (and focus) untouched this round
      }
      if (g.tr.getAttribute('data-version') !== String(byId[tid].version)) { replaceGroup(byId[tid]); }
    });
    // Order-aware reorder: compare the desired group order with the current
    // one and only move groups that are genuinely misplaced.
    var desired = Object.keys(byId);
    var current = Array.prototype.map.call(
      tbody.querySelectorAll('tr[data-task]'), function(tr) { return tr.getAttribute('data-task'); }
    ).filter(function(tid) { return byId[tid]; });
    var orderChanged = desired.length !== current.length || desired.some(function(tid, i) { return tid !== current[i]; });
    if (orderChanged) {
      desired.forEach(function(tid) {
        var g = groupNodes(tid);
        if (!g) return;
        if (containsActiveElement(g.tr) || containsActiveElement(g.formTr)) return;
        tbody.appendChild(g.tr);
        if (g.formTr) tbody.appendChild(g.formTr);
      });
    }
    Array.prototype.forEach.call(tbody.querySelectorAll('tr[data-task]'), function(tr) {
      if (!byId[tr.getAttribute('data-task')]) tbody.removeChild(tr);
    });
    Array.prototype.forEach.call(tbody.querySelectorAll('tr[data-taskform]'), function(tr) {
      if (!byId[tr.getAttribute('data-taskform')]) tbody.removeChild(tr);
    });
  }
  function refresh() {
    var seq = ++applySeq;
    fetch('/api/v1/tasks').then(function(r) {
      if (!r.ok) throw new Error('snapshot request failed');
      return r.json();
    }).then(function(state) {
      if (seq < lastApplied) return;  // a newer snapshot already applied
      if (!state || !Array.isArray(state.tasks)) throw new Error('invalid task snapshot');
      lastApplied = seq;
      render(state);
    }).catch(function() {
      if (seq < lastApplied) return;
      msg.textContent = 'refresh failed; retrying on next event';
    });
  }
  tbody.addEventListener('input', function(ev) {
    var form = ev.target.closest ? ev.target.closest('form') : null;
    if (form) form.dataset.dirty = '1';
  });
  tbody.addEventListener('submit', function(ev) {
    ev.preventDefault();
    var form = ev.target;
    var fd = new FormData(form);
    var body = {
      task_id: form.getAttribute('data-task'),
      expected_version: parseInt(form.getAttribute('data-version'), 10),
      actor: fd.get('actor'), decision: fd.get('decision'), notes: fd.get('notes') || '',
      command_id: '', csrf_token: CSRF
    };
    var patch = fd.get('input_patch');
    if (patch && String(patch).trim()) { body.input_patch = String(patch); }
    fetch('/api/v1/human-responses', {
      method: 'POST',
      headers: {'Content-Type': 'application/json', 'X-Task-Board-CSRF': CSRF},
      body: JSON.stringify(body)
    }).then(function(r) { return r.json().then(function(j) { return {ok: r.ok, j: j}; }); })
      .then(function(out) {
        if (out.ok) { form.dataset.dirty = ''; }  // accepted: no longer unsent input
        msg.textContent = out.ok ? 'recorded: ' + (out.j.task && out.j.task.status) : ('error: ' + (out.j.error || 'rejected'));
        refresh();
      }).catch(function() { msg.textContent = 'submit failed'; });
  });
  // ---- workbench overview bar (read-only projection of /api/v1/overview) ----
  var overviewBar = document.getElementById('overview');
  function showOverview(o) {
    if (!o || typeof o !== 'object') return;
    var engine = (o.engine || {}).event_intake_mode || '?';
    var market = o.market || {};
    var quotes = market.quotes || {};
    var missing = market.quotes_missing || [];
    var events = o.events || {};
    var tasks = o.tasks || {};
    var counts = tasks.status_counts || {};
    var awaiting = tasks.awaiting_human || [];
    var budget = o.budget || {};
    function chip(html) { return '<span class="chip">' + html + '</span>'; }
    var html = '';
    html += chip('engine <b>' + esc(engine) + '</b>');
    html += chip('quotes <b class="' + (missing.length && !Object.keys(quotes).length ? 'bad' : 'ok') + '">'
      + Object.keys(quotes).length + '</b>' + (missing.length
        ? ' / missing <b class="bad">' + esc(missing.length) + '</b>' : ''));
    html += chip('events 24h <b>' + esc(events.eligible_count || 0) + '</b>');
    html += chip('queued <b>' + esc(counts.queued || 0) + '</b>');
    html += chip('awaiting human <b class="' + (awaiting.length ? 'bad' : 'ok') + '">'
      + esc(awaiting.length) + '</b>');
    html += chip('model calls today <b>' + esc(budget.calls_today || 0) + '</b>'
      + (budget.enabled ? ' / limit ' + esc(budget.limit) : ' <span class="ok">(budget off)</span>'));
    overviewBar.innerHTML = html;
    overviewBar.hidden = false;
  }
  function fetchOverview() {
    fetch('/api/v1/overview')
      .then(function(r) { if (!r.ok) throw new Error('overview request failed'); return r.json(); })
      .then(showOverview)
      .catch(function() { /* overview stays hidden; the board itself still works */ });
  }

  // ---- todo section (what needs a human, from /api/v1/todo) ----
  var todoList = document.getElementById('todolist');
  var todoCount = document.getElementById('todocount');
  function showTodo(view) {
    if (!view || typeof view !== 'object') return;
    var counts = view.counts || {};
    var rq = view.review_queue || {};
    var total = (counts.awaiting_human || 0) + (counts.blocked || 0) + (rq.pending_count || 0);
    todoCount.textContent = '（' + total + '）';
    var html = '';
    (view.awaiting_human || []).forEach(function(item) {
      var age = item.age_minutes >= 60
        ? Math.floor(item.age_minutes / 60) + 'h' : item.age_minutes + 'm';
      html += '<div class="ev">'
        + '<span class="age">' + esc(age) + '</span>'
        + '<span class="t" title="' + esc(item.question) + '">' + esc(item.question) + '</span>'
        + (item.why_needed ? '<span class="why">' + esc(item.why_needed) + '</span>' : '')
        + '<span class="tl awaiting_human" data-tasklink="' + esc(item.task_id) + '"'
        + ' title="' + esc(item.task_id) + '">回答</span>'
        + '<span class="when">' + esc(String(item.updated_at || '').replace('T', ' ').slice(0, 16)) + '</span>'
        + '</div>';
    });
    (view.blocked || []).forEach(function(item) {
      html += '<div class="ev">'
        + '<span class="t blk" title="' + esc(item.error) + '">⚠ ' + esc(item.title) + '</span>'
        + '<span class="why">' + esc(item.error) + '</span>'
        + '<span class="tl blocked" data-tasklink="' + esc(item.task_id) + '"'
        + ' title="' + esc(item.task_id) + '">查看</span>'
        + '</div>';
    });
    if (rq.available && rq.pending_count) {
      html += '<div class="ev"><span class="t">复核队列</span>'
        + '<span class="why">pending ' + esc(rq.pending_count) + '（research-ops/review-queue 入口处理）</span></div>';
    }
    todoList.innerHTML = html;
  }
  function fetchTodo() {
    fetch('/api/v1/todo')
      .then(function(r) { if (!r.ok) throw new Error('todo request failed'); return r.json(); })
      .then(showTodo)
      .catch(function() { /* todo section stays empty; the board works */ });
  }

  // ---- ops section (run health from /api/v1/ops; projections only) ----
  var opsList = document.getElementById('opslist');
  function showOps(view) {
    if (!view || typeof view !== 'object') return;
    var engine = view.engine || {};
    var counts = engine.status_counts || {};
    var consumption = engine.consumption || {};
    var budget = view.budget || {};
    var registry = view.source_registry || {};
    var html = '';
    html += '<div class="ev"><span class="t">引擎 <b>' + esc(engine.event_intake_mode) + '</b></span>'
      + '<span class="why">queued ' + esc(counts.queued || 0)
      + ' · running ' + esc(counts.running || 0)
      + ' · succeeded ' + esc(counts.succeeded || 0)
      + ' · failed ' + esc(counts.failed || 0)
      + ' · blocked ' + esc(counts.blocked || 0)
      + ' · awaiting ' + esc(counts.awaiting_human || 0) + '</span>'
      + '<span class="when">outbox ' + esc(engine.outbox_events || 0) + '</span></div>';
    html += '<div class="ev"><span class="t">预算</span>'
      + '<span class="why">今日调用 ' + esc(budget.calls_today || 0)
      + (budget.enabled ? ' / 上限 ' + esc(budget.limit) : '（未启用）') + '</span>'
      + (consumption.orphan_tasks ? '<span class="stale">orphan ' + esc(consumption.orphan_tasks) + '</span>' : '')
      + '<span class="when">consumed ' + esc(consumption.consumed_events || 0) + '</span></div>';
    (view.recent_failures || []).forEach(function(item) {
      html += '<div class="ev">'
        + '<span class="t blk" title="' + esc(item.error) + '">⚠ ' + esc(item.title) + '</span>'
        + '<span class="why">' + esc(item.error) + '</span>'
        + '<span class="tl ' + esc(item.status) + '" data-tasklink="' + esc(item.task_id) + '">查看</span>'
        + '</div>';
    });
    if (registry.configured) {
      (registry.entries || []).forEach(function(entry) {
        html += '<div class="ev"><span class="t">' + esc(entry.source_id) + '</span>'
          + '<span class="why">' + esc(entry.kind) + ' · ' + esc(entry.approval_state)
          + (entry.expired ? ' · <span class="stale">已过期</span>' : '')
          + ' · 外发 ' + (entry.external_send_allowed ? '允许' : '否') + '</span></div>';
      });
    } else {
      html += '<div class="ev"><span class="t">来源登记</span><span class="muted">未配置</span></div>';
    }
    html += '<div class="ev"><span class="t">投影</span>'
      + (view.projections || []).map(function(p) {
        var text = p.present
          ? (p.age_minutes == null ? p.name : p.name + ' ' + p.age_minutes + 'm')
          : p.name + ' 缺失';
        return '<span class="' + (p.present ? 'src' : 'muted') + '">' + esc(text) + '</span>';
      }).join(' ') + '</div>';
    html += '<div class="ev"><span class="muted">' + esc(view.projections_note || '') + '</span></div>';
    html += '<div class="ev"><span class="muted">' + esc((view.source_registry || {}).note || '') + '</span></div>';
    opsList.innerHTML = html;
  }
  function fetchOps() {
    fetch('/api/v1/ops')
      .then(function(r) { if (!r.ok) throw new Error('ops request failed'); return r.json(); })
      .then(showOps)
      .catch(function() { /* ops section stays empty; the board works */ });
  }

  // ---- events section (deduped story events from /api/v1/events-view) ----
  var evList = document.getElementById('evlist');
  var evCount = document.getElementById('evcount');
  function showEvents(view) {
    if (!view || !Array.isArray(view.events)) return;
    evCount.textContent = '（' + (view.event_count || view.events.length) + '）';
    evList.innerHTML = view.events.map(function(ev) {
      var tasks = (ev.linked_tasks || []).map(function(t) {
        return '<span class="tl ' + esc(t.status) + '" data-tasklink="' + esc(t.task_id) + '"'
          + ' title="' + esc(t.task_id) + '">' + esc(t.status) + '</span>';
      }).join(' ');
      var sources = (ev.sources || []).map(function(s) { return '<span class="src">' + esc(s) + '</span>'; }).join(' ');
      return '<div class="ev" data-cluster="' + esc(ev.cluster_key) + '">'
        + '<span class="t" title="' + esc(ev.title) + '">' + esc(ev.title) + '</span>'
        + (ev.revision ? '<span class="rev">v' + esc((ev.versions || []).join('/')) + ' 修订</span>' : '')
        + sources
        + '<span class="src">' + esc((ev.symbols || []).join(',')) + '</span>'
        + '<span class="src">×' + esc(ev.report_count) + '</span>'
        + tasks
        + '<span class="when">' + esc(String(ev.last_published || '').replace('T', ' ').slice(0, 16)) + '</span>'
        + '</div>';
    }).join('');
  }
  function fetchEvents() {
    fetch('/api/v1/events-view')
      .then(function(r) { if (!r.ok) throw new Error('events request failed'); return r.json(); })
      .then(showEvents)
      .catch(function() { /* events section stays empty; the board works */ });
  }

  // ---- queries section (Kimi data-query ledger from /api/v1/queries-view) ----
  var kqList = document.getElementById('kqlist');
  var kqCount = document.getElementById('kqcount');
  function showQueries(view) {
    if (!view || !Array.isArray(view.queries)) return;
    kqCount.textContent = '（' + (view.query_count || view.queries.length) + '）';
    kqList.innerHTML = view.queries.map(function(q) {
      var result = q.result || {};
      var params = Object.keys(q.params || {}).map(function(k) {
        return '<span class="src">' + esc(k) + '=' + esc(q.params[k]) + '</span>';
      }).join(' ');
      return '<div class="ev">'
        + '<span class="t">' + esc(q.api_id || q.source_id) + '</span>'
        + '<span class="src">' + esc(q.data_kind) + '</span>'
        + (result.outcome
            ? '<span class="tl ' + (result.outcome === 'ok' ? 'succeeded' : 'failed') + '">'
              + esc(result.outcome_label || result.outcome) + '</span>'
              + '<span class="src">费用:' + esc(result.cost_status || 'unknown') + '</span>'
              + (result.attempts ? '<span class="src">×' + esc(result.attempts) + '</span>' : '')
            : '<span class="muted">无发送（门禁拦截或未启用）</span>')
        + params
        + '<span class="when">' + esc(String(q.created_at || '').replace('T', ' ').slice(0, 16)) + '</span>'
        + '</div>';
    }).join('');
  }
  function fetchQueries() {
    fetch('/api/v1/queries-view')
      .then(function(r) { if (!r.ok) throw new Error('queries request failed'); return r.json(); })
      .then(showQueries)
      .catch(function() { /* queries section stays empty; the board works */ });
  }
  evList.addEventListener('click', function(ev) {
    var link = ev.target.closest ? ev.target.closest('[data-tasklink]') : null;
    if (link) openDetail(link.getAttribute('data-tasklink'));
  });
  todoList.addEventListener('click', function(ev) {
    var link = ev.target.closest ? ev.target.closest('[data-tasklink]') : null;
    if (link) openDetail(link.getAttribute('data-tasklink'));
  });
  opsList.addEventListener('click', function(ev) {
    var link = ev.target.closest ? ev.target.closest('[data-tasklink]') : null;
    if (link) openDetail(link.getAttribute('data-tasklink'));
  });

  // ---- task detail drawer (read-only projection of /api/v1/tasks/{id}) ----
  var detail = document.getElementById('detail');
  function showDetail(d) {
    if (!d || !d.task_id) { msg.textContent = 'invalid detail payload'; return; }
    var rounds = d.research_rounds || [];
    var delivery = d.evidence_delivery || {};
    var model = d.model_call || {};
    var origin = d.origin || {};
    var html = '<h2><span class="status-' + esc(d.status) + '">' + esc(d.status) + '</span>' +
      '<span>(' + (d.is_replay ? 'REPLAY' : 'LIVE') + ')</span><span class="close" data-detail-close title="close (Esc)">✕</span></h2>' +
      '<dl><dt>task</dt><dd>' + esc(d.task_id) + '</dd>' +
      '<dt>title</dt><dd>' + esc(d.title || '') + '</dd>' +
      '<dt>versions</dt><dd>input v' + esc(d.input_version) + ' · row #' + esc(d.row_version) +
      ' · attempts ' + esc((d.attempt_count || 0) + '/' + (d.max_attempts || 0)) + '</dd>' +
      '<dt>origin</dt><dd>' + esc(origin.kind || 'unknown') +
      (origin.event_key ? ' · ' + esc(origin.event_key) : '') +
      (origin.supersedes_task_id ? ' · supersedes ' + esc(origin.supersedes_task_id) : '') + '</dd>' +
      '<dt>question</dt><dd>' + esc(d.research_question || '') + '</dd>' +
      '<dt>symbols</dt><dd>' + esc((d.symbols || []).join(', ')) + '</dd></dl>' +
      '<div class="sec">evidence actually delivered</div>' +
      '<dl><dt>quotes</dt><dd>' + esc((delivery.delivered_quotes || []).join(', ') || 'none') + '</dd>' +
      '<dt>evidence</dt><dd>' + esc((delivery.delivered_evidence || []).join(', ') || 'none') + '</dd>' +
      '<dt>dropped</dt><dd>' + esc(((delivery.dropped_quotes || []).concat(delivery.dropped_evidence || [])).join('; ') || 'none') + '</dd></dl>' +
      '<div class="sec">research rounds (' + rounds.length + ')</div>' +
      rounds.map(function(r) {
        var intents = r.intent_results || [];
        return '<div class="round">round ' + esc(r.round) + ' · ' + esc(r.actual_model || 'unknown') +
          ' · ' + (r.final ? 'final' : 'provisional') +
          (intents.length ? ' · intents ' + intents.map(function(i) {
            return esc(i.action || '?') + ':' + esc(i.status || '?');
          }).join(', ') : '') + '</div>';
      }).join('') +
      '<div class="sec">model</div>' +
      '<dl><dt>request</dt><dd>' + esc(model.request_model || '') + '</dd>' +
      '<dt>actual</dt><dd>' + esc(model.actual_model || '') + (model.called ? '' : ' (not called)') + '</dd>' +
      '<dt>usage</dt><dd>' + esc(JSON.stringify(model.usage || {})) + '</dd></dl>' +
      (d.output && d.output.summary ? '<div class="sec">AI output</div><div>' + esc(String(d.output.summary).slice(0, 400)) + '</div>' : '') +
      ((d.pending_human_questions || []).length ? '<div class="sec">pending questions</div>' +
        (d.pending_human_questions || []).map(function(q) {
          return '<div class="round">' + esc(q.question || '') + '</div>';
        }).join('') : '') +
      (d.last_error ? '<div class="sec">error</div><div>' + esc(d.last_error) + '</div>' : '') +
      '<p class="scope">' + esc(d.scope_note || '') + '</p>';
    detail.innerHTML = html;
    detail.hidden = false;
  }
  function closeDetail() { detail.hidden = true; detail.innerHTML = ''; }
  function openDetail(tid) {
    fetch('/api/v1/tasks/' + encodeURIComponent(tid))
      .then(function(r) { if (!r.ok) throw new Error('detail request failed'); return r.json(); })
      .then(showDetail)
      .catch(function() { msg.textContent = 'detail fetch failed for ' + tid; });
  }
  tbody.addEventListener('click', function(ev) {
    if (ev.target.closest && ev.target.closest('form')) return;  // never hijack feedback inputs
    var tr = ev.target.closest ? ev.target.closest('tr[data-task]') : null;
    if (tr) openDetail(tr.getAttribute('data-task'));
  });
  detail.addEventListener('click', function(ev) {
    if (ev.target.closest && ev.target.closest('[data-detail-close]')) closeDetail();
  });
  document.addEventListener('keydown', function(ev) { if (ev.key === 'Escape') closeDetail(); });
  var es = new EventSource('/api/v1/events');
  es.onopen = function() { conn.textContent = 'LIVE'; conn.className = 'live'; refresh(); fetchOverview(); fetchEvents(); fetchQueries(); fetchTodo(); fetchOps(); };
  es.onerror = function() { conn.textContent = 'RECONNECTING'; conn.className = 'down'; };
  es.onmessage = function(ev) { refresh(); };
  // Read-only hook for automated browser verification of the render contract
  // (SSR keys, form preservation, focus retention), the detail drawer and the
  // overview bar. They never mutate state.
  window.__taskBoardRender = render;
  window.__taskBoardShowDetail = showDetail;
  window.__taskBoardOverview = showOverview;
  window.__taskBoardEvents = showEvents;
  window.__taskBoardTodo = showTodo;
  window.__taskBoardOps = showOps;
  window.__taskBoardQueries = showQueries;
  fetchOverview();
  fetchEvents();
  fetchQueries();
  fetchTodo();
  fetchOps();
  refresh();
})();
</script></body></html>"""


def _esc(value: str) -> str:
    return (
        value.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;").replace('"', "&quot;")
    )


def _content_disposition(filename: str) -> str:
    """RFC 5987 filename for a Chinese original; HTML stays text/plain."""

    extension = Path(str(filename or "")).suffix
    safe_extension = "".join(ch for ch in extension if ch.isascii() and (ch.isalnum() or ch == "."))
    fallback = "announcement" + safe_extension
    return "inline; filename=\"{0}\"; filename*=UTF-8''{1}".format(
        fallback, quote(str(filename or "announcement"), safe="")
    )


def _is_loopback_host(host: str) -> bool:
    lowered = str(host or "").lower().split(":")[0]
    return lowered in {"127.0.0.1", "localhost", "[::1]", "::1"}


def create_task_board_server(store: TaskStore, host: str = "127.0.0.1", port: int = 8768, *,
                             config: Optional[Dict[str, Any]] = None,
                             sse_max_seconds: Optional[int] = None,
                             sse_keepalive_seconds: Optional[float] = None,
                             session_store: Optional[Any] = None,
                             login_authenticator: Optional[Any] = None,
                             personal_mode: Optional[bool] = None,
                             personal_research_module: Optional[Any] = None,
                             personal_store_factory: Optional[Any] = None) -> ThreadingHTTPServer:
    server = ThreadingHTTPServer((host, port), _TaskBoardHandler)
    server.task_store = store
    server.csrf_token = secrets.token_urlsafe(32)
    server.board_lock = threading.Lock()
    server.board_config = config or {}
    # Production bounds stay the module defaults; tests may tighten them to
    # exercise the slow-consumer behavior quickly.
    server.sse_max_seconds = int(sse_max_seconds or SSE_MAX_SECONDS)
    server.sse_keepalive_seconds = float(sse_keepalive_seconds or SSE_KEEPALIVE_SECONDS)
    # R10 personal sessions: when a session store is attached, protected
    # writes require a logged-in session and REJECT form-supplied actors
    # (A46). Without one the legacy form-actor path stays available
    # (rollback); production attaches the store + a provider authenticator.
    server.session_store = session_store
    server.login_authenticator = login_authenticator
    # Stage-1 personal page: explicit opt-in. The mode only changes GET /
    # and adds personal routes; every pre-existing route keeps its behavior.
    from .personal_page import personal_mode_enabled

    server.personal_mode = (
        personal_mode_enabled(config) if personal_mode is None else bool(personal_mode)
    )
    # Same-signature stub seam for offline browser/HTTP verification.
    server.personal_research_module = personal_research_module
    server.personal_store_factory = personal_store_factory
    return server


class _TaskBoardHandler(BaseHTTPRequestHandler):
    server: "ThreadingHTTPServer"

    def log_message(self, fmt: str, *args: Any) -> None:
        return

    def _send(self, code: int, body: bytes, content_type: str, *,
              set_cookie: str = "",
              extra_headers: Optional[Dict[str, str]] = None) -> None:
        self.send_response(code)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        if set_cookie:
            self.send_header("Set-Cookie", set_cookie)
        for name, value in (extra_headers or {}).items():
            self.send_header(str(name), str(value))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _send_json(self, code: int, payload: Dict[str, Any], *,
                   set_cookie: str = "") -> None:
        self._send(code, json.dumps(payload, ensure_ascii=False, default=str).encode("utf-8"),
                   "application/json; charset=utf-8", set_cookie=set_cookie)

    def _session_cookie(self, name: str) -> str:
        from http.cookies import SimpleCookie

        raw = self.headers.get("Cookie", "")
        try:
            jar = SimpleCookie()
            jar.load(raw)
            return str(jar[name].value) if name in jar else ""
        except Exception:
            return ""

    def _handle_personal_login(self) -> None:
        """R10: authenticate a real principal via the attached provider and
        mint one server-side session. Fails closed when no session store or
        no authenticator is attached (rollback stays the CLI/Windows path)."""
        from .identity_providers import SESSION_COOKIE_NAME, PersonalSessionError

        sessions = getattr(self.server, "session_store", None)
        authenticator = getattr(self.server, "login_authenticator", None)
        if sessions is None or authenticator is None:
            self._send_json(503, {"error": "personal_sessions_unavailable",
                                  "detail": "no session store/authenticator attached; use the CLI entry"})
            return
        length = int(self.headers.get("Content-Length") or 0)
        if length <= 0 or length > 16384:
            self._send_json(400, {"error": "invalid body size"})
            return
        try:
            body = json.loads(self.rfile.read(length).decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            self._send_json(400, {"error": "invalid JSON"})
            return
        actor = str(body.get("actor") or "").strip()
        symbols = [str(s) for s in (body.get("symbols") or []) if str(s).strip()]
        provider = str(body.get("provider") or "windows_local")
        if not actor or not symbols:
            self._send_json(400, {"error": "actor and symbols are required"})
            return
        try:
            binding = authenticator(self.server.board_config, actor, symbols)
            session = sessions.login(
                actor=binding["actor"], provider=binding["provider"],
                subject=binding["subject"],
                policy_sha256=str(binding.get("policy_sha256") or ""))
        except (PersonalSessionError, ValueError) as exc:
            self._send_json(403, {"error": "login_failed", "detail": str(exc)})
            return
        self._send_json(200, {"status": "logged_in", "session": session.as_dict()},
                        set_cookie="{0}={1}; HttpOnly; SameSite=Strict; Path=/".format(
                            SESSION_COOKIE_NAME, session.session_id))

    def _handle_personal_logout(self) -> None:
        """R10/A48: logout revokes NOW — the next protected action fails."""
        from .identity_providers import SESSION_COOKIE_NAME

        sessions = getattr(self.server, "session_store", None)
        if sessions is None:
            self._send_json(503, {"error": "personal_sessions_unavailable"})
            return
        cookie = self._session_cookie(SESSION_COOKIE_NAME)
        revoked = sessions.logout(cookie) if cookie else False
        self._send_json(200, {"status": "logged_out", "revoked": bool(revoked)},
                        set_cookie="{0}=; HttpOnly; SameSite=Strict; Path=/; Max-Age=0".format(
                            SESSION_COOKIE_NAME))

    def _handle_workspace(self, action: str) -> None:
        """R14 workspace actions: create / cancel / followup / rerun.

        Session mode is REQUIRED for all four (the session names the owner);
        CSRF is enforced exactly like every other POST."""
        from .identity_providers import SESSION_COOKIE_NAME, PersonalSessionError
        from . import personal_workspace

        sessions = getattr(self.server, "session_store", None)
        if sessions is None:
            self._send_json(503, {"error": "workspace_requires_sessions"})
            return
        length = int(self.headers.get("Content-Length") or 0)
        if length <= 0 or length > 65536:
            self._send_json(400, {"error": "invalid body size"})
            return
        try:
            body = json.loads(self.rfile.read(length).decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            self._send_json(400, {"error": "invalid JSON"})
            return
        if not hmac.compare_digest(str(self.headers.get("X-Task-Board-CSRF", "")),
                                   str(self.server.csrf_token)):
            self._send_json(403, {"error": "csrf validation failed"})
            return
        try:
            session = sessions.resolve(self._session_cookie(SESSION_COOKIE_NAME))
        except PersonalSessionError as exc:
            self._send_json(403, {"error": "session_required", "detail": str(exc)})
            return
        if "actor" in body:
            # Same A46 rule: the principal comes from the session.
            self._send_json(403, {"error": "actor_from_session_only"})
            return
        store: TaskStore = self.server.task_store
        config = self.server.board_config
        try:
            if action == "create":
                result = personal_workspace.create_personal_research(
                    store, actor=session.actor,
                    question=str(body.get("question") or ""),
                    symbols=[str(s) for s in (body.get("symbols") or [])],
                    execution_mode=str(body.get("execution_mode") or "replay"),
                    config=config)
            elif action == "cancel":
                result = {"task": personal_workspace.cancel_personal_task(
                    store, actor=session.actor,
                    task_id=str(body.get("task_id") or ""),
                    expected_version=int(body.get("expected_version") or 0),
                    reason=str(body.get("reason") or ""))}
            elif action == "followup":
                result = {"task": personal_workspace.follow_up_awaiting(
                    store, actor=session.actor,
                    task_id=str(body.get("task_id") or ""),
                    expected_version=int(body.get("expected_version") or 0),
                    note=str(body.get("note") or ""),
                    extra_note=str(body.get("extra_note") or ""),
                    command_id=str(body.get("command_id") or ""))}
            else:  # rerun
                result = personal_workspace.rerun_completed_research(
                    store, actor=session.actor,
                    task_id=str(body.get("task_id") or ""),
                    config=config,
                    execution_mode=str(body.get("execution_mode") or "replay"))
        except personal_workspace.WorkspaceError as exc:
            self._send_json(400, {"error": str(exc).split(":", 1)[0],
                                  "detail": str(exc)})
            return
        except (TaskVersionConflictError, TaskRuntimeError) as exc:
            self._send_json(409, {"error": type(exc).__name__, "detail": str(exc)})
            return
        task = result.get("task") or {}
        payload = {"status": "ok", "outcome": result.get("status"),
                   "task_id": str(task.get("task_id") or "")}
        if "supersedes_task_id" in result:
            payload["prior_task_id"] = result.get("supersedes_task_id")
        if task:
            payload["task"] = task
        self._send_json(200, payload)

    def _valid_host(self) -> bool:
        return _is_loopback_host(self.headers.get("Host", ""))

    def _valid_origin(self) -> bool:
        origin = self.headers.get("Origin", "")
        return not origin or _is_loopback_host(urlparse(origin).netloc)

    def _valid_loopback(self) -> bool:
        return self._valid_host() and self._valid_origin()

    def _is_personal_path(self, path: str) -> bool:
        """Personal page routes skip the Origin forgery check (plan §2.2).

        The loopback Host check still runs for every route; the classic board,
        personal login/logout and workspace/human-response routes keep their
        original Origin validation.
        """

        if path == "/personal" or path.startswith("/api/v1/personal/cases"):
            return True
        return path == "/" and self._personal_enabled()

    # ---- stage-1 personal page (web/HTTP only; entry is a stub seam) ----
    def _personal_enabled(self) -> bool:
        return bool(getattr(self.server, "personal_mode", False))

    def _personal_module(self) -> Any:
        module = getattr(self.server, "personal_research_module", None)
        if module is not None:
            return module
        try:
            from . import personal_research

            return personal_research
        except Exception:
            from .personal_page import PersonalPageError

            raise PersonalPageError(
                "研究入口尚未就绪（personal_research 不可用），请稍后重试。",
                code="unavailable",
            )

    def _personal_store(self) -> Any:
        """Return ``(store, owned)`` for a dedicated personal connection.

        The board serializes its own store on ``board_lock``; personal calls can
        block on a model request and therefore must not hold that lock. SQLite
        WAL plus the store's BEGIN IMMEDIATE + busy timeout keep the two
        connections ordered. A test may inject a factory; only stores we open
        here are closed here.
        """
        factory = getattr(self.server, "personal_store_factory", None)
        if factory is not None:
            return factory(), False
        return TaskStore(self.server.task_store.db_path), True

    def _send_personal_error(self, exc: BaseException) -> None:
        from .personal_page import classify_error

        code, status, message, retryable = classify_error(exc)
        self._send_json(
            status,
            {
                "status": "error",
                "error": {"code": code, "message": message, "retryable": retryable},
            },
        )

    def _send_personal_page(self) -> None:
        from .personal_page import render_personal_page

        page = render_personal_page(self.server.board_config)
        self._send(
            200,
            page.encode("utf-8"),
            "text/html; charset=utf-8",
            extra_headers={
                "Content-Security-Policy": (
                    "default-src 'none'; style-src 'unsafe-inline'; "
                    "script-src 'unsafe-inline'; connect-src 'self'; "
                    "img-src 'self' data:; form-action 'self'; "
                    "frame-ancestors 'none'; base-uri 'none'"
                ),
                "X-Content-Type-Options": "nosniff",
                "Referrer-Policy": "no-referrer",
            },
        )

    def _personal_case_id(self, path: str, suffix: str = "") -> str:
        from urllib.parse import unquote

        prefix = "/api/v1/personal/cases/"
        remainder = path[len(prefix):]
        if suffix:
            if not remainder.endswith(suffix):
                return ""
            remainder = remainder[: -len(suffix)]
        case_id = unquote(remainder)
        if not case_id or "/" in case_id:
            return ""
        return case_id

    def _handle_personal_list(self) -> None:
        if not self._personal_enabled():
            self._send_json(404, {"status": "error", "error": {
                "code": "not_found", "message": "个人模式未启用。", "retryable": False}})
            return
        from .personal_page import normalize_case_list, personal_limits

        store = None
        owned = False
        try:
            module = self._personal_module()
            store, owned = self._personal_store()
            payload = module.list_cases(store)
            self._send_json(200, {
                "status": "ok",
                "personal_mode": True,
                "cases": normalize_case_list(payload),
                "limits": personal_limits(self.server.board_config),
            })
        except Exception as exc:  # readable projection; no traceback to the page
            self._send_personal_error(exc)
        finally:
            if owned and store is not None:
                store.close()

    def _handle_personal_detail(self, case_id: str) -> None:
        if not self._personal_enabled():
            self._send_json(404, {"status": "error", "error": {
                "code": "not_found", "message": "个人模式未启用。", "retryable": False}})
            return
        from .personal_page import PersonalPageError, normalize_case_detail

        store = None
        owned = False
        try:
            module = self._personal_module()
            store, owned = self._personal_store()
            payload = module.get_case(store, case_id=case_id)
            detail = normalize_case_detail(payload)
            if detail is None:
                raise PersonalPageError("案件不存在。", code="not_found")
            self._send_json(200, {"status": "ok", "case": detail})
        except KeyError:
            self._send_personal_error(PersonalPageError("案件不存在。", code="not_found"))
        except Exception as exc:
            self._send_personal_error(exc)
        finally:
            if owned and store is not None:
                store.close()

    def _handle_personal_document(self, case_id: str) -> None:
        """Serve the audited original through its case metadata.

        personal_research owns the content-addressed store; this route only
        reads the path/sha256 it records, verifies the digest and returns the
        bytes. HTML is forced to text/plain (never an executable page).
        """

        if not self._personal_enabled():
            self._send_json(404, {"status": "error", "error": {
                "code": "not_found", "message": "个人模式未启用。", "retryable": False}})
            return
        from .personal_page import PersonalPageError, personal_limits

        store = None
        owned = False
        try:
            module = self._personal_module()
            store, owned = self._personal_store()
            payload = module.get_case(store, case_id=case_id)
            document = payload.get("document") if isinstance(payload, dict) else None
            if not isinstance(document, dict):
                raise PersonalPageError("该案件没有可回查的原件。", code="not_found")
            filename = str(document.get("filename") or "announcement")
            expected_sha = str(document.get("sha256") or "")
            if not expected_sha:
                raise PersonalPageError(
                    "案件缺少原件摘要，拒绝返回。",
                    code="file_validation",
                    http_status=409,
                )
            root = Path(store.db_path).resolve().parent
            candidates = []
            if document.get("path"):
                candidates.append(Path(str(document["path"])))
            if document.get("relative_path"):
                candidates.append(root / str(document["relative_path"]))
            resolved: Optional[Path] = None
            for candidate in candidates:
                path = candidate if candidate.is_absolute() else root / candidate
                try:
                    path = path.resolve()
                except OSError:
                    continue
                if path != root and root not in path.parents:
                    continue
                if path.is_file():
                    resolved = path
                    break
            if resolved is None:
                raise PersonalPageError("原件文件缺失，无法回查。", code="not_found")
            limit = int(personal_limits(self.server.board_config)["max_upload_bytes"])
            try:
                stored_size = resolved.stat().st_size
            except OSError:
                raise PersonalPageError("原件文件缺失，无法回查。", code="not_found")
            if stored_size > limit:
                raise PersonalPageError(
                    "原件超过页面可回查大小上限。", code="file_validation", http_status=413
                )
            # Bound the read itself, not only the earlier stat: a file that
            # grows between stat and open must not be pulled into memory.
            with resolved.open("rb") as handle:
                data = handle.read(limit + 1)
                if len(data) > limit or handle.read(1):
                    raise PersonalPageError(
                        "原件超过页面可回查大小上限。",
                        code="file_validation",
                        http_status=413,
                    )
            if hashlib.sha256(data).hexdigest() != expected_sha:
                raise PersonalPageError(
                    "原件摘要与案件记录不一致，拒绝返回。",
                    code="file_validation",
                    http_status=409,
                )
            document_format = str(document.get("format") or "").strip().lower()
            if not document_format and Path(filename).suffix.lower() == ".pdf":
                document_format = "pdf"
            content_type = (
                "application/pdf"
                if document_format == "pdf"
                else "text/plain; charset=utf-8"
            )
            self._send(200, data, content_type, extra_headers={
                "Content-Disposition": _content_disposition(filename),
                "X-Content-Type-Options": "nosniff",
                "Referrer-Policy": "no-referrer",
                "Content-Security-Policy": "default-src 'none'; frame-ancestors 'none'",
            })
        except KeyError:
            self._send_personal_error(PersonalPageError("案件不存在。", code="not_found"))
        except Exception as exc:
            self._send_personal_error(exc)
        finally:
            if owned and store is not None:
                store.close()

    def _handle_personal_create(self) -> None:
        if not self._personal_enabled():
            self._send_json(404, {"status": "error", "error": {
                "code": "not_found", "message": "个人模式未启用。", "retryable": False}})
            return
        from .personal_page import (
            MAX_MULTIPART_OVERHEAD,
            MAX_QUESTION_CHARS,
            MAX_SYMBOL_CHARS,
            PersonalPageError,
            normalize_case_detail,
            parse_multipart_form,
            personal_limits,
            sanitize_filename,
            validate_document,
        )

        limits = personal_limits(self.server.board_config)
        max_upload = int(limits["max_upload_bytes"])
        max_question = int(limits.get("max_question_chars") or MAX_QUESTION_CHARS)
        length = int(self.headers.get("Content-Length") or 0)
        if length <= 0:
            self._send_personal_error(
                PersonalPageError("上传内容为空，请重新选择文件。", code="invalid_request")
            )
            return
        if length > max_upload + MAX_MULTIPART_OVERHEAD:
            self._send_personal_error(
                PersonalPageError(
                    "上传内容超过 {0} MB 上限。".format(limits["max_upload_mb"]),
                    code="file_validation",
                    http_status=413,
                )
            )
            return
        body = self.rfile.read(length)
        store = None
        owned = False
        try:
            fields, upload = parse_multipart_form(
                self.headers.get("Content-Type", ""), body
            )
            symbol = str(fields.get("symbol") or "").strip()
            question = str(fields.get("question") or "").strip()
            if not symbol:
                raise PersonalPageError("请填写股票代码。", code="invalid_request")
            if len(symbol) > MAX_SYMBOL_CHARS:
                raise PersonalPageError("股票代码过长。", code="invalid_request")
            if not question:
                raise PersonalPageError("请填写研究问题。", code="invalid_request")
            if len(question) > max_question:
                raise PersonalPageError(
                    "研究问题超过 {0} 字上限。".format(max_question),
                    code="invalid_request",
                )
            if upload is None:
                raise PersonalPageError(
                    "请选择 HTML 或 PDF 公告原件。", code="file_validation"
                )
            _field, raw_filename, content_type, document = upload
            filename = sanitize_filename(raw_filename)
            validate_document(
                filename, content_type, document, max_bytes=max_upload
            )
            module = self._personal_module()
            store, owned = self._personal_store()
            payload = module.open_case(
                store,
                config=self.server.board_config,
                symbol=symbol,
                question=question,
                filename=filename,
                document=document,
            )
            detail = normalize_case_detail(payload)
            if detail is None:
                raise PersonalPageError(
                    "研究入口没有返回案件。", code="unavailable"
                )
            self._send_json(200, {"status": "ok", "case": detail})
        except Exception as exc:
            self._send_personal_error(exc)
        finally:
            if owned and store is not None:
                store.close()

    def _handle_personal_followup(self, case_id: str) -> None:
        if not self._personal_enabled():
            self._send_json(404, {"status": "error", "error": {
                "code": "not_found", "message": "个人模式未启用。", "retryable": False}})
            return
        from .personal_page import (
            MAX_QUESTION_CHARS,
            PersonalPageError,
            normalize_case_detail,
        )

        length = int(self.headers.get("Content-Length") or 0)
        if length <= 0 or length > 65536:
            self._send_personal_error(
                PersonalPageError("追问内容为空或过大。", code="invalid_request")
            )
            return
        try:
            body = json.loads(self.rfile.read(length).decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            self._send_personal_error(
                PersonalPageError("追问请求必须是有效的 JSON。", code="invalid_request")
            )
            return
        if not isinstance(body, dict):
            self._send_personal_error(
                PersonalPageError("追问请求必须是 JSON 对象。", code="invalid_request")
            )
            return
        question = str(body.get("question") or "").strip()
        if not question:
            self._send_personal_error(
                PersonalPageError("请填写追问内容。", code="invalid_request")
            )
            return
        from .personal_page import personal_limits

        max_question = int(
            personal_limits(self.server.board_config).get("max_question_chars")
            or MAX_QUESTION_CHARS
        )
        if len(question) > max_question:
            self._send_personal_error(
                PersonalPageError(
                    "追问内容超过 {0} 字上限。".format(max_question),
                    code="invalid_request",
                )
            )
            return
        parent_task_id = str(body.get("parent_task_id") or "").strip() or None
        store = None
        owned = False
        try:
            module = self._personal_module()
            store, owned = self._personal_store()
            payload = module.follow_up(
                store,
                config=self.server.board_config,
                case_id=case_id,
                question=question,
                parent_task_id=parent_task_id,
            )
            detail = normalize_case_detail(payload)
            if detail is None:
                raise PersonalPageError("案件不存在。", code="not_found")
            self._send_json(200, {"status": "ok", "case": detail})
        except KeyError:
            self._send_personal_error(PersonalPageError("案件不存在。", code="not_found"))
        except Exception as exc:
            self._send_personal_error(exc)
        finally:
            if owned and store is not None:
                store.close()

    def do_GET(self) -> None:
        parsed = urlparse(self.path)
        if not self._valid_host():
            self._send_json(403, {"error": "loopback only"})
            return
        if not self._is_personal_path(parsed.path) and not self._valid_origin():
            self._send_json(403, {"error": "loopback only"})
            return
        store: TaskStore = self.server.task_store
        if parsed.path == "/health":
            self._send_json(200, {"status": "ok", "pid": __import__("os").getpid(), "board_version": _BOARD_VERSION})
            return
        if parsed.path == "/api/v1/tasks":
            with self.server.board_lock:
                self._send_json(200, _board_state(store, self.server.board_config))
            return
        if parsed.path == "/api/v1/overview":
            from .overview import build_overview

            with self.server.board_lock:
                try:
                    payload = build_overview(self.server.board_config, store=store)
                except Exception as exc:  # overview is a projection; degrade honestly
                    self._send_json(503, {"error": "overview unavailable: {0}".format(type(exc).__name__)})
                    return
            self._send_json(200, payload)
            return
        if parsed.path == "/api/v1/ops":
            from .ops_view import build_ops_view

            with self.server.board_lock:
                try:
                    payload = build_ops_view(self.server.board_config, store=store)
                except Exception as exc:  # projection; degrade honestly
                    self._send_json(503, {"error": "ops view unavailable: {0}".format(type(exc).__name__)})
                    return
            self._send_json(200, payload)
            return
        if parsed.path == "/api/v1/todo":
            from .todo_view import build_todo_view

            with self.server.board_lock:
                try:
                    payload = build_todo_view(self.server.board_config, store=store)
                except Exception as exc:  # projection; degrade honestly
                    self._send_json(503, {"error": "todo view unavailable: {0}".format(type(exc).__name__)})
                    return
            self._send_json(200, payload)
            return
        if parsed.path == "/api/v1/events-view":
            # NOT /api/v1/events: that URL is the SSE stream contract frozen
            # by ADR-001 and must keep streaming.
            from .events_view import build_events_view

            with self.server.board_lock:
                try:
                    payload = build_events_view(self.server.board_config, store=store)
                except Exception as exc:  # projection; degrade honestly
                    self._send_json(503, {"error": "events view unavailable: {0}".format(type(exc).__name__)})
                    return
            self._send_json(200, payload)
            return
        if parsed.path == "/api/v1/queries-view":
            # Kimi data-query ledger projection: read-only, never triggers a
            # gateway call or quota consumption.
            from .queries_view import build_queries_view

            with self.server.board_lock:
                try:
                    payload = build_queries_view(self.server.board_config)
                except Exception as exc:  # projection; degrade honestly
                    self._send_json(503, {"error": "queries view unavailable: {0}".format(type(exc).__name__)})
                    return
            self._send_json(200, payload)
            return
        if parsed.path == "/api/v1/personal/cases":
            self._handle_personal_list()
            return
        if parsed.path.startswith("/api/v1/personal/cases/"):
            document_case = self._personal_case_id(parsed.path, suffix="/document")
            if document_case:
                self._handle_personal_document(document_case)
                return
            case_id = self._personal_case_id(parsed.path)
            if not case_id:
                self._send_json(404, {"status": "error", "error": {
                    "code": "not_found", "message": "案件不存在。", "retryable": False}})
                return
            self._handle_personal_detail(case_id)
            return
        if parsed.path.startswith("/api/v1/tasks/"):
            task_id = parsed.path[len("/api/v1/tasks/"):]
            from .task_detail import task_detail

            with self.server.board_lock:
                try:
                    detail = task_detail(store, task_id, config=self.server.board_config)
                except TaskRuntimeError:
                    self._send_json(404, {"error": "unknown task_id"})
                    return
            self._send_json(200, detail)
            return
        if parsed.path == "/api/v1/events":
            self._stream_events()
            return
        if parsed.path == "/board":
            # The classic board keeps its old rendering in both modes.
            with self.server.board_lock:
                state = _board_state(store, self.server.board_config)
            self._send(200, _render_html(state, str(self.server.csrf_token)).encode("utf-8"), "text/html; charset=utf-8")
            return
        if parsed.path == "/personal":
            if self._personal_enabled():
                self._send_personal_page()
            else:
                self._send_json(404, {"status": "error", "error": {
                    "code": "not_found", "message": "个人模式未启用。", "retryable": False}})
            return
        if parsed.path == "/":
            if self._personal_enabled():
                self._send_personal_page()
                return
            with self.server.board_lock:
                state = _board_state(store, self.server.board_config)
            self._send(200, _render_html(state, str(self.server.csrf_token)).encode("utf-8"), "text/html; charset=utf-8")
            return
        self._send_json(404, {"error": "not found"})

    def _stream_events(self) -> None:
        """Server-sent events from the task outbox with Last-Event-ID resume.

        ADR-001 stage one: only public task-domain projections are pushed; the
        stream is bounded (SSE_MAX_SECONDS) so a slow client reconnects with
        its last received id instead of pinning a worker thread forever. A
        write failure on a dead connection ends the stream immediately.
        """

        import time as _time

        store: TaskStore = self.server.task_store
        try:
            last_id = int(self.headers.get("Last-Event-ID") or 0)
        except ValueError:
            last_id = 0
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Connection", "close")
        self.end_headers()
        deadline = _time.monotonic() + getattr(self.server, "sse_max_seconds", SSE_MAX_SECONDS)
        keepalive = getattr(self.server, "sse_keepalive_seconds", SSE_KEEPALIVE_SECONDS)
        idle_since = _time.monotonic()
        try:
            while _time.monotonic() < deadline:
                try:
                    with self.server.board_lock:
                        events = store.events_after(last_id, limit=50)
                except Exception:
                    # The store was closed (server shutdown); end the stream.
                    return
                for event in events:
                    last_id = int(event["sequence"])
                    message = {
                        "sequence": event["sequence"],
                        "event_id": event["event_id"],
                        "event_type": event["event_type"],
                        "task_id": event["task_id"],
                        "actor": event["actor"],
                        "created_at": event["created_at"],
                    }
                    body = json.dumps(message, ensure_ascii=False, default=str)
                    # No named `event:` line: default (message) events let the
                    # browser's EventSource.onmessage handle every type with
                    # one handler; the type travels inside the JSON payload.
                    self.wfile.write("id: {0}\ndata: {1}\n\n".format(last_id, body).encode("utf-8"))
                    self.wfile.flush()
                    idle_since = _time.monotonic()
                if _time.monotonic() - idle_since >= keepalive:
                    self.wfile.write(b": keepalive\n\n")
                    self.wfile.flush()
                    idle_since = _time.monotonic()
                _time.sleep(SSE_POLL_SECONDS)
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
            return

    def do_POST(self) -> None:
        parsed = urlparse(self.path)
        if not self._valid_host():
            self._send_json(403, {"error": "loopback only"})
            return
        if not self._is_personal_path(parsed.path) and not self._valid_origin():
            self._send_json(403, {"error": "loopback only"})
            return
        # ---- R10 personal session routes (fail closed without a store) ----
        if parsed.path == "/api/v1/personal/login":
            self._handle_personal_login()
            return
        if parsed.path == "/api/v1/personal/logout":
            self._handle_personal_logout()
            return
        # ---- R14 workspace routes (session mode enforced, CSRF required) ----
        if parsed.path == "/api/v1/workspace/create":
            self._handle_workspace("create")
            return
        if parsed.path == "/api/v1/workspace/cancel":
            self._handle_workspace("cancel")
            return
        if parsed.path == "/api/v1/workspace/followup":
            self._handle_workspace("followup")
            return
        if parsed.path == "/api/v1/workspace/rerun":
            self._handle_workspace("rerun")
            return
        # ---- stage-1 personal page routes (loopback only, no login) ----
        if parsed.path == "/api/v1/personal/cases":
            self._handle_personal_create()
            return
        if parsed.path.startswith("/api/v1/personal/cases/"):
            case_id = self._personal_case_id(parsed.path, suffix="/followup")
            if not case_id:
                self._send_json(404, {"status": "error", "error": {
                    "code": "not_found", "message": "案件不存在。", "retryable": False}})
                return
            self._handle_personal_followup(case_id)
            return
        if parsed.path != "/api/v1/human-responses":
            self._send_json(404, {"error": "not found"})
            return
        length = int(self.headers.get("Content-Length") or 0)
        if length <= 0 or length > 65536:
            self._send_json(400, {"error": "invalid body size"})
            return
        raw = self.rfile.read(length).decode("utf-8", "replace")
        header_token = self.headers.get("X-Task-Board-CSRF", "")
        expected = str(self.server.csrf_token)
        supplied = header_token
        if not supplied:
            try:
                from urllib.parse import parse_qs

                values = parse_qs(raw).get("csrf_token") or []
                supplied = values[-1] if values else ""
            except Exception:
                supplied = ""
        if not supplied or not expected or not hmac.compare_digest(str(supplied), expected):
            self._send_json(403, {"error": "csrf validation failed"})
            return
        try:
            if header_token:
                body = json.loads(raw)
            else:
                from urllib.parse import parse_qs

                form = {key: (vals[-1] if vals else "") for key, vals in parse_qs(raw).items()}
                body = form
        except json.JSONDecodeError:
            self._send_json(400, {"error": "body must be JSON or a form"})
            return
        task_id = str(body.get("task_id") or "")
        decision = str(body.get("decision") or "")
        actor = str(body.get("actor") or "")
        # ---- R10/A46: session mode makes the principal SERVER-SIDE ----
        if getattr(self.server, "session_store", None) is not None:
            from .identity_providers import SESSION_COOKIE_NAME, PersonalSessionError

            if actor:
                # A form actor is not merged, not honored — it is rejected so
                # a forged name can never ride a valid session (A46).
                self._send_json(403, {"error": "actor_from_session_only",
                                      "detail": "supply no actor field; the session names the principal"})
                return
            cookie = self._session_cookie(SESSION_COOKIE_NAME)
            try:
                session = self.server.session_store.resolve(cookie)
            except PersonalSessionError as exc:
                self._send_json(403, {"error": "session_required",
                                      "detail": str(exc)})
                return
            actor = session.actor
        try:
            expected_version = int(body.get("expected_version") or 0)
        except (TypeError, ValueError):
            self._send_json(400, {"error": "expected_version must be an integer"})
            return
        if decision not in HUMAN_DECISIONS:
            self._send_json(400, {"error": "decision must be one of {0}".format(sorted(HUMAN_DECISIONS))})
            return
        input_patch: Optional[Dict[str, Any]] = None
        if decision == "provide_input":
            patch_text = str(body.get("input_patch") or "")
            try:
                input_patch = json.loads(patch_text) if patch_text.strip() else None
            except json.JSONDecodeError:
                self._send_json(400, {"error": "input_patch must be a JSON object"})
                return
        store: TaskStore = self.server.task_store
        try:
            with self.server.board_lock:
                task = store.record_human_response(
                    task_id,
                    actor=actor,
                    decision=decision,
                    expected_version=expected_version,
                    command_id=str(body.get("command_id") or ""),
                    input_patch=input_patch,
                    notes=str(body.get("notes") or ""),
                )
        except (TaskVersionConflictError, TaskIdempotencyConflictError) as exc:
            self._send_json(409, {"error": str(exc)})
            return
        except TaskRuntimeError as exc:
            self._send_json(400, {"error": str(exc)})
            return
        self._send_json(200, {
            "status": "recorded",
            "task": task,
            "scope_note": "personal acknowledgement is not institutional approval",
        })


def serve_task_board(config: Dict[str, Any], host: str = "127.0.0.1", port: int = 8768,
                     *, personal_mode: Optional[bool] = None) -> None:
    db_path = project_path(
        str((config.get("task_runtime") or {}).get("db_path") or "data/task_runtime/tasks.sqlite3")
    )
    store = TaskStore(db_path)
    server = create_task_board_server(store, host=host, port=port, config=config,
                                      personal_mode=personal_mode)
    resolved = bool(getattr(server, "personal_mode", False))
    print(
        "{0}: http://{1}:{2}/".format(
            "personal research" if resolved else "task board", host, port
        )
    )
    if resolved:
        print("classic board: http://{0}:{1}/board".format(host, port))
    try:
        server.serve_forever()
    finally:
        server.server_close()
        store.close()


def main() -> None:
    parser = argparse.ArgumentParser(description="Serve the read-only research task board")
    parser.add_argument("--config", default="config/watchlist.local.json")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8768)
    parser.add_argument(
        "--personal",
        action="store_true",
        help="显式启用个人研究页（也可在配置中设置 personal_page.enabled=true）",
    )
    args = parser.parse_args()
    from .config import load_config

    serve_task_board(
        load_config(args.config),
        host=args.host,
        port=args.port,
        personal_mode=True if args.personal else None,
    )


if __name__ == "__main__":
    main()
