// Runs the real frontend/wrapped.js against a hostile /api/wrapped payload and checks
// that no untrusted value reaches an HTML sink unescaped (finding C-04).
"use strict";

const test = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");

const { FakeDocument } = require("./fake-dom.js");

const FRONTEND = path.join(__dirname, "..", "..", "frontend");
const PAYLOAD = "<img src=x onerror=alert(1)>";
const ESCAPED = "&lt;img src=x onerror=alert(1)&gt;";
const ATTRIBUTE_BREAKOUT = '50" onmouseover="alert(2)';

function hostileWrapped() {
  return {
    year: 2024,
    available_years: [2023, 2024],
    total_minutes: 6000,
    total_plays: 1200,
    top_artists: [{ artist: `${PAYLOAD}artist`, minutes: 600 }, { artist: "Sigur Rós", minutes: 300 }],
    top_tracks: [{ track: `${PAYLOAD}track`, artist: `${PAYLOAD}track-artist`, minutes: 60 }],
    top_albums: [{ album: `${PAYLOAD}album`, artist: `${PAYLOAD}album-artist`, minutes: 30, plays: 3 }],
    peak_month: "03",
    peak_hour: 21,
    hourly_minutes: Array.from({ length: 24 }, (_, h) => h * 10),
    profile: { bucket_pct: { night: 10, morning: 20, afternoon: 30, evening: 40 }, primary: "evening" },
    monthly_trend: [{ month: 3, minutes: 100, plays: `${PAYLOAD}plays` }],
    heatmap: [{ date: "2024-03-01", minutes: 30, plays: 5 }],
    weekdays: { Mon: { minutes: 10, plays: 1 } },
    streaks: { longest: 2, active_days: 5 },
    most_active_day: { date: "2024-03-01", minutes: 30, plays: 5 },
    skip_stats: {
      skip_rate: `${PAYLOAD}rate`,
      most_skipped_tracks: [{ track: `${PAYLOAD}skipped`, artist: `${PAYLOAD}skipped-artist`, skips: 3 }],
    },
    diversity: { unique_artists: `${PAYLOAD}`, unique_tracks: 1, unique_albums: 1 },
    platforms: [{ platform: `${PAYLOAD}platform`, plays: 5, pct: ATTRIBUTE_BREAKOUT }],
    milestones: {
      first_track: { ts: "2024-01-01T00:00:00Z", track: `${PAYLOAD}first`, artist: `${PAYLOAD}first-artist` },
      last_track: { ts: "2024-12-31T23:00:00Z", track: `${PAYLOAD}last`, artist: `${PAYLOAD}last-artist` },
      top_daily_repeat: { date: `${PAYLOAD}date`, track: `${PAYLOAD}repeat`, artist: `${PAYLOAD}repeat-artist`, count: 4 },
    },
  };
}

async function runWrappedPage(apiData) {
  const document = new FakeDocument();
  const requests = [];
  const sandbox = {
    document,
    console,
    URLSearchParams,
    location: { search: "" },
    fetch: async (url) => {
      requests.push(url);
      return { status: 200, ok: true, json: async () => ({ meta: {}, data: apiData }) };
    },
  };
  sandbox.window = sandbox;
  vm.createContext(sandbox);
  for (const file of ["html.js", "wrapped.js"]) {
    vm.runInContext(fs.readFileSync(path.join(FRONTEND, file), "utf8"), sandbox, { filename: file });
  }
  const content = document.getElementById("content");
  const error = document.getElementById("error-state");
  for (let i = 0; i < 100 && content.style.display !== "block" && error.style.display !== "block"; i++) {
    await new Promise((resolve) => setImmediate(resolve));
  }
  return { document, requests, content, error };
}

test("hostile names and values never reach HTML sinks unescaped", async () => {
  const { document, requests, content, error } = await runWrappedPage(hostileWrapped());
  assert.deepEqual(requests, ["/api/wrapped"]);
  assert.equal(error.style.display, "none", `render failed: ${error.textContent}`);
  assert.equal(content.style.display, "block");

  const markup = document.htmlWrites.join("\n");
  assert.ok(!markup.includes("<img"), "raw <img> reached an HTML sink");
  assert.ok(!markup.includes('onmouseover="'), "attribute break-out reached an HTML sink");

  for (const label of [
    "artist", "track", "track-artist", "album", "album-artist", "skipped", "skipped-artist", "platform",
    "first", "first-artist", "last", "last-artist", "repeat", "repeat-artist",
  ]) {
    // Label must end at a non-name character so "track" does not match inside "track-artist".
    const rendered = new RegExp(`${ESCAPED.replace(/[.*+?^${}()|[\]\\]/g, "\\$&")}${label}(?![\\w-])`);
    assert.match(markup, rendered, `escaped ${label} was not rendered`);
  }
});

test("ordinary names render unchanged", async () => {
  const { document } = await runWrappedPage(hostileWrapped());
  assert.ok(document.htmlWrites.join("\n").includes('<div class="rank-name">Sigur Rós</div>'));
});

test("non-numeric values in numeric slots are neutralised", async () => {
  const { document } = await runWrappedPage(hostileWrapped());
  const markup = document.htmlWrites.join("\n");
  assert.ok(markup.includes('style="width:0%"'), "platform percentage was not coerced");
  assert.ok(!markup.includes(`${PAYLOAD}rate`) && !markup.includes(`${ESCAPED}rate`), "skip rate was not coerced");
});

test("heatmap uses the API date in a positive UTC offset", async () => {
  const previousTimezone = process.env.TZ;
  process.env.TZ = "Pacific/Auckland";
  try {
    const { document } = await runWrappedPage(hostileWrapped());
    const datedCells = document.getElementById("hm-grid").children.filter(cell => cell.dataset.date);
    assert.equal(datedCells[0].dataset.date, "2024-01-01");
    assert.equal(datedCells.at(-1).dataset.date, "2024-12-31");
    assert.equal(datedCells.find(cell => cell.dataset.date === "2024-03-01").dataset.plays, 5);
  } finally {
    if (previousTimezone === undefined) delete process.env.TZ;
    else process.env.TZ = previousTimezone;
  }
});
