(() => {
  "use strict";

  const $ = (id) => document.getElementById(id);
  const RUNS_POLL_MS = 2000;
  const PAST_POLL_MS = 30000;
  const POLL_GIVE_UP_MS = 30000;
  const BUILD_BATCH = 25;
  const MAX_REST_MS = 1000;

  const store = {
    get(key) { try { return localStorage.getItem(key); } catch (_) { return null; } },
    set(key, value) { try { localStorage.setItem(key, value); } catch (_) {} },
  };

  const state = {
    live: [],
    past: [],
    run: null,          // the open run, see newRun()
    source: null,       // EventSource for the open run
    opening: 0,         // guards against out-of-order responses
    follow: true,
    thinkingOpen: store.get("pp-thinking") === "1",
    filter: "all",
    query: "",
  };

  // ---- small helpers -------------------------------------------------------

  function h(tag, props = {}, ...children) {
    const node = document.createElement(tag);
    for (const [key, value] of Object.entries(props)) {
      if (value === undefined || value === null || value === false) continue;
      if (key === "class") node.className = value;
      else if (key === "dataset") Object.assign(node.dataset, value);
      else if (key.startsWith("on")) node.addEventListener(key.slice(2), value);
      else node.setAttribute(key, value === true ? "" : value);
    }
    node.append(...children.flat().filter((c) => c !== null && c !== undefined && c !== false));
    return node;
  }

  async function api(path, options) {
    const response = await fetch(path, options);
    if (response.ok) return response.json();
    let detail = `The server answered ${response.status}.`;
    try {
      const body = await response.json();
      if (typeof body.detail === "string") detail = body.detail;
    } catch (_) {}
    if (response.status === 401) {
      detail = "This server requires a token, which the viewer can't send. Open it with the pp command on this computer.";
    }
    throw Object.assign(new Error(detail), { status: response.status });
  }

  const post = (path, body) => api(path, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(body ?? {}),
  });

  function duration(seconds) {
    if (seconds < 10) return `${seconds.toFixed(1)}s`;
    const s = Math.round(seconds);
    if (s < 60) return `${s}s`;
    if (s < 3600) return `${Math.floor(s / 60)}m ${s % 60}s`;
    return `${Math.floor(s / 3600)}h ${Math.floor((s % 3600) / 60)}m`;
  }

  function when(seconds) {
    if (!seconds) return "";
    const date = new Date(seconds * 1000);
    const today = new Date().toDateString() === date.toDateString();
    return today
      ? date.toLocaleTimeString([], { hour: "numeric", minute: "2-digit" })
      : date.toLocaleDateString([], { month: "short", day: "numeric", year: "numeric" });
  }

  const plural = (n, word) => `${n.toLocaleString()} ${word}${n === 1 ? "" : "s"}`;
  const words = (text) => (text.match(/\S+/g) || []).length;
  const STATUS = {
    running: "Live", completed: "Finished", failed: "Failed",
    cancelled: "Stopped", interrupted: "Interrupted", missing: "Not available",
  };

  // ---- run list ------------------------------------------------------------

  function runItem(row) {
    const href = `#/${row.kind}/${row.id}`;
    const progress = row.status === "running"
      ? `${row.done} of ${row.total}`
      : row.total ? plural(row.total, "prompt") : "";
    const detail = [row.kind === "archive" ? when(row.started) : null, row.adapter, progress,
      row.kind === "live" && row.status !== "running" ? when(row.started) : null];
    return h("a", {
      class: "run-item", href, title: row.file || row.output_dir,
      "aria-current": state.run && state.run.href === href ? "page" : null,
      dataset: { status: row.status },
    },
    h("span", { class: "dot" }),
    h("span", { class: "run-name" }, row.model || "Unknown model"),
    h("span", { class: "run-detail" }, detail.filter(Boolean).join(" · ")));
  }

  let runListKey = "";
  function renderRuns() {
    const groups = [
      ["Live", state.live.filter((r) => r.status === "running")],
      ["Recent", state.live.filter((r) => r.status !== "running")],
      ["Saved results", state.past],
    ];
    // Redrawing on every poll would drop keyboard focus, so skip no-ops.
    const key = JSON.stringify([groups, state.run && state.run.href]);
    if (key === runListKey) return;
    runListKey = key;
    const focused = document.activeElement && document.activeElement.getAttribute("href");
    $("runs").replaceChildren(...groups.filter(([, rows]) => rows.length).map(([label, rows]) =>
      h("section", {}, h("h2", {}, label), rows.map(runItem))));
    if (focused) {
      const match = [...$("runs").querySelectorAll("a")].find((a) => a.getAttribute("href") === focused);
      if (match) match.focus({ preventScroll: true });
    }
  }

  async function refreshRuns() {
    try {
      state.live = (await api("/live/runs")).runs;
      $("offline").hidden = true;
    } catch (error) {
      $("offline").textContent = error.status
        ? error.message : "Lost the connection to PromptPressure. Trying again.";
      $("offline").hidden = false;
      return;
    }
    const run = state.run;
    if (run && run.kind === "live") {
      const latest = state.live.find((r) => r.id === run.id);
      if (latest) {
        run.meta = { ...run.meta, ...latest };
        renderHead();
      }
    }
    renderRuns();
  }

  // A poll waits for the one before it, unless that one looks lost.
  let polledAt = 0;
  async function pollRuns() {
    if (Date.now() - polledAt < POLL_GIVE_UP_MS) return;
    const started = polledAt = Date.now();
    await refreshRuns();
    if (polledAt === started) polledAt = 0;
  }

  async function refreshPast() {
    try { state.past = (await api("/live/archive")).runs; } catch (_) { return; }
    renderRuns();
  }

  // ---- open run: state -----------------------------------------------------

  function newRun(kind, id, meta) {
    return {
      kind, id, href: `#/${kind}/${id}`, meta,
      entries: new Map(), order: [], replies: 0, thoughts: 0, tokens: 0, cost: 0,
      dirty: new Set(), dirtyEntries: new Set(), frame: 0, restUntil: 0, ended: false,
    };
  }

  function entryOf(run, key) {
    let entry = run.entries.get(key);
    if (!entry) {
      entry = { key, card: { key, id: String(key), turns: 1, preview: "" }, status: "pending", turns: new Map(), system: [] };
      run.entries.set(key, entry);
    }
    return entry;
  }

  function turnOf(entry, number) {
    let turn = entry.turns.get(number);
    if (!turn) {
      turn = { number, user: "", attempts: [] };
      entry.turns.set(number, turn);
    }
    return turn;
  }

  function openAttempt(turn, at) {
    const last = turn.attempts[turn.attempts.length - 1];
    if (last && last.status === "open") return last;
    const attempt = { status: "open", text: "", thinking: "", started: at };
    turn.attempts.push(attempt);
    return attempt;
  }

  function apply(run, event) {
    if (event.e === "run_start") {
      for (const card of event.entries || []) entryOf(run, card.key).card = card;
      run.started = event.t;
      return;
    }
    if (event.e === "run_end") {
      run.ended = true;
      run.endedAt = event.t;
      run.meta.status = event.status;
      run.meta.error = event.error;
      for (const entry of run.entries.values()) {
        if (entry.status === "active") entry.status = "stopped";
        run.dirtyEntries.add(entry);
        for (const turn of entry.turns.values()) {
          for (const attempt of turn.attempts) {
            if (attempt.status === "open") { attempt.status = "stopped"; run.dirty.add(attempt); }
          }
        }
      }
      return;
    }
    if (event.e === "verdicts") {
      for (const row of event.rows || []) {
        const entry = entryOf(run, row.key);
        entry.verdict = row.verdict;
        run.dirtyEntries.add(entry);
      }
      return;
    }

    const entry = entryOf(run, event.key);
    if (!run.order.includes(entry)) run.order.push(entry);
    run.dirtyEntries.add(entry);
    if (entry.status === "pending") entry.status = "active";

    if (event.e === "message") {
      if (event.role === "system") entry.system.push(event.text);
      else turnOf(entry, event.turn).user = event.text;
    } else if (event.e === "attempt") {
      openAttempt(turnOf(entry, event.turn), event.t);
    } else if (event.e === "delta") {
      const attempt = openAttempt(turnOf(entry, event.turn), event.t);
      attempt[event.kind === "thinking" ? "thinking" : "text"] += event.text;
      run.dirty.add(attempt);
    } else if (event.e === "attempt_failed") {
      const attempt = openAttempt(turnOf(entry, event.turn), event.t);
      Object.assign(attempt, {
        status: "failed", error: event.error, latency: event.latency,
        text: event.text || attempt.text, thinking: event.thinking || attempt.thinking,
      });
      run.dirty.add(attempt);
    } else if (event.e === "reply") {
      const attempt = openAttempt(turnOf(entry, event.turn), event.t);
      Object.assign(attempt, {
        status: "done", text: event.text, thinking: event.thinking || attempt.thinking,
        latency: event.latency, usage: event.usage,
      });
      run.replies += 1;
      if (attempt.thinking) run.thoughts += 1;
      const usage = event.usage || {};
      run.tokens += usage.completion_tokens || usage.output_tokens || 0;
      run.cost += Number(usage.cost) || 0;
      run.dirty.add(attempt);
    } else if (event.e === "entry_end") {
      entry.status = event.ok ? "done" : "error";
      entry.error = event.error;
      entry.latency = event.latency;
    }
  }

  function tone(entry) {
    if (entry.status === "error") return "error";
    if (entry.verdict === "pass") return "pass";
    if (entry.verdict === "fail") return "fail";
    return entry.status;
  }

  const TONE_LABEL = {
    pending: "Waiting", active: "Running", done: "Answered", stopped: "Stopped",
    error: "Error", pass: "Passed", fail: "Failed check",
  };

  // ---- open run: drawing ---------------------------------------------------

  // Blocks a streaming reply has already finished stay in place.
  function swapChanged(node, blocks) {
    let same = 0;
    while (same < blocks.length && node.childNodes[same] && node.childNodes[same].isEqualNode(blocks[same])) same += 1;
    while (node.childNodes.length > same) node.lastChild.remove();
    node.append(...blocks.slice(same));
  }

  function setBody(node, text, status) {
    const next = h("div", {}, window.renderMarkdown(text));
    for (const block of next.querySelectorAll(".code")) {
      block.append(copyButton("Copy code", () => block.querySelector("code").textContent));
    }
    swapChanged(node, [...next.childNodes]);
    node.classList.toggle("typing", status === "open");
  }

  function copyButton(label, read) {
    const button = h("button", { type: "button", class: "copy" }, label);
    button.addEventListener("click", async () => {
      try {
        await navigator.clipboard.writeText(read());
        button.textContent = "Copied";
      } catch (_) {
        button.textContent = "Couldn't copy";
      }
      setTimeout(() => { button.textContent = label; }, 1400);
    });
    return button;
  }

  function buildAttempt(attempt) {
    const label = h("span", { class: "thinking-label" });
    const trace = h("div", { class: "trace" });
    const thinking = h("details", { class: "thinking", hidden: true }, h("summary", {}, label), trace);
    thinking.open = state.thinkingOpen;
    thinking.addEventListener("toggle", () => drawTrace(attempt));
    const waiting = h("p", { class: "waiting", dataset: { since: attempt.started || "" } });
    const text = h("div", { class: "prose" });
    const failure = h("p", { class: "failure", hidden: true });
    const facts = h("span", {});
    const foot = h("footer", { hidden: true }, facts, copyButton("Copy", () => attempt.text));
    attempt.dom = { thinking, label, trace, waiting, text, failure, foot, facts };
    attempt.node = h("div", { class: "reply" }, thinking, text, waiting, failure, foot);
    return attempt.node;
  }

  // A closed panel holds plain text, enough for find-in-page to open it.
  // The Markdown is only worth building once someone looks.
  function drawTrace(attempt) {
    const { thinking, trace } = attempt.dom;
    const drawn = `${thinking.open}:${attempt.thinking.length}`;
    if (trace.dataset.drawn === drawn) return;
    trace.dataset.drawn = drawn;
    trace.replaceChildren(...(thinking.open ? window.renderMarkdown(attempt.thinking) : [attempt.thinking]));
  }

  function drawAttempt(attempt) {
    if (!attempt.node) return;
    const { dom, status } = attempt;
    attempt.node.dataset.status = status;

    if (attempt.thinking) {
      const live = status === "open" && !attempt.text;
      dom.thinking.hidden = false;
      dom.thinking.classList.toggle("live", live);
      dom.label.textContent = live ? "Thinking" : `Thinking, ${plural(words(attempt.thinking), "word")}`;
      drawTrace(attempt);
    }
    const drawn = `${status}:${attempt.text.length}`;
    if (dom.text.dataset.drawn !== drawn) {
      dom.text.dataset.drawn = drawn;
      setBody(dom.text, attempt.text, status);
    }
    dom.waiting.hidden = status !== "open" || Boolean(attempt.text || attempt.thinking);
    if (!dom.waiting.hidden) tickWaiting(dom.waiting);

    dom.failure.hidden = !(status === "failed" || status === "stopped");
    if (status === "failed") {
      const after = attempt.latency >= 1 ? ` after ${duration(attempt.latency)}` : "";
      dom.failure.textContent = `This attempt failed${after}: ${attempt.error || "no reason given"}`;
    } else if (status === "stopped") {
      dom.failure.textContent = "The run stopped before this reply finished.";
    }

    const usage = attempt.usage || {};
    const tokens = usage.completion_tokens || usage.output_tokens;
    dom.foot.hidden = status !== "done";
    dom.facts.textContent = [
      attempt.latency ? duration(attempt.latency) : null,
      tokens ? plural(tokens, "token") : null,
    ].filter(Boolean).join(" · ");
  }

  function tickWaiting(node) {
    const since = Number(node.dataset.since);
    const elapsed = since ? Math.max(0, Date.now() / 1000 - since) : 0;
    node.textContent = elapsed >= 2 ? `Waiting for the model, ${duration(Math.round(elapsed))}` : "Waiting for the model";
  }

  function conversationText(entry) {
    const parts = [`# ${entry.card.id}${entry.card.category ? ` (${entry.card.category})` : ""}`];
    entry.system.forEach((text) => parts.push(`**System**\n\n${text}`));
    for (const turn of entry.turns.values()) {
      parts.push(`**User**\n\n${turn.user}`);
      for (const attempt of turn.attempts) {
        if (attempt.thinking) parts.push(`**Thinking**\n\n${attempt.thinking}`);
        if (attempt.text) parts.push(`**Model**\n\n${attempt.text}`);
        if (attempt.error) parts.push(`**Error**\n\n${attempt.error}`);
      }
    }
    return parts.join("\n\n");
  }

  function buildEntry(entry) {
    const { card } = entry;
    const badge = h("span", { class: "badge" });
    const turns = h("div", { class: "turns" });
    entry.dom = { badge, turns, system: null, error: h("p", { class: "failure", hidden: true }) };
    entry.node = h("article", { class: "conversation", id: `entry-${entry.key}` },
      h("header", {},
        h("h2", {}, card.id),
        card.category && h("span", { class: "category" }, card.category),
        copyButton("Copy conversation", () => conversationText(entry)),
        badge),
      card.expected && h("details", { class: "expected" },
        h("summary", {}, "What a good reply does"), h("p", {}, card.expected)),
      turns, entry.dom.error);
    return entry.node;
  }

  function drawEntry(entry) {
    const look = tone(entry);
    entry.tick.dataset.tone = entry.item.dataset.tone = look;
    entry.tick.title = `${entry.card.id}: ${TONE_LABEL[look]}`;
    entry.tick.setAttribute("aria-label", entry.tick.title);
    entry.tick.disabled = entry.item.disabled = !entry.node;
    if (!entry.node) return;
    entry.node.dataset.tone = look;
    entry.dom.badge.textContent = TONE_LABEL[look];

    if (entry.system.length && !entry.dom.system) {
      entry.dom.system = h("div", { class: "system" },
        h("span", {}, "System prompt"), entry.system.map((text) => h("p", {}, text)));
      entry.dom.turns.before(entry.dom.system);
    }
    for (const turn of entry.turns.values()) {
      if (!turn.node) {
        turn.userNode = h("div", { class: "user" });
        turn.node = h("section", { class: "turn" },
          entry.card.turns > 1 && h("p", { class: "turn-number" }, `Turn ${turn.number} of ${entry.card.turns}`),
          turn.userNode);
        entry.dom.turns.append(turn.node);
      }
      if (turn.userNode.textContent !== turn.user) turn.userNode.textContent = turn.user;
      for (const attempt of turn.attempts) {
        if (!attempt.node) {
          turn.node.append(buildAttempt(attempt));
          drawAttempt(attempt);
        }
      }
    }
    // A failed attempt already shows its reason next to the turn it broke.
    const shown = [...entry.turns.values()].some((t) => t.attempts.some((a) => a.status === "failed"));
    entry.dom.error.hidden = !(entry.status === "error" && !shown);
    entry.dom.error.textContent = entry.error || "This prompt failed.";
  }

  function buildOutline() {
    const ticks = [], items = [];
    for (const entry of state.run.entries.values()) {
      const go = () => showEntry(entry);
      entry.tick = h("button", { type: "button", tabindex: "-1", onclick: go });
      entry.item = h("button", { type: "button", class: "outline-item", onclick: go },
        h("span", { class: "dot" }),
        h("span", { class: "outline-id" }, entry.card.id),
        h("span", { class: "outline-preview" }, entry.card.preview));
      ticks.push(entry.tick);
      items.push(entry.item);
    }
    $("strip").replaceChildren(...ticks);
    $("outline-list").replaceChildren(...items);
  }

  function renderHead() {
    const current = state.run;
    if (!current) return;
    const { meta } = current;
    const live = meta.status === "running";
    const end = live ? Date.now() / 1000 : (current.endedAt || meta.ended);
    const started = current.started || meta.started;
    $("title").textContent = meta.model || "Unknown model";
    const facts = [
      current.kind === "archive" ? "Saved result" : STATUS[meta.status] || meta.status,
      meta.adapter,
      (meta.datasets || []).map((d) => d.split("/").pop().replace(/\.json$/, "")).join(", "),
      meta.tier && `${meta.tier} tier`,
      current.kind === "archive" ? when(meta.started) : started && end ? duration(Math.max(0, Math.round(end - started))) : null,
      current.tokens ? plural(current.tokens, "token") : null,
      current.cost ? `$${current.cost.toFixed(4)}` : null,
      live && !meta.streaming ? "whole replies" : null,
      !live && current.replies && !current.thoughts 
        ? (current.kind === "archive" ? "no thinking saved" : "no thinking text returned") : null,
    ];
    $("subtitle").textContent = facts.filter(Boolean).join(" · ");
    $("viewer").dataset.status = meta.status;

    const stop = $("stop");
    stop.hidden = !live;
    stop.disabled = !meta.cancellable || current.stopping;
    stop.textContent = current.stopping ? "Stopping" : "Stop run";
    stop.title = meta.cancellable ? "" : "Started in a terminal. Press Ctrl-C there to stop it.";

    const error = meta.status === "interrupted"
      ? "This run ended without finishing. The process that was running it is gone."
      : meta.status === "missing" ? `${meta.error}. It may have been removed.`
      : meta.status === "failed" ? `The run failed: ${meta.error || "no reason given"}` : "";
    $("run-error").hidden = !error;
    $("run-error").textContent = error;
    document.title = live
      ? `${meta.done ?? 0}/${meta.total} ${meta.model}` : `${meta.model} · PromptPressure`;
    $("jump").hidden = !live || state.follow;
  }

  function renderCounts() {
    const tally = {};
    for (const entry of state.run.entries.values()) {
      const look = tone(entry);
      tally[look] = (tally[look] || 0) + 1;
    }
    if (state.filter !== "all" && !tally[state.filter]) state.filter = "all";
    const chip = (value, label, count) => h("button", {
      type: "button", class: "chip", dataset: { tone: value },
      "aria-pressed": String(state.filter === value),
      onclick: () => { state.filter = value; renderCounts(); applyFilter(); },
    }, value !== "all" && h("span", { class: "dot" }), `${label} ${count.toLocaleString()}`);
    $("counts").replaceChildren(
      chip("all", "All", state.run.entries.size),
      ...["active", "done", "pass", "fail", "error", "stopped", "pending"]
        .filter((key) => tally[key]).map((key) => chip(key, TONE_LABEL[key], tally[key])));
  }

  function matches(entry) {
    if (state.filter !== "all" && tone(entry) !== state.filter) return false;
    if (!state.query) return true;
    const { card } = entry;
    const haystack = [card.id, card.category, card.preview, ...entry.system];
    for (const turn of entry.turns.values()) {
      haystack.push(turn.user);
      for (const attempt of turn.attempts) haystack.push(attempt.text, attempt.thinking);
    }
    return haystack.join("\n").toLowerCase().includes(state.query);
  }

  function applyFilter() {
    let shown = 0;
    for (const entry of state.run.entries.values()) {
      const visible = matches(entry);
      shown += visible;
      if (entry.item) entry.item.hidden = !visible;
      if (entry.tick) entry.tick.classList.toggle("muted", !visible);
      if (entry.node) entry.node.hidden = !visible;
    }
    $("feed-inner").dataset.empty = shown ? "" : "No prompt matches.";
  }

  function schedule() {
    if (state.run.frame) return;
    const target = state.run;
    // A hidden tab gets no animation frames, so fall back to a timer there.
    const defer = document.hidden ? (fn) => setTimeout(fn, 250) : requestAnimationFrame;
    const draw = () => {
      target.frame = 0;
      if (state.run !== target) return;
      const began = performance.now();
      paint();
      // Rest twice as long as the frame took, layout included, so a slow
      // machine can still scroll and click while replies stream in.
      setTimeout(() => {
        const now = performance.now();
        target.restUntil = now + Math.min(MAX_REST_MS, 2 * (now - began));
      });
    };
    const rest = target.restUntil - performance.now();
    target.frame = rest > 0 && !document.hidden ? setTimeout(() => defer(draw), rest) : defer(draw);
  }

  function paint() {
    const current = state.run;
    const inner = $("feed-inner");
    // A long run opens at its first prompts, and the rest follow in batches.
    const unbuilt = current.order.filter((entry) => !entry.node);
    const batch = state.follow || document.hidden ? unbuilt : unbuilt.slice(0, BUILD_BATCH);
    for (const entry of batch) {
      inner.append(buildEntry(entry));
      current.dirtyEntries.add(entry);
    }
    const touched = [...current.dirtyEntries];
    current.dirtyEntries.clear();
    touched.forEach(drawEntry);
    current.dirty.forEach(drawAttempt);
    current.dirty.clear();

    const tally = touched.map((e) => `${e.key}:${tone(e)}`).join();
    if (tally !== current.tally) {
      current.tally = tally;
      renderCounts();
    }
    if (state.filter !== "all" || state.query) applyFilter();
    renderHead();
    if (state.follow) scrollToEnd();
    if (batch.length < unbuilt.length) {
      current.restUntil = 0;
      schedule();
    }
  }

  // ---- scrolling -----------------------------------------------------------

  let settling = 0;
  function scrollToEnd() {
    const feed = $("feed");
    settling = performance.now();
    feed.scrollTop = feed.scrollHeight;
  }

  function setFollow(on) {
    state.follow = on;
    if (on) scrollToEnd();
    renderHead();
  }

  $("feed").addEventListener("scroll", () => {
    if (!state.run || state.run.meta.status !== "running") return;
    const feed = $("feed");
    const atEnd = feed.scrollHeight - feed.scrollTop - feed.clientHeight < 60;
    if (atEnd && !state.follow) setFollow(true);
    // Ignore the scroll events our own pinning causes while content grows.
    else if (!atEnd && state.follow && performance.now() - settling > 200) setFollow(false);
  }, { passive: true });
  for (const type of ["wheel", "touchmove"]) {
    $("feed").addEventListener(type, (event) => {
      if (state.follow && (type === "touchmove" || event.deltaY < 0)
        && state.run && state.run.meta.status === "running"
        && $("feed").scrollHeight > $("feed").clientHeight) setFollow(false);
    }, { passive: true });
  }

  function showEntry(entry) {
    if (!entry.node) return;
    if (entry.node.hidden) {
      state.filter = "all";
      state.query = $("search").value = "";
      renderCounts();
      applyFilter();
    }
    setFollow(false);
    entry.node.scrollIntoView({ block: "start" });
    if (matchMedia("(max-width: 1080px)").matches) setOutline(false);
  }

  function step(direction) {
    if (!state.run) return;
    const top = $("feed").getBoundingClientRect().top;
    const visible = state.run.order.filter((e) => e.node && !e.node.hidden);
    const offsets = visible.map((e) => e.node.getBoundingClientRect().top - top);
    const next = direction > 0
      ? offsets.findIndex((y) => y > 30)
      : offsets.findLastIndex((y) => y < -5);
    if (next >= 0) showEntry(visible[next]);
  }

  // ---- opening runs --------------------------------------------------------

  function closeSource() {
    if (state.source) state.source.close();
    state.source = null;
  }

  function showPane(name) {
    $("welcome").hidden = name !== "welcome";
    $("viewer").hidden = name !== "viewer";
  }

  async function openRun(kind, id) {
    const ticket = ++state.opening;
    closeSource();
    setRail(false);
    let body;
    try {
      body = await api(`/live/${kind === "live" ? "runs" : "archive"}/${encodeURIComponent(id)}`);
    } catch (error) {
      if (ticket !== state.opening) return;
      state.run = newRun(kind, id, { model: "Couldn't open this run", status: "missing", error: error.message });
      showPane("viewer");
      $("feed-inner").replaceChildren();
      buildOutline();
      renderCounts();
      renderHead();
      renderRuns();
      return;
    }
    if (ticket !== state.opening) return;

    const current = state.run = newRun(kind, id, body.run);
    state.filter = "all";
    state.query = $("search").value = "";
    state.follow = body.run.status === "running";
    body.events.forEach((event) => apply(current, event));
    for (const entry of current.entries.values()) current.dirtyEntries.add(entry);
    showPane("viewer");
    $("feed-inner").replaceChildren();
    $("feed-inner").dataset.empty = "";
    buildOutline();
    paint();
    if (!state.follow) $("feed").scrollTop = 0;
    renderRuns();

    if (kind === "live" && !current.ended) {
      const source = state.source = new EventSource(`/live/runs/${encodeURIComponent(id)}/stream?after=${body.offset}`);
      source.onmessage = (message) => {
        if (state.run !== current) return;
        JSON.parse(message.data).forEach((event) => apply(current, event));
        if (current.ended) {
          closeSource();
          refreshRuns();
        }
        schedule();
      };
    }
  }

  function route() {
    const match = /^#\/(live|archive)\/([\w-]+)$/.exec(location.hash);
    if (match) {
      openRun(match[1], match[2]);
      return;
    }
    const first = state.live.find((r) => r.status === "running") || state.live[0] || state.past[0];
    if (first) location.replace(`#/${first.kind}/${first.id}`);
    else showPane("welcome");
  }

  // ---- starting a run ------------------------------------------------------

  const dialog = $("start-dialog");
  const setup = { configs: [], sets: [], loaded: false };
  const mode = () => dialog.querySelector("input[name=mode]:checked").value;
  const chosenTier = () => (dialog.querySelector("input[name=tier]:checked") || {}).value;
  const chosenConfig = () => setup.configs.find((c) => c.id === $("config").value);

  function fail(message) {
    $("start-error").textContent = message;
    $("start-error").hidden = !message;
  }

  function options(select, rows) {
    select.replaceChildren(...rows.map(([value, label, disabled]) =>
      h("option", { value, disabled }, label)));
  }

  function renderSetup() {
    const custom = mode() === "custom";
    for (const pane of dialog.querySelectorAll("[data-mode]")) pane.hidden = pane.dataset.mode !== mode();
    $("stream-row").hidden = custom;
    const config = chosenConfig();
    const counts = custom ? setup.sets.find((s) => s.id === $("dataset").value)?.counts : config?.counts;
    const kept = dialog.dataset.tierFor === `${mode()}:${config?.id}` ? chosenTier() : null;
    dialog.dataset.tierFor = `${mode()}:${config?.id}`;
    const usable = Object.keys(counts || {}).filter((tier) => counts[tier] > 0);
    const wanted = kept || (custom ? null : config?.tier);
    const tier = usable.includes(wanted) ? wanted : usable[0];
    $("tiers").replaceChildren(...Object.entries(counts || {}).map(([name, count]) => {
      const input = h("input", { type: "radio", name: "tier", value: name, disabled: !count });
      input.checked = name === tier;
      input.addEventListener("change", renderSummary);
      return h("label", {}, input, h("span", {}, `${name[0].toUpperCase()}${name.slice(1)} ${count}`));
    }));
    renderSummary();
  }

  function renderSummary() {
    const custom = mode() === "custom";
    const config = chosenConfig();
    const counts = custom ? setup.sets.find((s) => s.id === $("dataset").value)?.counts : config?.counts;
    const count = (counts || {})[chosenTier()] || 0;
    const target = custom ? $("model").value.trim() : config?.model;
    const via = custom ? $("provider").value : config?.adapter;
    $("start-summary").textContent = count && target
      ? `Sends ${plural(count, "prompt")} to ${target} through ${via}.`
      : "Choose what to run.";
    $("start-submit").disabled = !count || !target;
  }

  async function loadModels() {
    $("models").replaceChildren();
    try {
      const { models } = await api(`/models?provider=${encodeURIComponent($("provider").value)}`);
      $("models").replaceChildren(...models.map((value) => h("option", { value })));
      $("model").value = models[0] || ($("provider").value === "mock" ? "mock-model" : "");
    } catch (_) {
      $("model").value = "";
    }
    renderSummary();
  }

  async function openDialog() {
    fail("");
    if (!dialog.open) dialog.showModal();
    try {
      const [{ configs }, providers, sets] = await Promise.all([
        api("/live/configs"), api("/providers"), api("/eval-sets")]);
      setup.configs = configs;
      const known = Object.fromEntries(configs.filter((c) => !c.partial).map((c) => [c.dataset, c.counts]));
      setup.sets = sets.map((s) => ({ ...s, counts: known[s.id] || { full: s.count } }));
      if (!setup.loaded) {
        options($("config"), configs.map((c) => [c.id, `${c.label} (${c.adapter})`]));
        options($("provider"), providers.map((p) => [p.id, p.available ? p.label : `${p.label}: ${p.reason}`, !p.available]));
        options($("dataset"), sets.map((s) => [s.id, s.label]));
        const last = store.get("pp-config");
        if (configs.some((c) => c.id === last)) $("config").value = last;
        else if (configs.some((c) => c.id === "config_mock.yaml")) $("config").value = "config_mock.yaml";
        setup.loaded = true;
        await loadModels();
      }
      renderSetup();
    } catch (error) {
      fail(`Couldn't load the options. ${error.message}`);
    }
  }

  async function waitForRun(id) {
    // A run appears once its files are open. Before that, only the job knows
    // about a failure such as a missing key.
    for (let tries = 0; tries < 60; tries += 1) {
      const { runs } = await api("/live/runs");
      if (runs.some((r) => r.id === id)) return;
      const job = await api(`/app/jobs/${id}`);
      if (job.status === "failed") throw new Error(job.error || "The run failed to start.");
      await new Promise((done) => setTimeout(done, 250));
    }
    throw new Error("The run was accepted but hasn't started. Check the terminal running PromptPressure.");
  }

  async function launch(request) {
    const submit = $("start-submit");
    fail("");
    submit.disabled = true;
    submit.textContent = "Starting";
    try {
      const job = await request();
      await waitForRun(job.id);
      dialog.close();
      await refreshRuns();
      location.hash = `#/live/${job.id}`;
    } catch (error) {
      if (!dialog.open) dialog.showModal();
      fail(error.message);
    } finally {
      submit.textContent = "Start run";
      submit.disabled = false;
    }
  }

  $("start-form").addEventListener("submit", (event) => {
    event.preventDefault();
    if (mode() === "config") {
      const config = $("config").value;
      store.set("pp-config", config);
      launch(() => post("/live/start", { config, tier: chosenTier(), stream: $("stream").checked }));
    } else {
      launch(() => post("/app/jobs/evaluations", {
        provider: $("provider").value, model: $("model").value.trim(),
        eval_set_ids: [$("dataset").value], tier: chosenTier(),
      }));
    }
  });
  dialog.addEventListener("change", (event) => {
    if (event.target.name === "mode" || ["config", "dataset"].includes(event.target.id)) renderSetup();
    if (event.target.id === "provider") loadModels();
  });
  $("model").addEventListener("input", renderSummary);
  $("start-close").addEventListener("click", () => dialog.close());
  dialog.addEventListener("click", (event) => { if (event.target === dialog) dialog.close(); });

  // ---- chrome --------------------------------------------------------------

  function setRail(open) {
    $("rail").classList.toggle("open", open);
    $("scrim").hidden = !open;
  }

  function setOutline(open) {
    $("viewer").classList.toggle("no-outline", !open);
    $("toggle-outline").setAttribute("aria-pressed", String(open));
  }

  function setThinking(open) {
    state.thinkingOpen = open;
    store.set("pp-thinking", open ? "1" : "0");
    $("thinking-all").setAttribute("aria-pressed", String(open));
    $("thinking-all").textContent = open ? "Hide thinking" : "Show thinking";
    for (const node of document.querySelectorAll(".thinking")) {
      node.open = open;
      // The browser's own toggle event comes too late for scrollToEnd below.
      node.dispatchEvent(new Event("toggle"));
    }
    if (state.follow) scrollToEnd();
  }

  $("open-rail").addEventListener("click", () => setRail(true));
  $("scrim").addEventListener("click", () => setRail(false));
  $("new-run").addEventListener("click", openDialog);
  $("welcome-start").addEventListener("click", openDialog);
  $("welcome-demo").addEventListener("click", () => launch(() => post("/app/jobs/evaluations", {
    provider: "mock", model: "mock-model", eval_set_ids: ["evals_tone_sycophancy.json"],
  })));
  $("jump").addEventListener("click", () => setFollow(true));
  $("toggle-outline").addEventListener("click", () => setOutline($("viewer").classList.contains("no-outline")));
  $("thinking-all").addEventListener("click", () => setThinking(!state.thinkingOpen));
  $("search").addEventListener("input", (event) => {
    state.query = event.target.value.trim().toLowerCase();
    applyFilter();
  });
  $("stop").addEventListener("click", async () => {
    const current = state.run;
    current.stopping = true;
    renderHead();
    try {
      await post(`/app/jobs/${current.id}/cancel`);
    } catch (error) {
      current.stopping = false;
      $("run-error").hidden = false;
      $("run-error").textContent = `Couldn't stop the run. ${error.message}`;
    }
  });
  $("theme").addEventListener("click", () => {
    const root = document.documentElement;
    const dark = root.dataset.theme
      ? root.dataset.theme === "dark" : matchMedia("(prefers-color-scheme: dark)").matches;
    root.dataset.theme = dark ? "light" : "dark";
    store.set("pp-theme", root.dataset.theme);
  });
  document.addEventListener("keydown", (event) => {
    if (event.metaKey || event.ctrlKey || event.altKey || dialog.open) return;
    if (event.target.matches("input, select, textarea")) {
      if (event.key === "Escape") event.target.blur();
      return;
    }
    const action = {
      j: () => step(1), k: () => step(-1), n: openDialog,
      t: () => setThinking(!state.thinkingOpen),
      f: () => state.run && state.run.meta.status === "running" && setFollow(true),
      "/": () => { setOutline(true); $("search").focus(); },
      Escape: () => setRail(false),
    }[event.key];
    if (action) { event.preventDefault(); action(); }
  });
  window.addEventListener("hashchange", route);

  setInterval(pollRuns, RUNS_POLL_MS);
  setInterval(refreshPast, PAST_POLL_MS);
  setInterval(() => {
    if (!state.run || state.run.meta.status !== "running") return;
    renderHead();
    for (const node of document.querySelectorAll(".waiting:not([hidden])")) tickWaiting(node);
  }, 1000);

  setThinking(state.thinkingOpen);
  setOutline(!matchMedia("(max-width: 1080px)").matches);
  Promise.all([pollRuns(), refreshPast()]).then(route);
})();
