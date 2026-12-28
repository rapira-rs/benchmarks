"use strict";

// The board draws run files of these schemas.
const RUN_SCHEMAS = ["rapira-bench-run/4"];
const BOARD_SCHEMA = "rapira-bench-board/1";
const COMMITS = "https://github.com/rapira-rs/rapira/commit/";
// Fallback colors used when CSS custom properties are unavailable (such as headless unit tests).
const DEFAULT_THEME = {
  ink: "#111827",
  muted: "#4b5565",
  subtle: "#6b7688",
  line: "#2c6e9b",
  zero: "#c2ccd9",
  grid: "#dfe5ee",
  frame: "#dfe5ee",
  crosshair: "#6b7688",
  tone: { better: "#15803d", worse: "#c53030", "": "#6b7688" },
  font: '"IBM Plex Sans", ui-sans-serif, system-ui, -apple-system, sans-serif',
};
// The distance in pixels between a point and its tooltip.
const TIP_OFFSET = 10;
// The noise floor of a paired delta in percent: the largest |paired delta| of the measure over all targets of the A/A
// run of 2026-09-27, rounded up to 0.5%. The p99 floor leaves out grpc-rapira, which has its own floor. NOTES.md
// holds the A/A results.
const NOISE_FLOOR_PCT = { capacity: 2.5, p99: 3, rss: 2 };
// The floors of one target that replace the floor of the measure: the largest |paired delta| of the target in its
// A/A calibration run, rounded up to 0.5%. OTel targets inherit their base workload floors until a dedicated OTel
// A/A calibration run replaces them.
const TARGET_NOISE_FLOOR_PCT = {
  "grpc-rapira": { p99: 19.5 },
  "grpc-rapira-otel-on": { p99: 19.5 },
  "web-rapira-dispatcher": { rss: 11.0 },
  "web-rapira-dispatcher-otel-on": { rss: 11.0 },
  "web-rapira-worker": { rss: 3.5 },
  "db-rapira-dispatcher": { capacity: 4.0 },
};
// Each chart shows the change of the new build from the baseline build. Tooltip medians use the given scale and digits.
const MEASURES = [
  { key: "capacity", name: "capacity", label: "Capacity", axis: "capacity change vs baseline build (%)", barHeading: "Throughput (req/s)", unit: "req/s", scale: 1, digits: 0, higherIsBetter: true },
  { key: "p99", name: "p99", label: "p99 latency", axis: "p99 change vs baseline build (%)", barHeading: "p99 latency (ms)", unit: "ms", scale: 1 / 1000, digits: 2, higherIsBetter: false },
  { key: "rss", name: "RSS", label: "Memory RSS", axis: "RSS change vs baseline build (%)", barHeading: "Memory RSS (MiB)", unit: "MiB", scale: 1 / 1024, digits: 1, higherIsBetter: false },
];
const MEASURE_BY_KEY = Object.fromEntries(MEASURES.map((measure) => [measure.key, measure]));
const CATEGORY_ORDER = ["web", "db", "hello", "grpc", "other"];
const CATEGORY_LABELS = {
  all: "All",
  web: "Web (HTTP)",
  db: "PostgreSQL",
  hello: "Hello",
  grpc: "gRPC",
  other: "Other",
};

// Manifest entries to show, oldest first. Smoke runs and runs of another schema are not shown.
function visibleRuns(entries) {
  return entries
    .filter((entry) => !entry.smoke && RUN_SCHEMAS.includes(entry.schema))
    .sort((a, b) => (a.started < b.started ? -1 : a.started > b.started ? 1 : 0));
}

// The x label of a run: the pull request number, or the first 7 characters of the sha without one.
function runLabel(run) {
  return run.rapira.pr ? "#" + run.rapira.pr.number : run.rapira.sha.slice(0, 7);
}

// The page that a click in a chart opens: the validated pull request URL, or the commit on GitHub.
function runLink(run) {
  const fallback = COMMITS + run.rapira.sha;
  const raw = run.rapira.pr?.url;
  if (!raw) {
    return fallback;
  }
  try {
    const parsed = new URL(raw);
    return parsed.protocol === "https:" || parsed.protocol === "http:" ? raw : fallback;
  } catch {
    return fallback;
  }
}

