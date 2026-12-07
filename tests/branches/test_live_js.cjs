"use strict";
// Runs the real branch_live.js against a small DOM stub (issue #25).
const test = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");

function run(replies) {
  const elements = [];
  const timers = [];
  class Element {
    constructor(tag) { this.tagName = tag; this.children = []; this.textContent = ""; this.className = ""; this.title = ""; elements.push(this); }
    append(...items) { this.children.push(...items); }
    replaceChildren(...items) { this.children = items; }
  }
  for (const id of ["collection-now", "collection-now-text", "collection-progress", "collection-feed"]) {
    const e = new Element("div"); e.id = id;
  }
  const document = {
    getElementById: id => elements.find(e => e.id === id) || null,
    createElement: tag => new Element(tag),
  };
  let calls = 0;
  const context = {
    document, Date, Math, Number, String, Object, Error,
    setInterval: (fn, ms) => timers.push({fn, ms}),
    fetch: async url => { assert.equal(url, "/api/collection/live"); const r = replies[Math.min(calls++, replies.length - 1)]; return {ok: true, json: async () => r}; },
  };
  vm.createContext(context);
  vm.runInContext(fs.readFileSync(path.join(__dirname, "..", "..", "branch_live.js"), "utf8"), context);
  const tick = () => new Promise(resolve => setImmediate(resolve));
  return {document, timers, tick};
}

const now = Date.now() / 1000;
const feedRow = (turn, end, extra = {}) => ({
  turn, pid: 7, end, start: end - 30, duration: 30.04, phase: "saved", outcome: "saved",
  text: "рядов 4 · точек 216", kind: "сравнение", query: "a, b", series: 4, points: 216, related: 0, new_nodes: 0, wait: null, ...extra});
const reply = {
  updated: now,
  now: {state: "turn", turn: 12, since: now - 40, query: "fidget spinner", phase: "ряд Trends", pause: null, maintenance: false},
  feed: [feedRow(11, now - 41), feedRow(10, now - 80, {outcome: "gateway_pause", phase: "no_route", text: "ожидание шлюза: шлюз недоступен", wait: 10, kind: null, query: null}),
    feedRow(9, now - 100, {outcome: "deferred", phase: "deferred", text: "отложено до 12:34 · шлюз не выполнил запрос (attempts_exhausted)", kind: null, query: null})],
  progress: {total: 1000, processed: 250, done: 240, failed: 10, left: 750, share: 0.25, rate_hour: 100, new_hour: 300, eta_seconds: 27000, growing: true},
};

test("renders now line, progress and feed rows", async () => {
  const {document, timers, tick} = run([reply]);
  await tick();
  assert.deepEqual(timers.map(t => t.ms).sort(), [1000, 5000]);
  assert.equal(document.getElementById("collection-now").className, "now turn");
  const text = document.getElementById("collection-now-text").textContent;
  assert.match(text, /^ход 12 идёт 40 с/);
  assert.match(text, /fidget spinner · ряд Trends/);
  const progress = document.getElementById("collection-progress").children;
  assert.equal(progress.length, 5);
  assert.equal(progress[3].children[0].textContent, "≈ 8 ч");
  assert.equal(progress[4].className, "bad");
  const rows = document.getElementById("collection-feed").children;
  assert.equal(rows.length, 3);
  assert.equal(rows[0].children[1].textContent, "11");
  assert.equal(rows[0].children[2].textContent, "сравнение: a, b");
  assert.equal(rows[1].className, "feed-gateway_pause");
  assert.equal(rows[1].children[2].textContent, "—");
  assert.equal(rows[1].children[3].textContent, "ожидание шлюза: шлюз недоступен · ожидание 10 с");
  // A 502: the task waits until the time shown; amber like the gateway's waits, not red (ADR-0010).
  assert.equal(rows[2].className, "feed-deferred");
  assert.equal(rows[2].children[3].textContent, "отложено до 12:34 · шлюз не выполнил запрос (attempts_exhausted)");
});

test("marks turns that arrive after the first refresh as fresh", async () => {
  const second = {...reply, feed: [feedRow(12, now - 1), ...reply.feed]};
  const {document, timers, tick} = run([reply, second]);
  await tick();
  timers.find(t => t.ms === 5000).fn();
  await tick();
  const rows = document.getElementById("collection-feed").children;
  assert.equal(rows.length, 4);
  assert.equal(rows[0].className, "feed-saved fresh");
  assert.equal(rows[1].className, "feed-saved");
});

test("two worker slots: one now line per slot and the slot in the feed", async () => {
  const slots = [
    {...reply.now, slot: 0},
    {slot: 1, state: "waiting", phase: "ожидание 30 с: queue idle", next_at: now + 30, pause: {until: now + 60, reason: "шлюз занят"}, maintenance: false},
  ];
  const {document, tick} = run([{...reply, now: slots[0], slots, feed: [feedRow(11, now - 41, {slot: 1})]}]);
  await tick();
  assert.equal(document.getElementById("collection-now").className, "now slots");
  const lines = document.getElementById("collection-now-text").children;
  assert.equal(lines[0], "1 из 2 слотов в ходе");
  assert.match(lines[1].textContent, /^слот 0: ход 12 идёт/);
  assert.equal(lines[2].className, "slot waiting");
  assert.match(lines[2].textContent, /^слот 1: ожидание 30 с: queue idle · следующий ход ≈ .* · пауза шлюза до .* \(шлюз занят\)$/);
  const row = document.getElementById("collection-feed").children[0];
  assert.equal(row.children[1].textContent, "слот 1 · 11");
});
