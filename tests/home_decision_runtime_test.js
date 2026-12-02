"use strict";
const assert = require("assert");
const fs = require("fs");
const path = require("path");
const vm = require("vm");
const crypto = require("crypto");
const root = path.join(__dirname, "..");
const home = path.join(root, "src/web/static/js/home");

// Small DOM transport, not a second implementation of the home event handler.
class Element {
  constructor(tag) {
    this.tagName = tag.toUpperCase(); this.children = []; this.attributes = {};
    this.style = {}; this.listeners = {}; this.className = ""; this.value = "";
    this.disabled = false; this.hidden = false; this._text = "";
    this.classList = {
      contains: c => this.className.split(/\s+/).includes(c),
      add: (...cs) => {this.className = [...new Set([...this.className.split(/\s+/).filter(Boolean), ...cs])].join(" ");},
      remove: c => {this.className = this.className.split(/\s+/).filter(x => x !== c).join(" ");},
    };
  }
  appendChild(child) {child.remove(); this.children.push(child); child.parentNode = this; return child;}
  insertBefore(child, reference) {
    if (reference === null) return this.appendChild(child);
    assert(this.children.includes(reference), "insertBefore reference must be a direct child");
    if (child === reference) return child;
    child.remove(); this.children.splice(this.children.indexOf(reference), 0, child);
    child.parentNode = this; return child;
  }
  removeChild(child) {this.children = this.children.filter(c => c !== child); child.parentNode = null;}
  remove() {this.parentNode?.removeChild(this);}
  replaceChildren(...children) {this.children.slice().forEach(c => c.remove()); children.forEach(c => this.appendChild(c));}
  setAttribute(k, v) {this.attributes[k] = String(v); if (k === "class") this.className = String(v);}
  getAttribute(k) {return k === "class" ? this.className : this.attributes[k] ?? null;}
  addEventListener(k, fn) {(this.listeners[k] ||= []).push(fn);}
  removeEventListener(k, fn) {this.listeners[k] = (this.listeners[k] || []).filter(listener => listener !== fn);}
  async expand() {this.open = true; await Promise.all((this.listeners.toggle || []).map(fn => fn({target: this})));}
  click() {if (!this.disabled) (this.listeners.click || []).forEach(fn => fn({target: this, preventDefault() {}}));}
  focus() {}
  get isConnected() {return this.root === true || Boolean(this.parentNode?.isConnected);}
  get lastChild() {return this.children.at(-1);}
  get nextSibling() {
    if (!this.parentNode) return null;
    const siblings = this.parentNode.children;
    return siblings[siblings.indexOf(this) + 1] ?? null;
  }
  contains(c) {return c === this || this.children.some(x => x.contains(c));}
  get textContent() {return this._text + this.children.map(c => c.textContent).join("");}
  set textContent(s) {this.replaceChildren(); this._text = String(s);}
  set innerHTML(s) {this.replaceChildren(); this._text = String(s);}
  get innerHTML() {return this._text;}
  matches(selector) {
    const last = selector.endsWith(":last-child");
    if (last && this.parentNode?.lastChild !== this) return false;
    selector = selector.replace(":last-child", "");
    if (selector.startsWith(".")) return selector.slice(1).split(".").every(c => this.classList.contains(c));
    if (selector.startsWith("#")) return this.id === selector.slice(1);
    const attr = selector.match(/^\[([^=]+)="([^"]+)"\]$/);
    if (attr) return this.getAttribute(attr[1]) === attr[2];
    return this.tagName.toLowerCase() === selector;
  }
  querySelectorAll(selector) {
    const parts = selector.trim().split(/\s+/);
    return this.children.flatMap(c => [c, ...c.descendants()]).filter(c => {
      if (!c.matches(parts.at(-1))) return false;
      let parent = c.parentNode;
      for (let i = parts.length - 2; i >= 0; i--) {
        while (parent && !parent.matches(parts[i])) parent = parent.parentNode;
        if (!parent) return false;
        parent = parent.parentNode;
      }
      return true;
    });
  }
  descendants() {return this.children.flatMap(c => [c, ...c.descendants()]);}
  querySelector(selector) {return this.querySelectorAll(selector)[0] || null;}
  closest(selector) {return this.matches(selector) ? this : this.parentNode?.closest(selector) || null;}
}

function loadHome({request, fetchDetails, dockingFetch, format = String, storedPointer = null, storedWaiting = null,
                   advancedConfig = {ragCount: 3, temperature: 0.7, molCount: 1}} = {}) {
  const body = new Element("body"); body.root = true;
  const composer = body.appendChild(new Element("div")); composer.className = "chat-composer";
  const fill = composer.appendChild(new Element("div")); fill.className = "fill";
  const input = fill.appendChild(new Element("textarea")), send = fill.appendChild(new Element("button"));
  const toolbar = composer.appendChild(new Element("div")); toolbar.className = "tool";
  const layout = body.appendChild(new Element("div")); layout.className = "index_con";
  const right = layout.appendChild(new Element("div")); right.className = "right";
  const chat = right.appendChild(new Element("div")); chat.style.display = "none";
  const timers = new Map(), sockets = [], logs = [], requests = [], detailsMounts = [], formatCalls = [];
  let detailsAborts = 0;
  let timer = 0, stored = storedPointer;
  const storage = new Map(storedWaiting ? [["medchat.decision.waiting.v1", storedWaiting]] : []);
  class Socket {
    static CONNECTING = 0; static OPEN = 1; static CLOSING = 2; static CLOSED = 3;
    constructor(url) {this.url = url; this.readyState = 0; this.sent = []; sockets.push(this);}
    send(raw) {assert.equal(this.readyState, 1); this.sent.push(JSON.parse(raw));}
    open() {this.readyState = 1; this.onopen();}
    emit(message) {this.onmessage({data: typeof message === "string" ? message : JSON.stringify(message)});}
    close(code = 1000, reason = "") {this.readyState = 3; this.onclose?.({code, reason, wasClean: true});}
  }
  const document = {body, readyState: "loading", addEventListener() {},
    createElement(tag) {return Object.assign(new Element(tag), {ownerDocument: document});},
    querySelector: s => body.querySelector(s), querySelectorAll: s => body.querySelectorAll(s),
    getElementById: id => body.querySelector("#" + id)};
  const renderer = {getCurrentTime: () => "12:00", updateConnectionStatus() {}, showNotification() {}};
  const window = {location: {host: "example.invalid", protocol: "http:"}, addEventListener() {},
    sessionStorage: {
      getItem: key => key.startsWith("medchat.decision.") || key.startsWith("medchat.docking.") ? storage.get(key) || null : stored,
      setItem: (key, value) => {if (key.startsWith("medchat.decision.") || key.startsWith("medchat.docking.")) storage.set(key, value); else stored = value;},
      removeItem: key => {if (key.startsWith("medchat.decision.") || key.startsWith("medchat.docking.")) storage.delete(key); else stored = null;},
    },
    HomeChatRenderer: renderer, WebSocket: Socket,
    HomeResultDetails: {
      mount(container, options) {detailsMounts.push({container, options});
        const node = new Element("details"); node.className = "result-details"; node.open = false;
        node.textContent = "查看明细"; container.appendChild(node); return node;},
      dispose(container) {container.querySelector(".result-details")?.remove();},
      abortAll() {detailsAborts++;},
    }};
  const context = vm.createContext({window, document, WebSocket: Socket, TextEncoder, AbortController, console: Object.fromEntries(
    ["log", "warn", "error"].map(k => [k, (...args) => logs.push([k, ...args])])),
    HomeChatRenderer: renderer, HomeFormatters: {formatContent: (s, options) => {formatCalls.push(options); return format(s);}},
    HomeAdvancedOptions: {getConfig: () => ({...advancedConfig})},
    setTimeout: (fn, ms) => {timers.set(++timer, {fn, ms}); return timer;}, clearTimeout: id => timers.delete(id),
    fetch: async (url, options) => {
      if (dockingFetch && url.startsWith("/api/agent/docking/")) return dockingFetch(url, options);
      requests.push([url, JSON.parse(options.body)]);
      return {ok: true, json: async () => vm.runInContext("JSON.parse", context)(JSON.stringify({success: true,
        data: request ? await request(url, JSON.parse(options.body)) : {confirmed: true}}))};},
  });
  for (const file of ["state.js", "chat_renderer.js", "config.js", "../shared/status.js", "molecule_candidates.js", "scientific_references.js", "evidence_report.js", "connection.js", "protocol.js", "task_state.js", "task_status.js", "task_panel.js", "docking_batch.js", "docking_consent.js"]) {
    vm.runInContext(fs.readFileSync(path.join(home, file), "utf8"), context, {filename: file});
  }
  context.HomeChatRenderer = window.HomeChatRenderer = Object.assign(window.HomeChatRenderer, renderer);
  context.HomeState = window.HomeState;
  context.HomeState.elements.chatContainer = chat;
  context.HomeConfig = window.HomeConfig;
  if (fetchDetails) {
    window.fetch = fetchDetails;
    Object.assign(context, {TextDecoder, Uint8Array});
    vm.runInContext(fs.readFileSync(path.join(home, "result_details.js"), "utf8"), context, {filename: "result_details.js"});
  }
  let source = fs.readFileSync(path.join(home, "main.js"), "utf8");
  // Expose lexical entry points only in this VM; run the complete real script.
  source = source.replace(/\}\)\(\);\s*$/, `window.testHome = {connectWebSocket, sendMessage, elements, scientificReferences,
    addUserMessage, addAssistantMessage, appendToLastMessage, displayRAGInfo, handleQuickAction, toggleRAG,
    prepare() {elements.input = window.testInput; elements.sendBtn = window.testSend;
      elements.chatContainer = window.testChat; bindEvents();}};})();`);
  Object.assign(window, {testInput: input, testSend: send, testChat: chat});
  vm.runInContext(source, context, {filename: "main.js"});
  window.testHome.prepare(); window.testHome.connectWebSocket(); sockets[0].open();
  return {body, chat, input, composer, fill, render: window.testHome, logs, requests, timers, sockets, storage, formatCalls, socket: sockets[0], refs: window.testHome.scientificReferences,
    renderer: window.HomeChatRenderer, detailsMounts, detailsAborts: () => detailsAborts,
    send: () => window.testHome.sendMessage(), reconnect: () => window.testHome.connectWebSocket(),
    button: name => body.querySelectorAll("button").find(b => b.textContent === name),
    ready: (mode, docking = false, details = false, goals = false) => sockets.at(-1).emit({type: "connection_ready", normal_chat_mode: mode,
      capabilities: {cancel: true, rag_retrieval: false, scientific_tools: ["property_calculator"],
        ...(goals ? {goal_steering: true} : {}), ...(details ? {result_formats: ["summary_details_v1"]} : {}),
        ...(docking ? {chat_docking: {preparation_available: true, execution_authorized: false}} : {})}}),
    flushTimers: () => {const pending = [...timers.values()]; timers.clear(); pending.forEach(t => t.fn());},
  };
}
const turn = "1".repeat(32), trace = "2".repeat(32), nonce = "3".repeat(32);
const accepted = (t = turn, tr = trace) => ({type: "request_accepted", turn_id: t, trace_id: tr});
const result = (status, t = turn, tr = trace) => ({type: "agent_result", turn_id: t, trace_id: tr,
  status, final_answer: "Measured value 0; unavailable is not zero.", message: "server result", warnings: [],
  metadata: {rag_requested: true, retrieval_performed: false,
    ...(status === "waiting_for_input" ? {waiting_for_input: true, continuation_id: nonce} : {})}});
const complete = (status, t = turn, tr = trace) => ({type: "complete", turn_id: t, trace_id: tr,
  status, content: "Measured value 0; unavailable is not zero.",
  continuation_id: status === "waiting_for_input" ? nonce : null});