// Workload category key of a benchmark target name.
function targetCategory(name) {
  if (name.startsWith("web-")) return "web";
  if (name.startsWith("db-")) return "db";
  if (name.startsWith("hello-")) return "hello";
  if (name === "grpc" || name.startsWith("grpc-")) return "grpc";
  return "other";
}

// Short human-readable workload and runtime mode descriptor for one target.
function targetMeta(name) {
  const category = targetCategory(name);
  const parts = name.split("-");
  const appLabel = {
    web: "Mixed HTTP",
    db: "PostgreSQL",
    hello: "Hello HTTP",
    grpc: "gRPC echo",
    other: "Benchmark",
  }[category];
  if (category === "grpc") {
    const suffix = parts.slice(2);
    const mode = suffix.length ? "dispatcher + " + suffix.join(" + ") : "dispatcher";
    return { category, subtitle: appLabel + " · " + mode };
  }
  const suffix = parts.slice(2);
  const mode = suffix.length ? suffix.join(" + ") : parts.slice(1).join(" ");
  return { category, subtitle: mode ? appLabel + " · " + mode : appLabel };
}

// Detect rotated baseline epochs strictly after the last run that uses the origin baseline.
// Any run of at least 2 consecutive runs sharing a new base SHA forms a paired epoch without chaining deltas.
function findEpochs(runs, origin) {
  if (!runs.length) {
    return { epochs: [], pairedIndex: new Set() };
  }
  let lastOrigin = 0;
  for (let i = 0; i < runs.length; i++) {
    if (runs[i].base.sha === origin) {
      lastOrigin = i;
    }
  }
  const epochs = [];
  const pairedIndex = new Set();
  for (let i = 0; i <= lastOrigin; i++) {
    if (runs[i].base.sha === origin) {
      pairedIndex.add(i);
    }
  }
  let i = lastOrigin + 1;
  while (i < runs.length) {
    const sha = runs[i].base.sha;
    let j = i + 1;
    while (j < runs.length && runs[j].base.sha === sha) {
      j++;
    }
    if (sha !== origin && j - i >= 2) {
      epochs.push({ index: i, baseline: sha });
      for (let k = i; k < j; k++) {
        pairedIndex.add(k);
      }
    }
    i = j;
  }
  return { epochs, pairedIndex };
}

// Return the origin baseline SHA: the base SHA for a single run or an initial fixed-baseline series, or the first run SHA.
function originBaseline(runs) {
  if (!runs.length) {
    return "";
  }
  const firstBase = runs[0].base?.sha ?? "";
  if (firstBase && (runs.length === 1 || runs[1].base?.sha === firstBase)) {
    return firstBase;
  }
  return runs[0].rapira.sha;
}

// Runs arrive oldest first. The origin baseline comes from originBaseline(runs). A point is the summary record of one
// target and one measure in one run, with change_pct, its change from the active epoch baseline:
// - A paired run (whose base matches the origin baseline or a later rotated baseline epoch) gives its same-rig delta_pct.
// - Another run gives 100 x (new / new of the start - 1) between two rigs. The start is the first run with a new median
//   above zero for the target and the measure, and its own change is 0%.
// A run without the target, or a measure with 0 pairs, gives null.
function targetSeries(runs) {
  const origin = originBaseline(runs);
  const { epochs, pairedIndex } = findEpochs(runs, origin);
  const baseline = epochs.length ? epochs[epochs.length - 1].baseline : origin;
  const names = Array.from(new Set(runs.flatMap((run) => Object.keys(run.summary)))).sort((a, b) => a.localeCompare(b));
  const targets = {};
  names.forEach((name) => {
    targets[name] = {};
    MEASURES.forEach((measure) => {
      const points = runs.map((run) => run.summary[name]?.[measure.key]);
      const start = points.findIndex((point) => point?.new > 0);
      targets[name][measure.key] = points.map((point, i) => {
        if (!point?.pairs) {
          return null;
        }
        if (pairedIndex.has(i)) {
          return { ...point, change_pct: point.delta_pct, paired: true };
        }
        return start < 0 ? null : {
          ...point,
          change_pct: 100 * (point.new / points[start].new - 1),
          paired: false,
          initial: i === start,
          start_sha: runs[start].rapira.sha,
          start_label: runLabel(runs[start]),
          start_new: points[start].new,
        };
      });
    });
  });
  return {
    labels: runs.map(runLabel),
    // started is an ISO 8601 UTC time, for example 2026-09-26T19:10:13Z.
    dates: runs.map((run) => run.started.slice(0, 16).replace("T", " ") + " UTC"),
    links: runs.map(runLink),
    titles: runs.map((run) => (run.rapira.pr ? run.rapira.pr.title : "")),
    baseline,
    origin,
    epochs,
    bases: runs.map((run) => run.base.sha.slice(0, 7)),
    rounds: runs.map((run) => run.suite.rounds),
    targets,
  };
}

