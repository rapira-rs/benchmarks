"use strict";

// Run with node --test. PLAYWRIGHT_CORE and CHROMIUM can select local installations.
const assert = require("node:assert/strict");
const path = require("node:path");
const { after, before, test } = require("node:test");
const { chromium } = require(process.env.PLAYWRIGHT_CORE || "playwright-core");
const runs = require("./fixtures/board_runs.json").slice(0, 3);
const board = path.join(__dirname, "..", "board");
const prA = "https://github.com/rapira-rs/rapira/pull/101";
const commitB = "https://github.com/rapira-rs/rapira/commit/bbbbbbb0000000000000000000000000000000b2";

const history = JSON.parse(JSON.stringify([runs[0], runs[1], runs[2], runs[2]]));
history[3].id = "20260928T010000Z-ci-ddddddd";
history[3].started = "2026-09-28T01:00:00Z";
history[3].rapira.sha = "ddddddd0000000000000000000000000000000d4";
history[3].summary["hello-rapira-worker"].capacity = { pairs: 3, delta_pct: 6, min_pct: 5, max_pct: 7, base: 100000, new: 106000, flags: [] };
const longHistory = [history[0], history[1], history[2], ...Array.from({ length: 61 }, (_, i) => ({
  ...history[3],
  id: "later-" + i,
  started: new Date(Date.UTC(2026, 8, 28 + i, 1)).toISOString(),
  rapira: { sha: String(i).padStart(7, "0") + "0".repeat(33), pr: null },
}))];

const rotatedHistory = JSON.parse(JSON.stringify([runs[0], runs[1], runs[2], runs[1], runs[2]]));
rotatedHistory[3].id = "20260928T010000Z-ci-eeee111";
rotatedHistory[3].started = "2026-09-28T01:00:00Z";
rotatedHistory[3].rapira = { sha: "eeee111000000000000000000000000000000001", pr: null };
rotatedHistory[3].base = { sha: "ddddddd0000000000000000000000000000000d4" };
rotatedHistory[3].summary["hello-rapira-worker"].capacity = { pairs: 3, delta_pct: 5, min_pct: 4, max_pct: 6, base: 120000, new: 126000, flags: [] };
rotatedHistory[4].id = "20260929T010000Z-ci-ffff222";
rotatedHistory[4].started = "2026-09-29T01:00:00Z";
rotatedHistory[4].rapira = { sha: "ffff222000000000000000000000000000000002", pr: null };
rotatedHistory[4].base = { sha: "ddddddd0000000000000000000000000000000d4" };
rotatedHistory[4].summary["hello-rapira-worker"].capacity = { pairs: 3, delta_pct: 3, min_pct: 2.5, max_pct: 3.5, base: 120000, new: 123600, flags: [] };

