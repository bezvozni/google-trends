"use strict";
// «Состояние сбора»: GET /api/collection, read-only (issues #16, #33).
(() => {
  const $ = id => document.getElementById(id);
  const ns = "http://www.w3.org/2000/svg";
  const number = value => value === null || value === undefined ? "нет" : value.toLocaleString("ru-RU");
  const clock = value => value ? new Date(value * 1000).toLocaleString("ru-RU") : "нет";
  function svg(tag, attrs, text) {
    const n = document.createElementNS(ns, tag);
    for (const [k, v] of Object.entries(attrs)) n.setAttribute(k, v);
    if (text !== undefined) n.textContent = text;
    return n;
  }
  function metric(label, value, hint) {
    const span = document.createElement("span");
    const strong = document.createElement("b");
    strong.textContent = value;
    span.append(strong, " " + label);
    if (hint) span.title = hint;
    return span;
  }
  function chart(hourly) {
    const box = $("collection-chart");
    box.replaceChildren();
    const top = Math.max(1, ...hourly.series, ...hourly.nodes);
    const width = 760 / 24, base = 100;
    box.append(svg("text", {x: 0, y: 10}, number(top)), svg("text", {x: 0, y: base}, "0"));
    hourly.series.forEach((value, i) => {
      const x = 36 + i * width;
      const hour = new Date((hourly.start + i * 3600) * 1000).getHours();
      for (const [kind, v, dx] of [["series", value, 1], ["nodes", hourly.nodes[i], width / 2]]) {
        const h = Math.round(v / top * 88);
        const bar = svg("rect", {class: "bar-" + kind, x: x + dx, y: base - h, width: width / 2 - 2, height: h});
        bar.append(svg("title", {}, `${String(hour).padStart(2, "0")}:00 — ${kind === "series" ? "рядов" : "новых узлов"}: ${number(v)}`));
        box.append(bar);
      }
      if (i % 3 === 0) box.append(svg("text", {x: x + 2, y: 115}, String(hour).padStart(2, "0") + ":00"));
    });
  }
  async function collection() {
    const response = await fetch("/api/collection");
    const h = await response.json();
    if (!response.ok) throw Error(h.error || "Ошибка сервера");
    $("collection-light").className = "light " + h.verdict.level;
    $("collection-verdict").textContent = h.verdict.text;
    const a = h.attempts;
    const slots = Array.isArray(h.slots) && h.slots.length > 1 ? h.slots : [];
    const share = x => x.share === null ? "нет попыток" : Math.round(x.share * 100) + "%";
    const perSlot = slots.map(s => `слот ${s.slot}: ${share(s.attempts)} (${s.attempts.failed} из ${s.attempts.hour})` +
      (s.pause ? `, пауза до ${clock(s.pause.until)} (${s.pause.reason})` : "")).join("; ");
    $("collection-metrics").replaceChildren(
      metric("рядов за час", number(h.series.hour)),
      metric("рядов за сутки", number(h.series.day)),
      metric("новых узлов за час", number(h.nodes.hour)),
      metric("новых узлов за сутки", number(h.nodes.day)),
      metric("в очереди (pending)", number(h.queue.pending), `готовы сейчас: ${number(h.queue.ready)}; подсказки: ${number(h.queue.discovery_pending)}; связанные: ${number(h.queue.related_pending)}`),
      metric("неудачных попыток за час", share(a), `${a.failed} из ${a.hour} ${a.source === "turn" ? "по ходам работников" : "по журналу работника"}` +
        `; из них отложено после отказа шлюза (502): ${a.deferred || 0}; ожиданий шлюза: ${a.no_route}` + (perSlot ? "; " + perSlot : "")),
      metric("пауза шлюза", h.pause.active ? "до " + clock(h.pause.until) + " · " + (h.pause.reason || "") : "нет"),
      metric("последний ряд", clock(h.series.last)));
    const cases = h.cases;
    if (cases) {
      const item = metric("случаев для шлюза за сутки", number(cases.day),
        `за час: ${number(cases.hour)}; последний: ${clock(cases.last)}` + (cases.problem ? ` (${cases.problem})` : "") +
        (cases.path ? `; файл ${cases.path}` : ""));
      if (cases.hour) item.className = "bad";
      $("collection-metrics").append(item);
    }
    if (slots.length) {
      const up = slots.filter(s => s.alive !== false && s.seen !== null && h.updated - s.seen <= 1260).length;
      $("collection-metrics").append(metric("слотов отвечают", up + " из " + slots.length, perSlot));
    }
    chart(h.hourly);
    const c = h.checks;
    $("collection-checks").replaceChildren();
    for (const [label, value] of [["ряды без точек за сутки", c.series_without_points], ["значения вне 0–100 за сутки", c.values_out_of_range], ["в running дольше 15 мин", c.stuck_running]]) {
      const span = document.createElement("span");
      span.textContent = `${label}: ${number(value)}`;
      if (value) span.className = "bad";
      $("collection-checks").append(span, " · ");
    }
    $("collection-checks").append("Обновлено: " + clock(h.updated));
  }
  function refresh() {
    collection().catch(e => {
      $("collection-light").className = "light";
      $("collection-verdict").textContent = "Состояние сбора недоступно: " + e.message;
    });
  }
  refresh();
  setInterval(refresh, 15000);
})();