// A point has a tone when it is a paired point, it has one pair per round, all its paired deltas are on one side of
// zero, and |delta_pct| is at least the noise floor: the floor of the target for the measure, or else the floor of the
// measure. A point between two rigs is gray: NOTES.md shows differences of one build between two rigs above any of
// these floors.
function tone(point, target, measure, rounds) {
  if (!point?.paired || !(rounds > 0) || point.pairs < rounds) {
    return "";
  }
  const up = point.min_pct > 0;
  const floor = TARGET_NOISE_FLOOR_PCT[target]?.[measure] ?? NOISE_FLOOR_PCT[measure];
  if (!(up || point.max_pct < 0) || Math.abs(point.delta_pct) < floor) {
    return "";
  }
  return up === MEASURE_BY_KEY[measure].higherIsBetter ? "better" : "worse";
}

// A percent value with its sign, for example +4.0%. Values rounding to zero print as 0.0%.
function percent(value) {
  const rounded = Math.abs(value) < 0.05 ? 0 : value;
  return (rounded > 0 ? "+" : "") + rounded.toFixed(1) + "%";
}

// Locale-independent integer grouping, for example 460955 -> "460,955".
function formatInt(value) {
  return String(Math.round(value)).replace(/\B(?=(\d{3})+(?!\d))/g, ",");
}

// Format a measured value for the results summary table.
function formatMeasure(key, rawValue) {
  if (rawValue === null || rawValue === undefined) {
    return "-";
  }
  if (key === "capacity") {
    return formatInt(rawValue);
  }
  const spec = MEASURE_BY_KEY[key];
  return (rawValue * spec.scale).toFixed(spec.digits) + " " + spec.unit;
}

// Build the latest-run snapshot for the latest results panel. Returns null when there are no runs.
function latestSnapshot(runs, series) {
  if (!runs.length) {
    return null;
  }
  const lastIndex = runs.length - 1;
  const latest = runs[lastIndex];
  const rounds = series.rounds[lastIndex];
  const rows = [];
  Object.keys(latest.summary).sort((a, b) => a.localeCompare(b)).forEach((name) => {
    const meta = targetMeta(name);
    const row = { name, category: meta.category, subtitle: meta.subtitle };
    let hasAny = false;
    MEASURES.forEach((measure) => {
      const raw = latest.summary[name]?.[measure.key] ?? null;
      if (raw && raw.pairs > 0 && raw.new !== null && raw.new !== undefined) {
        hasAny = true;
        row[measure.key] = {
          value: raw.new,
          delta_pct: raw.delta_pct,
          tone: tone({ ...raw, paired: true }, name, measure.key, rounds),
        };
      } else {
        row[measure.key] = null;
      }
    });
    if (hasAny) {
      rows.push(row);
    }
  });
  const present = new Set(rows.map((row) => row.category));
  const categories = CATEGORY_ORDER.filter((cat) => present.has(cat));
  return {
    label: series.labels[lastIndex],
    date: series.dates[lastIndex],
    link: series.links[lastIndex],
    base: series.bases[lastIndex],
    runCount: runs.length,
    categories,
    rows,
  };
}