const cases = [
  { name: "desktop hover at a zero-pair gap hides the previous tooltip", target: "grpc-rapira", index: 2, from: 1, action: "hover", tooltip: null, links: [] },
  { name: "desktop click at a zero-pair gap opens its run", target: "grpc-rapira", index: 2, action: "click", tooltip: null, links: [commitB] },
  { name: "desktop hover at a missing target hides the tooltip", target: "hello-rapira-dispatcher", index: 1, action: "hover", tooltip: null, links: [] },
  { name: "desktop click at a missing target opens its run", target: "hello-rapira-dispatcher", index: 1, action: "click", tooltip: null, links: [prA] },
  { name: "desktop hover from a gap to a point shows the measured values", target: "grpc-rapira", index: 1, from: 2, action: "hover", tooltip: ["2026-09-26 01:00 UTC - #101", "new 150,750 vs base 150,000 req/s"], links: [] },
  { name: "desktop hover from a missing target to a point keeps the tooltip in the plot", target: "hello-rapira-dispatcher", index: 2, from: 1, action: "hover", tooltip: ["2026-09-27 01:00 UTC - bbbbbbb", "new 24,000 vs base 25,000 req/s"], links: [] },
  { name: "desktop click at a measurement opens its run", target: "hello-rapira-worker", index: 2, action: "click", tooltip: ["2026-09-27 01:00 UTC - bbbbbbb", "new 103,480 vs base 104,000 req/s"], links: [commitB] },
  { name: "desktop hover at the first run shows the start", target: "hello-rapira-worker", index: 0, action: "hover", tooltip: ["2026-09-25 01:00 UTC - #100", "change vs ccccccc in run #100 (100,000 req/s) 0.0% (starting point)"], links: [] },
  { name: "desktop hover on p99 chart formats milliseconds", target: "hello-rapira-worker", measure: "p99", index: 1, action: "hover", tooltip: ["2026-09-26 01:00 UTC - #101", "new 1.05 vs base 1.20 ms"], links: [] },
  { name: "desktop hover on RSS chart formats MiB", target: "hello-rapira-worker", measure: "RSS", index: 1, action: "hover", tooltip: ["2026-09-26 01:00 UTC - #101", "new 204.0 vs base 200.0 MiB"], links: [] },
  { name: "touch tap in the plot shows a tooltip without navigation", touch: true, target: "grpc-rapira", index: 1, action: "tap", tooltip: ["2026-09-26 01:00 UTC - #101", "new 150,750 vs base 150,000 req/s"], links: [] },
  { name: "touch tap at a gap hides the previous tooltip without navigation", touch: true, target: "grpc-rapira", index: 2, from: 1, action: "tap", tooltip: null, links: [] },
  { name: "touch tap on a point opens its run", touch: true, target: "grpc-rapira", index: 1, point: true, action: "tap", tooltip: ["2026-09-26 01:00 UTC - #101", "new 150,750 vs base 150,000 req/s"], links: [prA] },
  { name: "the chart plots the start and the paired deltas against the baseline build", runs: history, target: "hello-rapira-worker", index: 3, action: "hover", tooltip: ["2026-09-28 01:00 UTC - ddddddd", "delta vs ccccccc +6.0% (min +5.0%, max +7.0%, 3 pairs)"], links: [], values: [0, 4, -0.5, 6] },
  { name: "the chart loads all runs from compact board.json in one request", runs: longHistory, target: "hello-rapira-worker", index: 63, action: "hover", tooltip: ["2026-11-27 01:00 UTC - 0000060", "delta vs ccccccc +6.0% (min +5.0%, max +7.0%, 3 pairs)"], links: [], values: [0, 4, -0.5, ...Array(61).fill(6)] },
  { name: "rotated baseline epoch updates header and keeps paired deltas", runs: rotatedHistory, target: "hello-rapira-worker", index: 4, action: "hover", tooltip: ["2026-09-29 01:00 UTC - ffff222", "delta vs ddddddd +3.0% (min +2.5%, max +3.5%, 3 pairs)"], links: [], values: [0, 4, -0.5, 5, 3], baselineText: "Baseline build: ddddddd (earlier: ccccccc)." },
  { name: "fixed-baseline history without the baseline run keeps first point paired", runs: [runs[1], runs[2]], target: "hello-rapira-worker", index: 0, action: "hover", tooltip: ["2026-09-26 01:00 UTC - #101", "delta vs ccccccc +4.0% (min +3.5%, max +4.6%, 3 pairs)"], links: [], values: [4, -0.5], firstToneVar: "--syn-ins", lastToneVar: "--text-subtle", baselineText: "Baseline build: ccccccc." },
];

let browser;
before(async () => {
  browser = await chromium.launch({ executablePath: process.env.CHROMIUM, headless: true });
});
after(async () => {
  await browser?.close();
});

