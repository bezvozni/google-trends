"use strict";
// Runs the real branch_collection.js against a small DOM stub (issue #16).
const test = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");

function run(reply) {
  const elements = [];
  class Element {
    constructor(tag) { this.tagName = tag; this.children = []; this.textContent = ""; this.className = ""; this.attrs = {}; elements.push(this); }
    append(...items) { this.children.push(...items); }
    replaceChildren(...items) { this.children = items; }
    setAttribute(k, v) { this.attrs[k] = v; }
  }
  for (const id of ["collection-light", "collection-verdict", "collection-metrics", "collection-chart", "collection-checks"]) {
    const e = new Element("div"); e.id = id;
  }
  const document = {
    getElementById: id => elements.find(e => e.id === id) || null,
    createElement: tag => new Element(tag),
    createElementNS: (_, tag) => new Element(tag),
  };
  const context = {
    document, Date, Math, Number, String, Object, Error,
    setInterval: () => 0,
    fetch: async () => ({ok: true, json: async () => reply}),
  };
  vm.createContext(context);
  vm.runInContext(fs.readFileSync(path.join(__dirname, "..", "..", "branch_collection.js"), "utf8"), context);
  return new Promise(resolve => setImmediate(() => resolve(document)));
}

const reply = {
  updated: 1800001800, verdict: {level: "yellow", code: "gateway_pause", text: "Пауза шлюза до 12:34 (Google ограничил частоту, шлюз ждёт)"},
  series: {hour: 3, day: 40, last: 1800001500}, nodes: {hour: 7, day: 90, last: 1800001000},
  queue: {pending: 5, ready: 2, running: 1, failed: 0, discovery_pending: 3, related_pending: 4},
  pause: {active: true, until: 1800002040, reason: "Google ограничил частоту, шлюз ждёт", code: "rate limited"},
  worker: {pid: 1, seen: 1800001700, alive: true, maintenance: false},
  attempts: {hour: 4, failed: 1, share: 0.25, no_route: 0, deferred: 1},
  hourly: {start: 1799917200, series: Array.from({length: 24}, (_, i) => i), nodes: Array(24).fill(2)},
  checks: {series_without_points: 0, values_out_of_range: 2, stuck_running: 0},
};

test("renders verdict, metrics, 24-hour chart and checks", async () => {
  const document = await run(reply);
  assert.equal(document.getElementById("collection-light").className, "light yellow");
  assert.equal(document.getElementById("collection-verdict").textContent, reply.verdict.text);
  const metrics = document.getElementById("collection-metrics").children;
  assert.equal(metrics.length, 8);
  assert.equal(metrics[5].children[0].textContent, "25%");
  const bars = document.getElementById("collection-chart").children.filter(n => n.tagName === "rect");
  assert.equal(bars.length, 48);
  assert.equal(bars.filter(b => b.attrs.class === "bar-series").length, 24);
  const bad = document.getElementById("collection-checks").children.filter(n => n.className === "bad");
  assert.equal(bad.length, 1);
  assert.match(bad[0].textContent, /вне 0–100.*2/);
});

test("two worker slots: a slot metric and per-slot failed share", async () => {
  const slot = (n, seen, failed, hour, pause = null) => ({slot: n, pid: 7 + n, seen, alive: true, silent: 1,
    attempts: {hour, failed, share: hour ? failed / hour : null, no_route: 0}, pause});
  const document = await run({...reply, attempts: {...reply.attempts, source: "turn"},
    slots: [slot(0, 1800001700, 1, 4), slot(1, 1800000000, 0, 0, {until: 1800002040, reason: "шлюз занят"})]});
  const metrics = document.getElementById("collection-metrics").children;
  assert.equal(metrics.length, 9);
  assert.match(metrics[5].title, /по ходам работников.*слот 0: 25% \(1 из 4\); слот 1: нет попыток \(0 из 0\), пауза до/);
  assert.equal(metrics[8].children[0].textContent, "1 из 2");
});

test("pages kept for the gateway: a counter, red only when one came in the last hour", async () => {
  const quiet = await run({...reply, cases: {hour: 0, day: 2, last: 1800000000, problem: "http_404", path: "data/queue/gateway-cases.jsonl"}});
  let metrics = quiet.getElementById("collection-metrics").children;
  assert.equal(metrics.length, 9);
  assert.equal(metrics[8].children[0].textContent, "2");
  assert.match(metrics[8].title, /за час: 0; последний: .*\(http_404\); файл data\/queue\/gateway-cases.jsonl/);
  assert.notEqual(metrics[8].className, "bad");
  assert.match(metrics[5].title, /отложено после отказа шлюза \(502\): 1/);
  const fresh = await run({...reply, cases: {hour: 1, day: 1, last: 1800001700, problem: "invalid_json", path: null}});
  metrics = fresh.getElementById("collection-metrics").children;
  assert.equal(metrics[8].className, "bad");
});