// Rank and scale rows for one workload category ("all" or a category id) and one measure ("capacity", "p99", "rss").
function rankResults(rows, category, metric) {
  const spec = MEASURE_BY_KEY[metric];
  const filtered = category === "all" ? rows.slice() : rows.filter((row) => row.category === category);
  const hasValue = (row) => row[metric] && (spec.higherIsBetter ? row[metric].value >= 0 : row[metric].value > 0);
  const measured = filtered.filter(hasValue);
  const missing = filtered.filter((row) => !hasValue(row));
  measured.sort((a, b) => {
    const diff = spec.higherIsBetter
      ? b[metric].value - a[metric].value
      : a[metric].value - b[metric].value;
    return diff !== 0 ? diff : a.name.localeCompare(b.name);
  });
  missing.sort((a, b) => a.name.localeCompare(b.name));
  const maxVal = measured.length ? Math.max(...measured.map((row) => row[metric].value)) : 0;
  return [
    ...measured.map((row, idx) => {
      const val = row[metric].value;
      return {
        ...row,
        rank: idx + 1,
        barPct: maxVal > 0 ? (val / maxVal) * 100 : 0,
        sharePct: spec.higherIsBetter && maxVal > 0 ? (val / maxVal) * 100 : null,
      };
    }),
    ...missing.map((row) => ({ ...row, rank: null, barPct: 0, sharePct: null })),
  ];
}

// The hover lines of point i of one target and measure. The point is not null.
function tooltipLines(series, name, measure, i) {
  const spec = MEASURE_BY_KEY[measure];
  const point = series.targets[name][measure][i];
  const value = (number) => (measure === "capacity" ? formatInt(number) : (number * spec.scale).toFixed(spec.digits));
  const lines = [{ text: series.dates[i] + " - " + series.labels[i], tone: "" }];
  if (series.titles[i]) {
    lines.push({ text: series.titles[i], tone: "" });
  }
  lines.push({ text: "new " + value(point.new) + " vs base " + value(point.base) + " " + spec.unit, tone: "" });
  if (!point.paired) {
    lines.push({
      text: "change vs " + point.start_sha.slice(0, 7) + " in run " + point.start_label + " (" + value(point.start_new) + " " +
        spec.unit + ") " + percent(point.change_pct) + (point.initial ? " (starting point)" : ""),
      tone: "",
    });
  }
  lines.push({
    text: "delta vs " + series.bases[i] + " " + percent(point.delta_pct) + " (min " + percent(point.min_pct) +
      ", max " + percent(point.max_pct) + ", " + point.pairs + (point.pairs === 1 ? " pair)" : " pairs)"),
    tone: tone(point, name, measure, series.rounds[i]),
  });
  if (point.flags.length) {
    lines.push({ text: point.flags.join(", "), tone: "" });
  }
  return lines;
}

function el(tag, text) {
  const node = document.createElement(tag);
  if (text !== undefined) {
    node.textContent = text;
  }
  return node;
}

function readChartTheme() {
  if (typeof window === "undefined" || !window.getComputedStyle) {
    return DEFAULT_THEME;
  }
  const style = getComputedStyle(document.documentElement);
  const pick = (name, fallback) => style.getPropertyValue(name).trim() || fallback;
  return {
    ink: pick("--text", DEFAULT_THEME.ink),
    muted: pick("--text-muted", DEFAULT_THEME.muted),
    subtle: pick("--text-subtle", DEFAULT_THEME.subtle),
    line: pick("--accent", DEFAULT_THEME.line),
    zero: pick("--border-strong", DEFAULT_THEME.zero),
    grid: pick("--border", DEFAULT_THEME.grid),
    frame: pick("--border", DEFAULT_THEME.frame),
    crosshair: pick("--text-subtle", DEFAULT_THEME.crosshair),
    tone: {
      better: pick("--syn-ins", DEFAULT_THEME.tone.better),
      worse: pick("--danger", DEFAULT_THEME.tone.worse),
      "": pick("--text-subtle", DEFAULT_THEME.tone[""]),
    },
    font: pick("--font-sans", DEFAULT_THEME.font),
  };
}

async function fetchJson(path) {
  const response = await fetch(path, { cache: "no-cache" });
  if (!response.ok) {
    throw new Error(path + ": HTTP " + response.status);
  }
  return response.json();
}