async function openBoard(page, data, { status = 200, requests = null } = {}) {
  await page.route("https://board-audit.invalid/**", async (route) => {
    const pathname = new URL(route.request().url()).pathname;
    if (requests) {
      requests.push(pathname);
    }
    if (pathname === "/data/board.json") {
      if (status !== 200) {
        await route.fulfill({ status, body: "error" });
      } else {
        await route.fulfill({ json: { schema: "rapira-bench-board/1", runs: data } });
      }
    } else {
      await route.fulfill({ path: path.join(board, pathname === "/" ? "index.html" : pathname) });
    }
  });
  await page.addInitScript(() => {
    window.opened = [];
    window.open = (url) => window.opened.push(url);
  });
  await page.goto("https://board-audit.invalid/");
}

for (const c of cases) {
  test(c.name, async () => {
    const page = await browser.newPage({ hasTouch: !!c.touch, isMobile: !!c.touch, viewport: c.touch ? { width: 390, height: 844 } : { width: 1280, height: 900 } });
    const errors = [];
    const requests = [];
    page.on("pageerror", (error) => errors.push(error.message));
    try {
      await openBoard(page, c.runs || runs, { requests });
      await page.waitForFunction(() => document.querySelectorAll("canvas").length === 9);
      assert.deepEqual(requests.filter((p) => p.startsWith("/data/")), ["/data/board.json"]);
      const measure = c.measure || "capacity";
      const canvas = page.locator(`canvas[aria-label^="${measure} "][aria-label$="of ${c.target} by run"]`);
      if (c.values) {
        const expectedColors = await page.evaluate(
          ([firstVar, lastVar]) => {
            const style = getComputedStyle(document.documentElement);
            return [style.getPropertyValue(firstVar).trim(), style.getPropertyValue(lastVar).trim()];
          },
          [c.firstToneVar || "--text-subtle", c.lastToneVar || "--syn-ins"],
        );
        const datasets = await canvas.evaluate((el) => Chart.getChart(el).data.datasets);
        assert.equal(datasets.length, 1);
        assert.equal(datasets[0].data.length, c.values.length);
        datasets[0].data.forEach((value, i) => assert.ok(Math.abs(value - c.values[i]) < 1e-10));
        assert.equal(datasets[0].pointBackgroundColor[0], expectedColors[0]);
        assert.equal(datasets[0].pointBackgroundColor.at(-1), expectedColors[1]);
        assert.match(await canvas.getAttribute("aria-label"), /change vs baseline build/);
        assert.equal(await page.locator("#baseline").textContent(), c.baselineText || "Baseline build: ccccccc.");
      }
      await canvas.scrollIntoViewIfNeeded();
      const positions = await canvas.evaluate((el, item) => {
        const chart = Chart.getChart(el);
        const rect = el.getBoundingClientRect();
        return [item.from ?? item.index, item.index].map((index) => ({
          x: rect.left + Math.max(chart.chartArea.left + 1, Math.min(chart.chartArea.right - 1, chart.scales.x.getPixelForValue(index))),
          y: rect.top + (item.point ? chart.getDatasetMeta(0).data[index].y : chart.chartArea.top + 10),
        }));
      }, c);
      if (c.from !== undefined) {
        if (c.touch) {
          await page.touchscreen.tap(positions[0].x, positions[0].y);
        } else {
          await page.mouse.move(positions[0].x, positions[0].y);
        }
        await page.evaluate(() => new Promise(requestAnimationFrame));
      }
      const { x, y } = positions[1];
      if (c.action === "tap") {
        await page.touchscreen.tap(x, y);
      } else if (c.action === "click") {
        await page.mouse.click(x, y);
      } else {
        await page.mouse.move(x, y);
      }
      await page.evaluate(() => new Promise(requestAnimationFrame));
      if (c.touch) {
        await page.waitForTimeout(100);
      }
      assert.deepEqual(await page.evaluate(() => window.opened), c.links);
      const tooltip = canvas.locator("..").locator(".tooltip");
      assert.equal(await tooltip.evaluate((el) => el.hidden), c.tooltip === null);
      assert.equal(await tooltip.isVisible(), c.tooltip !== null);
      if (c.tooltip) {
        const lines = await tooltip.locator("div").allTextContents();
        assert.equal(lines[0], c.tooltip[0]);
        assert.ok(lines.includes(c.tooltip[1]), JSON.stringify(lines));
        const plotBox = await canvas.boundingBox();
        const tipBox = await tooltip.boundingBox();
        assert.ok(tipBox.x >= plotBox.x && tipBox.x + tipBox.width <= plotBox.x + plotBox.width + 1, JSON.stringify({ plotBox, tipBox }));
        assert.ok(tipBox.y >= plotBox.y && tipBox.y + tipBox.height <= plotBox.y + plotBox.height + 1, JSON.stringify({ plotBox, tipBox }));
      }
      assert.deepEqual(errors, []);
    } finally {
      await page.close();
    }
  });
}

