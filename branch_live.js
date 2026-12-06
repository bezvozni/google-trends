"use strict";
// Живая часть «Состояния сбора»: GET /api/collection/live раз в 5 с, только чтение (issues #25, #33).
// При нескольких слотах работников «Сейчас» — строка на слот, в ленте у хода указан слот.
(() => {
  const $ = id => document.getElementById(id);
  const number = value => value === null || value === undefined ? "нет" : value.toLocaleString("ru-RU");
  const clock = value => value ? new Date(value * 1000).toLocaleTimeString("ru-RU") : "нет";
  const seconds = value => value < 90 ? Math.round(value) + " с" : value < 5400 ? Math.round(value / 60) + " мин" :
    value < 172800 ? Math.round(value / 3600) + " ч" : Math.round(value / 86400) + " сут";
  let last = null, received = 0, newest = null;

  function cell(row, text, title) {
    const td = document.createElement("td");
    td.textContent = text;
    if (title) td.title = title;
    row.append(td);
  }
  function metric(label, value, hint) {
    const span = document.createElement("span");
    const strong = document.createElement("b");
    strong.textContent = value;
    span.append(strong, " " + label);
    if (hint) span.title = hint;
    return span;
  }

  const several = () => last && Array.isArray(last.slots) && last.slots.length > 1;

  // «Сейчас» перерисовывается каждую секунду по последнему ответу и ходу часов.
  function renderNow() {
    if (!last) return;
    const at = last.updated + (Date.now() - received) / 1000;
    if (!several()) {
      $("collection-now").className = "now " + last.now.state;
      $("collection-now-text").textContent = nowText(last.now, at);
      return;
    }
    const lines = last.slots.map(n => {
      const div = document.createElement("div");
      div.className = "slot " + n.state;
      div.textContent = "слот " + n.slot + ": " + nowText(n, at);
      return div;
    });
    const working = last.slots.filter(n => n.state === "turn").length;
    $("collection-now").className = "now slots";
    $("collection-now-text").replaceChildren(working + " из " + last.slots.length + " слотов в ходе", ...lines);
  }

  function nowText(n, at) {
    const parts = [];
    if (n.state === "turn") {
      parts.push((n.turn ? "ход " + n.turn : "ход") + " идёт " + seconds(Math.max(0, at - n.since)) + " (с " + clock(n.since) + ")");
      if (n.query) parts.push(n.query);
      parts.push(n.phase);
      parts.push("следующий ход — после текущего");
    } else if (n.state === "waiting") {
      parts.push(n.phase);
      parts.push("следующий ход ≈ " + clock(n.next_at) + (n.next_at > at ? " (через " + seconds(n.next_at - at) + ")" : ""));
    } else {
      parts.push(n.phase || "состояние неизвестно");
      if (n.since) parts.push("с " + clock(n.since));
    }
    if (n.pause) parts.push("пауза шлюза до " + clock(n.pause.until) + " (" + n.pause.reason + ")");
    if (n.maintenance) parts.push("пауза обслуживания");
    return parts.join(" · ");
  }

  function renderProgress(p) {
    const share = p.share === null ? "" : " (" + (p.share * 100).toLocaleString("ru-RU", {maximumFractionDigits: 1}) + "%)";
    const items = [
      metric("обработано из " + number(p.total) + share, number(p.processed), `done: ${number(p.done)}; failed: ${number(p.failed)}; осталось: ${number(p.left)}`),
      metric("обработано за час", number(p.rate_hour), "запросы, перешедшие в done или failed за последний час"),
      metric("новых узлов за час", number(p.new_hour)),
      metric("до конца очереди", p.eta_seconds === null ? "нет оценки" : "≈ " + seconds(p.eta_seconds), "оставшиеся запросы ÷ скорость за час, без учёта новых узлов"),
    ];
    if (p.growing) {
      const warn = document.createElement("span");
      warn.className = "bad";
      warn.textContent = "очередь растёт быстрее, чем обрабатывается";
      items.push(warn);
    }
    $("collection-progress").replaceChildren(...items);
  }

  function renderFeed(feed) {
    const body = $("collection-feed");
    const rows = feed.map(f => {
      const tr = document.createElement("tr");
      tr.className = "feed-" + f.outcome + (newest !== null && f.end > newest ? " fresh" : "");
      cell(tr, clock(f.end), "ход начат " + clock(f.start));
      if (several()) cell(tr, "слот " + f.slot + " · " + f.turn, "процесс " + f.pid);
      else cell(tr, String(f.turn), "процесс " + f.pid);
      cell(tr, f.query ? (f.kind ? f.kind + ": " : "") + f.query : "—");
      cell(tr, f.text + (f.wait ? " · ожидание " + f.wait + " с" : ""));
      cell(tr, f.duration.toLocaleString("ru-RU", {maximumFractionDigits: 1}) + " с");
      return tr;
    });
    if (!rows.length) {
      const tr = document.createElement("tr");
      cell(tr, "Журнал работника пуст или недоступен");
      tr.children[0].colSpan = 5;
      rows.push(tr);
    }
    body.replaceChildren(...rows);
    if (feed.length) newest = Math.max(newest || 0, feed[0].end);
  }

  async function live() {
    const response = await fetch("/api/collection/live");
    const value = await response.json();
    if (!response.ok) throw Error(value.error || "Ошибка сервера");
    last = value;
    received = Date.now();
    renderNow();
    renderProgress(value.progress);
    renderFeed(value.feed);
  }
  function refresh() {
    live().catch(e => {
      $("collection-now").className = "now";
      $("collection-now-text").textContent = "Живая лента недоступна: " + e.message;
    });
  }
  refresh();
  setInterval(refresh, 5000);
  setInterval(renderNow, 1000);
})();