// A thin frame around the plot area, a zero line, baseline-epoch boundaries, and a dashed pointer crosshair.
const plotMarks = {
  id: "plotMarks",
  beforeDatasetsDraw(chart, _args, pluginOptions) {
    const theme = pluginOptions?.theme || DEFAULT_THEME;
    const { ctx, chartArea: area } = chart;
    ctx.save();
    ctx.lineWidth = 1;
    ctx.strokeStyle = theme.frame;
    ctx.strokeRect(area.left + 0.5, area.top + 0.5, area.width - 1, area.height - 1);
    const zero = Math.round(chart.scales.y.getPixelForValue(0)) + 0.5;
    ctx.strokeStyle = theme.zero;
    ctx.beginPath();
    ctx.moveTo(area.left, zero);
    ctx.lineTo(area.right, zero);
    ctx.stroke();
    const epochs = pluginOptions?.epochs || [];
    if (epochs.length) {
      ctx.strokeStyle = theme.subtle;
      ctx.fillStyle = theme.subtle;
      ctx.font = "11px " + theme.font;
      ctx.setLineDash([4, 4]);
      epochs.forEach((epoch) => {
        const x = Math.round(chart.scales.x.getPixelForValue(epoch.index)) + 0.5;
        ctx.beginPath();
        ctx.moveTo(x, area.top);
        ctx.lineTo(x, area.bottom);
        ctx.stroke();
        const label = "base " + epoch.baseline.slice(0, 7);
        const textWidth = ctx.measureText(label).width;
        const textX = x + 4 + textWidth <= area.right - 2 ? x + 4 : Math.max(area.left + 2, x - 4 - textWidth);
        ctx.fillText(label, textX, area.top + 12);
      });
      ctx.setLineDash([]);
    }
    const active = chart.getActiveElements();
    if (active.length) {
      const x = Math.round(active[0].element.x) + 0.5;
      ctx.strokeStyle = theme.crosshair;
      ctx.setLineDash([3, 3]);
      ctx.beginPath();
      ctx.moveTo(x, area.top);
      ctx.lineTo(x, area.bottom);
      ctx.stroke();
    }
    ctx.restore();
  },
};

const renderedCharts = [];

function applyChartTheme(theme) {
  Chart.defaults.color = theme.muted;
  Chart.defaults.font.family = theme.font;
  renderedCharts.forEach((entry) => {
    const { chart, tones } = entry;
    chart.options.plugins.plotMarks.theme = theme;
    const ds = chart.data.datasets[0];
    const pointColors = tones.map((t) => theme.tone[t]);
    ds.borderColor = theme.line;
    ds.pointBackgroundColor = pointColors;
    ds.pointBorderColor = pointColors;
    chart.options.scales.x.ticks.color = theme.muted;
    chart.options.scales.y.ticks.color = theme.muted;
    chart.options.scales.y.grid.color = theme.grid;
    chart.options.scales.y.title.color = theme.ink;
    chart.update("none");
  });
}