test("gutter click does not open undefined and invalid pr url falls back to commit url", async () => {
  const badPrRuns = JSON.parse(JSON.stringify(runs));
  badPrRuns[1].rapira.pr.url = "javascript:alert(1)";
  const page = await browser.newPage({ viewport: { width: 1280, height: 900 } });
  const errors = [];
  page.on("pageerror", (error) => errors.push(error.message));
  try {
    await openBoard(page, badPrRuns);
    await page.waitForFunction(() => document.querySelectorAll("canvas").length === 9);
    const canvas = page.locator('canvas[aria-label^="capacity "][aria-label$="of hello-rapira-worker by run"]');
    await canvas.scrollIntoViewIfNeeded();
    const coords = await canvas.evaluate((el) => {
      const chart = Chart.getChart(el);
      const rect = el.getBoundingClientRect();
      return {
        gutterX: rect.left + Math.max(1, chart.chartArea.left - 12),
        gutterY: rect.top + chart.chartArea.top + 10,
        pointX: rect.left + chart.scales.x.getPixelForValue(1),
        pointY: rect.top + chart.chartArea.top + 10,
      };
    });
    await page.mouse.click(coords.gutterX, coords.gutterY);
    await page.evaluate(() => new Promise(requestAnimationFrame));
    assert.deepEqual(await page.evaluate(() => window.opened), []);
    await page.mouse.click(coords.pointX, coords.pointY);
    await page.evaluate(() => new Promise(requestAnimationFrame));
    assert.deepEqual(await page.evaluate(() => window.opened), [
      "https://github.com/rapira-rs/rapira/commit/" + badPrRuns[1].rapira.sha,
    ]);
    assert.deepEqual(errors, []);
  } finally {
    await page.close();
  }
});

test("missing or failing board.json reveals the error banner", async () => {
  for (const status of [404, 500]) {
    const page = await browser.newPage({ viewport: { width: 1280, height: 900 } });
    try {
      await openBoard(page, [], { status });
      await page.waitForFunction(() => !document.getElementById("error").hidden);
      assert.match(await page.locator("#error").textContent(), new RegExp(`data/board\\.json: HTTP ${status}`));
    } finally {
      await page.close();
    }
  }
});

