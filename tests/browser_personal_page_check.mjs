// Real-Chromium walkthrough for the 8768 personal research page.
//
// Zero npm dependencies: launches an installed Chrome/Chromium and drives it
// over the DevTools protocol. Start the fixture first:
//
//   python3 tests/personal_page_fixture_server.py --port 8769 --xss --pending-polls 1 --race
//   node tests/browser_personal_page_check.mjs --url http://127.0.0.1:8769/
//
// The fixture returns one deferred (running) result so this check also proves
// the 处理中 state and polling path. No model call or document parsing happens.
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { spawn } from "node:child_process";

const args = new Map();
for (let i = 2; i < process.argv.length; i += 2) {
  args.set(String(process.argv[i]).replace(/^--/, ""), process.argv[i + 1]);
}
const pageUrl = args.get("url") || "http://127.0.0.1:8769/";
const uploadPath = args.get("upload");
const screenshotPath = args.get("screenshot");
const cdpPort = Number(args.get("cdp-port") || 9333);

function findChrome() {
  const explicit = args.get("chrome") || process.env.CHROME_PATH;
  if (explicit) return explicit;
  const candidates = [
    "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
    "/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge",
    "/usr/bin/google-chrome",
    "/usr/bin/chromium",
  ];
  const cacheRoot = path.join(os.homedir(), "Library/Caches/ms-playwright");
  try {
    for (const name of fs.readdirSync(cacheRoot).filter((entry) => entry.startsWith("chromium-"))) {
      candidates.push(path.join(
        cacheRoot, name, "chrome-mac-arm64",
        "Google Chrome for Testing.app/Contents/MacOS/Google Chrome for Testing"
      ));
    }
  } catch (error) { /* no Playwright cache */ }
  const found = candidates.find((candidate) => fs.existsSync(candidate));
  if (!found) {
    throw new Error("No Chrome/Chromium found. Pass --chrome <path> or set CHROME_PATH.");
  }
  return found;
}

const chrome = findChrome();
const userDataDir = fs.mkdtempSync(path.join(os.tmpdir(), "personal-page-chrome-"));
const child = spawn(chrome, [
  "--headless=new",
  "--disable-gpu",
  "--no-first-run",
  "--no-default-browser-check",
  "--disable-extensions",
  `--remote-debugging-port=${cdpPort}`,
  `--user-data-dir=${userDataDir}`,
  "about:blank",
], { stdio: ["ignore", "ignore", "pipe"] });
child.stderr.on("data", () => {});

const checks = [];
function check(name, condition, detail = "") {
  checks.push({ name, ok: Boolean(condition), detail });
  console.log(`${condition ? "PASS" : "FAIL"} ${name}${!condition && detail ? " :: " + detail : ""}`);
}
const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms));

async function json(url) {
  const response = await fetch(url);
  if (!response.ok) throw new Error(`${url} -> ${response.status}`);
  return response.json();
}

async function waitForTarget() {
  for (let i = 0; i < 100; i += 1) {
    try {
      const targets = await json(`http://127.0.0.1:${cdpPort}/json/list`);
      const target = targets.find((item) => item.type === "page");
      if (target) return target;
    } catch (error) { /* still starting */ }
    await sleep(100);
  }
  throw new Error("Chromium DevTools endpoint did not start");
}