// One chart of one measure of one target over the runs.
function drawChart(parent, series, name, measure, theme) {
  const points = series.targets[name][measure.key];
  const touchOnly = matchMedia("(hover: none)").matches;
  const tones = points.map((point, i) => tone(point, name, measure.key, series.rounds[i]));
  const colors = tones.map((t) => theme.tone[t]);
  const box = el("div");
  box.className = "chart-cell";
  const title = el("h3", measure.label);
  title.className = "title";
  const plot = el("div");
  plot.className = "plot";
  const canvas = el("canvas");
  canvas.setAttribute("role", "img");
  canvas.setAttribute("aria-label", measure.axis + " of " + name + " by run");
  const tip = el("div");
  tip.className = "tooltip";
  tip.hidden = true;
  plot.append(canvas, tip);
  box.append(title, plot);
  parent.appendChild(box);
  let pointerIndex = null;
  function hideTip() {
    tip.hidden = true;
    canvas.style.cursor = "";
  }
  function showTip(tipChart, tooltip, index) {
    const lines = tooltipLines(series, name, measure.key, index);
    tip.replaceChildren(...lines.map((line) => {
      const node = el("div", line.text);
      node.className = line.tone;
      return node;
    }));
    tip.hidden = false;
    canvas.style.cursor = "pointer";
    // An absolute box shrinks to the space right of its left edge, so measure it at the left edge of the plot.
    tip.style.left = "0px";
    const width = tip.offsetWidth;
    const height = tip.offsetHeight;
    const right = tooltip.caretX + TIP_OFFSET;
    const left = right + width > tipChart.width ? Math.max(0, tooltip.caretX - TIP_OFFSET - width) : right;
    const top = Math.max(0, Math.min(tipChart.height - height, tooltip.caretY + TIP_OFFSET));
    tip.style.left = left + "px";
    tip.style.top = top + "px";
  }
  const chart = new Chart(canvas, {
    type: "line",
    data: {
      labels: series.labels,
      datasets: [
        {
          data: points.map((point) => point?.change_pct ?? null),
          borderColor: theme.line,
          borderWidth: 1.5,
          pointRadius: 3,
          pointBackgroundColor: colors,
          pointBorderColor: colors,
          segment: {
            borderColor: (ctx) =>
              series.epochs.some((e) => ctx.p0DataIndex < e.index && ctx.p1DataIndex >= e.index)
                ? "transparent"
                : (ctx.chart.options.plugins.plotMarks.theme || theme).line,
          },
        },
      ],
    },
    options: {
      animation: false,
      responsive: true,
      maintainAspectRatio: false,
      // Touch screens have no pointer hover; omit mouseout so synthetic mouse events after a tap do not hide the tooltip.
      events: touchOnly ? ["click", "touchstart", "touchmove"] : ["mousemove", "mouseout", "click", "touchstart", "touchmove"],
      interaction: { mode: "index", intersect: false },
      onHover: (event, elements, activeChart) => {
        const i = activeChart.scales.x.getValueForPixel(event.x);
        pointerIndex = Number.isInteger(i) ? i : null;
        if (pointerIndex === null || !points[pointerIndex]) {
          hideTip();
        } else if (activeChart.tooltip?.opacity && activeChart.tooltip.dataPoints?.[0]?.dataIndex === pointerIndex) {
          showTip(activeChart, activeChart.tooltip, pointerIndex);
        }
      },
      // A touch screen has no hover. There, a tap in the plot shows the tooltip, and only a tap on a point opens the run.
      onClick: (event, elements, activeChart) => {
        let i;
        if (touchOnly) {
          i = activeChart.getElementsAtEventForMode(event, "nearest", { intersect: true }, false)[0]?.index;
        } else {
          const area = activeChart.chartArea;
          if (!area || event.x < area.left || event.x > area.right) {
            return;
          }
          i = activeChart.scales.x.getValueForPixel(event.x);
        }
        if (Number.isInteger(i) && i >= 0 && i < series.links.length && series.links[i]) {
          window.open(series.links[i], "_blank", "noopener");
        }
      },
      scales: {
        x: { grid: { display: false }, border: { display: false }, ticks: { color: theme.muted } },
        // The suggested min and max keep zero in the plot, and the data can go below and above it.
        y: {
          suggestedMin: 0,
          suggestedMax: 0,
          grace: "20%",
          grid: { color: theme.grid },
          border: { display: false },
          ticks: { color: theme.muted },
          title: { display: true, text: measure.axis, color: theme.ink, font: { weight: "600" } },
        },
      },
      plugins: {
        legend: { display: false },
        plotMarks: { epochs: series.epochs, theme },
        tooltip: {
          enabled: false,
          // Shows the text right of the point and below it, clamped inside the plot box.
          external: ({ chart: tipChart, tooltip }) => {
            if (!tooltip.opacity) {
              pointerIndex = null;
              hideTip();
              return;
            }
            const index = tooltip.dataPoints?.[0]?.dataIndex;
            if (index === undefined || !points[index] || (pointerIndex !== null && !points[pointerIndex])) {
              hideTip();
              return;
            }
            showTip(tipChart, tooltip, index);
          },
        },
      },
    },
    plugins: [plotMarks],
  });
  renderedCharts.push({ chart, tones });
}