test("latest results panel re-sorts distinctly for capacity, p99, and rss, filters categories, and supports arrow keys", async () => {
  const multi = JSON.parse(JSON.stringify(runs));
  multi[2].summary["web-rapira-dispatcher"] = {
    capacity: { pairs: 3, delta_pct: 3.0, min_pct: 2.6, max_pct: 3.4, base: 90000, new: 92700, flags: [] },
    p99: { pairs: 3, delta_pct: -1.0, min_pct: -1.5, max_pct: -0.5, base: 2050, new: 2030, flags: [] },
    rss: { pairs: 3, delta_pct: 0.0, min_pct: -0.5, max_pct: 0.5, base: 600000, new: 600000, flags: [] },
  };
  multi[2].summary["db-rapira-dispatcher"] = {
    capacity: { pairs: 3, delta_pct: 0.5, min_pct: 0.1, max_pct: 0.9, base: 39000, new: 39195, flags: [] },
    p99: { pairs: 3, delta_pct: 0.2, min_pct: -0.2, max_pct: 0.6, base: 600, new: 600, flags: [] },
    rss: { pairs: 3, delta_pct: 0.1, min_pct: 0.0, max_pct: 0.2, base: 65536, new: 65600, flags: [] },
  };
  const page = await browser.newPage({ viewport: { width: 1280, height: 900 } });
  const errors = [];
  page.on("pageerror", (error) => errors.push(error.message));
  try {
    await openBoard(page, multi);
    await page.waitForFunction(() => document.querySelectorAll("#results-body tr").length === 4);
    assert.equal(await page.locator("#tfb-delta-heading").textContent(), "vs ccccccc");
    assert.deepEqual(
      await page.locator("#results-body tr").evaluateAll((rows) => rows.map((r) => r.dataset.target)),
      ["hello-rapira-worker", "web-rapira-dispatcher", "db-rapira-dispatcher", "hello-rapira-dispatcher"],
    );
    await page.locator('#metric-switch button[data-metric="capacity"]').focus();
    await page.keyboard.press("ArrowRight");
    assert.equal(await page.locator("#tfb-bar-heading").textContent(), "p99 latency (ms)");
    // Ascending p99: db (600) < worker (1050) < web (2030) < dispatcher (4080).
    assert.deepEqual(
      await page.locator("#results-body tr").evaluateAll((rows) => rows.map((r) => r.dataset.target)),
      ["db-rapira-dispatcher", "hello-rapira-worker", "web-rapira-dispatcher", "hello-rapira-dispatcher"],
    );
    await page.keyboard.press("ArrowRight");
    assert.equal(await page.locator("#tfb-bar-heading").textContent(), "Memory RSS (MiB)");
    // Ascending RSS: db (65600) < worker (209305.6) < dispatcher (524288) < web (600000).
    assert.deepEqual(
      await page.locator("#results-body tr").evaluateAll((rows) => rows.map((r) => r.dataset.target)),
      ["db-rapira-dispatcher", "hello-rapira-worker", "hello-rapira-dispatcher", "web-rapira-dispatcher"],
    );
    await page.locator('#category-tabs button[data-category="all"]').focus();
    await page.keyboard.press("ArrowRight");
    assert.deepEqual(
      await page.locator("#results-body tr").evaluateAll((rows) => rows.map((r) => r.dataset.target)),
      ["web-rapira-dispatcher"],
    );
    await page.locator('#category-tabs button[data-category="db"]').click();
    assert.deepEqual(
      await page.locator("#results-body tr").evaluateAll((rows) => rows.map((r) => r.dataset.target)),
      ["db-rapira-dispatcher"],
    );
    assert.equal(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth), true);
    assert.deepEqual(errors, []);
  } finally {
    await page.close();
  }
});

