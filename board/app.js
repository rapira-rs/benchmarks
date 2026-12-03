"use strict";

// The board draws run files of these schemas. Their summary records have the same fields.
const RUN_SCHEMAS = ["rapira-bench-run/3", "rapira-bench-run/4"];
const COMMITS = "https://github.com/rapira-rs/rapira/commit/";
const INK = "#000000";
const LINE = "#2f6fdf";
const ZERO = "#999999";
const GRID = "rgba(0, 0, 0, 0.07)";
const FRAME = "#cccccc";
const CROSSHAIR = "#607d8b";
// The point color of each tone.
const TONE_COLORS = { better: "#1a7f37", worse: "#cf222e", "": "#8c959f" };
const SANS = 'system-ui, -apple-system, "Segoe UI", Roboto, "Helvetica Neue", Arial, "Noto Sans", sans-serif';
// The distance in pixels between a point and its tooltip.
const TIP_OFFSET = 10;
// The noise floor of a paired delta in percent: the largest |paired delta| of the measure over all targets of the A/A
// run of 2026-09-27, rounded up to 0.5%. The p99 floor leaves out grpc-rapira, which has its own floor. NOTES.md
// holds the A/A results.
const NOISE_FLOOR_PCT = { capacity: 2.5, p99: 3, rss: 2 };
// The floors of one target that replace the floor of the measure: the largest |paired delta| of the target in its
// A/A calibration run, rounded up to 0.5%.
const TARGET_NOISE_FLOOR_PCT = {
  "grpc-rapira": { p99: 19.5 },
  "web-rapira-dispatcher": { rss: 11.0 },
  "web-rapira-worker": { rss: 3.5 },
  "db-rapira-dispatcher": { capacity: 4.0 },
};
// Each chart shows the change of the new build from the baseline build. Tooltip medians use the given scale and digits.
const MEASURES = [
  { key: "capacity", name: "capacity", axis: "capacity change vs baseline build (%)", unit: "req/s", scale: 1, digits: 0, higherIsBetter: true },
  { key: "p99", name: "p99", axis: "p99 change vs baseline build (%)", unit: "ms", scale: 1 / 1000, digits: 2, higherIsBetter: false },
  { key: "rss", name: "RSS", axis: "RSS change vs baseline build (%)", unit: "MiB", scale: 1 / 1024, digits: 1, higherIsBetter: false },
];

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

// The page that a click in a chart opens: the pull request, or the commit on GitHub.
function runLink(run) {
  return run.rapira.pr ? run.rapira.pr.url : COMMITS + run.rapira.sha;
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

// Runs arrive oldest first. The origin baseline is the new build of the first run. A point is the summary record of one
// target and one measure in one run, with change_pct, its change from the active epoch baseline:
// - A paired run (whose base matches the origin baseline or a later rotated baseline epoch) gives its same-rig delta_pct.
// - Another run gives 100 x (new / new of the start - 1) between two rigs. The start is the first run with a new median
//   above zero for the target and the measure, and its own change is 0%.
// A run without the target, or a measure with 0 pairs, gives null.
function targetSeries(runs) {
  const origin = runs[0]?.rapira.sha ?? "";
  const { epochs, pairedIndex } = findEpochs(runs, origin);
  const baseline = epochs.length ? epochs[epochs.length - 1].baseline : origin;
  const names = Array.from(new Set(runs.flatMap((run) => Object.keys(run.summary)))).sort();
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
  if (!point?.paired || point.pairs < rounds) {
    return "";
  }
  const up = point.min_pct > 0;
  const floor = TARGET_NOISE_FLOOR_PCT[target]?.[measure] ?? NOISE_FLOOR_PCT[measure];
  if (!(up || point.max_pct < 0) || Math.abs(point.delta_pct) < floor) {
    return "";
  }
  return up === MEASURES.find((m) => m.key === measure).higherIsBetter ? "better" : "worse";
}

// A percent value with its sign, for example +4.0%. Values rounding to zero print as 0.0%.
function percent(value) {
  const rounded = Math.abs(value) < 0.05 ? 0 : value;
  return (rounded > 0 ? "+" : "") + rounded.toFixed(1) + "%";
}

// The hover lines of point i of one target and measure. The point is not null.
function tooltipLines(series, name, measure, i) {
  const spec = MEASURES.find((m) => m.key === measure);
  const point = series.targets[name][measure][i];
  const value = (number) => (number * spec.scale).toFixed(spec.digits);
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
    const { ctx, chartArea: area } = chart;
    ctx.save();
    ctx.lineWidth = 1;
    ctx.strokeStyle = FRAME;
    ctx.strokeRect(area.left + 0.5, area.top + 0.5, area.width - 1, area.height - 1);
    const zero = Math.round(chart.scales.y.getPixelForValue(0)) + 0.5;
    ctx.strokeStyle = ZERO;
    ctx.beginPath();
    ctx.moveTo(area.left, zero);
    ctx.lineTo(area.right, zero);
    ctx.stroke();
    const epochs = pluginOptions?.epochs || [];
    if (epochs.length) {
      ctx.strokeStyle = ZERO;
      ctx.fillStyle = ZERO;
      ctx.font = "10px " + SANS;
      ctx.setLineDash([4, 4]);
      epochs.forEach((epoch) => {
        const x = Math.round(chart.scales.x.getPixelForValue(epoch.index)) + 0.5;
        ctx.beginPath();
        ctx.moveTo(x, area.top);
        ctx.lineTo(x, area.bottom);
        ctx.stroke();
        ctx.fillText("base " + epoch.baseline.slice(0, 7), x + 4, area.top + 12);
      });
      ctx.setLineDash([]);
    }
    const active = chart.getActiveElements();
    if (active.length) {
      const x = Math.round(active[0].element.x) + 0.5;
      ctx.strokeStyle = CROSSHAIR;
      ctx.setLineDash([3, 3]);
      ctx.beginPath();
      ctx.moveTo(x, area.top);
      ctx.lineTo(x, area.bottom);
      ctx.stroke();
    }
    ctx.restore();
  },
};

