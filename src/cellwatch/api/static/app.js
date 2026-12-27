"use strict";

const css = (name) => getComputedStyle(document.documentElement).getPropertyValue(name).trim();

// Some BMS send only every 10 s. Three missed messages are a hole, fewer are not.
const holeAfter = (bucket) => Math.max(3 * bucket, 35);

// Temperature arrives every 5 s, the cells every second. Between two readings the last one still
// holds, but not across a hole: there nothing is known.
function heldTemperature(data) {
  const hold = holeAfter(data.bucket_s);
  let last = null;
  let lastAt = 0;
  return data.temp.map((value, i) => {
    if (value != null) { last = value; lastAt = data.t[i]; return value; }
    return last != null && data.t[i] - lastAt <= hold ? last : null;
  });
}

// A line across a hole in the data would show measurements that do not exist.
function withGaps(data) {
  const series = ["delta_max", "delta_avg", "current", "soc", "temp"];
  const out = { t: [], delta_max: [], delta_avg: [], current: [], soc: [], temp: [] };
  const maxGap = holeAfter(data.bucket_s);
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

const utcTime = new Intl.DateTimeFormat("en-GB", {
  timeZone: "UTC", day: "numeric", month: "short", hour: "2-digit", minute: "2-digit", second: "2-digit",
});
const whole = (value) => Math.round(value);

function covers(bucket) {
  if (bucket < 60) return `${bucket} seconds`;
  if (bucket < 3600) return `${Math.round(bucket / 60)} minutes`;
  return `${Math.round(bucket / 3600)} hours`;
}

// What the current says, in words. "limits" are the alert limits of this site.
function flow(point, limits) {
  if (point.current == null) return null;
  const amps = `${Math.abs(point.current).toFixed(1)} A`;
  if (point.current >= limits.rest_a) return { state: "charging", text: `The battery was charging at ${amps}: energy was flowing into it.` };
  if (point.current <= -limits.rest_a) return { state: "discharging", text: `The battery was discharging at ${amps}: it was supplying the house.` };
  return { state: "resting", text: "The battery was resting: almost no current was flowing." };
}

function balance(point, limits, moving) {
  if (point.delta_max == null) return null;
  const apart = `The cells were ${whole(point.delta_max)} mV apart`;
  if (point.delta_max < limits.limit_mv) return `${apart}, below the limit of ${limits.limit_mv} mV. That is normal.`;
  const how = point.delta_max >= limits.strong_mv ? "far above" : "above";
  let hint = "";
  if (moving) {
    hint = moving.state === "resting"
      ? " Without current, this means a cell really holds a different charge."
      : " While current flows, a poor connection at one cell can cause this.";
  }
  return `${apart}, ${how} the limit of ${limits.limit_mv} mV: at least one cell was away from the others.${hint}`;
}

// The words of the hover card: what one point of one chart means for somebody who is not an engineer.
function story(kind, point, limits) {
  const moving = flow(point, limits);
  if (kind === "delta") {
    if (point.delta_max == null) return null;
    const average = point.delta_avg != null && whole(point.delta_avg) !== whole(point.delta_max)
      ? ` (average ${whole(point.delta_avg)} mV)` : "";
    return { value: `Cell difference: ${whole(point.delta_max)} mV${average}`, lines: [balance(point, limits, moving), moving && moving.text] };
  }
  if (kind === "current") {
    if (!moving) return null;
    const sign = point.current > 0 ? "+" : "";
    const apart = point.delta_max == null ? null : `The cells were ${whole(point.delta_max)} mV apart at that moment.`;
    return { value: `Current: ${sign}${point.current.toFixed(1)} A`, lines: [moving.text, apart] };
  }
  if (kind === "temp") {
    if (point.temp == null) return null;
    const read = `The hottest sensor measured ${point.temp.toFixed(1)} °C`;
    let meaning = `below the limit of ${limits.temp_limit_c} °C. That is normal.`;
    if (point.temp > limits.temp_limit_c) meaning = `above the limit of ${limits.temp_limit_c} °C. That is too hot for the battery.`;
    else if (point.temp > limits.temp_limit_c - 5) meaning = `close to the limit of ${limits.temp_limit_c} °C.`;
    return { value: `Temperature: ${point.temp.toFixed(1)} °C`, lines: [`${read}, ${meaning}`, moving && moving.text] };
  }
  if (point.soc == null) return null;
  const trend = { charging: "and filling up", discharging: "and emptying", resting: "and holding its level" };
  const full = `The battery was ${whole(point.soc)} % full${moving ? ` ${trend[moving.state]}` : ""}.`;
  return { value: `Charge: ${whole(point.soc)} %`, lines: [full, moving && moving.text] };
}

function fillCard(card, time, told, bucket) {
  const part = (tag, text, name) => {
    const element = document.createElement(tag);
    element.textContent = text;
    if (name) element.className = name;
    return element;
  };
  const parts = [part("time", `${utcTime.format(new Date(time * 1e3))} UTC`)];
  if (told) {
    parts.push(part("strong", told.value), ...told.lines.filter(Boolean).map((line) => part("p", line)));
    if (bucket > 1) parts.push(part("p", `This point summarises ${covers(bucket)}.`, "tip-note"));
  } else {
    parts.push(part("strong", "No data"), part("p", "The site sent no measurements at this time."));
  }
  card.replaceChildren(...parts);
}

// A card that follows the dot. "describe" returns the words for a point, or null in a hole.
function hoverCard(describe, main) {
  let card;
  const place = (u) => {
    const { left, top, idx } = u.cursor;
    if (!u.over.matches(":hover") || idx == null || left < 0) { card.hidden = true; return; }
    const { time, told, bucket } = describe(idx, u.posToVal(left, "x"));
    fillCard(card, time, told, bucket);
    card.hidden = false;
    const value = told ? u.data[main][idx] : null;
    const dot = value == null ? top : u.valToPos(value, "y");
    const room = u.over.clientWidth - left;
    // To the right of the dot, or to the left where the right edge is near.
    card.style.left = `${room > card.offsetWidth + 16 ? left + 14 : left - card.offsetWidth - 14}px`;
    // Beside the dot, but never above the plot: there it would slide under the page header.
    card.style.top = `${Math.max(0, dot - card.offsetHeight / 2)}px`;
  };
  return {
    hooks: {
      init: (u) => {
        card = document.createElement("div");
        card.className = "tip";
        card.hidden = true;
        u.over.appendChild(card);
        // The three charts share one cursor. Only the chart under the mouse explains itself.
        u.over.addEventListener("mouseleave", () => { card.hidden = true; });
      },
      setCursor: place,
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
    plugins: [eventMarker(options.marker), hoverCard(options.describe, 1)],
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
  const tempLimit = Number(root.dataset.tempLimit) || data.temp_limit_c;
  const g = withGaps({ ...data, temp: heldTemperature(data) });
  const base = { from: data.from, to: data.to, marker: Number(root.dataset.marker) || 0, sync: `site-${root.dataset.site}` };
  const line = (label, color, unit) => ({
    label, stroke: css(color), width: 2, points: { show: false },
    value: (_, v) => (v == null ? "–" : `${v} ${unit}`),
  });
  const at = (name) => root.querySelector(`[data-chart="${name}"]`);
  const limits = { limit_mv: data.limit_mv, strong_mv: data.strong_mv, rest_a: data.rest_a, temp_limit_c: tempLimit };
  const describe = (kind) => (index, time) => {
    // The cursor snaps to the nearest point. Far from any point, there was no measurement.
    if (Math.abs(time - g.t[index]) > holeAfter(data.bucket_s)) return { time, told: null, bucket: data.bucket_s };
    const point = { delta_max: g.delta_max[index], delta_avg: g.delta_avg[index], current: g.current[index], soc: g.soc[index], temp: g.temp[index] };
    return { time: g.t[index], told: story(kind, point, limits), bucket: data.bucket_s };
  };
  plot(at("delta"), [g.t, g.delta_max, g.delta_avg, g.t.map(() => limit)], [
    line("Highest", "--series-1", "mV"), line("Average", "--series-2", "mV"),
    { ...line("Limit", "--muted", "mV"), dash: [6, 5], width: 1.5 },
  ], { ...base, describe: describe("delta"), height: 240, range: (_, __, max) => [0, Math.max(max || 0, limit) * 1.15] });
  plot(at("current"), [g.t, g.current], [line("Current", "--series-1", "A")],
    { ...base, describe: describe("current"), height: 160, range: (_, min, max) => [Math.min(min ?? 0, -5) * 1.15, Math.max(max ?? 0, 5) * 1.15] });
  plot(at("soc"), [g.t, g.soc], [line("Charge", "--series-1", "%")],
    { ...base, describe: describe("soc"), height: 160, range: () => [0, 100] });
  plot(at("temp"), [g.t, g.temp, g.t.map(() => tempLimit)], [
    line("Hottest sensor", "--series-1", "°C"), { ...line("Limit", "--muted", "°C"), dash: [6, 5], width: 1.5 },
  ], { ...base, describe: describe("temp"), height: 180, range: (_, min, max) => [Math.min(min ?? 20, 15), Math.max(max ?? 0, tempLimit) * 1.1] });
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