test("theme switcher supports T shortcut, hover preview restore on Escape, System reset, and chart updates", async () => {
  const page = await browser.newPage({ viewport: { width: 1280, height: 900 } });
  const errors = [];
  page.on("pageerror", (error) => errors.push(error.message));
  try {
    await openBoard(page, history);
    await page.waitForFunction(() => document.querySelectorAll("canvas").length === 9);
    await page.keyboard.press("t");
    assert.equal(await page.locator("#theme-popover").isVisible(), true);
    await page.locator('.theme-option[data-theme-pick="tokyo-night"]').hover();
    assert.equal(await page.evaluate(() => document.documentElement.dataset.theme), "tokyo-night");
    await page.mouse.move(10, 10);
    assert.equal(await page.evaluate(() => document.documentElement.dataset.theme), "rapira-light");
    await page.locator('.theme-option[data-theme-pick="tokyo-night"]').hover();
    assert.equal(await page.evaluate(() => document.documentElement.dataset.theme), "tokyo-night");
    await page.keyboard.press("Escape");
    assert.equal(await page.locator("#theme-popover").isVisible(), false);
    assert.equal(await page.evaluate(() => document.documentElement.dataset.theme), "rapira-light");
    await page.locator("#theme-toggle").click();
    await page.locator('.theme-option[data-theme-pick="rapira-dark"]').click();
    assert.equal(await page.evaluate(() => document.documentElement.dataset.theme), "rapira-dark");
    assert.equal(await page.evaluate(() => localStorage.getItem("rapira-theme")), "rapira-dark");
    const expectedIns = await page.evaluate(() => getComputedStyle(document.documentElement).getPropertyValue("--syn-ins").trim());
    const canvas = page.locator('canvas[aria-label^="capacity "][aria-label$="of hello-rapira-worker by run"]');
    const pointColor = await canvas.evaluate((el) => Chart.getChart(el).data.datasets[0].pointBackgroundColor.at(-1));
    assert.equal(pointColor, expectedIns);
    await page.locator("#theme-toggle").click();
    assert.equal(await page.locator(".theme-system-btn").getAttribute("aria-pressed"), "false");
    await page.locator(".theme-system-btn").click();
    assert.equal(await page.evaluate(() => localStorage.getItem("rapira-theme")), null);
    await page.locator("#theme-toggle").click();
    assert.equal(await page.locator(".theme-system-btn").getAttribute("aria-pressed"), "true");
    assert.deepEqual(errors, []);
  } finally {
    await page.close();
  }
});

test("empty runs hide results and history sections without page errors", async () => {
  const page = await browser.newPage({ viewport: { width: 1280, height: 900 } });
  const errors = [];
  page.on("pageerror", (error) => errors.push(error.message));
  try {
    await openBoard(page, []);
    await page.waitForLoadState("networkidle");
    assert.equal(await page.locator("#results").isVisible(), false);
    assert.equal(await page.locator("#history").isVisible(), false);
    assert.equal(await page.locator("#error").isVisible(), false);
    assert.deepEqual(errors, []);
  } finally {
    await page.close();
  }
});

test("mobile 360px viewport handles -100.0% delta without overflow and keeps overlays mutually exclusive", async () => {
  const extreme = JSON.parse(JSON.stringify(runs));
  extreme[2].summary["hello-rapira-worker"].capacity = {
    pairs: 3, delta_pct: -100.0, min_pct: -100.0, max_pct: -100.0, base: 100000, new: 0, flags: [],
  };
  const page = await browser.newPage({ hasTouch: true, isMobile: true, viewport: { width: 360, height: 800 } });
  const errors = [];
  page.on("pageerror", (error) => errors.push(error.message));
  try {
    await openBoard(page, extreme);
    await page.waitForFunction(() => document.querySelectorAll("canvas").length === 9);
    assert.equal(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth), true);
    assert.equal(
      await page.locator(".tfb-table-wrap").evaluate((el) => el.scrollWidth <= el.clientWidth),
      true,
    );
    await page.locator("#mobile-nav-toggle").click();
    assert.equal(await page.locator("#mobile-nav-drawer").isVisible(), true);
    await page.locator("#theme-toggle").click();
    assert.equal(await page.locator("#theme-popover").isVisible(), true);
    assert.equal(await page.locator("#mobile-nav-drawer").isVisible(), false);
    await page.locator("#mobile-nav-toggle").click();
    assert.equal(await page.locator("#mobile-nav-drawer").isVisible(), true);
    assert.equal(await page.locator("#theme-popover").isVisible(), false);
    await page.setViewportSize({ width: 568, height: 240 });
    await page.locator("#theme-toggle").click();
    const popBox = await page.locator("#theme-popover").boundingBox();
    assert.ok(popBox.y + popBox.height <= 240, JSON.stringify(popBox));
    await page.locator('.theme-option[data-theme-pick="flexoki-light"]').scrollIntoViewIfNeeded();
    await page.locator('.theme-option[data-theme-pick="flexoki-light"]').click();
    assert.equal(await page.evaluate(() => document.documentElement.dataset.theme), "flexoki-light");
    assert.deepEqual(errors, []);
  } finally {
    await page.close();
  }
});
