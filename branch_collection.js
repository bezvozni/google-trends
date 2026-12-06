"use strict";
// «Состояние сбора»: GET /api/collection, read-only (issue #16).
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
    $("collection-metrics").replaceChildren(
      metric("рядов за час", number(h.series.hour)),
      metric("рядов за сутки", number(h.series.day)),
      metric("новых узлов за час", number(h.nodes.hour)),
      metric("новых узлов за сутки", number(h.nodes.day)),
      metric("в очереди (pending)", number(h.queue.pending), `готовы сейчас: ${number(h.queue.ready)}; подсказки: ${number(h.queue.discovery_pending)}; связанные: ${number(h.queue.related_pending)}`),
      metric("неудачных попыток за час", a.share === null ? "нет попыток" : Math.round(a.share * 100) + "%", `${a.failed} из ${a.hour} по журналу работника; без маршрута: ${a.no_route}`),
      metric("пауза шлюза", h.pause.active ? "до " + clock(h.pause.until) + " · " + (h.pause.reason || "") : "нет"),
      metric("последний ряд", clock(h.series.last)));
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