// One chart of one measure of one target over the runs.
function drawChart(parent, series, name, measure) {
  const points = series.targets[name][measure.key];
  const touchOnly = matchMedia("(hover: none)").matches;
  const colors = points.map((point, i) => TONE_COLORS[tone(point, name, measure.key, series.rounds[i])]);
  const box = el("div");
  const title = el("h2", name + " · " + measure.name);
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
  new Chart(canvas, {
    type: "line",
    data: {
      labels: series.labels,
      datasets: [
        {
          data: points.map((point) => point?.change_pct ?? null),
          borderColor: LINE,
          borderWidth: 1,
          pointRadius: 3,
          pointBackgroundColor: colors,
          pointBorderColor: colors,
          segment: {
            borderColor: (ctx) =>
              series.epochs.some((e) => ctx.p0DataIndex < e.index && ctx.p1DataIndex >= e.index) ? "transparent" : LINE,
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
      onHover: (event, elements, chart) => {
        const i = chart.scales.x.getValueForPixel(event.x);
        tip.style.visibility = points[i] ? "" : "hidden";
      },
      // A touch screen has no hover. There, a tap in the plot shows the tooltip, and only a tap on a point opens the run.
      onClick: (event, elements, chart) => {
        const i = touchOnly
          ? chart.getElementsAtEventForMode(event, "nearest", { intersect: true }, false)[0]?.index
          : chart.scales.x.getValueForPixel(event.x);
        if (i !== undefined) {
          window.open(series.links[i], "_blank", "noopener");
        }
      },
      scales: {
        x: { grid: { display: false }, border: { display: false } },
        // The suggested min and max keep zero in the plot, and the data can go below and above it.
        y: {
          suggestedMin: 0,
          suggestedMax: 0,
          grace: "20%",
          grid: { color: GRID },
          border: { display: false },
          title: { display: true, text: measure.axis, font: { weight: "bold" } },
        },
      },
      plugins: {
        legend: { display: false },
        plotMarks: { epochs: series.epochs },
        tooltip: {
          enabled: false,
          // Shows the text right of the point and below it, or left of the point when the text does not fit on the right.
          external: ({ chart, tooltip }) => {
            if (!tooltip.opacity) {
              tip.hidden = true;
              canvas.style.cursor = "";
              return;
            }
            const lines = tooltipLines(series, name, measure.key, tooltip.dataPoints[0].dataIndex);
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
            const right = tooltip.caretX + TIP_OFFSET;
            const left = right + width > chart.width ? Math.max(0, tooltip.caretX - TIP_OFFSET - width) : right;
            tip.style.left = left + "px";
            tip.style.top = tooltip.caretY + TIP_OFFSET + "px";
          },
        },
      },
    },
    plugins: [plotMarks],
  });
}

function showError(error) {
  const node = document.getElementById("error");
  node.textContent = String(error);
  node.hidden = false;
}

async function loadRuns() {
  const response = await fetch("data/board.json", { cache: "no-cache" });
  if (response.ok) {
    return visibleRuns((await response.json()).runs);
  }
  if (response.status !== 404) {
    throw new Error("data/board.json: HTTP " + response.status);
  }
  const entries = visibleRuns((await fetchJson("data/index.json")).runs);
  return Promise.all(entries.map((entry) => fetchJson("data/" + entry.id + ".json")));
}

async function main() {
  Chart.defaults.color = INK;
  Chart.defaults.font.family = SANS;
  const series = targetSeries(await loadRuns());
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
  const root = document.getElementById("charts");
  Object.keys(series.targets).forEach((name) => {
    MEASURES.forEach((measure) => drawChart(root, series, name, measure));
  });
}

if (typeof module !== "undefined" && module.exports) {
  module.exports = { visibleRuns, runLabel, runLink, targetSeries, tone, tooltipLines, percent };
} else {
  document.addEventListener("DOMContentLoaded", () => main().catch(showError));
}