function renderResults(snapshot) {
  const section = document.getElementById("results");
  if (!section || !snapshot || !snapshot.rows.length) {
    return;
  }
  section.hidden = false;

  const tabsEl = document.getElementById("category-tabs");
  const metricSwitch = document.getElementById("metric-switch");
  const barHeading = document.getElementById("tfb-bar-heading");
  const deltaHeading = document.getElementById("tfb-delta-heading");
  const bodyEl = document.getElementById("results-body");
  if (deltaHeading && snapshot.base) {
    deltaHeading.textContent = "vs " + snapshot.base;
  }

  let activeCategory = "all";
  let activeMetric = "capacity";

  function wireArrowKeys(container, selector) {
    container.addEventListener("keydown", (e) => {
      const items = Array.from(container.querySelectorAll(selector));
      const idx = items.indexOf(document.activeElement);
      if (idx === -1) return;
      let next = -1;
      if (e.key === "ArrowRight") next = (idx + 1) % items.length;
      else if (e.key === "ArrowLeft") next = (idx - 1 + items.length) % items.length;
      else if (e.key === "Home") next = 0;
      else if (e.key === "End") next = items.length - 1;
      if (next !== -1) {
        e.preventDefault();
        items[next].focus();
        items[next].click();
      }
    });
  }

  const categories = ["all", ...snapshot.categories];
  tabsEl.replaceChildren(...categories.map((cat) => {
    const btn = el("button", CATEGORY_LABELS[cat] || cat);
    btn.type = "button";
    btn.className = "tfb-tab";
    btn.setAttribute("role", "tab");
    btn.dataset.category = cat;
    btn.setAttribute("aria-selected", cat === activeCategory ? "true" : "false");
    btn.addEventListener("click", () => {
      activeCategory = cat;
      Array.from(tabsEl.children).forEach((tab) => {
        tab.setAttribute("aria-selected", tab.dataset.category === activeCategory ? "true" : "false");
      });
      drawRows();
    });
    return btn;
  }));
  wireArrowKeys(tabsEl, "[role='tab']");

  Array.from(metricSwitch.querySelectorAll("[data-metric]")).forEach((btn) => {
    btn.addEventListener("click", () => {
      activeMetric = btn.dataset.metric;
      Array.from(metricSwitch.querySelectorAll("[data-metric]")).forEach((opt) => {
        const selected = opt.dataset.metric === activeMetric;
        opt.classList.toggle("is-active", selected);
        opt.setAttribute("aria-checked", selected ? "true" : "false");
      });
      drawRows();
    });
  });
  wireArrowKeys(metricSwitch, "[data-metric]");

  function drawRows() {
    const spec = MEASURE_BY_KEY[activeMetric];
    barHeading.textContent = spec.barHeading;
    const ranked = rankResults(snapshot.rows, activeCategory, activeMetric);
    bodyEl.replaceChildren(...ranked.map((row) => {
      const tr = el("tr");
      tr.className = "tfb-row";
      tr.dataset.target = row.name;
      tr.addEventListener("click", (e) => {
        if (e.target.closest("a")) return;
        const anchor = document.getElementById("target-" + row.name);
        if (anchor) {
          const reduced = window.matchMedia && window.matchMedia("(prefers-reduced-motion: reduce)").matches;
          anchor.scrollIntoView({ behavior: reduced ? "auto" : "smooth", block: "start" });
        }
      });

      const tdRank = el("td", row.rank === null ? "-" : String(row.rank));
      tdRank.className = "col-rank";

      const tdTarget = el("td");
      tdTarget.className = "col-target";
      const link = el("a", row.name);
      link.className = "target-link";
      link.href = "#target-" + row.name;
      const sub = el("span", row.subtitle);
      sub.className = "target-sub";
      tdTarget.append(link, sub);

      const tdBar = el("td");
      tdBar.className = "col-bar";
      const barCell = el("div");
      barCell.className = "tfb-bar-cell";
      const track = el("div");
      track.className = "tfb-bar-track";
      const fill = el("div");
      fill.className = "tfb-bar-fill";
      fill.style.width = row.barPct.toFixed(1) + "%";
      track.appendChild(fill);
      const valText = formatMeasure(activeMetric, row[activeMetric]?.value);
      const meta = el("div");
      meta.className = "tfb-bar-meta";
      const mobileVal = el("span", valText);
      mobileVal.className = "tfb-bar-mobile-val";
      meta.appendChild(mobileVal);
      if (row.sharePct !== null) {
        const share = el("span", row.sharePct.toFixed(1) + "%");
        share.className = "tfb-bar-share";
        meta.appendChild(share);
      }
      barCell.append(track, meta);
      tdBar.appendChild(barCell);

      const tdCap = el("td", formatMeasure("capacity", row.capacity?.value));
      tdCap.className = "col-num" + (activeMetric === "capacity" ? " is-primary" : "");
      const tdP99 = el("td", formatMeasure("p99", row.p99?.value));
      tdP99.className = "col-num" + (activeMetric === "p99" ? " is-primary" : "");
      const tdRss = el("td", formatMeasure("rss", row.rss?.value));
      tdRss.className = "col-num" + (activeMetric === "rss" ? " is-primary" : "");

      const activePoint = row[activeMetric];
      const tdDelta = el("td", activePoint ? percent(activePoint.delta_pct) : "-");
      const deltaTone = activePoint?.tone || "";
      tdDelta.className = "col-delta " + (deltaTone === "better" ? "delta-better" : deltaTone === "worse" ? "delta-worse" : "delta-neutral");

      tr.append(tdRank, tdTarget, tdBar, tdCap, tdP99, tdRss, tdDelta);
      return tr;
    }));
  }

  drawRows();
}