function start(h, t = turn, tr = trace) {h.input.value = "Explain logP"; h.send(); h.socket.emit(accepted(t, tr));}
function candidateEvent(tr = trace) {
  const candidates = ["CCO", "CCN"].map((smiles, i) => ({
    candidate_id: `cand-${String(i + 1).padStart(3, "0")}-${crypto.createHash("sha256").update(smiles).digest("hex").slice(0, 8)}`,
    source_index: i + 1, smiles, original_smiles: smiles, canonical_smiles: smiles,
    validation: {valid: true, method: "RDKit"}, generation_provenance: {}, metadata: {}}));
  return {type: "molecule_candidates", trace_id: tr,
    source: {tool_name: "llm_molecular_generator", model_name: "synthetic historical fixture only", status: "partial"},
    candidate_set: {version: "1", requested_count: 3, valid_count: 2, unique_count: 2,
      invalid_count: 0, duplicate_count: 0, candidates, rejected: [], status: "partial"},
    warnings: ["synthetic historical candidates; no live generation"],
    reference: {trace_id: tr, presentation_id: "11111111-1111-4111-8111-111111111111", revision: "a".repeat(64),
      ordered_keys: candidates.map(c => ["observation", c.candidate_id])}};
}
const tick = () => new Promise(resolve => setImmediate(resolve));
let passed = 0, failed = 0;
async function test(name, fn) {
  try {await fn(); passed++; console.log("PASS " + name);}
  catch (error) {failed++; console.error("FAIL " + name, error.stack);}
}
async function run() {
  await test("a delivered answer precedes the original expandable execution events", () => {
    const h = loadHome(); h.ready("pi"); start(h);
    h.socket.emit({type:"agent_event", turn_id:turn, event:{trace_id:trace, event:"tool_started", tool:"property_calculator"}});
    const panel = h.chat.querySelector(".agent-task-panel");
    h.socket.emit(result("completed")); h.socket.emit(complete("completed"));
    const box = h.chat.querySelector(".assistant-wrapper .message-box");
    assert.strictEqual(panel.parentNode, box);
    assert(box.children.indexOf(panel) > box.children.indexOf(box.querySelector(".message-content")));
    assert(panel.textContent.includes("属性计算"));
  });
  await test("partial scientific results show an otherwise hidden stop reason exactly once", () => {
    const h = loadHome(); h.ready("pi"); start(h);
    h.socket.emit({...result("partial"), display_answer:"CCO 分子量 46.07 Da。",
      error:{message:"活性模型超时。"}, metadata:{stop_reason:"model_timeout"}});
    h.socket.emit(complete("partial"));
    const answer = h.chat.querySelector(".message-content").textContent;
    assert(answer.includes("46.07") && answer.split("活性模型超时。").length === 2);
  });
  await test("a reconnect asks for the last verified result without replaying chat or tools", () => {
    const h = loadHome();
    h.ready("pi"); start(h); h.socket.emit(result("completed"));
    h.socket.emit({...complete("completed"), metadata: {research_context: nonce}});
    h.reconnect();
    const socket = h.sockets.at(-1);
    socket.open();
    socket.emit({type:"connection_ready", normal_chat_mode:"pi", capabilities:{research_readback:true}});
    assert.deepEqual(socket.sent.filter(f => f.type !== "ping"), [{type:"restore_research_context", pointer:nonce}]);
    socket.emit({type:"research_context_restored", available:true});
    assert(h.chat.textContent.includes("已恢复上一轮可核验的研究结果"));
    assert(!socket.sent.some(f => f.type === "chat" || f.type === "resume"));
  });
  await test("refresh restores only the pointer returned with the cancelled read", () => {
    for (const authorized of [true, false]) {
      const h = loadHome(); h.ready("pi"); start(h);
      h.socket.emit(result("cancelled"));
      h.socket.emit({...complete("cancelled"), metadata: authorized ? {research_context: nonce} : {}});
      h.reconnect();
      const socket = h.sockets.at(-1);
      socket.open();
      socket.emit({type:"connection_ready", normal_chat_mode:"pi", capabilities:{research_readback:true}});
      assert.deepEqual(socket.sent.filter(f => f.type !== "ping"),
        authorized ? [{type:"restore_research_context", pointer:nonce}] : []);
    }
  });
  await test("a default chat can revise a server-selected scientific plan", () => {
    const h = loadHome(); h.ready("pi", false, false, true);
    h.input.value = "比较两个结构，只检查较轻的那个"; h.send();
    assert.equal(h.socket.sent.at(-1).type, "chat");
    h.socket.emit(accepted());
    const planning = {type: "goal_progress", turn_id: turn, trace_id: trace, revision: 1,
      phase: "planning", message: "正在比较", from_chat: true};
    h.socket.emit({...planning, trace_id: nonce});
    assert(!h.chat.textContent.includes("正在比较"));
    h.socket.emit(planning);
    assert(h.chat.textContent.includes("正在比较"));
    h.input.value = "只比较，不再检查规则"; h.send();
    assert.deepEqual(h.socket.sent.at(-1), {type: "goal_update", turn_id: turn, trace_id: trace,
      revision: 1, message: "只比较，不再检查规则"});
  });
  await test("goal revisions update one live analysis and preserve a newer draft", () => {
    const h = loadHome(); h.ready("pi", false, false, true);
    const mode = h.button("按目标分析"), send = h.render.elements.sendBtn;
    const offset = h.socket.sent.length;
    mode.click();
    h.input.value = "为这两个结构准备实验前简报"; send.click(); send.click();
    assert.deepEqual(h.socket.sent.slice(offset), [{type: "goal_start", message: "为这两个结构准备实验前简报",
      enable_tools: true}]);
    assert(send.disabled);
    h.socket.emit({...accepted(), goal_revision: 1});
    assert(!send.disabled && mode.disabled);
    const frame = {turn_id: turn, trace_id: trace, revision: 1, type: "goal_progress", phase: "observed", message: "性质已核验"};
    h.socket.emit(frame); assert(h.chat.textContent.includes("性质已核验"));
    const changed = "保留性质数据，只补做剩余分析";
    h.input.value = changed; send.click(); h.send();
    assert.deepEqual(h.socket.sent.at(-1), {type: "goal_update", turn_id: turn, trace_id: trace, revision: 1, message: changed});
    assert(send.disabled && h.socket.sent.length === offset + 2);
    h.input.value = "第三版草稿";
    const ack = {...frame, type: "goal_updated", revision: 2, message: changed};
    h.socket.emit({...ack, trace_id: nonce}); h.socket.emit({...ack, revision: 3});
    assert(send.disabled && !h.chat.textContent.includes(changed));
    h.socket.emit(ack); h.socket.emit(ack);
    assert.equal(h.chat.querySelectorAll(".user-message").length, 2);
    assert(h.chat.textContent.includes(changed) && !send.disabled);
    assert.equal(h.input.value, "第三版草稿");
    h.socket.emit({...frame, message: "迟到的旧进度"}); assert(!h.chat.textContent.includes("迟到的旧进度"));
    h.socket.emit({...frame, revision: 2, phase: "reused", message: "已复用性质"}); assert(h.chat.textContent.includes("已复用性质"));
    h.socket.emit({...result("completed"), goal_revision: 1}); assert(!send.disabled);
    h.socket.emit({...complete("completed"), goal_revision: 1}); assert(mode.disabled);
    h.socket.emit(result("completed")); assert(send.disabled);
    h.socket.emit(complete("completed")); assert(!send.disabled && !mode.disabled);
    assert.equal(h.chat.querySelectorAll(".assistant-message.complete").length, 1);
  });
  await test("goal mode requires the server capability and a rejected update keeps its draft", () => {
    const h = loadHome(); h.ready("pi"); assert(!h.button("按目标分析") || h.button("按目标分析").hidden);
    h.ready("pi", false, false, true); h.button("按目标分析").click();
    h.input.value = "研究目标"; h.send(); h.socket.emit({...accepted(), goal_revision: 1});
    h.input.value = "改目标"; h.send();
    const error = {type: "error", code: "goal_update_rejected", trace_id: trace, turn_id: turn, revision: 1};
    h.socket.emit({...error, turn_id: nonce}); assert(h.render.elements.sendBtn.disabled);
    h.socket.emit(error); assert(!h.render.elements.sendBtn.disabled && h.input.value === "改目标");
    assert(h.chat.querySelector('[role="status"]').textContent.includes("更新未被接受"));
    h.send(); assert.deepEqual(h.socket.sent.at(-1), h.socket.sent.at(-2));
  });
  await test("rejected goal start restores the draft without sending a second request", () => {
    const h = loadHome(); h.ready("pi", false, false, true); h.button("按目标分析").click();
    h.input.value = "我的目标"; h.send();
    const sent = h.socket.sent.length;
    h.socket.emit({type: "error", code: "invalid_goal_request"});
    assert(!h.render.elements.sendBtn.disabled && h.input.value === "我的目标");
    assert(h.chat.textContent.includes("目标未被接受") && h.socket.sent.length === sent);
    h.send(); h.input.value = "后来编辑的草稿";
    h.socket.emit({type: "error", code: "invalid_goal_request"});
    assert.equal(h.input.value, "后来编辑的草稿");
  });
  await test("a finished goal never swallows a racing revision", () => {
    const h = loadHome(); h.ready("pi", false, false, true); h.button("按目标分析").click();
    const notices = []; h.renderer.showNotification = msg => notices.push(msg);
    h.input.value = "初始目标"; h.send(); h.socket.emit({...accepted(), goal_revision: 1});
    h.input.value = "刚编辑的目标"; h.send();
    h.socket.emit({...result("completed"), goal_revision: 1});
    h.socket.emit({...complete("completed"), goal_revision: 1});
    assert(!h.render.elements.sendBtn.disabled && h.input.value === "刚编辑的目标");
    assert.equal(h.chat.querySelectorAll(".user-message").length, 1);
    assert(notices.some(msg => msg.includes("目标修改未生效")));
  });
  await test("reload restores an ordered batch in the chat using only its owner-scoped GET", async () => {
    const reads = [];
    const h = loadHome({dockingFetch: async (url, options) => {
      reads.push([url, options.method, options.credentials]);
      return {ok: true, json: async () => ({task_id: trace, status: "partial", pdb_id: "6SAM",
        rows: [{ordinal: 3, smiles: "CCO", status: "completed", best_energy: -3.1, total_poses: 2,
          download_path: `/api/agent/docking/tasks/${trace}/batch-poses/3`},
        {ordinal: 1, smiles: "CCN", status: "failed", error: "配体转换失败"}]})};
    }});
    h.storage.set("medchat.docking.batch.task.v1", trace);
    h.ready("pi", true); await tick();
    assert.deepEqual(reads, [[`/api/agent/docking/tasks/${trace}/batch-status`, "GET", "same-origin"]]);
    assert.equal(h.chat.style.display, "");
    assert(h.chat.textContent.includes("部分完成") && h.chat.textContent.includes("配体转换失败"));
    assert(h.chat.textContent.indexOf("候选 3") < h.chat.textContent.indexOf("候选 1"));
    assert(!h.button("确认并运行批量对接") && !h.button("取消批量对接"));
  });
  await test("a delivered target stays readable and the next draft waits for its own handoff", () => {
    const h = loadHome(); h.ready("pi", true); start(h);
    h.socket.emit(result("completed"));
    h.socket.emit({...complete("completed"), metadata: {structure_handoff_pending: true}});
    h.input.value = "用这个结构对接"; h.send();
    assert.equal(h.input.value, "用这个结构对接");
    assert(h.chat.textContent.includes("Measured value"));
    const ready = {type: "followup_ready", turn_id: turn, trace_id: trace};
    h.socket.emit({...ready, trace_id: nonce}); h.send();
    assert.equal(h.socket.sent.filter(f => f.type === "chat").length, 1);
    h.socket.emit(ready); h.send(); h.send();
    assert.deepEqual(h.socket.sent.filter(f => f.type === "chat").map(f => f.message), ["Explain logP", "用这个结构对接"]);
  });
  await test("first send opens the chat and enables system messages in the renderer", () => {
    const h = loadHome(); h.ready("pi");
    assert.equal(h.chat.style.display, "none");
    h.renderer.addSystemMessage("首页提示");
    assert(!h.chat.querySelector(".system-message"));
    h.input.value = "你好"; h.send();
    assert.equal(h.chat.style.display, "");
    assert(h.body.classList.contains("chat-active"));
    assert(h.chat.parentNode.classList.contains("chat-mode"));
    assert.deepEqual(h.socket.sent.filter(frame => frame.type === "chat").map(frame => frame.message), ["你好"]);
    h.renderer.addSystemMessage("聊天提示");
    assert(h.chat.querySelector(".system-message").textContent.includes("聊天提示"));
  });
  for (const top of [50, 400]) await test(`restored candidates reveal the chat and respect scroll position ${top}`, async () => {
    const event = candidateEvent();
    const {trace_id, presentation_id, revision} = event.reference;
    const h = loadHome({storedPointer: JSON.stringify({trace_id, presentation_id, revision}), request: async url => {
      assert(url.endsWith("/restore"));
      return {reference: event.reference, events: [event], source_status: "partial", warnings: [], expires_at: Date.now() / 1000 + 60};
    }});
    h.chat.clientHeight = 400;
    Object.defineProperty(h.chat, "scrollHeight", {get: () => 800 + h.chat.textContent.length});
    h.chat.scrollTop = top;
    h.ready("pi"); await tick();
    assert.equal(h.chat.style.display, "");
    assert(h.chat.textContent.includes("CCO"));
    assert.equal(h.chat.scrollTop, top === 50 ? top : h.chat.scrollHeight);
    assert(!h.socket.sent.some(frame => frame.type === "chat"));
  });
  await test("blank decision input gives feedback without sending chat", () => {
    const h = loadHome();
    h.ready("pi");
    let notice;
    h.render.elements.input.value = "   ";
    h.renderer.showNotification = message => { notice = message; };
    h.send();
    assert.equal(notice, "请输入消息内容");
    assert(!h.socket.sent.some(frame => frame.type === "chat"));
  });
  const repeatQuery = "请重复执行 3 次 CCO 的综合评价，比较每次调用的工具顺序、事件流和最终结论是否一致。";
  await test("the wording of a question cannot start a second run by itself", () => {
    const h = loadHome(); h.ready("pi"); h.input.value = repeatQuery; h.send();
    h.socket.emit(accepted()); h.socket.emit(result("completed")); h.socket.emit(complete("completed"));
    assert.equal(h.socket.sent.filter(f => f.type === "chat").length, 1);
  });
  function repeatComplete(status, t = turn, tr = trace, run = 1, series = trace) {
    return {...complete(status, t, tr), model_generation: "gen-A",
      metadata: {repeat_evaluation: {series, run, count: 3}}};
  }
  await test("a reviewed alternate phrasing uses the server's count and last trace", () => {
    const h = loadHome(); h.ready("pi");
    h.input.value = "同一份 CCO 帮我完整评两遍，把两份结论连同工具顺序摆在一起。";
    h.send(); h.socket.emit(accepted()); h.socket.emit(result("completed"));
    const first = repeatComplete("completed");
    first.metadata.repeat_evaluation.count = 2;
    h.socket.emit(first);
    const sends = () => h.socket.sent.filter(f => f.type === "chat");
    assert.equal(sends().length, 2);
    assert.equal(sends()[1].repeat_of, trace);
    const t = "9".repeat(32), tr = "7".repeat(32);
    h.socket.emit(accepted(t, tr)); h.socket.emit(result("completed", t, tr));
    const second = repeatComplete("completed", t, tr, 2);
    second.metadata.repeat_evaluation.count = 2;
    h.socket.emit(second);
    assert.equal(sends().length, 2);
    assert(h.chat.textContent.includes("2 次运行的工具顺序"));
  });
  for (const [subject, punctuation] of [["次 CCO", "?"], ["次 CCO", "？"], ["次CCO", "?"], ["次CCO", "？"]]) {
    await test("three repeat turns with " + subject + " and " + punctuation, () => {
      const h = loadHome(); h.ready("pi", false, true);
      h.input.value = repeatQuery.replace("次 CCO", subject).replace("。", punctuation); h.send();
      for (let i = 0; i < 3; i++) {
        const t = String(i + 1).repeat(32), tr = String(i + 4).repeat(32);
        assert.equal(h.socket.sent.filter(f => f.type === "chat").length, i + 1);
        h.socket.emit(accepted(t, tr)); h.socket.emit(result("completed", t, tr)); h.socket.emit(repeatComplete("completed", t, tr, i + 1, "4".repeat(32)));
      }
      assert.equal(h.socket.sent.filter(f => f.type === "chat").length, 3);
      assert(h.chat.textContent.includes("3 次运行的工具顺序"));
    });
  }
  await test("repeat pins the first executed model generation and stops on a configuration change", () => {
    const h = loadHome(); h.ready("pi", false, true);
    h.input.value = repeatQuery; h.send(); h.socket.emit(accepted());
    h.socket.emit(result("completed")); h.socket.emit(repeatComplete("completed"));
    const chats = () => h.socket.sent.filter(f => f.type === "chat");
    assert.equal(chats()[1].expected_model_generation, "gen-A");
    const t = "3".repeat(32), tr = "4".repeat(32);
    h.socket.emit(accepted(t, tr));
    const frame = result("rejected", t, tr);
    frame.metadata.stop_reason = "repeat_model_changed";
    frame.final_answer = "模型配置已变更，已停止比较。";
    h.socket.emit(frame); h.socket.emit(complete("rejected", t, tr));
    assert.equal(chats().length, 2);
    assert(h.chat.textContent.includes("模型配置已变更，已停止比较"));
    h.input.value = repeatQuery; h.send();
    assert(!("expected_model_generation" in chats()[2]));
  });
  for (const [reason, statusCode] of [["model_authentication_failed", 401], ["model_service_unavailable", 503]])
    await test("a provider HTTP " + statusCode + " after a property result ends the repeat", () => {
    const h = loadHome(); h.ready("pi", false, true);
    h.input.value = repeatQuery; h.send(); h.socket.emit(accepted());
    const frame = result("partial");
    frame.metadata.stop_reason = reason;
    frame.final_answer = "分子量 46.07 Da。";
    frame.error = {code: "validation_error", message: "模型服务返回 HTTP " + statusCode + "。"};
    frame.result_format = "summary_details_v1"; frame.details_state = "available";
    frame.details = {view_id: "00000000000040008000000000000001", revision: "a".repeat(64), byte_length: 100};
    h.socket.emit(frame); h.socket.emit(repeatComplete("partial"));
    assert.equal(h.socket.sent.filter(f => f.type === "chat").length, 1);
    assert(h.chat.textContent.includes(frame.final_answer) && h.chat.textContent.includes("已停止比较"));
    assert(h.chat.textContent.includes(frame.error.message));
    assert.equal(h.detailsMounts.length, 1);
    assert.deepEqual(h.detailsMounts[0].options.reference, frame.details);
    assert.equal(h.detailsMounts[0].options.traceId, trace);
  });
  await test("all repeat requests retain the originally submitted settings", () => {
    const advancedConfig = {ragCount: 3, temperature: 0.7, molCount: 1};
    const h = loadHome({advancedConfig}); h.ready("pi", false, true);
    h.input.value = repeatQuery; h.send();
    const first = h.socket.sent.at(-1);
    for (let i = 0; i < 3; i++) {
      const t = String(i + 1).repeat(32), tr = String(i + 4).repeat(32);
      h.socket.emit(accepted(t, tr));
      if (i === 0) {
        h.render.toggleRAG();
        Object.assign(advancedConfig, {ragCount: 8, temperature: 0.2, molCount: 4});
      }
      h.socket.emit(result("completed", t, tr)); h.socket.emit(repeatComplete("completed", t, tr, i + 1, "4".repeat(32)));
    }
    const sent = h.socket.sent.filter(f => f.type === "chat");
    assert.deepEqual(sent, [first, {...first, expected_model_generation: "gen-A", repeat_of: "4".repeat(32)},
      {...first, expected_model_generation: "gen-A", repeat_of: "5".repeat(32)}]);
    h.input.value = "另一个请求"; h.send();
    assert.equal(h.socket.sent.at(-1).temperature, 0.2);
    assert.equal(h.socket.sent.at(-1).enable_rag, true);
  });
  for (const selected of [false, true]) await test(`a repeat retains the submitted binding for the server to validate against explicit SMILES and a prior ${selected ? "selection" : "collection"}`, async () => {
    const h = loadHome(); h.ready("pi"); start(h);
    h.socket.emit(result("partial")); h.socket.emit(candidateEvent()); h.socket.emit(complete("partial"));
    await tick();
    assert(h.refs.outgoing().reference && !h.refs.outgoing().selection);
    if (selected) h.body.querySelectorAll(".molecule-selection-button")[1].click();
    const previous = h.refs.outgoing();
    assert.equal(Boolean(previous.selection), selected);
    h.input.value = repeatQuery; h.send();
    for (let i = 0; i < 3; i++) {
      const t = String(i + 3).repeat(32), tr = String(i + 6).repeat(32);
      h.socket.emit(accepted(t, tr)); h.socket.emit(result("completed", t, tr)); h.socket.emit(repeatComplete("completed", t, tr, i + 1, "6".repeat(32)));
    }
    const requests = h.socket.sent.filter(f => f.message === repeatQuery);
    assert.equal(requests.length, 3);
    for (const request of requests) {
      assert.deepEqual(request.reference, previous.reference);
      assert.deepEqual(request.selection, previous.selection);
    }
    h.input.value = "计算上次候选的 logP"; h.send();
    assert.deepEqual(h.socket.sent.at(-1).reference, previous.reference);
    assert.deepEqual(h.socket.sent.at(-1).selection, previous.selection);
  });
  await test("explicit repeated evaluation submits three serial turns and preserves composer draft", () => {
    const h = loadHome(); h.ready("pi");
    const q = "请重复执行 3 次 CCO 的综合评价，比较每次调用的工具顺序、事件流和最终结论是否一致。";
    h.input.value = q; h.send();
    const firstCount = h.socket.sent.length;
    h.input.value = "草稿";
    for (let i = 0; i < 3; i++) {
      const t = String(i + 1).repeat(32), tr = String(i + 4).repeat(32);
      h.socket.emit(accepted(t, tr));
      h.socket.emit({type: "agent_event", turn_id: t, event: {trace_id: tr, event: "tool_started", tool: "reverse_target_predictor"}});
      h.socket.emit(result("partial", t, tr));
      assert.equal(h.socket.sent.length, firstCount + i);
      h.socket.emit(repeatComplete("partial", t, tr, i + 1, "4".repeat(32)));
      assert.equal(h.socket.sent.length, firstCount + Math.min(i + 1, 2));
    }
    assert.equal(h.input.value, "草稿");
    assert(h.chat.querySelectorAll(".message-box").some(box => box.getAttribute("data-content")?.includes("3 次运行")));
  });
  await test("a failed repeat reports how far the comparison ran and stops dispatch", () => {
    const h = loadHome(); h.ready("pi");
    h.input.value = "请重复执行 3 次 CCO 的综合评价，比较每次调用的工具顺序、事件流和最终结论是否一致。";
    h.send();
    const count = h.socket.sent.length;
    for (const [i, status] of ["partial", "failed"].entries()) {
      const t = String(i + 1).repeat(32), tr = String(i + 4).repeat(32);
      h.socket.emit(accepted(t, tr));
      h.socket.emit(result(status, t, tr)); h.socket.emit(repeatComplete(status, t, tr, i + 1, "4".repeat(32)));
    }
    assert.equal(h.socket.sent.length, count + 1);
    assert(h.chat.querySelectorAll(".message-box").some(box =>
      box.getAttribute("data-content")?.includes("第 2/3 次运行失败，已停止比较")));
  });
  await test("an authorization stop retains partial results and ends the repeat", () => {
    const h = loadHome(); h.ready("pi");
    h.input.value = "请重复执行 3 次 CCO 的综合评价，比较每次调用的工具顺序、事件流和最终结论是否一致。";
    h.send(); h.socket.emit(accepted());
    const frame = result("partial");
    frame.metadata.stop_reason = "tool_not_authorized";
    h.socket.emit(frame); h.socket.emit(repeatComplete("partial"));
    assert.equal(h.socket.sent.filter(f => f.type === "chat").length, 1);
    const body = h.chat.querySelectorAll(".message-box").at(-1).getAttribute("data-content");
    assert(body.includes(frame.final_answer) && body.includes("已停止比较"));
  });
  await test("missing structure restores the original task for editing without sending it", () => {
    const h = loadHome(); h.ready("pi");
    h.input.value = "帮我分析一下分子性质"; h.send(); h.socket.emit(accepted(turn, trace));
    const frame = result("rejected");
    frame.metadata.missing_fields = ["smiles"];
    h.socket.emit(frame); h.socket.emit(complete("rejected"));
    const supply = h.button("补充 SMILES");
    assert(supply);
    const sent = h.socket.sent.length;
    supply.click();
    assert.equal(h.input.value, "帮我分析一下分子性质\nSMILES: ");
    assert.equal(h.socket.sent.length, sent);
    h.input.value = "另一条未发送的消息"; supply.click();
    assert.equal(h.input.value, "另一条未发送的消息");
  });
  await test("invalid structure can be corrected in the original request", () => {
    const h = loadHome(); h.ready("pi");
    h.input.value = "计算 SMILES: C1CC 的分子量"; h.send(); h.socket.emit(accepted(turn, trace));
    const frame = result("rejected");
    frame.metadata.stop_reason = "invalid_molecular_input";
    h.socket.emit(frame); h.socket.emit(complete("rejected"));
    h.button("更正 SMILES").click();
    assert.equal(h.input.value, "计算 SMILES: C1CC 的分子量");
    assert.equal(h.socket.sent.filter(message => message.type === "chat").length, 1);
  });
  const lifecycle = (h, event, t = turn, tr = trace, message = event) => h.sockets.at(-1).emit({
    type: "agent_event", turn_id: t, event: {trace_id: tr, event, message},
  });
  await test("allocation heartbeats belong to the pending calculation and clear on execution", () => {
    const h = loadHome(); h.ready("pi"); start(h);
    const heartbeat = {type: "agent_status", stage: "allocation", turn_id: turn, trace_id: trace,
      message: "正在分配任务，尚未启动科学工具…"};
    h.socket.emit({...heartbeat, turn_id: nonce}); h.socket.emit({...heartbeat, trace_id: nonce});
    assert(!h.chat.textContent.includes(heartbeat.message));
    h.socket.emit(heartbeat); h.socket.emit(heartbeat);
    assert.equal(h.chat.textContent.split(heartbeat.message).length, 2);
    lifecycle(h, "tool_started");
    assert(!h.chat.textContent.includes(heartbeat.message));
    h.socket.emit(result("partial")); h.socket.emit(heartbeat);
    assert(!h.chat.textContent.includes(heartbeat.message));
    h.socket.emit(complete("partial"));
  });
  await test("long calculations follow the bottom until the reader scrolls up; a new send follows again", () => {
    const h = loadHome();
    const chat = h.chat;
    let top = 0;
    Object.defineProperties(chat, {
      clientHeight: {value: 400},
      scrollHeight: {get: () => 800 + chat.textContent.length},
      scrollTop: {get: () => top, set: y => {top = Math.min(y, chat.scrollHeight - chat.clientHeight);}},
    });
    chat.scrollTop = chat.scrollHeight;
    h.ready("pi"); start(h);
    lifecycle(h, "tool_started");
    chat.scrollTop = 70;
    lifecycle(h, "tool_completed");
    h.flushTimers();
    assert.equal(top, 70, "progress or a queued scroll displaced the reader");
    const frame = result("completed");
    frame.final_answer = "a ".repeat(3000);
    h.socket.emit(frame);
    assert.equal(top, 70, "the whole result displaced the reader");
    chat.scrollTop = chat.scrollHeight;
    h.socket.emit(complete("completed"));
    assert.equal(top, chat.scrollHeight - chat.clientHeight, "returning to the bottom resumes following");
    chat.scrollTop = 70;
    h.input.value = "继续解释这两组数值"; h.send();
    assert.equal(top, chat.scrollHeight - chat.clientHeight, "active submission should reveal the new turn");
    const next = "4".repeat(32), nextTrace = "5".repeat(32);
    h.socket.emit(accepted(next, nextTrace));
    h.socket.emit({...frame, turn_id: next, trace_id: nextTrace});
    assert.equal(top, chat.scrollHeight - chat.clientHeight, "a large result should follow a reader at the bottom");
  });
  await test("a terminal result settles the panel if the last event was still running", () => {
    const h = loadHome(); h.ready("pi"); start(h); lifecycle(h, "tool_started");
    h.socket.emit(result("cancelled")); h.socket.emit(complete("cancelled"));
    assert.equal(h.chat.querySelector(".agent-task-progress").textContent, "已取消");
    assert(!h.chat.querySelector(".agent-task-list").lastChild.textContent.includes("完成"));
  });
  for (const [event, status, label] of [
    ["task_completed", "failed", "失败"], ["task_failed", "completed", "已完成"],
    ["task_rejected", "waiting_for_input", "等待补充输入"], ["task_cancelled", "partial", "部分完成"],
  ]) await test(`source check stays pending until its own ${status} result`, () => {
    const h = loadHome(); h.ready("pi"); start(h);
    lifecycle(h, "task_started");
    h.socket.emit({type: "agent_event", turn_id: turn, event: {event, trace_id: trace,
      message: "Decision terminal attempt pending verification",
      payload: {publication_stage: "pending_source_check", answer_released: false}}});
    const panel = h.chat.querySelector(".agent-task-panel");
    const progress = panel.querySelector(".agent-task-progress");
    const latest = () => panel.querySelector(".agent-task-list").lastChild;
    assert.equal(progress.textContent, "等待结果验证");
    assert.equal(latest().querySelector("strong").textContent, "等待结果验证");
    h.socket.emit(result(status, turn, "5".repeat(32)));
    assert.equal(progress.textContent, "等待结果验证");
    h.socket.emit(result(status));
    assert.equal(progress.textContent, status === "completed" ? "正在交付结果" : label);
    assert.equal(latest().querySelector("strong").textContent, status === "completed" ? "结果校验完成" : label);
    h.socket.emit(complete(status));
    assert.equal(progress.textContent, label);
  });
  for (const confirmed of [false, true]) await test(`disconnect after source check (result received: ${confirmed})`, () => {
    const h = loadHome(); h.ready("pi"); start(h);
    lifecycle(h, "task_completed");
    h.socket.emit(result("completed")); h.socket.emit(complete("completed"));
    const history = h.chat.querySelector(".agent-task-panel"), before = history.textContent;
    const t2 = "4".repeat(32), tr2 = "5".repeat(32);
    start(h, t2, tr2);
    h.socket.emit({type: "agent_event", turn_id: t2, event: {event: "task_completed", trace_id: tr2,
      payload: {publication_stage: "pending_source_check", answer_released: false}}});
    const panel = h.chat.querySelectorAll(".agent-task-panel")[1];
    assert.equal(panel.querySelector(".agent-task-progress").textContent, "等待结果验证");
    h.socket.emit(result("completed", t2, confirmed ? tr2 : trace));
    h.socket.close();
    const expected = confirmed ? "连接已断开，交付未确认" : "连接已断开，结果未确认";
    const item = panel.querySelector(".agent-task-list").lastChild;
    assert.equal(panel.querySelector(".agent-task-progress").textContent, expected);
    assert.equal(item.querySelector("strong").textContent, confirmed ? "结果校验完成" : expected);
    assert(item.classList.contains(confirmed ? "is-complete" : "is-warning"));
    assert.equal(history.textContent, before);
  });
  for (const status of ["completed", "cancelled"]) await test(`${status} task history belongs to its request after the next request`, () => {
    const h = loadHome(); h.ready("pi"); start(h);
    lifecycle(h, "task_started"); lifecycle(h, status === "completed" ? "task_completed" : "task_cancelled");
    h.socket.emit(result(status)); h.socket.emit(complete(status));
    const first = h.chat.querySelector(".agent-task-panel"), before = first.textContent;
    const t2 = "4".repeat(32), tr2 = "5".repeat(32);
    start(h, t2, tr2); lifecycle(h, "task_started", t2, tr2, "second request");
    const panels = h.chat.querySelectorAll(".agent-task-panel");
    assert.equal(panels.length, 2, "each accepted request must own a separate panel");
    assert.equal(first.textContent, before, "new events must not rewrite historical steps");
    assert.equal(panels[1].getAttribute("data-turn-id"), t2);
    const users = h.chat.querySelectorAll(".user-wrapper");
    assert.strictEqual(h.chat.children[h.chat.children.indexOf(users[1]) + 1], panels[1]);
    lifecycle(h, "task_failed", turn, trace, "stale turn");
    lifecycle(h, "task_failed", t2, trace, "foreign trace");
    assert(!panels[1].textContent.includes("stale turn"));
    assert(!panels[1].textContent.includes("foreign trace"));
    lifecycle(h, "task_completed", t2, tr2);
    h.socket.emit(result("completed", t2, tr2)); h.socket.emit(complete("completed", t2, tr2));
    const secondBefore = panels[1].textContent;
    lifecycle(h, "task_failed", t2, tr2, "after result");
    assert.equal(panels[1].textContent, secondBefore);
    assert.equal(first.textContent, before);
    assert.equal(h.chat.querySelectorAll(".assistant-wrapper").length, 2);
  });
  await test("same-trace resume retains the old waiting panel and creates a new turn panel", () => {
    const h = loadHome(); h.ready("pi"); start(h);
    lifecycle(h, "task_rejected");
    h.socket.emit(result("waiting_for_input")); h.socket.emit(complete("waiting_for_input"));
    const first = h.chat.querySelector(".agent-task-panel"), before = first.textContent;
    const t2 = "4".repeat(32);
    h.input.value = "CCO"; h.button("继续").click(); h.socket.emit(accepted(t2));
    lifecycle(h, "task_started", t2); lifecycle(h, "task_completed", t2);
    h.socket.emit(result("completed", t2)); h.socket.emit(complete("completed", t2));
    assert.equal(h.chat.querySelectorAll(".agent-task-panel").length, 2);
    assert.equal(first.textContent, before);
    assert.equal(first.querySelector(".agent-task-progress").textContent, "等待补充输入");
  });
  await test("textarea Enter continues a delivered clarification once with the original pointer", () => {
    const h = loadHome(); h.ready("pi"); start(h);
    h.socket.emit(result("waiting_for_input"));
    const sent = h.socket.sent.length;
    const enter = (extra = {}) => {
      let prevented = false;
      h.input.listeners.keydown[0]({key: "Enter", preventDefault() {prevented = true;}, ...extra});
      return prevented;
    };
    h.input.value = "CCO"; enter();
    assert.equal(h.socket.sent.length, sent, "delivery has not finished");
    h.socket.emit(complete("waiting_for_input"));
    h.render.handleQuickAction({currentTarget: {dataset: {action: "analyze-ethanol"}}});
    h.input.value = "CCO"; h.send();
    for (const key of [{shiftKey: true}, {isComposing: true}, {keyCode: 229}]) assert(!enter(key));
    assert.equal(h.socket.sent.length, sent);
    assert(enter());
    assert.deepEqual(h.socket.sent.at(-1), {type: "resume", trace_id: trace, continuation_id: nonce, message: "CCO"});
    assert.equal(h.input.value, "");
    h.input.value = "CCN"; enter(); h.button("继续").click();
    assert.equal(h.socket.sent.length, sent + 1, "a pending resume cannot be repeated");
  });
  await test("a reconnected request cannot mutate the disconnected turn panel", () => {
    const h = loadHome(); h.ready("pi"); start(h); lifecycle(h, "task_started");
    const first = h.chat.querySelector(".agent-task-panel");
    h.socket.close();
    assert.equal(first.querySelector(".agent-task-progress").textContent, "连接已断开，结果未确认");
    const before = first.textContent;
    h.reconnect(); const current = h.sockets.at(-1); current.open(); h.ready("pi");
    h.input.value = "CCN"; h.send();
    const t2 = "4".repeat(32), tr2 = "5".repeat(32);
    current.emit(accepted(t2, tr2)); lifecycle(h, "task_started", t2, tr2);
    h.socket.emit({type: "agent_event", turn_id: turn, event: {trace_id: trace, event: "task_completed"}});
    assert.equal(h.chat.querySelectorAll(".agent-task-panel").length, 2);
    assert.equal(first.textContent, before);
    current.emit(result("completed", t2, tr2)); current.emit(complete("completed", t2, tr2));
    assert.equal(h.chat.querySelectorAll(".assistant-wrapper").length, 2);
  });
  await test("same-turn provisional terminal does not erase earlier execution steps", () => {
    const h = loadHome(); h.ready("pi"); start(h);
    lifecycle(h, "task_started", turn, trace, "first planning pass");
    const firstStep = h.chat.querySelector(".agent-task-item");
    lifecycle(h, "task_rejected"); lifecycle(h, "task_started", turn, trace, "verified retry");
    const panel = h.chat.querySelector(".agent-task-panel");
    assert.strictEqual(panel.querySelector(".agent-task-item"), firstStep);
    assert.equal(panel.querySelectorAll(".agent-task-item").length, 3);
  });
  await test("a no-event resumed waiting result never borrows the historical panel", () => {
    const h = loadHome(); h.ready("pi"); start(h);
    lifecycle(h, "task_rejected");
    h.socket.emit(result("waiting_for_input")); h.socket.emit(complete("waiting_for_input"));
    const first = h.chat.querySelector(".agent-task-panel");
    first.querySelector(".agent-task-progress").textContent = "historical marker";
    const before = first.textContent, t2 = "4".repeat(32);
    h.input.value = "still missing"; h.button("继续").click(); h.socket.emit(accepted(t2));
    h.socket.emit(result("waiting_for_input", t2)); h.socket.emit(complete("waiting_for_input", t2));
    assert.equal(first.textContent, before);
    assert.equal(h.chat.querySelectorAll(".agent-task-panel").length, 1);
  });
  await test("decision controls precede the input row in DOM order, including after reconnect", () => {
    const h = loadHome(); h.ready("pi");
    const expectedOrder = ["decision-runtime-controls", "fill", "tool"];
    assert.deepEqual(h.composer.children.map(node => node.className), expectedOrder,
      "controls must be above .fill in DOM order, not merely reordered by CSS");
    h.socket.close(); h.reconnect(); h.sockets.at(-1).open(); h.ready("pi");
    assert.deepEqual(h.composer.children.map(node => node.className), expectedOrder);
    assert.strictEqual(h.input.parentNode, h.fill);
  });
  await test("decision controls occupy their own composer row without changing authority gates", () => {
    const h = loadHome(); h.ready("pi");
    const controls = h.body.querySelector(".decision-runtime-controls");
    assert(controls.parentNode === h.composer, "controls must be a direct composer row, not inside .fill");
    assert(!h.fill.contains(controls));
    assert.strictEqual(h.input.parentNode, h.fill);
    assert(controls.hidden);
    assert(h.button("停止").disabled && h.button("继续").disabled && h.button("开始新请求").disabled);
    start(h); assert(!controls.hidden && !h.button("停止").hidden);
    assert(h.button("继续").hidden); h.button("停止").click();
    assert.deepEqual(h.socket.sent.at(-1), {type: "cancel", turn_id: turn});
    h.socket.emit(result("waiting_for_input")); h.socket.emit(complete("waiting_for_input"));
    assert(!h.button("继续").disabled && !h.button("开始新请求").disabled);
    h.input.value = "CCO"; h.button("继续").click();
    assert.deepEqual(h.socket.sent.at(-1), {type: "resume", trace_id: trace, continuation_id: nonce, message: "CCO"});
    h.socket.close(); assert(controls.hidden);
    h.reconnect(); h.sockets.at(-1).open(); h.ready("pi");
    assert(!controls.hidden);
    assert.equal(h.composer.querySelectorAll(".decision-runtime-controls").length, 1);
  });
  for (const [kind, render] of [
    ["user", h => h.render.addUserMessage("CCO")],
    ["assistant", h => h.render.addAssistantMessage("value 0")],
    ["streaming", h => h.render.appendToLastMessage("value 0")],
    ["RAG", h => h.render.displayRAGInfo([{smiles: "CCO", properties: {logp: 0}}], "fixture")],
  ]) await test(`${kind} message uses a shared responsive shell without inline width limits`, () => {
    const h = loadHome(); render(h);
    const shell = h.chat.querySelector(".message-wrapper").children[0];
    assert(shell.classList.contains("message-container"), `${kind} needs the shared containment class`);
    assert(!/max-width\s*:/.test(shell.style.cssText), "stylesheet must own desktop/mobile width limits");
  });
  await test("lazy details component and styles load before the opt-in main script", () => {
    const template = fs.readFileSync(path.join(root, "src/web/templates/index.html"), "utf8");
    const scripts = [...template.matchAll(/<script[^>]+src="([^"]+)"/g)].map(match => match[1]);
    assert(scripts.some(src => src.startsWith("/static/js/home/result_details.js?v=")));
    assert(scripts.findIndex(src => src.includes("/result_details.js")) <
      scripts.findIndex(src => src.includes("/home/main.js")));
    assert(template.includes('/static/css/result_details.css?v='));
  });
  await test("summary format is negotiated per socket for chat and resume, never control actions", () => {
    const h = loadHome(); h.ready("pi", false, true); start(h);
    assert.equal(h.socket.sent.at(-1).result_format, "summary_details_v1");
    h.button("停止").click();
    assert(!("result_format" in h.socket.sent.at(-1)));
    h.socket.emit(result("waiting_for_input")); h.socket.emit(complete("waiting_for_input"));
    h.input.value = "CCO"; h.button("继续").click();
    assert.equal(h.socket.sent.at(-1).result_format, "summary_details_v1");
    h.socket.close(); h.reconnect(); const socket = h.sockets.at(-1); socket.open(); h.ready("pi");
    h.input.value = "CCN"; h.button("继续").click();
    assert(!("result_format" in socket.sent.at(-1)));
  });
  await test("details mount after final rendering and remain bound to the original message", () => {
    const h = loadHome(); h.ready("pi", false, true); start(h);
    const reference = {view_id: "00000000000040008000000000000001", revision: "a".repeat(64), byte_length: 100};
    const frame = {...result("completed"), result_format: "summary_details_v1", details_state: "available", details: reference};
    h.socket.emit(frame); assert.equal(h.detailsMounts.length, 0);
    h.socket.emit(complete("completed"));
    assert.equal(h.detailsMounts.length, 1);
    assert.equal(h.detailsMounts[0].options.traceId, trace);
    assert.equal(JSON.stringify(h.detailsMounts[0].options.reference), JSON.stringify(reference));
    assert(h.detailsMounts[0].container.isConnected);
    assert(h.chat.textContent.includes("查看明细"));
    const originalBox = h.detailsMounts[0].container;
    h.input.value = "next request"; h.send();
    assert(originalBox.isConnected && originalBox.textContent.includes("查看明细"));
    assert.equal(h.detailsMounts.length, 1);
    const aborts = h.detailsAborts();
    h.socket.close(); assert.equal(h.detailsAborts(), aborts + 1);
  });
  await test("typed reverse summary reaches its scoped renderer", () => {
    const h = loadHome(); h.ready("pi", false, true); start(h);
    h.socket.emit({...result("completed"), result_format: "summary_details_v1",
      metadata: {display_kind: "reverse_target_rank_v1"}});
    assert.equal(h.formatCalls.at(-1).displayKind, "reverse_target_rank_v1");
    h.socket.emit(complete("completed"));
  });
  await test("technical lifecycle chatter stays out of progress while specific failures stay visible", () => {
    const h = loadHome(); h.ready("pi", false, true); start(h);
    h.socket.emit({type: "agent_event", turn_id: turn, trace_id: trace,
      event: {event: "tool_started", trace_id: trace, tool_name: "property_calculator",
        message: "Running web-property:fixture-internal-step"}});
    assert(!h.chat.textContent.includes("web-property"));
    assert(!h.chat.textContent.includes("AGENT WORKFLOW"));
    assert(h.chat.textContent.includes("属性计算"));
    h.socket.emit({type: "agent_event", turn_id: turn, trace_id: trace,
      event: {event: "tool_failed", trace_id: trace, tool_name: "property_calculator",
        message: "输入 SMILES 无效，请检查环闭合编号。"}});
    assert(h.chat.textContent.includes("输入 SMILES 无效，请检查环闭合编号。"));
    h.socket.emit({type: "agent_event", turn_id: turn, trace_id: trace,
      event: {event: "tool_completed", trace_id: trace, tool_name: "molecular_docking",
        payload: {status: "not_calculated", quality: {reason: "dependency_blocked", executed: false,
          blocked_by: ["web-reverse:fixture-private-id"]}}}});
    assert(h.chat.textContent.includes("依赖未完成"));
    assert(!h.chat.textContent.includes("fixture-private-id"));
  });
  for (const [label, message, expectedCode] of [
    ["malformed", "{broken", 4002],
    ["oversized", "x".repeat(256 * 1024 + 1), 4009],
  ]) {
    await test(`${label} frame closes with a browser-permitted application code`, () => {
      const h = loadHome(); h.ready("pi"); start(h);
      const originalClose = h.socket.close.bind(h.socket);
      const closed = [];
      h.socket.close = (code, reason) => {
        assert(code === 1000 || (code >= 3000 && code <= 4999), "browser rejects reserved close codes");
        closed.push(code); originalClose(code, reason);
      };
      assert.doesNotThrow(() => h.socket.emit(message));
      assert.deepEqual(closed, [expectedCode]);
      assert(h.chat.textContent.includes("执行结果未确认"));
      assert(!h.chat.textContent.includes("Measured value"));
    });
  }
  for (const mode of ["legacy", "pi"]) {
    for (const status of ["FAILED", "CANCELLED", "TIMED_OUT", "UNKNOWN"]) {
      await test(`${mode} terminal ${status} keeps cleanup status refresh until drained`, () => {
        const h = loadHome(); h.ready(mode, true); h.input.value = "run docking"; h.send(); h.socket.emit(accepted());
        const event = {type: "docking_event", schema: "DockingView@1", request_id: trace, root_trace_id: trace,
          task_id: "test-task", preparation_id: "test-preparation", origin_turn_id: turn, revision: 0,
          sequence: 1, send_generation: 1, phase: "terminal", segment_complete: false, terminal: true,
          view_status: status, task_status: "unavailable", cleanup_status: "pending", reason_code: "status_" + status.toLowerCase(),
          persistence_pending: false, missing_fields: [], preview: null, result: null};
        h.socket.emit(event);
        const sent = h.socket.sent.length;
        h.input.value = "must wait for cleanup"; h.send();
        assert.equal(h.socket.sent.length, sent);
        const refresh = h.button("刷新状态");
        assert(refresh && !refresh.disabled, "terminal pending cleanup needs a status-only recovery path");
        refresh.click();
        assert.deepEqual(h.socket.sent.at(-1), {type: "docking_watch", task_id: "test-task"});
        assert.equal(h.requests.length, 0, "status refresh cannot authorize, cancel or rerun science");
        h.socket.emit({...event, sequence: 2, send_generation: 2, cleanup_status: "settled", segment_complete: true});
        assert(!h.button("刷新状态"));
        const after = h.socket.sent.length;
        h.input.value = "explicit next request"; h.send();
        assert.equal(h.socket.sent.length, after + 1);
      });
    }
  }
  for (const mode of ["legacy", "pi"]) {
    for (const unconfirmed of [false, true]) await test(`${mode} failure before first view stays sticky (${unconfirmed})`, () => {
      const h = loadHome(); h.ready(mode, true); h.input.value = "run docking"; h.send(); h.socket.emit(accepted());
      if (unconfirmed) h.socket.emit({type: "error", code: "docking_unavailable", trace_id: trace, turn_id: turn, docking_segment_complete: false});
      const hash = "a".repeat(64), task = "test-task";
      h.socket.emit({type: "docking_event", schema: "DockingView@1", request_id: trace, root_trace_id: trace,
        task_id: task, preparation_id: "test-preparation", origin_turn_id: turn, revision: 0,
        sequence: 1, send_generation: 1, phase: "terminal", segment_complete: true, terminal: true,
        view_status: "SUCCEEDED", task_status: "unavailable", cleanup_status: "settled", reason_code: "status_succeeded",
        persistence_pending: false, missing_fields: [], preview: null,
        result: {tool_name: "molecular_docking", tool_version: "Vina synthetic test", execution_backend: "local",
          input_hash: hash, config_hash: hash, tool_policy_digest: hash, source_digest: hash,
          original_receptor_digest: hash, ligand_identity_digest: hash, projection_digest: hash,
          score_kind: "vina_affinity", pose_count: 2, best_energy_kcal_mol: -7.2, energy_unit: "kcal/mol",
          pose: {artifact_id: "pose", size_bytes: 100, sha256: hash,
            download_path: `/api/agent/docking/tasks/${task}/artifacts/pose`}}});
      assert.equal(h.chat.textContent.includes("下载已验证构象"), !unconfirmed);
      assert.equal(h.chat.textContent.includes("-7.2"), !unconfirmed);
      if (unconfirmed) assert(h.chat.textContent.includes("对接请求未完成"));
      const sent = h.socket.sent.length;
      h.input.value = "explicit next request after actual drain"; h.send();
      assert.equal(h.socket.sent.length, sent + 1);
    });
  }
  await test("marked C busy rejection releases pending abandon but preserves its waiting authority", () => {
    const h = loadHome(); h.ready("pi", true); start(h);
    h.socket.emit(result("waiting_for_input")); h.socket.emit(complete("waiting_for_input"));
    h.button("开始新请求").click();
    const sent = h.socket.sent.length;
    h.socket.emit({type: "error", code: "docking_in_progress"});
    assert(h.button("开始新请求").disabled, "unmarked control error is not an abandon response");
    h.socket.emit({type: "error", code: "docking_in_progress", docking_request_rejected: true});
    assert(!h.button("开始新请求").disabled && !h.button("继续").disabled);
    assert.equal(h.socket.sent.length, sent, "no automatic abandon or resume");
    h.button("开始新请求").click();
    assert.equal(h.socket.sent.length, sent + 1);
    assert.equal(h.socket.sent.at(-1).type, "abandon");
  });
  for (const code of ["docking_unavailable", "docking_request_active", "docking_in_progress"]) {
    await test(`C chat rejection ${code} requires an explicit admission marker`, () => {
      const h = loadHome(); h.ready("pi", true); h.input.value = "run docking"; h.send();
      const sent = h.socket.sent.length;
      h.socket.emit({type: "error", code});
      h.input.value = "must not overlap"; h.send();
      assert.equal(h.socket.sent.length, sent, "uncorrelated late watch/refine errors cannot release another request");
      h.socket.emit({type: "error", code, docking_request_rejected: true});
      assert(h.chat.textContent.includes("对接请求未完成"));
      assert(!h.chat.querySelector(".typing-indicator-wrapper"));
      assert.equal(h.socket.sent.length, sent, "no automatic replay");
      h.input.value = "next explicit ordinary request"; h.send();
      assert.equal(h.socket.sent.length, sent + 1);
    });
  }
  for (const mode of ["legacy", "pi"]) {
    for (const withView of [false, true]) await test(`${mode} correlated C failure releases only its drained owner (${withView})`, () => {
      const h = loadHome(); h.ready(mode, true); h.input.value = "run docking"; h.send(); h.socket.emit(accepted());
      if (withView) h.socket.emit({type: "docking_event", schema: "DockingView@1", request_id: trace, root_trace_id: trace,
        task_id: "test-task", preparation_id: "test-preparation", origin_turn_id: turn, revision: 0,
        sequence: 1, send_generation: 1, phase: "running", segment_complete: false, terminal: false,
        view_status: "ACTIVE", task_status: "unavailable", cleanup_status: "pending", reason_code: "status_active",
        persistence_pending: false, missing_fields: [], preview: null, result: null});
      const failure = {type: "error", code: "docking_unavailable", trace_id: trace, turn_id: turn, docking_segment_complete: true};
      const sent = h.socket.sent.length;
      h.socket.emit({...failure, trace_id: "9".repeat(32)});
      h.socket.emit({...failure, docking_segment_complete: false});
      h.input.value = "must wait"; h.send();
      assert.equal(h.socket.sent.length, sent);
      h.socket.emit(failure);
      assert(h.chat.textContent.includes("对接请求未完成"));
      assert(!h.chat.querySelector(".typing-indicator-wrapper"));
      assert.equal(h.socket.sent.length, sent);
      h.input.value = "new explicit request"; h.send();
      assert.equal(h.socket.sent.length, sent + 1);
      h.socket.emit(failure); h.input.value = "old failure must not release new work"; h.send();
      assert.equal(h.socket.sent.length, sent + 1);
    });
  }
  for (const mode of ["legacy", "pi"]) {
    for (const stage of ["rejected", "accepted"]) await test(`${mode} scoped docking ${stage} failure releases only its pending request`, () => {
      const h = loadHome(); h.ready(mode, true); h.input.value = "run docking"; h.send();
      if (stage === "accepted") h.socket.emit(accepted());
      const count = () => h.socket.sent.filter(frame => frame.type === "chat").length;
      const initial = count();
      // An uncorrelated old watch error is not a completion receipt.
      h.socket.emit({type: "error", code: "docking_unavailable", message: "old watch failed"});
      h.input.value = "next message"; h.send();
      assert.equal(count(), initial, "unscoped control error cannot release the current request");
      if (stage === "accepted") {
        h.socket.emit({type: "error", code: "docking_unavailable", docking_segment_complete: true,
          turn_id: "9".repeat(32), trace_id: trace});
        h.send(); assert.equal(count(), initial, "foreign completion cannot release the current request");
      }
      const failure = stage === "rejected"
        ? {type: "error", code: "docking_request_active", docking_request_rejected: true}
        : {type: "error", code: "docking_unavailable", docking_segment_complete: true, turn_id: turn, trace_id: trace};
      h.socket.emit(failure);
      assert(h.chat.textContent.includes("对接请求未完成"));
      assert(!h.chat.querySelector(".typing-indicator-wrapper"));
      h.send(); assert.equal(count(), initial + 1);
      if (stage === "accepted") {
        h.socket.emit(failure); h.input.value = "must remain pending"; h.send();
        assert.equal(count(), initial + 1, "late old completion cannot release a new request");
      }
    });
    await test(`${mode} routes docking views to original chat and releases only drained segment`, () => {
      const h = loadHome(); h.ready(mode, true); h.input.value = "run docking"; h.send();
      h.socket.emit(accepted());
      const event = {type: "docking_event", schema: "DockingView@1", request_id: trace, root_trace_id: trace,
        task_id: "test-task", preparation_id: "test-preparation", origin_turn_id: turn, revision: 0,
        sequence: 1, send_generation: 1, phase: "running", segment_complete: false, terminal: false,
        view_status: "ACTIVE", task_status: "unavailable", cleanup_status: "pending", reason_code: "status_active",
        persistence_pending: false, missing_fields: [], preview: null, result: null};
      h.socket.emit(event);
      assert(h.chat.textContent.includes("分子对接"), "normal homepage must mount its actual C event");
      const card = h.chat.querySelector(".docking-consent-card");
      assert(card.parentNode === h.chat, "docking response needs its own chat row");
      assert(h.chat.querySelector(".user-wrapper").nextSibling === card, "response must follow its original request");
      const count = h.socket.sent.filter(frame => frame.type === "chat").length;
      h.input.value = "another message"; h.send();
      assert.strictEqual(h.socket.sent.filter(frame => frame.type === "chat").length, count);
      h.socket.emit({...event, sequence: 2, send_generation: 2, segment_complete: true,
        cleanup_status: "settled", phase: "awaiting_input", view_status: "AWAITING_INPUT", reason_code: "clarification_required"});
      assert(h.button("补充本次请求"));
      assert(!h.button("确认并运行 Vina"));
      h.send();
      assert.strictEqual(h.socket.sent.filter(frame => frame.type === "chat").length, count + 1);
      h.socket.emit({...event, sequence: 3, send_generation: 3, segment_complete: true,
        cleanup_status: "settled", phase: "awaiting_input", view_status: "AWAITING_INPUT", reason_code: "clarification_required"});
      h.input.value = "must not overlap the ordinary request"; h.send();
      assert.strictEqual(h.socket.sent.filter(frame => frame.type === "chat").length, count + 1,
        "old docking refresh cannot release the new ordinary chat");
      h.socket.close(); h.reconnect(); h.sockets.at(-1).open(); h.ready(mode, true);
      assert(h.button("刷新状态（只读）"));
      assert(!h.sockets.at(-1).sent.some(frame => frame.type === "docking_watch" || frame.type === "chat"));
    });
  }
  await test("legacy announcement has no decision controls and sends a valid legacy payload", () => {
    const h = loadHome(); h.ready("legacy");
    assert(!h.button("停止") && !h.button("继续") && !h.button("开始新请求"));
    h.input.value = "legacy input"; h.send();
    assert(!Object.hasOwn(h.socket.sent.at(-1), "client_id"));
  });
  for (const [previous, mode] of [[null, "pi"], [null, "legacy"], ["legacy", "pi"]]) {
    await test(`${previous || "first connection"} to ${mode} waits for server ready without replay`, () => {
      const h = loadHome();
      if (previous) {
        h.ready(previous); h.socket.close(); h.reconnect(); h.sockets.at(-1).open();
      }
      const socket = h.sockets.at(-1);
      const sendButton = h.fill.querySelector("button");
      h.input.value = "Explain logP"; h.send();
      assert(socket.sent.every(f => f.type === "ping"), "unknown connection mode must not dispatch legacy input");
      assert.equal(h.input.value, "Explain logP", "unsent input remains available");
      assert(sendButton.disabled, "native send is disabled until the announcement");
      assert(!h.chat.querySelector(".typing-indicator-wrapper"));
      if (previous) {
        h.socket.emit({type: "connection_ready", normal_chat_mode: "legacy"});
        assert(sendButton.disabled, "old socket ready cannot enable the new connection");
      }
      h.ready(mode);
      assert(socket.sent.every(f => f.type === "ping"), "ready does not automatically replay input");
      assert.equal(h.input.value, "Explain logP"); assert(!sendButton.disabled);
      h.send();
      assert.equal(socket.sent.filter(f => f.type !== "ping").length, 1);
      if (mode === "legacy") {
        assert(!Object.hasOwn(socket.sent.at(-1), "client_id"));
        assert(!h.button("停止"), "legacy ready retains its existing UI");
      } else {
        socket.emit(accepted()); assert(!h.button("停止").disabled);
        socket.emit({...result("completed"), final_answer: "READY_RESPONSE_MUST_BE_VISIBLE"});
        socket.emit(complete("completed"));
        assert(h.chat.textContent.includes("READY_RESPONSE_MUST_BE_VISIBLE"));
        assert.equal(h.chat.querySelectorAll(".decision-runtime-status").length, 1);
        assert(!h.chat.querySelector(".typing-indicator-wrapper"));
      }
    });
  }
  await test("only server announcement enables controls; accepted turn owns Stop", () => {
    const h = loadHome(); h.ready("pi");
    const stop = h.button("停止"); assert(stop, "missing accessible Stop button");
    assert(stop.disabled);
    h.input.value = "Explain logP"; h.send();
    assert(stop.disabled, "pending acceptance has no fabricated turn id");
    const sent = h.socket.sent.length; h.input.value = "second concurrent request";
    h.send(); assert.equal(h.socket.sent.length, sent);
    h.socket.emit(accepted()); assert(!stop.disabled); stop.click();
    assert.deepEqual(h.socket.sent.at(-1), {type: "cancel", turn_id: turn});
    stop.click(); assert.equal(h.socket.sent.filter(f => f.type === "cancel").length, 1);
  });
  for (const [status, label] of Object.entries({completed: "已完成", waiting_for_input: "等待补充输入",
    partial: "部分完成", failed: "失败", rejected: "已拒绝", cancelled: "已取消"})) {
    await test(`persistent ${status} survives complete, timers and stale frames`, () => {
      const h = loadHome(); h.ready("pi"); start(h);
      h.socket.emit(result(status)); h.socket.emit(complete(status));
      const state = h.chat.querySelector('.decision-runtime-status');
      assert(state, "missing per-message persistent status");
      assert.equal(state.getAttribute("role"), "status");
      assert(state.textContent.includes(label) && state.textContent.includes("未执行知识库检索"),
        'RAG metadata must not imply that target or other database searches did not run');
      const before = state.textContent;
      h.flushTimers(); h.socket.emit(result("completed")); h.socket.emit(complete("completed"));
      assert.equal(state.textContent, before);
      assert(state.isConnected && !h.chat.querySelector(".typing-indicator-wrapper"));
      if (status !== "waiting_for_input") {
        start(h, "4".repeat(32), "5".repeat(32));
        h.socket.emit(result("failed", turn, trace));
        assert.equal(state.textContent, before, "next turn cannot overwrite the previous status");
      }
    });
  }
  await test("completed scientific result hides the redundant success status", () => {
    const h = loadHome(); h.ready("pi"); start(h);
    const frame = result('completed'); frame.metadata.rag_requested = false;
    h.socket.emit(frame); h.socket.emit(complete("completed"));
    const state = h.chat.querySelector(".decision-runtime-status");
    assert(state, "status remains available to assistive technology and diagnostics");
    assert(state.hidden, "successful completion should not add a second visible answer");
  });
  await test('completed result retains a visible unperformed requested RAG warning', () => {
    const h = loadHome(); h.ready('pi'); start(h);
    h.socket.emit(result('completed')); h.socket.emit(complete('completed'));
    const state = h.chat.querySelector('.decision-runtime-status');
    assert(!state.hidden && state.textContent.includes('未执行知识库检索'));
  });
  await test('requested retrieval reports an unconfirmed result after completion', () => {
    for (const status of ['partial', 'completed']) {
      const h = loadHome(); h.ready('pi'); start(h);
      const frame = result(status); frame.metadata.retrieval_performed = null;
      h.socket.emit(frame); h.socket.emit(complete(status));
      const state = h.chat.querySelector('.decision-runtime-status');
      assert(!state.hidden && state.textContent.includes('未能确认知识库检索结果'));
    }
    for (const outcome of [true, undefined]) {
      const h = loadHome(); h.ready('pi'); start(h);
      const frame = result('completed'); frame.metadata.retrieval_performed = outcome;
      h.socket.emit(frame); h.socket.emit(complete('completed'));
      assert(h.chat.querySelector('.decision-runtime-status').hidden);
    }
  });
  for (const status of ['partial', 'completed']) await test(`attach only this turn's retrieved molecules to its ${status} answer`, async () => {
    const h = loadHome(); h.ready('pi'); start(h);
    const cards = {type: 'rag_info', turn_id: turn, trace_id: trace, molecules: [{smiles: 'CCCl'}]};
    h.socket.emit({...cards, molecules: [{smiles: 'early'}]});
    const frame = result(status);
    frame.metadata.retrieval_performed = true;
    h.socket.emit(frame); h.socket.emit(candidateEvent());
    h.socket.emit({...cards, trace_id: '9'.repeat(32), molecules: [{smiles: 'wrong trace'}]});
    h.socket.emit({...cards, turn_id: '9'.repeat(32), molecules: [{smiles: 'wrong turn'}]});
    h.socket.emit(cards);
    const warning = {type: 'status', stage: 'retrieval_cards', turn_id: turn, trace_id: trace,
      message: '部分检索卡片格式无效，无法展示。'};
    h.socket.emit({...warning, turn_id: '9'.repeat(32), message: 'wrong turn'});
    h.socket.emit(warning);
    h.socket.emit(complete(status)); await tick();
    h.socket.emit(cards);
    const box = h.chat.querySelector('.assistant-wrapper .message-box');
    assert(box.classList.contains('complete'));
    const notice = box.querySelector('.decision-runtime-status');
    assert(!notice.hidden && notice.textContent.includes(warning.message) && !notice.textContent.includes('wrong turn'));
    assert.equal(h.chat.querySelectorAll('.rag-info-container').length, 1);
    assert.equal(box.querySelector('.rag-info-container details').textContent, '显示 SMILESCCCl');
    assert(box.querySelector('[data-candidate-id="' + candidateEvent().candidate_set.candidates[0].candidate_id + '"]'));
    assert.equal(h.requests.length, 1, 'the confirmed selection must still belong to the generated collection');
  });
  await test('a formatting error keeps the accepted text, scientific status and next turn', () => {
    const text = 'CCO · logP -0.001\n<img src=x onerror=alert(1)>';
    const h = loadHome({format(value) {
      if (value.includes(text)) throw new Error('formatting failed');
      return value;
    }});
    h.ready('pi'); start(h);
    h.socket.emit({...result('partial'), display_answer: text});
    h.socket.emit(complete('partial'));
    const box = h.chat.querySelector('.assistant-message.complete');
    assert.equal(h.socket.readyState, 1, 'a local display failure must not close the session');
    assert(box && box.querySelector('.message-content').textContent.includes(text));
    assert.equal(box.querySelector('img'), null);
    assert(box.querySelector('.decision-runtime-status').textContent.includes('部分完成'));
    h.input.value = '继续解释 logP'; h.send();
    assert.deepEqual(h.socket.sent.filter(f => f.type === 'chat').map(f => f.message), ['Explain logP', '继续解释 logP']);
  });
  await test('a retrieval card render failure retains the accepted answer and releases the turn', () => {
    const h = loadHome(); h.ready('pi'); start(h);
    const frame = result('completed');
    frame.metadata.retrieval_performed = true;
    h.socket.emit(frame);
    h.socket.emit({type: 'rag_info', turn_id: turn, trace_id: trace, molecules: [{smiles: 'CCO'}]});
    const box = h.chat.querySelector('.assistant-wrapper .message-box');
    const append = box.appendChild;
    box.appendChild = function(child) {
      if (child.className === 'rag-info-container') throw new Error('injected render failure');
      return append.call(this, child);
    };
    h.socket.emit(complete('completed'));
    assert(box.classList.contains('complete') && box.textContent.includes(frame.final_answer));
    assert(box.textContent.includes('分子卡片暂时无法显示'));
    assert.equal(h.chat.querySelector('.typing-indicator-wrapper'), null);
    h.input.value = 'Explain the result'; h.send();
    const chats = h.socket.sent.filter(row => row.type === 'chat');
    assert.deepEqual(chats.map(row => row.message), ['Explain logP', 'Explain the result']);
  });
  await test('retrieval cards distinguish raw scores from missing or invalid measurements', () => {
    const h = loadHome();
    h.render.displayRAGInfo([
      {smiles: 'CCO', similarity: -2, properties: {qed: '0.5invalid', logp: '1.5e-3', hba: '0x10'}},
      {smiles: 'CCN', similarity: 0, properties: {logp: false}},
      {smiles: 'CCCl', similarity: 3.5}, {smiles: 'CCC'}, {smiles: 'CCF', similarity: '0.9oops'},
    ]);
    const cards = h.chat.querySelectorAll('.molecule-card');
    for (const [index, value] of ['-2', '0', '3.5', '未提供', '无效'].entries()) {
      assert(cards[index].textContent.includes('检索得分：' + value), value);
      assert(!cards[index].textContent.includes('% 相似'));
    }
    assert(cards[0].textContent.includes('1.5e-3') && !cards[0].textContent.includes('0.50'));
    assert.equal(cards[0].textContent.split('无效').length - 1, 2, 'both malformed numeric fields remain unavailable');
    assert(cards[1].textContent.includes('无效'), 'a boolean is not a measured property');
  });
  await test('unrequested RAG does not imply target retrieval was skipped', () => {
    const h = loadHome(); h.ready('pi'); start(h);
    const frame = result('failed'); frame.metadata.rag_requested = false;
    h.socket.emit(frame); h.socket.emit(complete('failed'));
    assert(!h.chat.querySelector('.decision-runtime-status').textContent.includes('检索'));
  });
  await test("Continue has exact socket-local nonce and full input; Start new abandons", () => {
    const h = loadHome(); h.ready("pi"); start(h);
    h.socket.emit(result("waiting_for_input")); h.socket.emit(complete("waiting_for_input"));
    const next = h.button("继续"), fresh = h.button("开始新请求");
    assert(next && fresh && !next.disabled && !fresh.disabled);
    h.input.value = "计算 logP；SMILES: CCO\n完整澄清文本"; next.click();
    assert.deepEqual(h.socket.sent.at(-1), {type: "resume", trace_id: trace, continuation_id: nonce,
      message: "计算 logP；SMILES: CCO\n完整澄清文本"});
    const t2 = "4".repeat(32); h.socket.emit(accepted(t2));
    h.socket.emit(result("waiting_for_input", t2)); h.socket.emit(complete("waiting_for_input", t2));
    fresh.click(); assert.deepEqual(h.socket.sent.at(-1), {type: "abandon", trace_id: trace, continuation_id: nonce});
    h.socket.emit({type: "continuation_abandoned", trace_id: trace});
    h.input.value = "Explain logP"; h.send(); assert.equal(h.socket.sent.at(-1).type, "chat");
  });
  await test("validated waiting result replaces provisional rejected task presentation", () => {
    const h = loadHome(); h.ready("pi"); start(h);
    h.socket.emit({type: "agent_event", turn_id: turn,
      event: {trace_id: trace, event: "task_rejected", message: "Decision terminal attempt pending verification"}});
    h.socket.emit(result("waiting_for_input")); h.socket.emit(complete("waiting_for_input"));
    const panel = h.chat.querySelector(".agent-task-panel");
    assert(panel);
    assert.equal(panel.querySelector(".agent-task-progress").textContent, "等待补充输入");
    assert(!panel.textContent.includes("已拒绝"));
    assert(!panel.querySelector(".is-error"));
    assert(!h.button("继续").disabled);
  });
  await test("waiting continuation is restored from the tab session cache after refresh", () => {
    const h = loadHome({storedWaiting: JSON.stringify({traceId: trace, nonce})}); h.ready("pi");
    const next = h.button("继续");
    assert(next && !next.disabled, "restored waiting state must enable Continue");
    h.input.value = "计算 logP；SMILES: CCO"; next.click();
    assert.deepEqual(h.socket.sent.at(-1), {type: "resume", trace_id: trace,
      continuation_id: nonce, message: "计算 logP；SMILES: CCO"});
  });
  for (const response of ["success", "expired"]) await test(`abandon awaits ${response} before an explicit new chat`, () => {
    const h = loadHome(); h.ready("pi"); start(h);
    h.socket.emit(result("waiting_for_input")); h.socket.emit(complete("waiting_for_input"));
    h.button("开始新请求").click();
    assert.deepEqual(h.socket.sent.at(-1), {type: "abandon", trace_id: trace, continuation_id: nonce});
    const sent = h.socket.sent.length;
    h.input.value = "Explain logP"; h.send();
    assert.equal(h.socket.sent.length, sent, "nonempty new input must not race abandon response");
    assert(h.button("继续").disabled && h.button("开始新请求").disabled);
    assert(h.fill.querySelector("button").disabled);
    h.button("继续").click(); h.button("开始新请求").click();
    h.input.listeners.keydown[0]({key: "Enter", preventDefault() {}});
    assert.equal(h.socket.sent.length, sent, "no repeat abandon or queued resume");
    h.socket.emit({type: "continuation_abandoned", trace_id: "9".repeat(32)});
    h.send(); assert.equal(h.socket.sent.length, sent, "wrong trace cannot resolve abandon");
    h.socket.emit(response === "expired" ? {type: "error", code: "continuation_unavailable"}
      : {type: "continuation_abandoned", trace_id: trace});
    assert.equal(h.socket.sent.length, sent, "response must not automatically send stored input");
    assert.equal(h.input.value, "Explain logP");
    h.send(); assert.equal(h.socket.sent.at(-1).type, "chat");
    const t2 = "4".repeat(32), tr2 = "5".repeat(32);
    h.socket.emit(accepted(t2, tr2)); assert(!h.button("停止").disabled);
    h.socket.emit(result("completed", t2, tr2)); h.socket.emit(complete("completed", t2, tr2));
    assert(h.chat.querySelectorAll(".decision-runtime-status").at(-1).textContent.includes("已完成"));
  });
  for (const code of ["invalid_frame", "turn_in_progress"]) await test(`abandon ${code} retains waiting authority for an explicit retry`, () => {
    const h = loadHome(); h.ready("pi"); start(h);
    h.socket.emit(result("waiting_for_input")); h.socket.emit(complete("waiting_for_input"));
    h.button("开始新请求").click();
    h.socket.emit({type: "error", code});
    assert(!h.button("开始新请求").disabled && !h.button("继续").disabled);
    h.input.value = "must not become fresh chat"; const count = h.socket.sent.length;
    h.send(); assert.equal(h.socket.sent.length, count);
    h.button("开始新请求").click();
    assert.deepEqual(h.socket.sent.at(-1), {type: "abandon", trace_id: trace, continuation_id: nonce});
    assert.equal(h.socket.sent.length, count + 1);
  });
  for (const action of ["duplicate-abandon", "resume-before-reply"]) await test(`late cancel error cannot permit ${action}`, () => {
    const h = loadHome(); h.ready("pi"); start(h);
    h.button("停止").click(); assert.equal(h.socket.sent.at(-1).type, "cancel");
    h.socket.emit(result("waiting_for_input")); h.socket.emit(complete("waiting_for_input"));
    h.button("开始新请求").click(); assert.equal(h.socket.sent.at(-1).type, "abandon");
    const sent = h.socket.sent.length;
    // The previous cancel's error is not a reply to this pending abandon.
    h.socket.emit({type: "error", code: "invalid_control"});
    h.input.value = "计算 logP；SMILES: CCO";
    h.button(action === "duplicate-abandon" ? "开始新请求" : "继续").click();
    assert.equal(h.socket.sent.length, sent, "late cancel must not release outstanding abandon");
    assert(h.button("开始新请求").disabled && h.button("继续").disabled);
    h.send(); assert.equal(h.socket.sent.length, sent, "fresh nonempty input remains blocked");
    h.socket.emit(action === "duplicate-abandon"
      ? {type: "continuation_abandoned", trace_id: trace}
      : {type: "error", code: "continuation_unavailable"});
    assert.equal(h.socket.sent.length, sent, "real abandon reply never automatically resends");
    h.send(); assert.equal(h.socket.sent.at(-1).type, "chat");
    const t2 = "4".repeat(32), tr2 = "5".repeat(32);
    h.socket.emit(accepted(t2, tr2)); assert(!h.button("停止").disabled);
    h.socket.emit(result("completed", t2, tr2)); h.socket.emit(complete("completed", t2, tr2));
    assert(h.chat.querySelectorAll(".decision-runtime-status").at(-1).textContent.includes("已完成"));
  });
  for (const resumed of [false, true]) await test(`late cancel invalid_control preserves pending ${resumed ? "resume" : "chat"}`, () => {
    const h = loadHome(); h.ready("pi"); start(h);
    h.button("停止").click(); assert.equal(h.socket.sent.at(-1).type, "cancel");
    const priorStatus = resumed ? "waiting_for_input" : "completed";
    h.socket.emit(result(priorStatus)); h.socket.emit(complete(priorStatus));
    const prior = h.chat.querySelector(".decision-runtime-status").textContent;
    h.input.value = resumed ? "计算 logP；SMILES: CCO" : "解释分子生成的概念";
    if (resumed) h.button("继续").click(); else h.send();
    assert.equal(h.socket.sent.at(-1).type, resumed ? "resume" : "chat");
    const sent = h.socket.sent.length;
    // The old turn completed before the server received its cancel. Its
    // uncorrelated error can arrive before acceptance of the next request.
    h.socket.emit({type: "error", code: "invalid_control"});
    assert.equal(h.chat.querySelector(".decision-runtime-status").textContent, prior);
    const t2 = "4".repeat(32), tr2 = resumed ? trace : "5".repeat(32);
    h.socket.emit(accepted(t2, tr2));
    assert(!h.button("停止").disabled, "late prior cancel error must not discard new acceptance");
    h.socket.emit({...result("completed", t2, tr2), final_answer: "SECOND_TURN_DISPLAY_MARKER"});
    h.socket.emit(complete("completed", t2, tr2));
    assert(h.chat.textContent.includes("SECOND_TURN_DISPLAY_MARKER"));
    assert.equal(h.socket.sent.length, sent, "no synthetic cancel ACK, queue or replay");
    assert.equal(h.chat.querySelectorAll(".decision-runtime-status").length, 2);
    assert.equal(h.socket.readyState, 1);
  });
  for (const code of ["invalid_frame", "turn_in_progress", "continuation_unavailable"]) {
    await test(`current pending rejection ${code} releases UI without scientific success`, () => {
      const h = loadHome(); h.ready("pi");
      const resumed = code === "continuation_unavailable";
      if (resumed) {
        start(h); h.socket.emit(result("waiting_for_input")); h.socket.emit(complete("waiting_for_input"));
      }
      h.input.value = "计算 logP；SMILES: CCO";
      if (resumed) h.button("继续").click(); else h.send();
      const sent = h.socket.sent.length;
      h.socket.emit({type: "error", code});
      assert(h.chat.querySelectorAll(".decision-runtime-status").at(-1).textContent.includes("请求未被接受"));
      assert(!h.chat.querySelector(".typing-indicator-wrapper"));
      assert(h.button("停止").disabled && h.button("继续").disabled);
      assert.equal(h.socket.sent.length, sent);
      h.input.value = "Explain logP"; h.send(); assert.equal(h.socket.sent.length, sent + 1);
      assert.equal(h.socket.sent.at(-1).type, "chat");
      const t2 = "4".repeat(32), tr2 = "5".repeat(32);
      h.socket.emit(accepted(t2, tr2)); assert(!h.button("停止").disabled);
      h.socket.emit(result("completed", t2, tr2)); h.socket.emit(complete("completed", t2, tr2));
      assert(h.chat.querySelectorAll(".decision-runtime-status").at(-1).textContent.includes("已完成"));
    });
  }
  await test("waiting result caches a recovery pointer before complete without enabling live controls", () => {
    const h = loadHome(); h.ready("pi"); start(h);
    h.socket.emit(result("waiting_for_input"));
    const stored = h.storage.get("medchat.decision.waiting.v1");
    assert.equal(typeof stored, "string", "waiting pointer must survive loss of complete");
    assert.deepEqual(JSON.parse(stored), {traceId: trace, nonce});
    assert(h.button("继续").disabled && h.button("开始新请求").disabled);
    h.socket.close(); h.reconnect(); const newer = h.sockets.at(-1); newer.open(); h.ready("pi");
    assert(!h.button("继续").disabled);
    assert(newer.sent.every(f => f.type === "ping"), "recovery must not execute automatically");
    h.input.value = "计算 logP；SMILES: CCO"; h.button("继续").click();
    assert.deepEqual(newer.sent.at(-1), {type: "resume", trace_id: trace,
      continuation_id: nonce, message: "计算 logP；SMILES: CCO"});
    const refreshed = loadHome({storedWaiting: stored}); refreshed.ready("pi");
    assert(!refreshed.button("继续").disabled);
    assert(refreshed.socket.sent.every(f => f.type === "ping"));
  });
  await test("unconfirmed recovery pointer is discarded by authoritative rejection", () => {
    const h = loadHome({storedWaiting: JSON.stringify({traceId: trace, nonce})}); h.ready("pi");
    h.input.value = "计算 logP；SMILES: CCO"; h.button("继续").click();
    h.socket.emit({type: "error", code: "continuation_unavailable"});
    assert(!h.storage.has("medchat.decision.waiting.v1"));
    assert(h.button("继续").disabled);
    h.input.value = "Explain logP"; h.send();
    assert.equal(h.socket.sent.at(-1).type, "chat");
  });
  await test("stale or malformed waiting results cannot cache a recovery pointer", () => {
    const h = loadHome(); h.ready("pi"); start(h);
    h.socket.emit(result("waiting_for_input", "9".repeat(32)));
    h.socket.emit({...result("waiting_for_input"), metadata: {waiting_for_input: true, continuation_id: "bad"}});
    assert(!h.storage.has("medchat.decision.waiting.v1"));
  });
  await test("disconnect retains an unconfirmed abandon until the server settles it", () => {
    const h = loadHome(); h.ready("pi"); start(h);
    h.socket.emit(result("waiting_for_input")); h.socket.emit(complete("waiting_for_input"));
    h.button("开始新请求").click(); assert(h.button("开始新请求").disabled);
    h.socket.close(); h.reconnect(); const newer = h.sockets.at(-1); newer.open(); h.ready("pi");
    assert(!h.button("继续").disabled && !h.button("开始新请求").disabled);
    assert(newer.sent.every(f => f.type === "ping"));
    h.button("开始新请求").click();
    newer.emit({type: "continuation_abandoned", trace_id: trace});
    h.input.value = "Explain logP"; h.send();
    const t2 = "4".repeat(32), tr2 = "5".repeat(32);
    newer.emit(accepted(t2, tr2)); newer.emit(result("waiting_for_input", t2, tr2));
    newer.emit(complete("waiting_for_input", t2, tr2)); h.button("开始新请求").click();
    const sent = newer.sent.length;
    h.socket.emit({type: "continuation_abandoned", trace_id: tr2});
    h.socket.emit({type: "error", code: "continuation_unavailable"});
    h.input.value = "new socket explicit input"; h.send();
    assert.equal(newer.sent.length, sent); assert(h.button("开始新请求").disabled);
    newer.emit({type: "continuation_abandoned", trace_id: tr2});
    assert.equal(newer.sent.length, sent); h.send(); assert.equal(newer.sent.at(-1).type, "chat");
  });
  await test("disconnect restores a durable continuation without replaying stale frames", () => {
    const h = loadHome(); h.ready("pi"); start(h);
    h.socket.emit(result("waiting_for_input")); h.socket.emit(complete("waiting_for_input"));
    h.socket.close(); h.reconnect(); const newer = h.sockets.at(-1); newer.open(); h.ready("pi");
    h.socket.emit(accepted()); h.socket.emit(result("waiting_for_input"));
    assert(!h.button("继续").disabled && h.button("停止").disabled);
    assert(newer.sent.every(f => f.type === "ping"));
  });
  await test("transport logging never captures user text or inbound raw frames", () => {
    const h = loadHome(); h.ready("pi");
    h.input.value = "PRIVATE_OUTBOUND_MARKER"; h.send(); h.socket.emit(accepted());
    h.socket.emit({...result("completed"), final_answer: "PRIVATE_INBOUND_MARKER"});
    h.socket.emit('{"PRIVATE_MALFORMED_MARKER":');
    assert(!JSON.stringify(h.logs).match(/PRIVATE_(OUTBOUND|INBOUND|MALFORMED)_MARKER/));
  });
  await test("known decision socket cannot fall back to legacy during reconnect before ready", () => {
    const h = loadHome(); h.ready("pi"); h.socket.close(); h.reconnect();
    const newer = h.sockets.at(-1); newer.open();
    h.input.value = "pending server mode"; h.send();
    assert(newer.sent.every(f => f.type === "ping"));
    h.ready("pi"); h.send(); assert.equal(newer.sent.at(-1).type, "chat");
  });
  for (const mode of ["legacy", "pi"]) await test(`${mode} sends multiline candidate lists without merging structures`, () => {
    const h = loadHome(); h.ready(mode);
    const message = "比较以下两个分子的性质：\nCCO\nCCN";
    h.input.value = message; h.send();
    assert.equal(h.socket.sent.at(-1).type, "chat");
    assert.equal(h.socket.sent.at(-1).message, message);
    assert.equal(h.input.value, "", "successful send clears the textarea");
  });
  await test("the homepage loads the matching candidate selection controller before its consumer", () => {
    const template = fs.readFileSync(path.join(root, "src/web/templates/index.html"), "utf8");
    const scripts = [...template.matchAll(/<script\s+src="([^"]*\/home\/(?:main|scientific_references)\.js[^"]*)"/g)].map(m => m[1]);
    assert.deepEqual(scripts, [
      "/static/js/home/scientific_references.js?v=20261130-research-readback",
      "/static/js/home/main.js?v=20261130-research-readback",
    ]);
  });
  await test("WebSocket transport follows the page protocol", () => {
    const source = fs.readFileSync(path.join(home, "main.js"), "utf8");
    assert(source.includes('window.location.protocol === "https:" ? "wss:" : "ws:"'),
      "secure pages must use wss while local HTTP keeps ws");
    assert(!source.includes("const wsUrl = `ws://${window.location.host}/ws`;"),
      "WebSocket URL must not be hard-coded to ws");
  });
  await test("non-success decision results present structured failure reasons", () => {
    const h = loadHome(); h.ready("pi"); start(h);
    const failure = result("failed");
    failure.final_answer = "任务未完成";
    failure.error = {code: "tool_timeout", message: "AutoDock Vina 在截止时间内未完成"};
    h.socket.emit(failure); h.socket.emit(complete("failed"));
    assert(h.chat.textContent.includes("AutoDock Vina 在截止时间内未完成"),
      "the UI must expose the structured server failure reason");
  });
  await test('publication invalidation is explained without exposing internal diagnostics', () => {
    const h = loadHome(); h.ready('pi'); start(h);
    const failure = result('failed');
    failure.final_answer = 'Decision publication invalidated';
    failure.error = {code:'invalid_output', message:'Decision publication invalidated'};
    h.socket.emit(failure); h.socket.emit(complete('failed'));
    assert(h.chat.textContent.includes('结果校验未通过，无法交付本次任务结果'));
    assert(!h.chat.textContent.includes('Decision publication invalidated'));
  });
  await test("strict candidate trace is socket-bound and receive is not mounted ACK", async () => {
    const h = loadHome(); h.ready("pi"); start(h);
    h.socket.emit(result("partial"));
    h.socket.emit(candidateEvent("9".repeat(32)));
    const event = candidateEvent(); h.socket.emit(event);
    assert.equal(h.requests.length, 0, "receiving candidates must not confirm");
    assert.equal(h.chat.querySelectorAll(".molecule-card").length, 0);
    h.socket.emit(complete("partial")); await tick();
    assert.deepEqual(h.requests.map(r => r[1]), [event.reference]);
    assert(h.chat.textContent.includes("synthetic historical candidates"));
    assert(h.chat.textContent.includes("CCO") && h.chat.textContent.includes("CCN"));
    h.button("选择此分子").click();
    h.input.value = "计算 logP"; h.send();
    assert.equal(h.socket.sent.at(-1).selection.candidate_id, event.reference.ordered_keys[0][1]);
    assert(!("turn_id" in event));
  });
  await test("candidate selection has visible accessible state and switches cards exclusively", async () => {
    const h = loadHome(); h.ready("pi"); start(h);
    h.socket.emit(result("partial"));
    const event = candidateEvent(); h.socket.emit(event);
    h.socket.emit(complete("partial")); await tick();
    const buttons = h.body.querySelectorAll(".molecule-selection-button");
    assert.equal(buttons.length, 2);
    assert.equal(buttons[0].textContent, "选择此分子");
    assert.equal(buttons[0].getAttribute("aria-pressed"), "false");
    buttons[0].click();
    assert.equal(buttons[0].textContent, "已选择");
    assert.equal(buttons[0].getAttribute("aria-pressed"), "true");
    assert.equal(buttons[1].textContent, "选择此分子");
    buttons[1].click();
    assert.equal(buttons[0].textContent, "选择此分子");
    assert.equal(buttons[0].getAttribute("aria-pressed"), "false");
    assert.equal(buttons[1].textContent, "已选择");
    assert.equal(buttons[1].getAttribute("aria-pressed"), "true");
  });
  await test("a failed candidate confirmation can be retried and selected on the original card", async () => {
    let confirms = 0;
    const h = loadHome({request: async url => {
      assert(url.endsWith("/confirm"));
      if (++confirms === 1) throw Error("connection lost");
      return {confirmed:true};
    }});
    h.ready("pi"); start(h); h.socket.emit(result("completed"));
    const e = candidateEvent(); h.socket.emit(e); h.socket.emit(complete("completed")); await tick();
    const cards = h.chat.querySelectorAll(".molecule-card");
    const button = cards[1].querySelector(".molecule-selection-button");
    assert.equal(button.textContent, "重试确认");
    button.click(); button.click(); await tick();
    assert.strictEqual(h.chat.querySelectorAll(".molecule-card")[1], cards[1]);
    assert.equal(confirms, 2); assert.equal(h.socket.sent.filter(f => f.type === "chat").length, 1);
    button.click(); assert.equal(h.refs.outgoing().selection.candidate_id, e.reference.ordered_keys[1][1]);
  });
  await test("only cards from a confirmed current presentation are selectable", async () => {
    let resolveAck;
    const h = loadHome({request: () => new Promise(resolve => {resolveAck = resolve;})});
    h.ready("pi"); start(h);
    h.socket.emit(result("partial")); h.socket.emit(candidateEvent()); h.socket.emit(complete("partial"));
    await tick();
    const old = h.body.querySelectorAll(".molecule-selection-button")[0];
    assert(old.disabled);
    resolveAck({confirmed: true}); await tick();
    assert(!old.disabled); old.click();
    const nextTurn = "4".repeat(32), nextTrace = "5".repeat(32);
    h.input.value = "重新生成两个候选"; h.send(); h.socket.emit(accepted(nextTurn, nextTrace));
    const batch = candidateEvent(nextTrace);
    batch.reference.presentation_id = "22222222-2222-4222-8222-222222222222";
    h.socket.emit(result("partial", nextTurn, nextTrace)); h.socket.emit(batch);
    h.socket.emit(complete("partial", nextTurn, nextTrace)); await tick();
    const fresh = h.body.querySelectorAll(".molecule-selection-button").at(-2);
    assert(old.disabled && fresh.disabled);
    resolveAck({confirmed: true}); await tick(); fresh.click();
    assert(old.disabled && !fresh.disabled);
    assert.equal(old.getAttribute("aria-pressed"), "false");
    assert.equal(fresh.getAttribute("aria-pressed"), "true");
  });
  for (const fault of ["detached", "partial"]) await test(`${fault} candidate mount cannot ACK`, async () => {
    const h = loadHome(); h.ready("pi"); start(h); h.socket.emit(result("partial"));
    const event = candidateEvent(); h.socket.emit(event);
    const append = Element.prototype.appendChild;
    try {
      if (fault === "detached") h.chat.remove();
      else Element.prototype.appendChild = function(child) {
        if (child.getAttribute("data-candidate-id") === event.candidate_set.candidates[1].candidate_id) return child;
        return append.call(this, child);
      };
      h.socket.emit(complete("partial")); await tick();
      assert.equal(h.requests.length, 0);
    } finally {Element.prototype.appendChild = append;}
  });
  for (const boundary of ["next-turn", "disconnect"]) await test(`slow ACK cannot authorize after ${boundary}`, async () => {
    let resolveAck;
    const h = loadHome({request: () => new Promise(resolve => {resolveAck = resolve;})});
    h.ready("pi"); start(h); h.socket.emit(result("partial")); h.socket.emit(candidateEvent());
    h.socket.emit(complete("partial")); await tick();
    assert.equal(typeof resolveAck, "function");
    if (boundary === "next-turn") {h.input.value = "Explain logP"; h.send();}
    else h.socket.close();
    resolveAck({confirmed: true}); await tick();
    h.button("选择此分子").click();
    assert.equal(JSON.stringify(h.refs.outgoing()), "{}");
  });
  await test("wrong turn/trace and repeated acceptance cannot seize a new turn", () => {
    const h = loadHome(); h.ready("pi"); start(h);
    h.socket.emit(result("completed")); h.socket.emit(complete("completed"));
    h.input.value = "next concept"; h.send(); h.socket.emit(accepted());
    assert(h.button("停止").disabled);
    const freshTurn = "4".repeat(32), freshTrace = "5".repeat(32);
    h.socket.emit(accepted(freshTurn, freshTrace));
    h.socket.emit(result("failed", turn, freshTrace)); h.socket.emit(result("failed", freshTurn, trace));
    h.button("停止").click(); assert.deepEqual(h.socket.sent.at(-1), {type: "cancel", turn_id: freshTurn});
    h.socket.emit(result("partial", freshTurn, freshTrace));
    h.socket.emit(complete("completed", freshTurn, freshTrace));
    assert(h.chat.querySelectorAll(".decision-runtime-status").at(-1).textContent.includes("部分完成"));
  });
  for (const [status, label] of Object.entries({completed: "已完成", partial: "部分完成", waiting_for_input: "等待补充输入"})) {
    await test(`projection failure after ${status} is visible without rewriting scientific status`, async () => {
      const h = loadHome(); h.ready("pi"); start(h); lifecycle(h, "task_completed"); h.socket.emit(result(status));
      h.socket.emit(candidateEvent());
      const failedCompletion = {...complete("failed"),
        content: "结果展示未完成，请稍后重试。已完成的计算记录仍保留。",
        error: {code: "result_projection_failed", message: "结果投影失败"}};
      h.socket.emit({...failedCompletion, turn_id: "9".repeat(32)});
      h.socket.emit({...failedCompletion, trace_id: "9".repeat(32)});
      assert(!h.chat.textContent.includes("结果展示失败"), "foreign terminal frames are ignored");
      h.socket.emit(failedCompletion); await tick();
      const state = h.chat.querySelector(".decision-runtime-status");
      assert(state.textContent.includes(label), "retain the earlier scientific status");
      assert(state.textContent.includes("结果展示失败"), "delivery failure must remain visible");
      assert.equal(h.chat.querySelector(".agent-task-progress").textContent, "结果展示失败");
      assert(h.chat.textContent.includes(failedCompletion.content));
      assert(h.chat.textContent.includes("Measured value 0; unavailable is not zero."));
      assert.equal(h.requests.length, 0, "discard incomplete candidate projection without ACK");
      assert.equal(h.chat.querySelectorAll(".molecule-card").length, 0);
      assert(h.button("继续").disabled && h.button("停止").disabled);
      assert(!h.chat.querySelector(".typing-indicator-wrapper"));
      const prior = state.textContent;
      h.socket.emit(complete("completed")); h.flushTimers();
      assert.equal(state.textContent, prior);
      h.input.value = "Explicit new request"; h.send();
      assert.equal(h.socket.sent.at(-1).type, "chat", "projection failure cannot authorize resume");
    });
  }
  await test("1011 after result preserves science status but never claims delivery complete", () => {
    const h = loadHome(); h.ready("pi"); start(h); h.socket.emit(result("partial"));
    h.socket.close(1011); const state = h.chat.querySelector(".decision-runtime-status");
    assert(state.textContent.includes("部分完成") && state.textContent.includes("传输未确认结束"));
    assert(!state.textContent.includes("已取消"));
    assert(h.button("继续").disabled && h.button("停止").disabled);
  });
  await test("errored decision socket cannot reinterpret late frames as legacy traffic", () => {
    const h = loadHome(); h.ready("pi"); start(h); h.socket.emit(result("partial"));
    h.socket.onerror({type: "error"});
    h.socket.emit({type: "stream", content: "LATE_FRAME_MUST_NOT_RENDER"});
    assert(!h.chat.textContent.includes("LATE_FRAME_MUST_NOT_RENDER"));
    h.input.value = "cannot send before new ready";
    const count = h.socket.sent.length; h.send(); assert.equal(h.socket.sent.length, count);
  });
  console.log(`${passed} passed, ${failed} failed`);
  if (failed) process.exitCode = 1;
}
async function runFrameContracts(frames) {
  // Supplied by the approved isolated Python runner: real RDKit/SQLite report
  // from explicitly synthetic historical generation, NOT A2 generation admission.
  const event = frames.find(f => f.type === "molecule_candidates");
  const report = frames.find(f => f.type === "scientific_report");
  assert(event && report && /^[a-f0-9]{32}$/.test(event.trace_id));
  const original = JSON.stringify(frames);
  for (const mode of ["positive", "absent", "foreign-trace"]) await test(`full main script same-frame report ${mode}`, async () => {
    const h = loadHome(); h.ready("pi"); start(h, turn, event.trace_id);
    h.socket.emit(result("partial", turn, event.trace_id)); h.socket.emit(event);
    if (mode !== "absent") h.socket.emit(mode === "positive" ? report : {...report, trace_id: "9".repeat(32)});
    assert.equal(h.requests.length, 0);
    h.socket.emit(complete("partial", turn, event.trace_id)); await tick();
    assert.deepEqual(h.requests.map(r => r[1]), [event.reference]);
    assert.equal(Boolean(h.chat.querySelector(".scientific-evidence-report")), mode === "positive");
    if (mode === "positive") assert(h.chat.textContent.includes("46.07"), "actual independent RDKit row must render");
    else assert(h.chat.textContent.includes("当前候选事件未携带经独立性质工具验证的属性"));
    assert(!("turn_id" in report) && !("turn_id" in event));
  });
  await test("protected candidate-only restore cannot resurrect live report", async () => {
    const pointer = {trace_id: event.trace_id, presentation_id: event.reference.presentation_id, revision: event.reference.revision};
    const h = loadHome({storedPointer: JSON.stringify(pointer), request: async url => {
      assert(url.endsWith("/restore"));
      return {reference: event.reference, events: [event], source_status: "partial", warnings: [], expires_at: Date.now()/1000 + 60};
    }});
    h.ready("pi"); await tick();
    assert(h.chat.textContent.includes("已恢复此前确认的候选集合"));
    assert(!h.chat.querySelector(".scientific-evidence-report"));
    assert(h.chat.textContent.includes("当前候选事件未携带经独立性质工具验证的属性"));
    assert(!h.chat.textContent.includes("46.07"));
  });
  assert.equal(JSON.stringify(frames), original);
  console.log(`${passed} same-frame passed, ${failed} failed`);
  if (failed) process.exitCode = 1;
}
async function replayRepeat({query, ready, rounds, details}) {
  const reads = [];
  const h = loadHome({fetchDetails: async (url, options) => {
    reads.push(url);
    assert.equal(options.method, "GET");
    return new Response(details[url], {status: Object.hasOwn(details, url) ? 200 : 404});
  }});
  h.socket.emit(ready);
  h.input.value = query;
  h.send();
  const chats = () => h.socket.sent.filter(frame => frame.type === "chat");
  const results = [];
  for (const [i, frames] of rounds.entries()) {
    assert.equal(chats().length, i + 1, "exactly one request for this round");
    assert.equal(chats()[i].message, query);
    assert.equal(chats()[i].result_format, "summary_details_v1");
    for (const frame of frames) {
      assert.equal(chats().length, i + 1, "wait for the terminal frame before dispatching");
      h.socket.emit(frame);
      if (frame.type === "agent_result") results.push(frame);
    }
  }
  await tick();
  h.flushTimers();
  await tick();
  assert.equal(chats().length, rounds.length, "no additional round after stop");
  assert.equal(results.length, rounds.length);
  const boxes = h.chat.querySelectorAll(".assistant-wrapper .message-box");
  assert.equal(boxes.length, rounds.length);
  const finalText = boxes.at(-1).getAttribute("data-content");
  if (results.at(-1).status === "failed") {
    assert(finalText.includes(`第 ${rounds.length}/3 次运行失败，已停止比较。此前返回结果的轮次：${rounds.length - 1}。`));
  } else {
    assert(finalText.includes("3 次运行的工具顺序一致"));
  }

  assert.deepEqual(reads, [], "details are read on demand");
  for (const [i, result] of results.entries()) {
    if (result.status === "failed") continue;
    const box = boxes[i];
    const answer = result.display_answer;
    const visible = box.querySelector(".message-content").textContent;
    assert(answer && visible.includes(i < results.length - 1 ? answer : answer.split("\n")[0]));
    const root = box.querySelector(".home-result-details");
    assert(root?.isConnected);
    await root.expand();
    const ref = result.details;
    assert.equal(reads.at(-1), `/api/agent/runs/${result.trace_id}/result-details/${ref.view_id}?revision=${ref.revision}`);
    const steps = root.querySelectorAll("details").find(node => node.children[0]?.textContent === "计算步骤（5）");
    assert(steps, "render the stored steps for this round");
    await steps.expand();
    assert.deepEqual(steps.querySelectorAll("summary").map(node => node.textContent),
      ["计算步骤（5）", "分子性质计算", "类药性评估", "ADMET 预测", "活性预测", "反向寻靶"]);
  }
  assert.equal(reads.length, Object.keys(details).length);
  assert.equal(chats().length, rounds.length, "opening historical details does not submit another turn");
}

async function selectLastCandidate(events) {
  const h = loadHome();
  const traceId = events[0].trace_id;
  h.ready("pi"); start(h, turn, traceId);
  h.socket.emit(result("completed", turn, traceId));
  for (const event of events) h.socket.emit(event);
  assert.equal(h.requests.length, 0);
  h.socket.emit(complete("completed", turn, traceId));
  await tick();
  const cards = h.chat.querySelectorAll(".molecule-card");
  assert.equal(cards.length, 32);
  const last = cards.at(-1);
  assert.match(last.textContent, /候选 32/);
  last.querySelector(".molecule-selection-button").click();
  h.input.value = "计算所选分子的 logP"; h.send();
  const confirms = h.requests.map(([url, body]) => {
    assert.equal(url, "/api/agent/workflows/references/confirm");
    return body;
  });
  process.stdout.write(JSON.stringify({confirms, followup: h.socket.sent.at(-1)}));
}

const mode = process.argv[2];
const replay = {"--frames-stdin": runFrameContracts, "--repeat-stdin": replayRepeat, "--select-last-stdin": selectLastCandidate}[mode];
(replay ? replay(JSON.parse(fs.readFileSync(0, "utf8"))) : run()).catch(error => {
  console.error(error); process.exitCode = 1;
});
