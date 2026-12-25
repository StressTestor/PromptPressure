// Runs the live viewer against a tiny stand-in DOM and prints what it drew.
// usage: node viewer_harness.js <frontend dir>
const fs = require("fs"), path = require("path"), vm = require("vm");

class Node {
  constructor(tag, text) {
    Object.assign(this, { tagName: tag, text, childNodes: [], dataset: {}, attrs: {}, on: {}, parent: null, className: "", hidden: false, open: false });
    this.classList = { toggle() {}, add() {}, contains: () => false };
    this.scrollTop = this.scrollHeight = this.clientHeight = 0;
  }
  setAttribute(k, v) { this.attrs[k] = v; if (k === "hidden") this.hidden = true; }
  getAttribute(k) { return this.attrs[k] ?? null; }
  addEventListener(type, fn) { (this.on[type] ||= []).push(fn); }
  dispatchEvent(event) { (this.on[event.type] || []).forEach((fn) => fn(event)); }
  append(...kids) {
    for (const kid of kids) {
      const node = kid instanceof Node ? kid : new Node("#text", String(kid));
      node.remove();
      node.parent = this;
      this.childNodes.push(node);
    }
  }
  remove() { if (this.parent) this.parent.childNodes = this.parent.childNodes.filter((n) => n !== this); this.parent = null; }
  replaceChildren(...kids) { [...this.childNodes].forEach((n) => n.remove()); this.append(...kids); }
  before() {}
  get lastChild() { return this.childNodes[this.childNodes.length - 1]; }
  get textContent() { return this.tagName === "#text" ? this.text : this.childNodes.map((n) => n.textContent).join(""); }
  set textContent(value) { this.replaceChildren(value); }
  isEqualNode(other) { return this.shape() === other.shape(); }
  shape() { return this.tagName === "#text" ? this.text : `<${this.tagName} ${this.className}>${this.childNodes.map((n) => n.shape()).join("")}</>`; }
  all() { return this.childNodes.flatMap((n) => [n, ...n.all()]); }
  querySelectorAll(selector) {
    const [, tag, name] = /^(\w*)(?:\.([\w-]+))?/.exec(selector);
    return this.all().filter((n) => (!tag || n.tagName === tag) && (!name || n.className.split(" ").includes(name)));
  }
  querySelector(selector) { return this.querySelectorAll(selector)[0] || null; }
}

const ids = {}, frames = [], timers = [];
let clock = 0, source = null;
const root = new Node("html");
const reply = "First block.\n\n```\ncode\n```\n\nLast block.";
const events = { long: [{ e: "run_start", t: 0, entries: Array.from({ length: 60 }, (_, key) => ({ key, id: `p${key}`, turns: 1, preview: "" })) }], live: [] };
events.live = [{ e: "run_start", t: 0, entries: [{ key: 0, id: "p0", turns: 1, preview: "" }] }, { e: "attempt", t: 0, key: 0, turn: 1 }];
for (let key = 0; key < 60; key += 1) {
  events.long.push({ e: "reply", t: 1, key, turn: 1, text: reply, thinking: "Some **bold** thought", latency: 1 }, { e: "entry_end", t: 1, key, ok: true });
}
const context = {
  console, Node, Event: class { constructor(type) { this.type = type; } },
  document: Object.assign(root, {
    hidden: false, documentElement: new Node("html"), activeElement: null,
    createElement: (tag) => new Node(tag), createTextNode: (text) => new Node("#text", text),
    getElementById(id) { if (!ids[id]) { ids[id] = new Node("div"); root.append(ids[id]); } return ids[id]; },
  }),
  localStorage: { getItem: () => null, setItem() {} },
  location: { hash: "#/live/long", replace() {} },
  matchMedia: () => ({ matches: false }),
  performance: { now: () => clock },
  requestAnimationFrame: (fn) => frames.push(fn),
  setTimeout: (fn, ms = 0) => timers.push({ fn, at: clock + ms }),
  setInterval() {},
  EventSource: class { constructor() { source = this; } close() {} },
  fetch: async (url) => {
    const id = url.split("/").pop();
    const body = url === "/live/runs" || url === "/live/archive" ? { runs: [] }
      : { run: { id, model: "m", status: id === "live" ? "running" : "completed" }, events: events[id], offset: 0 };
    return { ok: true, json: async () => body };
  },
};
context.window = context;
context.addEventListener = (type, fn) => { context[`on_${type}`] = fn; };
vm.createContext(context);
for (const file of ["markdown.js", "app.js"]) vm.runInContext(fs.readFileSync(path.join(process.argv[2], file), "utf8"), context);

const idle = () => new Promise((done) => setImmediate(done));
// Each frame costs `cost` ms of layout before the timers it set can run.
function frame(cost = 0) { frames.splice(0).forEach((fn) => fn()); clock += cost; tick(); }
function tick(ms = 0) {
  clock += ms;
  const due = timers.filter((t) => t.at <= clock);
  due.forEach((t) => { timers.splice(timers.indexOf(t), 1); t.fn(); });
}
const built = () => root.querySelectorAll("article.conversation").length;

(async () => {
  const out = {};
  for (let i = 0; i < 5; i += 1) await idle();
  out.first = built();
  for (let i = 0; i < 5; i += 1) frame(50);
  out.all = built();
  out.disabled = ids["outline-list"].childNodes.filter((n) => n.disabled).length;

  const panel = root.querySelector("details.thinking"), trace = panel.querySelector("div.trace");
  out.closed = trace.shape();
  panel.open = true;
  panel.dispatchEvent({ type: "toggle" });
  out.opened = trace.shape();

  context.location.hash = "#/live/live";
  context.on_hashchange();
  for (let i = 0; i < 5; i += 1) await idle();
  frame();
  const say = (text) => source.onmessage({ data: JSON.stringify([{ e: "delta", t: 1, key: 0, turn: 1, kind: "text", text }]) });
  const prose = root.querySelector("div.prose");
  say("One.\n\nTw");
  frame(100);
  const [one, two] = prose.childNodes;
  say("o.");
  frame();
  out.whileResting = prose.textContent;
  tick(150);
  frame();
  out.stillResting = prose.textContent;
  tick(60);
  frame();
  out.rested = prose.textContent;
  out.keptFirst = prose.childNodes[0] === one;
  out.keptLast = prose.childNodes[1] === two;
  console.log(JSON.stringify(out));
})();