let ws;
try {
  const target = await waitForTarget();
  ws = new WebSocket(target.webSocketDebuggerUrl);
  await new Promise((resolve, reject) => {
    ws.onopen = resolve;
    ws.onerror = reject;
  });
  let nextId = 0;
  const pending = new Map();
  ws.onmessage = (event) => {
    const message = JSON.parse(event.data);
    if (!message.id || !pending.has(message.id)) return;
    const { resolve, reject } = pending.get(message.id);
    pending.delete(message.id);
    if (message.error) reject(new Error(JSON.stringify(message.error)));
    else resolve(message.result);
  };
  const send = (method, params = {}) => new Promise((resolve, reject) => {
    const id = ++nextId;
    pending.set(id, { resolve, reject });
    ws.send(JSON.stringify({ id, method, params }));
  });
  await send("Page.enable");
  await send("Runtime.enable");

  const evaluate = async (expression) => {
    const result = await send("Runtime.evaluate", {
      expression, returnByValue: true, awaitPromise: true, userGesture: true,
    });
    if (result.exceptionDetails) {
      throw new Error("page evaluate failed: " + JSON.stringify(result.exceptionDetails));
    }
    return result.result.value;
  };
  const waitFor = async (expression, timeoutMs = 20000, label = expression) => {
    const started = Date.now();
    while (Date.now() - started < timeoutMs) {
      let value;
      try { value = await evaluate(expression); } catch (error) { value = false; }
      if (value) return value;
      await sleep(200);
    }
    throw new Error("timeout waiting for: " + label);
  };

  await send("Page.navigate", { url: pageUrl });
  await waitFor("document.readyState === 'complete'", 10000, "initial load");
  await waitFor("!!window.__personalPageState", 10000, "personal page JS");

  // ---- first question + upload -------------------------------------------
  const uploadName = uploadPath ? path.basename(uploadPath) : "公告 2026.html";
  const uploadContent = uploadPath
    ? fs.readFileSync(uploadPath, "utf8")
    : "<html><body><p>2026 年半年度报告：营业收入同比增长 12.3%。</p>" +
      "<p>经营活动现金流量净额为 8.5 亿元。</p>" +
      "<p>应收账款增加主要系客户账期调整所致。</p>" +
      "<script>window.__uploadedPwned=1</script></body></html>";
  const selectedName = await evaluate(`(() => {
    const symbol = document.getElementById('symbol');
    symbol.value = '600519';
    symbol.dispatchEvent(new Event('input', {bubbles: true}));
    const question = document.getElementById('question');
    question.value = '这份公告对公司的经营和现金流意味着什么？';
    question.dispatchEvent(new Event('input', {bubbles: true}));
    const input = document.getElementById('file');
    const file = new File([${JSON.stringify(uploadContent)}], ${JSON.stringify(uploadName)},
                          {type: 'text/html'});
    const transfer = new DataTransfer();
    transfer.items.add(file);
    input.files = transfer.files;
    input.dispatchEvent(new Event('change', {bubbles: true}));
    return input.files.length + ':' + input.files[0].name;
  })()`);
  check("browser_file_input_has_chinese_name", selectedName === `1:${uploadName}`, selectedName);
  await evaluate("document.getElementById('new-form').requestSubmit(); true");

  // The entry is slow enough (deferred stub or fake client) to observe 处理中.
  await waitFor(
    "document.getElementById('status').className.indexOf('processing') >= 0",
    5000, "processing feedback"
  );
  const processing = await evaluate(`(() => {
    const status = document.getElementById('status');
    return {text: status.textContent, cls: status.className};
  })()`);
  check("processing_state_visible_before_model_returns",
        /处理中|正在上传并研究/.test(processing.text) && processing.cls.includes("processing"),
        JSON.stringify(processing));
  await waitFor("window.__personalPageState().versions.length >= 1", 20000, "first version");
  await waitFor(
    "(() => { const s = window.__personalPageState();" +
    " return s.versions.length >= 1 && s.status_class === 'ok'; })()",
    20000, "first version completed"
  );

  const first = await evaluate(`(() => ({
    state: window.__personalPageState(),
    text: document.getElementById('case-panel').innerText,
    citations: Array.from(document.querySelectorAll('.citation')).map((node) => node.innerText),
    badges: document.querySelectorAll('.badge.verify').length,
    missing: Array.from(document.querySelectorAll('.missing')).map((node) => node.innerText),
    tabs: Array.from(document.querySelectorAll('.version-tab')).map((node) => ({
      text: node.innerText, selected: node.classList.contains('selected'),
      taskId: node.getAttribute('data-task-id')
    })),
    pwnedStub: window.__stubPwned === undefined ? null : window.__stubPwned,
    pwnedUpload: window.__uploadedPwned === undefined ? null : window.__uploadedPwned,
    injectedScripts: Array.from(document.querySelectorAll('script'))
      .filter((node) => /__stubPwned|__uploadedPwned/.test(node.textContent || '')).length,
    badImages: document.querySelectorAll('img[src="x"]').length
  }))()`);
  check("first_version_selected",
        first.state.selected_index === 0 && first.tabs.length === 1 && first.tabs[0].selected,
        JSON.stringify(first.tabs));
  check("original_upload_name_displayed", first.text.includes(uploadName), first.text.slice(0, 400));
  check("analysis_displayed", first.text.includes("营业收入同比增长 12.3%"));
  check("counterevidence_displayed", first.text.includes("应收账款"));
  check("per_claim_citations_displayed",
        first.citations.length >= 2 &&
        first.citations.every((text) => text.includes(uploadName)) &&
        first.citations.some((text) => /第\s*[0-9]+\s*[页段]/.test(text)) &&
        first.citations.some((text) => text.includes("营业收入") ||
                                        text.includes("现金流量净额")),
        JSON.stringify(first.citations));
  check("pending_verification_displayed",
        first.badges >= 1 && first.text.includes("待核实"));
  check("null_metric_displayed",
        first.missing.some((text) => text.includes("null（缺失）")),
        JSON.stringify(first.missing));
  check("originals_never_execute_html_or_pdf",
        first.pwnedStub === null && first.pwnedUpload === null &&
        first.injectedScripts === 0 && first.badImages === 0,
        JSON.stringify({ pwnedStub: first.pwnedStub, pwnedUpload: first.pwnedUpload,
                         injectedScripts: first.injectedScripts, badImages: first.badImages }));

  // ---- follow-up ---------------------------------------------------------
  await evaluate(`(() => {
    const input = document.getElementById('followup-question');
    input.value = '应收账款上升的原因是什么？';
    input.dispatchEvent(new Event('input', {bubbles: true}));
    document.getElementById('followup-form').requestSubmit();
    return true;
  })()`);
  await waitFor("window.__personalPageState().versions.length >= 2", 20000, "second version");
  await waitFor(
    "(() => { const s = window.__personalPageState();" +
    " return s.versions.length >= 2 && s.status_class === 'ok'; })()",
    20000, "second version complete"
  );
  const second = await evaluate(`(() => ({
    state: window.__personalPageState(),
    text: document.getElementById('case-panel').innerText,
    claims: Array.from(document.querySelectorAll('#version-view .claim-text'))
      .map((node) => node.innerText),
    tabs: Array.from(document.querySelectorAll('.version-tab')).map((node) => ({
      text: node.innerText, selected: node.classList.contains('selected')
    }))
  }))()`);
  check("followup_added_version_and_selected_latest",
        second.state.versions.length === 2 && second.state.selected_index === 1 &&
        second.tabs.length === 2 && second.tabs[1].selected,
        JSON.stringify(second.tabs));
  check("followup_analysis_visible",
        second.claims.some((text) => text.includes("账期调整")),
        JSON.stringify(second.claims));
  check("followup_parent_is_previous_version",
        second.state.versions[1].parent_task_id === second.state.versions[0].task_id,
        JSON.stringify(second.state.versions));

  // ---- select the earlier version ---------------------------------------
  await evaluate("document.querySelectorAll('.version-tab')[0].click(); true");
  await sleep(200);
  const earlier = await evaluate(`(() => ({
    state: window.__personalPageState(),
    text: document.getElementById('case-panel').innerText,
    claims: Array.from(document.querySelectorAll('#version-view .claim-text'))
      .map((node) => node.innerText),
    tabs: Array.from(document.querySelectorAll('.version-tab')).map((node) => ({
      text: node.innerText, selected: node.classList.contains('selected')
    })),
    parentText: document.getElementById('followup-parent').textContent
  }))()`);
  check("earlier_version_selected_clearly",
        earlier.state.selected_index === 0 && earlier.tabs[0].selected && !earlier.tabs[1].selected,
        JSON.stringify(earlier.tabs));
  check("earlier_version_content_restored",
        earlier.claims.some((text) => /营收|营业收入/.test(text)) &&
        !earlier.claims.some((text) => text.includes("账期调整")),
        JSON.stringify(earlier.claims));
  check("followup_targets_selected_version",
        earlier.parentText.includes(earlier.state.versions[0].task_id), earlier.parentText);

  // ---- reopen the case from history -------------------------------------
  await send("Page.reload");
  await waitFor("document.readyState === 'complete' && !!window.__personalPageState", 10000, "reload");
  await waitFor("document.querySelectorAll('.case-link').length >= 1", 10000, "history entry");
  await evaluate("document.querySelector('.case-link').click(); true");
  await waitFor("window.__personalPageState().versions.length >= 2", 15000, "reopened case");
  const reopened = await evaluate(`(() => ({
    state: window.__personalPageState(),
    text: document.getElementById('case-panel').innerText,
    tabs: Array.from(document.querySelectorAll('.version-tab')).map((node) => ({
      text: node.innerText, selected: node.classList.contains('selected')
    }))
  }))()`);
  check("reopen_from_history_shows_both_versions",
        reopened.state.versions.length === 2 && reopened.tabs.length === 2 &&
        reopened.state.selected_index === 1,
        JSON.stringify(reopened.tabs));
  check("reopen_shows_selected_version_and_original",
        reopened.text.includes(uploadName) && reopened.text.includes("账期调整"));

  // ---- original document retrieval --------------------------------------
  const documentHref = await evaluate(
    "(() => { const link = document.querySelector('#version-view a.orig-link');" +
    " return link ? link.getAttribute('href') : ''; })()"
  );
  check("original_link_visible", documentHref.indexOf("/document") >= 0, documentHref);
  const original = await evaluate(`(async () => {
    const response = await fetch(${JSON.stringify(documentHref)});
    const text = await response.text();
    return {
      status: response.status,
      type: response.headers.get('content-type'),
      text: text,
      pwned: window.__uploadedPwned === undefined ? null : window.__uploadedPwned
    };
  })()`);
  check("original_served_as_safe_text",
        original.status === 200 &&
        String(original.type || "").startsWith("text/plain") &&
        original.text.indexOf("营业收入同比增长 12.3%") >= 0 &&
        original.pwned === null,
        JSON.stringify({ status: original.status, type: original.type,
                         pwned: original.pwned, text: original.text.slice(0, 120) }));

  // ---- history race: a slow older detail response must not win -----------
  // Start the server with --race: symbol 600519's detail response is delayed.
  async function createCase(symbol, question) {
    const form = new FormData();
    form.append("symbol", symbol);
    form.append("question", question);
    form.append("file", new File(
      ["<html><body><p>", symbol, " 公告：营业收入同比增长 12.3%。</p></body></html>"],
      "公告-" + symbol + ".html", { type: "text/html" }
    ));
    const response = await fetch(new URL("api/v1/personal/cases", pageUrl), {
      method: "POST", body: form,
    });
    const data = await response.json();
    if (!response.ok || data.status !== "ok") {
      throw new Error("create case failed: " + response.status + " " + JSON.stringify(data));
    }
    return data.case;
  }
  const slowCase = await createCase("600519", "慢请求案件");
  const fastCase = await createCase("600900", "最后点击的案件");
  await send("Page.reload");
  await waitFor("document.readyState === 'complete' && !!window.__personalPageState",
                10000, "race reload");
  const slowSelector = `.case-link[data-case-id="${slowCase.case_id}"]`;
  const fastSelector = `.case-link[data-case-id="${fastCase.case_id}"]`;
  await waitFor(`!!document.querySelector('${slowSelector}')`, 10000, "slow case entry");
  await waitFor(`!!document.querySelector('${fastSelector}')`, 10000, "fast case entry");
  await evaluate(`document.querySelector('${slowSelector}').click(); true`);
  await sleep(150);
  await evaluate(`document.querySelector('${fastSelector}').click(); true`);
  await sleep(2000);  // longer than the fixture's slow response
  const race = await evaluate(`(() => ({
    state: window.__personalPageState(),
    title: document.getElementById('case-title').textContent,
    parent: document.getElementById('followup-parent').textContent,
    selectedLink: (document.querySelector('.case-link.selected') || {}).getAttribute
      ? document.querySelector('.case-link.selected').getAttribute('data-case-id') : ''
  }))()`);
  const fastTask = fastCase.versions[fastCase.versions.length - 1].task_id;
  check("history_keeps_last_clicked_case",
        race.state.case_id === fastCase.case_id &&
        race.state.symbol === "600900" &&
        race.title.indexOf("600900") === 0 &&
        race.selectedLink === fastCase.case_id,
        JSON.stringify(race));
  check("race_followup_targets_last_case", race.parent.includes(fastTask), race.parent);

  async function getJson(url) {
    const response = await fetch(url);
    return response.json();
  }

  // ---- completed follow-up must not pull the page back to its old case ----
  const followupPath = "/api/v1/personal/cases/" + fastCase.case_id + "/followup";
  await evaluate(`(() => {
    const originalFetch = window.fetch.bind(window);
    window.__realFetch = originalFetch;
    const gate = new Promise((resolve) => { window.releasePendingFollowup = resolve; });
    window.fetch = (url, options) => {
      const response = originalFetch(url, options);
      if (url !== ${JSON.stringify(followupPath)} || options.method !== "POST") return response;
      return response.then((pending) => {
        window.pendingFollowupHttpStatus = pending.status;
        return gate.then(() => pending);
      });
    };
    document.getElementById("followup-question").value = "这是用于历史切换测试的追问。";
    document.getElementById("followup-form").requestSubmit();
    return true;
  })()`);
  await waitFor("window.pendingFollowupHttpStatus === 200", 10000, "follow-up POST completed");
  await evaluate(`document.querySelector('${slowSelector}').click(); true`);
  await waitFor("window.__personalPageState().case_id === " + JSON.stringify(slowCase.case_id),
                10000, "other history case is open");
  await evaluate("window.releasePendingFollowup(); true");
  await waitFor("!document.querySelector('#followup-form button[type=submit]').disabled",
                5000, "follow-up UI has processed its response");
  await evaluate("window.fetch = window.__realFetch; true");
  const selectedAfterFollowup = await evaluate(`(() => ({
    state: window.__personalPageState(),
    parent: document.getElementById("followup-parent").textContent
  }))()`);
  const reopenedFollowup = await getJson(
    new URL("api/v1/personal/cases/" + fastCase.case_id, pageUrl)
  );
  const slowTask = slowCase.versions[slowCase.versions.length - 1].task_id;
  check("completed_followup_stays_in_its_case",
        reopenedFollowup.case.versions.length > fastCase.versions.length);
  check("completed_followup_keeps_selected_history_case",
        selectedAfterFollowup.state.case_id === slowCase.case_id &&
        selectedAfterFollowup.parent.includes(slowTask),
        "expected 600519; displayed " + selectedAfterFollowup.state.symbol);

  // ---- reopening the same case discards the previous poll's callbacks -----
  const pollPath = "/api/v1/personal/cases/" + fastCase.case_id;
  const finishedDetail = await getJson(new URL(pollPath, pageUrl));
  const runningDetail = JSON.parse(JSON.stringify(finishedDetail));
  runningDetail.case.versions[runningDetail.case.versions.length - 1].status = "running";
  await evaluate(`(() => {
    const originalFetch = window.fetch.bind(window);
    window.__realFetch = originalFetch;
    const oldPoll = new Promise((resolve) => { window.releaseOldPoll = resolve; });
    const currentPoll = new Promise((resolve) => { window.releaseCurrentPoll = resolve; });
    const running = ${JSON.stringify(runningDetail)};
    const finished = ${JSON.stringify(finishedDetail)};
    const response = (body, status = 200) => new Response(JSON.stringify(body), {
      status, headers: {"Content-Type":"application/json"}
    });
    window.historyPollRequests = 0;
    window.fetch = (url, options) => {
      if (url !== ${JSON.stringify(pollPath)}) return originalFetch(url, options);
      window.historyPollRequests++;
      switch (window.historyPollRequests) {
        case 1:
        case 3:
          return Promise.resolve(response(running));
        case 2:
          return oldPoll.then(() => response({
            status:"error", error: {code:"unavailable", message:"旧轮询失败"}
          }, 503));
        default:
          return currentPoll.then(() => response(finished));
      }
    };
    document.querySelector('${fastSelector}').click();
    return true;
  })()`);
  await waitFor("window.historyPollRequests === 2", 8000, "first visit poll is in flight");
  await evaluate(`document.querySelector('${slowSelector}').click(); true`);
  await waitFor("window.__personalPageState().case_id === " + JSON.stringify(slowCase.case_id),
                8000, "other case visible");
  await evaluate(`document.querySelector('${fastSelector}').click(); true`);
  await waitFor("window.historyPollRequests === 4", 8000, "new visit poll is in flight");
  await evaluate("window.releaseOldPoll(); true");
  await sleep(300);
  const statusAfterOldPoll = await evaluate("window.__personalPageState().status_class");
  await evaluate("window.releaseCurrentPoll(); true");
  await sleep(300);
  const statusAfterCurrentPoll = await evaluate("window.__personalPageState().status_class");
  check("reopened_case_ignores_old_poll_error", statusAfterOldPoll === "processing",
        "expected processing; status=" + statusAfterOldPoll);
  check("reopened_case_accepts_current_poll", statusAfterCurrentPoll === "ok",
        "expected ok; status=" + statusAfterCurrentPoll);
  await evaluate("window.fetch = window.__realFetch; true");

  // ---- no follow-up POST while the newly clicked case is still loading ----
  const pendingSwitch = await evaluate(`(() => {
    const network = [];
    const originalFetch = window.fetch;
    window.fetch = function (request, options) {
      if (String(request).includes('/followup') && options && options.method === 'POST') {
        network.push({url: String(request), body: JSON.parse(options.body)});
        return new Promise(() => {});
      }
      return originalFetch.apply(this, arguments);
    };
    document.querySelector('${slowSelector}').click();
    const form = document.getElementById('followup-form');
    document.getElementById('followup-question').value = '切换加载中立即尝试追问';
    const button = form.querySelector('[type=submit]');
    const disabled = button.disabled;
    button.click();
    window.fetch = originalFetch;
    return {network, disabled};
  })()`);
  check("no_followup_posts_to_previous_case_while_selection_loads",
        !pendingSwitch.network.some((post) => post.url.includes(fastCase.case_id)),
        JSON.stringify(pendingSwitch));

  if (screenshotPath) {
    await evaluate(
      "document.getElementById('version-view').scrollIntoView({block: 'start'}); true"
    );
    await sleep(500);
    const shot = await send("Page.captureScreenshot", { format: "png" });
    fs.writeFileSync(screenshotPath, Buffer.from(shot.data, "base64"));
    console.log("screenshot: " + screenshotPath);
  }
} finally {
  try { if (ws) ws.close(); } catch (error) { /* already closed */ }
  child.kill("SIGTERM");
  await sleep(300);
  try { fs.rmSync(userDataDir, { recursive: true, force: true }); } catch (error) { /* best effort */ }
}

const failed = checks.filter((item) => !item.ok);
console.log(`\n${checks.length - failed.length}/${checks.length} browser checks passed`);
process.exit(failed.length ? 1 : 0);
