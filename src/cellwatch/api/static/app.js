"use strict";

const css = (name) => getComputedStyle(document.documentElement).getPropertyValue(name).trim();

// A line across a hole in the data would show measurements that do not exist.
function withGaps(data) {
  const series = ["delta_max", "delta_avg", "current", "soc"];
  const out = { t: [], delta_max: [], delta_avg: [], current: [], soc: [] };
  // Some BMS send only every 10 s. Three missed messages are a hole, fewer are not.
  const maxGap = Math.max(3 * data.bucket_s, 35);
  data.t.forEach((t, i) => {
    if (i > 0 && t - data.t[i - 1] > maxGap) {
      out.t.push(data.t[i - 1] + data.bucket_s);
      series.forEach((name) => out[name].push(null));
    }
    out.t.push(t);
    series.forEach((name) => out[name].push(data[name][i]));
  });
  return out;
}

function eventMarker(epoch) {
  return {
    hooks: {
      draw: (u) => {
        if (!epoch) return;
        const x = u.valToPos(epoch, "x", true);
        u.ctx.save();
        u.ctx.strokeStyle = css("--critical");
        u.ctx.lineWidth = 2;
        u.ctx.setLineDash([]);
        u.ctx.beginPath();
        u.ctx.moveTo(x, u.bbox.top);
        u.ctx.lineTo(x, u.bbox.top + u.bbox.height);
        u.ctx.stroke();
        u.ctx.restore();
      },
    },
  };
}

function plot(target, data, series, options) {
  target.replaceChildren();
  const time = [[86400, "{D} {MMM}", null, null, null, null, null, null, 1], [3600, "{HH}:{mm}", "\n{D} {MMM}", null, "\n{D} {MMM}", null, null, null, 1],
    [60, "{HH}:{mm}", "\n{D} {MMM}", null, "\n{D} {MMM}", null, null, null, 1], [1, "{HH}:{mm}:{ss}", "\n{D} {MMM}", null, "\n{D} {MMM}", null, null, null, 1]];
  const axis = { stroke: css("--muted"), grid: { stroke: css("--line"), width: 1 }, ticks: { show: false } };
  return new uPlot({
    width: target.clientWidth,
    height: options.height,
    cursor: { sync: { key: options.sync } },
    scales: { x: { min: options.from, max: options.to }, y: { range: options.range } },
    tzDate: (ts) => uPlot.tzDate(new Date(ts * 1e3), "Etc/UTC"), // like every other time on the page
    axes: [{ ...axis, values: time }, { ...axis, size: 48 }],
    series: [{ label: "Time (UTC)", value: "{D} {MMM} {HH}:{mm}:{ss}" }, ...series],
    plugins: [eventMarker(options.marker)],
  }, data, target);
}

async function drawCharts(root) {
  const note = root.querySelector(".chart-note");
  const query = new URLSearchParams();
  if (root.dataset.from) query.set("from", root.dataset.from);
  if (root.dataset.to) query.set("to", root.dataset.to);
  let data;
  try {
    const response = await fetch(`/api/sites/${root.dataset.site}/cells?${query}`);
    if (response.status === 401) { location.href = "/login?expired=1"; return; }
    if (!response.ok) throw new Error(String(response.status));
    data = await response.json();
  } catch {
    note.textContent = "The chart could not be loaded. Reload the page to try again.";
    return;
  }
  note.textContent = data.t.length ? "" : "No measurements in this time range.";
  const limit = Number(root.dataset.limit) || data.limit_mv;
  const g = withGaps(data);
  const base = { from: data.from, to: data.to, marker: Number(root.dataset.marker) || 0, sync: `site-${root.dataset.site}` };
  const line = (label, color, unit) => ({
    label, stroke: css(color), width: 2, points: { show: false },
    value: (_, v) => (v == null ? "–" : `${v} ${unit}`),
  });
  const at = (name) => root.querySelector(`[data-chart="${name}"]`);
  plot(at("delta"), [g.t, g.delta_max, g.delta_avg, g.t.map(() => limit)], [
    line("Highest", "--series-1", "mV"), line("Average", "--series-2", "mV"),
    { ...line("Limit", "--muted", "mV"), dash: [6, 5], width: 1.5 },
  ], { ...base, height: 240, range: (_, __, max) => [0, Math.max(max || 0, limit) * 1.15] });
  plot(at("current"), [g.t, g.current], [line("Current", "--series-1", "A")],
    { ...base, height: 160, range: (_, min, max) => [Math.min(min ?? 0, -5) * 1.15, Math.max(max ?? 0, 5) * 1.15] });
  plot(at("soc"), [g.t, g.soc], [line("Charge", "--series-1", "%")],
    { ...base, height: 160, range: () => [0, 100] });
}

document.addEventListener("DOMContentLoaded", () => {
  const roots = document.querySelectorAll(".charts");
  const redraw = () => roots.forEach(drawCharts);
  redraw();
  document.querySelectorAll("[data-hours]").forEach((button) => {
    button.addEventListener("click", () => {
      document.querySelectorAll("[data-hours]").forEach((b) => b.setAttribute("aria-pressed", String(b === button)));
      roots.forEach((root) => {
        root.dataset.from = new Date(Date.now() - button.dataset.hours * 3600e3).toISOString();
        root.dataset.to = new Date().toISOString();
      });
      redraw();
    });
  });
  let timer;
  let width = window.innerWidth;
  window.addEventListener("resize", () => {
    // Mobile browsers fire resize when the address bar hides. Only the width matters.
    if (window.innerWidth === width) return;
    width = window.innerWidth;
    clearTimeout(timer);
    timer = setTimeout(redraw, 200);
  });
  matchMedia("(prefers-color-scheme: dark)").addEventListener("change", redraw);
});