function showError(error) {
  const node = document.getElementById("error");
  node.textContent = String(error);
  node.hidden = false;
}

async function loadRuns() {
  const doc = await fetchJson("data/board.json");
  if (doc?.schema !== BOARD_SCHEMA || !Array.isArray(doc.runs)) {
    throw new Error("data/board.json: unsupported schema " + JSON.stringify(doc?.schema));
  }
  return visibleRuns(doc.runs);
}

async function main() {
  const runs = await loadRuns();
  let theme = readChartTheme();
  Chart.defaults.color = theme.muted;
  Chart.defaults.font.family = theme.font;
  document.addEventListener("rapira:themechange", () => {
    theme = readChartTheme();
    applyChartTheme(theme);
  });
  const series = targetSeries(runs);
  if (series.baseline) {
    const link = el("a", series.baseline.slice(0, 7));
    link.href = COMMITS + series.baseline;
    const parts = ["Baseline build: ", link];
    if (series.origin && series.origin !== series.baseline) {
      const originLink = el("a", series.origin.slice(0, 7));
      originLink.href = COMMITS + series.origin;
      parts.push(" (earlier: ", originLink, ")");
    }
    parts.push(".");
    document.getElementById("baseline").replaceChildren(...parts);
  }
  const snapshot = latestSnapshot(runs, series);
  const latestMeta = document.getElementById("latest-meta");
  if (snapshot && latestMeta) {
    const runAnchor = el("a", snapshot.label);
    runAnchor.href = snapshot.link;
    runAnchor.target = "_blank";
    runAnchor.rel = "noopener";
    const runsWord = snapshot.runCount === 1 ? " run" : " runs";
    latestMeta.replaceChildren("Latest run: ", runAnchor, " (" + snapshot.date + ", " + snapshot.runCount + runsWord + ").");
  }
  renderResults(snapshot);
  const root = document.getElementById("charts");
  const historySection = document.getElementById("history");
  const orderedNames = Object.keys(series.targets).sort((a, b) => {
    const catDiff = CATEGORY_ORDER.indexOf(targetCategory(a)) - CATEGORY_ORDER.indexOf(targetCategory(b));
    return catDiff !== 0 ? catDiff : a.localeCompare(b);
  });
  if (historySection && orderedNames.length) {
    historySection.hidden = false;
  }
  orderedNames.forEach((name) => {
    const meta = targetMeta(name);
    const group = el("section");
    group.className = "target-group";
    group.id = "target-" + name;
    const head = el("div");
    head.className = "target-group-head";
    const heading = el("h3", name);
    heading.className = "target-group-name";
    const sub = el("span", meta.subtitle);
    sub.className = "target-group-sub";
    head.append(heading, sub);
    const grid = el("div");
    grid.className = "target-charts";
    MEASURES.forEach((measure) => drawChart(grid, series, name, measure, theme));
    group.append(head, grid);
    root.appendChild(group);
  });
}

if (typeof module !== "undefined" && module.exports) {
  module.exports = {
    visibleRuns,
    runLabel,
    runLink,
    targetSeries,
    tone,
    tooltipLines,
    percent,
    formatInt,
    formatMeasure,
    targetCategory,
    targetMeta,
    latestSnapshot,
    rankResults,
  };
} else {
  document.addEventListener("DOMContentLoaded", () => main().catch(showError));
}
