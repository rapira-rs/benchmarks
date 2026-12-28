"use strict";

// Data transform tests of board/app.js. Run with: node --test tests/test_board_data.cjs
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const { test } = require("node:test");
const board = require("../board/app.js");
const [RUN_C, RUN_A, RUN_B, RUN_S] = require("./fixtures/board_runs.json");

const SUMMARY_C = RUN_C.summary;
const SUMMARY_A = RUN_A.summary;
const SUMMARY_B = RUN_B.summary;
const BASELINE_SHA = RUN_C.rapira.sha;
const COMMIT_B = "https://github.com/rapira-rs/rapira/commit/bbbbbbb0000000000000000000000000000000b2";
const HELLO = "hello-rapira-worker";

const OLD_ENTRY = {
  id: "20260925T010000Z-ci-ac56141",
  started: "2026-09-25T01:00:00Z",
  suite: "ci",
  rapira_sha: "ac56141000000000000000000000000000000000",
  rapira_version: "0.8.1-nightly.ac56141",
  status: "complete",
  smoke: false,
  pr: null,
};

function entry(run) {
  return { id: run.id, started: run.started, smoke: run.smoke, schema: run.schema };
}

function paired(summary) {
  return { ...summary, change_pct: summary.delta_pct, paired: true };
}

function start(summary) {
  return {
    ...summary,
    change_pct: 0,
    paired: false,
    initial: true,
    start_sha: BASELINE_SHA,
    start_label: "#100",
    start_new: summary.new,
  };
}

function makePoint(pairs, deltaPct, minPct, maxPct, isPaired = true) {
  return {
    pairs,
    delta_pct: deltaPct,
    min_pct: minPct,
    max_pct: maxPct,
    base: 100.0,
    new: 104.0,
    flags: [],
    change_pct: deltaPct,
    paired: isPaired,
  };
}

function makeRun(sha, baseSha, base, next, { pairs = 3, measure = "capacity", pr = null, started = "2026-09-26T01:00:00Z" } = {}) {
  const delta = pairs ? 100 * (next / base - 1) : null;
  return {
    schema: "rapira-bench-run/4",
    id: sha,
    started,
    smoke: false,
    suite: { name: "ci", rounds: 3 },
    rapira: { sha, version: "0.8.1-nightly." + sha.slice(0, 7), pr },
    base: { sha: baseSha, version: "0.8.1-nightly." + baseSha.slice(0, 7) },
    summary: {
      [HELLO]: {
        [measure]: {
          pairs,
          delta_pct: delta,
          min_pct: delta,
          max_pct: delta,
          base: pairs ? base : null,
          new: pairs ? next : null,
          flags: [],
        },
      },
    },
  };
}

const SERIES_CASES = [
  {
    name: "series of a start and paired points, with 0 pairs and a target in one run",
    runs: [RUN_C, RUN_A, RUN_B],
    expected: {
      labels: ["#100", "#101", "bbbbbbb"],
      dates: ["2026-09-25 01:00 UTC", "2026-09-26 01:00 UTC", "2026-09-27 01:00 UTC"],
      links: ["https://github.com/rapira-rs/rapira/pull/100", "https://github.com/rapira-rs/rapira/pull/101", COMMIT_B],
      titles: ["Baseline", "Faster hello", ""],
      baseline: BASELINE_SHA,
      origin: BASELINE_SHA,
      epochs: [],
      bases: ["eeeeeee", "ccccccc", "ccccccc"],
      rounds: [3, 3, 3],
      targets: {
        "grpc-rapira": {
          capacity: [start(SUMMARY_C["grpc-rapira"].capacity), paired(SUMMARY_A["grpc-rapira"].capacity), null],
          p99: [start(SUMMARY_C["grpc-rapira"].p99), paired(SUMMARY_A["grpc-rapira"].p99), null],
          rss: [start(SUMMARY_C["grpc-rapira"].rss), paired(SUMMARY_A["grpc-rapira"].rss), null],
        },
        "hello-rapira-dispatcher": {
          capacity: [null, null, paired(SUMMARY_B["hello-rapira-dispatcher"].capacity)],
          p99: [null, null, paired(SUMMARY_B["hello-rapira-dispatcher"].p99)],
          rss: [null, null, paired(SUMMARY_B["hello-rapira-dispatcher"].rss)],
        },
        "hello-rapira-worker": {
          capacity: [start(SUMMARY_C[HELLO].capacity), paired(SUMMARY_A[HELLO].capacity), paired(SUMMARY_B[HELLO].capacity)],
          p99: [start(SUMMARY_C[HELLO].p99), paired(SUMMARY_A[HELLO].p99), paired(SUMMARY_B[HELLO].p99)],
          rss: [start(SUMMARY_C[HELLO].rss), paired(SUMMARY_A[HELLO].rss), paired(SUMMARY_B[HELLO].rss)],
        },
      },
    },
  },
  {
    name: "no runs",
    runs: [],
    expected: { labels: [], dates: [], links: [], titles: [], baseline: "", origin: "", epochs: [], bases: [], rounds: [], targets: {} },
  },
];

const SERIES_CAB = SERIES_CASES[0].expected;

const BASELINE_CASES = [
  {
    name: "a run of another base build compares its new median with the first run",
    runs: [makeRun("A", "outside", 50, 100), makeRun("B", "X", 105, 95), makeRun("C", "B", 80, 88)],
    values: [0, -5, -12],
    paired: [false, false, false],
    initial: [true, false, false],
    start: "A",
    startNew: 100,
  },
  {
    name: "a run of the baseline build gives its paired delta",
    runs: [makeRun("A", "outside", 50, 100), makeRun("B", "A", 105, 95), makeRun("C", "B", 80, 88)],
    values: [0, -9.5238, -12],
    paired: [false, true, false],
    initial: [true, null, false],
    start: "A",
    startNew: 100,
  },
  {
    name: "the p99 runs from #150 to #156",
    measure: "p99",
    runs: [
      makeRun("A", "outside", 5680, 5798, { measure: "p99" }),
      makeRun("B", "A", 5940, 5721, { measure: "p99" }),
      makeRun("C", "B", 5606, 6650, { measure: "p99" }),
      makeRun("D", "C", 5462, 5912, { measure: "p99" }),
      makeRun("E", "D", 4222, 4181, { measure: "p99" }),
    ],
    values: [0, -3.6869, 14.6947, 1.9662, -27.8889],
    paired: [false, true, false, false, false],
    initial: [true, null, false, false, false],
    start: "A",
    startNew: 5798,
  },
  {
    name: "an A/A rerun of the baseline build is a paired point",
    runs: [makeRun("A", "outside", 50, 100), makeRun("A", "A", 98, 102)],
    values: [0, 4.0816],
    paired: [false, true],
    initial: [true, null],
    start: "A",
    startNew: 100,
  },
  {
    name: "zero capacity is a complete regression",
    runs: [makeRun("A", "outside", 50, 100), makeRun("B", "X", 100, 0)],
    values: [0, -100],
    paired: [false, false],
    initial: [true, false],
    start: "A",
    startNew: 100,
  },
  {
    name: "a zero new median cannot be the start",
    runs: [makeRun("A", "outside", 50, 0), makeRun("B", "X", 100, 100), makeRun("C", "B", 100, 50)],
    values: [-100, 0, -50],
    paired: [false, false, false],
    initial: [false, true, false],
    start: "B",
    startNew: 100,
  },
  {
    name: "missing pairs give a gap",
    runs: [makeRun("A", "outside", 50, 100), makeRun("B", "X", 100, 100, { pairs: 0 }), makeRun("C", "B", 100, 90)],
    values: [0, null, -10],
    paired: [false, null, false],
    initial: [true, null, false],
    start: "A",
    startNew: 100,
  },
  {
    name: "missing pairs in the first run start the measure at its first value",
    runs: [makeRun("A", "outside", 50, 100, { pairs: 0 }), makeRun("B", "X", 100, 100), makeRun("C", "B", 100, 110)],
    values: [null, 0, 10],
    paired: [null, false, false],
    initial: [null, true, false],
    start: "B",
    startNew: 100,
  },
  {
    name: "a paired point needs no start",
    runs: [makeRun("A", "outside", 50, 100, { pairs: 0 }), makeRun("B", "A", 100, 110)],
    values: [null, 10],
    paired: [null, true],
    initial: [null, null],
    start: "A",
    startNew: 100,
  },
];

const TONE_CASES = [
  { name: "capacity at +2.5% floor is better", point: makePoint(3, 2.5, 2.0, 3.5), target: HELLO, measure: "capacity", rounds: 3, expected: "better" },
  { name: "capacity at -2.5% floor is worse", point: makePoint(3, -2.5, -3.5, -2.0), target: HELLO, measure: "capacity", rounds: 3, expected: "worse" },
  { name: "capacity under floor is gray", point: makePoint(3, 2.4, 2.0, 2.9), target: HELLO, measure: "capacity", rounds: 3, expected: "" },
  { name: "hello p99 at +3.0% floor is worse", point: makePoint(3, 3.0, 2.0, 4.0), target: HELLO, measure: "p99", rounds: 3, expected: "worse" },
  { name: "hello p99 at -3.0% floor is better", point: makePoint(3, -3.0, -4.0, -2.0), target: HELLO, measure: "p99", rounds: 3, expected: "better" },
  { name: "hello p99 under floor is gray", point: makePoint(3, 2.9, 2.0, 4.0), target: HELLO, measure: "p99", rounds: 3, expected: "" },
  { name: "rss at +2.0% floor is worse", point: makePoint(3, 2.0, 1.5, 2.5), target: HELLO, measure: "rss", rounds: 3, expected: "worse" },
  { name: "rss at -2.0% floor is better", point: makePoint(3, -2.0, -2.5, -1.5), target: HELLO, measure: "rss", rounds: 3, expected: "better" },
  { name: "rss under floor is gray", point: makePoint(3, -1.9, -2.5, -1.5), target: HELLO, measure: "rss", rounds: 3, expected: "" },
  { name: "grpc p99 under 19.5% floor is gray", point: makePoint(3, 19.4, 17.0, 21.0), target: "grpc-rapira", measure: "p99", rounds: 3, expected: "" },
  { name: "grpc p99 at +19.5% floor is worse", point: makePoint(3, 19.5, 17.0, 21.0), target: "grpc-rapira", measure: "p99", rounds: 3, expected: "worse" },
  { name: "grpc p99 at -19.5% floor is better", point: makePoint(3, -19.5, -21.0, -17.0), target: "grpc-rapira", measure: "p99", rounds: 3, expected: "better" },
  { name: "grpc capacity uses 2.5% floor", point: makePoint(3, 2.5, 2.0, 3.5), target: "grpc-rapira", measure: "capacity", rounds: 3, expected: "better" },
  { name: "web dispatcher rss under 11.0% floor is gray", point: makePoint(3, 10.9, 9.0, 12.0), target: "web-rapira-dispatcher", measure: "rss", rounds: 3, expected: "" },
  { name: "web dispatcher rss at +11.0% floor is worse", point: makePoint(3, 11.0, 9.0, 12.0), target: "web-rapira-dispatcher", measure: "rss", rounds: 3, expected: "worse" },
  { name: "web worker rss under 3.5% floor is gray", point: makePoint(3, -3.4, -4.0, -2.0), target: "web-rapira-worker", measure: "rss", rounds: 3, expected: "" },
  { name: "web worker rss at -3.5% floor is better", point: makePoint(3, -3.5, -4.0, -2.0), target: "web-rapira-worker", measure: "rss", rounds: 3, expected: "better" },
  { name: "db dispatcher capacity under 4.0% floor is gray", point: makePoint(3, 3.9, 2.0, 5.0), target: "db-rapira-dispatcher", measure: "capacity", rounds: 3, expected: "" },
  { name: "db dispatcher capacity at +4.0% floor is better", point: makePoint(3, 4.0, 2.0, 5.0), target: "db-rapira-dispatcher", measure: "capacity", rounds: 3, expected: "better" },
  { name: "db worker capacity uses 2.5% floor", point: makePoint(3, 2.5, 2.0, 3.5), target: "db-rapira-worker", measure: "capacity", rounds: 3, expected: "better" },
  { name: "db dispatcher fiber capacity under 2.5% floor is gray", point: makePoint(3, 2.4, 2.0, 3.5), target: "db-rapira-dispatcher-fiber", measure: "capacity", rounds: 3, expected: "" },
  { name: "db dispatcher fiber capacity uses 2.5% floor", point: makePoint(3, 2.5, 2.0, 3.5), target: "db-rapira-dispatcher-fiber", measure: "capacity", rounds: 3, expected: "better" },
  { name: "grpc otel on p99 under 19.5% floor is gray", point: makePoint(3, 19.4, 17.0, 21.0), target: "grpc-rapira-otel-on", measure: "p99", rounds: 3, expected: "" },
  { name: "grpc otel on p99 at +19.5% floor is worse", point: makePoint(3, 19.5, 17.0, 21.0), target: "grpc-rapira-otel-on", measure: "p99", rounds: 3, expected: "worse" },
  { name: "web dispatcher otel on rss under 11.0% floor is gray", point: makePoint(3, 10.9, 9.0, 12.0), target: "web-rapira-dispatcher-otel-on", measure: "rss", rounds: 3, expected: "" },
  { name: "web dispatcher otel on rss at +11.0% floor is worse", point: makePoint(3, 11.0, 9.0, 12.0), target: "web-rapira-dispatcher-otel-on", measure: "rss", rounds: 3, expected: "worse" },
  { name: "fewer pairs than rounds is gray", point: makePoint(2, 4.0, 3.5, 4.6), target: HELLO, measure: "capacity", rounds: 3, expected: "" },
  { name: "smallest delta at zero is gray", point: makePoint(3, 4.0, 0.0, 6.0), target: HELLO, measure: "capacity", rounds: 3, expected: "" },
  { name: "largest delta at zero is gray", point: makePoint(3, -12.0, -15.0, 0.0), target: HELLO, measure: "p99", rounds: 3, expected: "" },
  { name: "deltas crossing zero is gray", point: makePoint(3, 2.5, -0.5, 2.6), target: HELLO, measure: "rss", rounds: 3, expected: "" },
  {
    name: "null rounds stays gray even with paired points",
    point: makePoint(1, 5.0, 4.0, 6.0),
    target: HELLO,
    measure: "capacity",
    rounds: null,
    expected: "",
  },
  { name: "1 pair in a 1-round suite colors", point: makePoint(1, -11.0, -11.0, -11.0), target: HELLO, measure: "p99", rounds: 1, expected: "better" },
  { name: "null point is gray", point: null, target: HELLO, measure: "p99", rounds: 3, expected: "" },
  { name: "two-rig point above floor is gray", point: makePoint(3, -15.7, -16.0, -15.0, false), target: "grpc-rapira", measure: "capacity", rounds: 3, expected: "" },
];

function line(text, tone = "") {
  return { text, tone };
}

const TOOLTIP_CASES = [
  {
    name: "start shows change line and gray delta",
    target: HELLO,
    measure: "capacity",
    index: 0,
    expected: [
      line("2026-09-25 01:00 UTC - #100"),
      line("Baseline"),
      line("new 100,000 vs base 97,000 req/s"),
      line("change vs ccccccc in run #100 (100,000 req/s) 0.0% (starting point)"),
      line("delta vs eeeeeee +3.0% (min +2.6%, max +3.4%, 3 pairs)"),
    ],
  },
  {
    name: "capacity with pull request title and better tone",
    target: HELLO,
    measure: "capacity",
    index: 1,
    expected: [
      line("2026-09-26 01:00 UTC - #101"),
      line("Faster hello"),
      line("new 104,000 vs base 100,000 req/s"),
      line("delta vs ccccccc +4.0% (min +3.5%, max +4.6%, 3 pairs)", "better"),
    ],
  },
  {
    name: "p99 without pull request and 2 of 3 pairs",
    target: HELLO,
    measure: "p99",
    index: 2,
    expected: [
      line("2026-09-27 01:00 UTC - bbbbbbb"),
      line("new 1.05 vs base 1.20 ms"),
      line("delta vs ccccccc -12.5% (min -14.0%, max -11.0%, 2 pairs)"),
    ],
  },
  {
    name: "RSS worse with one flag",
    target: HELLO,
    measure: "rss",
    index: 1,
    expected: [
      line("2026-09-26 01:00 UTC - #101"),
      line("Faster hello"),
      line("new 204.0 vs base 200.0 MiB"),
      line("delta vs ccccccc +2.0% (min +1.5%, max +2.5%, 3 pairs)", "worse"),
      line("loader_skew"),
    ],
  },
  {
    name: "capacity crossing zero with two flags",
    target: "grpc-rapira",
    measure: "capacity",
    index: 1,
    expected: [
      line("2026-09-26 01:00 UTC - #101"),
      line("Faster hello"),
      line("new 150,750 vs base 150,000 req/s"),
      line("delta vs ccccccc +0.5% (min -0.8%, max +1.2%, 3 pairs)"),
      line("loader_busy, not_saturated"),
    ],
  },
  {
    name: "singular pair label",
    target: "hello-rapira-dispatcher",
    measure: "capacity",
    index: 2,
    expected: [
      line("2026-09-27 01:00 UTC - bbbbbbb"),
      line("new 24,000 vs base 25,000 req/s"),
      line("delta vs ccccccc -4.0% (min -4.0%, max -4.0%, 1 pair)"),
    ],
  },
];

const VISIBLE_CASES = [
  {
    name: "old entry and smoke entry dropped, sorted by started",
    entries: [entry(RUN_B), OLD_ENTRY, entry(RUN_S), entry(RUN_A), entry(RUN_C)],
    expected: [entry(RUN_C), entry(RUN_A), entry(RUN_B)],
  },
  {
    name: "schema 3 entry dropped",
    entries: [{ ...entry(RUN_A), schema: "rapira-bench-run/3" }, entry(RUN_B)],
    expected: [entry(RUN_B)],
  },
  {
    name: "schema 2 entry dropped",
    entries: [{ ...entry(RUN_A), schema: "rapira-bench-run/2" }, entry(RUN_B)],
    expected: [entry(RUN_B)],
  },
  {
    name: "only old entries",
    entries: [OLD_ENTRY],
    expected: [],
  },
  {
    name: "equal timestamps preserve input order",
    entries: [entry(RUN_A), { ...entry(RUN_B), started: RUN_A.started }],
    expected: [entry(RUN_A), { ...entry(RUN_B), started: RUN_A.started }],
  },
];

const LABEL_CASES = [
  { name: "run with a pull request", run: RUN_A, label: "#101", link: "https://github.com/rapira-rs/rapira/pull/101" },
  { name: "run without a pull request", run: RUN_B, label: "bbbbbbb", link: COMMIT_B },
  {
    name: "run with javascript pr url falls back to commit url",
    run: { ...RUN_A, rapira: { ...RUN_A.rapira, pr: { number: 101, url: "javascript:alert(1)", title: "Bad" } } },
    label: "#101",
    link: "https://github.com/rapira-rs/rapira/commit/" + RUN_A.rapira.sha,
  },
];

for (const c of SERIES_CASES) {
  test("targetSeries: " + c.name, () => {
    const series = board.targetSeries(c.runs);
    assert.deepEqual(series, c.expected);
    assert.deepEqual(Object.keys(series.targets), Object.keys(c.expected.targets));
  });
}

for (const c of BASELINE_CASES) {
  test("baseline: " + c.name, () => {
    const series = board.targetSeries(c.runs);
    const points = series.targets[HELLO][c.measure || "capacity"];
    assert.equal(series.baseline, "A");
    assert.equal(points.length, c.values.length);
    points.forEach((pt, i) => {
      if (c.values[i] === null) {
        assert.equal(pt, null);
        return;
      }
      assert.ok(Math.abs(pt.change_pct - c.values[i]) < 1e-3, `${pt.change_pct} vs ${c.values[i]}`);
      assert.equal(pt.paired, c.paired[i]);
      if (!c.paired[i]) {
        assert.equal(pt.initial, c.initial[i]);
        assert.equal(pt.start_sha, c.start);
        assert.equal(pt.start_label, c.start.slice(0, 7));
        assert.equal(pt.start_new, c.startNew);
      }
    });
  });
}

for (const c of TONE_CASES) {
  test("tone: " + c.name, () => {
    assert.equal(board.tone(c.point, c.target, c.measure, c.rounds), c.expected);
  });
}

for (const c of TOOLTIP_CASES) {
  test("tooltipLines: " + c.name, () => {
    assert.deepEqual(board.tooltipLines(SERIES_CAB, c.target, c.measure, c.index), c.expected);
  });
}

for (const c of VISIBLE_CASES) {
  test("visibleRuns: " + c.name, () => {
    assert.deepEqual(board.visibleRuns(c.entries), c.expected);
  });
}

const EPOCH_CASES = [
  {
    name: "two consecutive runs with a new base start a paired epoch",
    runs: [
      makeRun("A", "outside", 50, 100),
      makeRun("R1", "A", 100, 110),
      makeRun("R2", "A", 100, 120),
      makeRun("R3", "B2", 120, 126),
      makeRun("R4", "B2", 120, 132),
    ],
    origin: "A",
    baseline: "B2",
    epochs: [{ index: 3, baseline: "B2" }],
    paired: [false, true, true, true, true],
    values: [0, 10, 20, 5, 10],
  },
  {
    name: "two baseline rotations produce two epoch boundaries",
    runs: [
      makeRun("A", "outside", 50, 100),
      makeRun("R1", "A", 100, 110),
      makeRun("R2", "B2", 110, 121),
      makeRun("R3", "B2", 110, 99),
      makeRun("R4", "B3", 200, 210),
      makeRun("R5", "B3", 200, 220),
    ],
    origin: "A",
    baseline: "B3",
    epochs: [{ index: 2, baseline: "B2" }, { index: 4, baseline: "B3" }],
    paired: [false, true, true, true, true, true],
    values: [0, 10, 10, -10, 5, 10],
  },
  {
    name: "a temporary base detour before returning to origin stays cross-rig",
    runs: [
      makeRun("A", "outside", 50, 100),
      makeRun("R1", "A", 100, 110),
      makeRun("R2", "TEMP", 100, 115),
      makeRun("R3", "TEMP", 100, 120),
      makeRun("R4", "A", 100, 125),
    ],
    origin: "A",
    baseline: "A",
    epochs: [],
    paired: [false, true, false, false, true],
    values: [0, 10, 15, 20, 25],
  },
  {
    name: "single run uses its base build as a paired origin baseline",
    runs: [makeRun("R1", "B1", 100, 105)],
    origin: "B1",
    baseline: "B1",
    epochs: [],
    paired: [true],
    values: [5],
  },
  {
    name: "initial fixed-baseline runs stay paired against their shared base build",
    runs: [
      makeRun("R1", "B1", 100, 105),
      makeRun("R2", "B1", 100, 96),
    ],
    origin: "B1",
    baseline: "B1",
    epochs: [],
    paired: [true, true],
    values: [5, -4],
  },
  {
    name: "baseline rotation after an initial fixed-baseline series starts a second epoch",
    runs: [
      makeRun("R1", "B1", 100, 105),
      makeRun("R2", "B1", 100, 110),
      makeRun("R3", "B2", 200, 210),
      makeRun("R4", "B2", 200, 190),
    ],
    origin: "B1",
    baseline: "B2",
    epochs: [{ index: 2, baseline: "B2" }],
    paired: [true, true, true, true],
    values: [5, 10, 5, -5],
  },
];

const PERCENT_CASES = [
  { name: "negative value rounding to zero drops minus sign", value: -0.04, expected: "0.0%" },
  { name: "negative zero drops minus sign", value: -0, expected: "0.0%" },
  { name: "positive value rounding to zero drops plus sign", value: 0.04, expected: "0.0%" },
  { name: "positive value keeps plus sign", value: 0.06, expected: "+0.1%" },
  { name: "negative value keeps minus sign", value: -0.06, expected: "-0.1%" },
];

const CATEGORY_CASES = [
  { name: "web dispatcher belongs to web", target: "web-rapira-dispatcher", expected: "web" },
  { name: "db worker belongs to db", target: "db-rapira-worker", expected: "db" },
  { name: "hello static belongs to hello", target: "hello-rapira-dispatcher-static", expected: "hello" },
  { name: "hello otel belongs to hello", target: "hello-rapira-dispatcher-otel-on", expected: "hello" },
  { name: "web otel belongs to web", target: "web-rapira-dispatcher-otel-off", expected: "web" },
  { name: "grpc target belongs to grpc", target: "grpc-rapira", expected: "grpc" },
  { name: "grpc otel belongs to grpc", target: "grpc-rapira-otel-on", expected: "grpc" },
  { name: "unknown prefix belongs to other", target: "custom-app", expected: "other" },
];

const TARGET_META_CASES = [
  { name: "web dispatcher metadata", target: "web-rapira-dispatcher", expected: { category: "web", subtitle: "Mixed HTTP · dispatcher" } },
  { name: "db worker metadata", target: "db-rapira-worker", expected: { category: "db", subtitle: "PostgreSQL · worker" } },
  { name: "db dispatcher fiber metadata", target: "db-rapira-dispatcher-fiber", expected: { category: "db", subtitle: "PostgreSQL · dispatcher + fiber" } },
  { name: "hello dispatcher static metadata", target: "hello-rapira-dispatcher-static", expected: { category: "hello", subtitle: "Hello HTTP · dispatcher + static" } },
  { name: "hello dispatcher otel on metadata", target: "hello-rapira-dispatcher-otel-on", expected: { category: "hello", subtitle: "Hello HTTP · dispatcher + otel + on" } },
  { name: "web dispatcher otel off metadata", target: "web-rapira-dispatcher-otel-off", expected: { category: "web", subtitle: "Mixed HTTP · dispatcher + otel + off" } },
  { name: "grpc target metadata", target: "grpc-rapira", expected: { category: "grpc", subtitle: "gRPC echo · dispatcher" } },
  { name: "grpc otel off metadata", target: "grpc-rapira-otel-off", expected: { category: "grpc", subtitle: "gRPC echo · dispatcher + otel + off" } },
  { name: "grpc otel on metadata", target: "grpc-rapira-otel-on", expected: { category: "grpc", subtitle: "gRPC echo · dispatcher + otel + on" } },
  { name: "unknown multi-part target metadata", target: "custom-app", expected: { category: "other", subtitle: "Benchmark · app" } },
  { name: "single-part target metadata", target: "single", expected: { category: "other", subtitle: "Benchmark" } },
];

const RANK_ROWS = [
  {
    name: "hello-rapira-worker",
    category: "hello",
    capacity: { value: 400000, delta_pct: 2.6, tone: "better" },
    p99: { value: 3800, delta_pct: 2.7, tone: "" },
    rss: { value: 56000, delta_pct: 1.8, tone: "" },
  },
  {
    name: "web-rapira-dispatcher",
    category: "web",
    capacity: { value: 100000, delta_pct: 0.0, tone: "" },
    p99: { value: 2000, delta_pct: 0.0, tone: "" },
    rss: { value: 196608, delta_pct: 0.0, tone: "" },
  },
  {
    name: "db-rapira-dispatcher",
    category: "db",
    capacity: { value: 40000, delta_pct: 0.0, tone: "" },
    p99: { value: 2500, delta_pct: 0.0, tone: "" },
    rss: { value: 65536, delta_pct: 0.0, tone: "" },
  },
];

const RANK_EDGE_ROWS = [
  { name: "beta-target", category: "other", capacity: { value: 50000, delta_pct: 0, tone: "" }, p99: null, rss: { value: 0, delta_pct: 0, tone: "" } },
  { name: "alpha-target", category: "other", capacity: { value: 50000, delta_pct: 0, tone: "" }, p99: { value: 0, delta_pct: 0, tone: "" }, rss: null },
  { name: "zero-cap", category: "other", capacity: { value: 0, delta_pct: -100, tone: "worse" }, p99: { value: 1500, delta_pct: 0, tone: "" }, rss: { value: 40000, delta_pct: 0, tone: "" } },
  { name: "missing-cap", category: "other", capacity: null, p99: { value: 3000, delta_pct: 0, tone: "" }, rss: { value: 20000, delta_pct: 0, tone: "" } },
];

const RANK_CASES = [
  {
    name: "capacity sorts descending and scales bars to fastest target",
    rows: RANK_ROWS,
    category: "all",
    metric: "capacity",
    order: ["hello-rapira-worker", "web-rapira-dispatcher", "db-rapira-dispatcher"],
    ranks: [1, 2, 3],
    barPcts: [100, 25, 10],
    sharePcts: [100, 25, 10],
  },
  {
    name: "p99 sorts ascending and scales bars to highest latency",
    rows: RANK_ROWS,
    category: "all",
    metric: "p99",
    order: ["web-rapira-dispatcher", "db-rapira-dispatcher", "hello-rapira-worker"],
    ranks: [1, 2, 3],
    barPcts: [(2000 / 3800) * 100, (2500 / 3800) * 100, 100],
    sharePcts: [null, null, null],
  },
  {
    name: "rss sorts ascending and filters by category",
    rows: RANK_ROWS,
    category: "db",
    metric: "rss",
    order: ["db-rapira-dispatcher"],
    ranks: [1],
    barPcts: [100],
    sharePcts: [null],
  },
  {
    name: "capacity breaks ties alphabetically, ranks zero last, and leaves null unranked",
    rows: RANK_EDGE_ROWS,
    category: "all",
    metric: "capacity",
    order: ["alpha-target", "beta-target", "zero-cap", "missing-cap"],
    ranks: [1, 2, 3, null],
    barPcts: [100, 100, 0, 0],
    sharePcts: [100, 100, 0, null],
  },
  {
    name: "p99 treats null and zero as unranked sorted by name",
    rows: RANK_EDGE_ROWS,
    category: "all",
    metric: "p99",
    order: ["zero-cap", "missing-cap", "alpha-target", "beta-target"],
    ranks: [1, 2, null, null],
    barPcts: [50, 100, 0, 0],
    sharePcts: [null, null, null, null],
  },
  {
    name: "all-zero capacities stay ranked without NaN bar percentages",
    rows: [{ name: "only-zero", category: "other", capacity: { value: 0, delta_pct: -100, tone: "worse" }, p99: null, rss: null }],
    category: "all",
    metric: "capacity",
    order: ["only-zero"],
    ranks: [1],
    barPcts: [0],
    sharePcts: [null],
  },
];

const LATEST_SNAPSHOT_CASES = [
  {
    name: "skips zero-pair targets and exposes latest run metadata",
    runs: [RUN_C, RUN_A, RUN_B],
    expected: {
      label: "bbbbbbb",
      link: COMMIT_B,
      base: "ccccccc",
      runCount: 3,
      categories: ["hello"],
      targets: ["hello-rapira-dispatcher", "hello-rapira-worker"],
      capacityTone: { "hello-rapira-dispatcher": "", "hello-rapira-worker": "" },
    },
  },
  {
    name: "cross-rig latest run keeps zero capacity and same-rig tone",
    runs: [makeRun("A000000", "outside", 50, 0), makeRun("B000000", "X123456", 100, 0)],
    expected: {
      label: "B000000",
      link: "https://github.com/rapira-rs/rapira/commit/B000000",
      base: "X123456",
      runCount: 2,
      categories: ["hello"],
      targets: [HELLO],
      capacityTone: { [HELLO]: "worse" },
      capacityValue: { [HELLO]: 0 },
    },
  },
  {
    name: "no runs returns null",
    runs: [],
    expected: null,
  },
];

for (const c of LABEL_CASES) {
  test("label and link: " + c.name, () => {
    assert.equal(board.runLabel(c.run), c.label);
    assert.equal(board.runLink(c.run), c.link);
  });
}

for (const c of EPOCH_CASES) {
  test("epoch: " + c.name, () => {
    const series = board.targetSeries(c.runs);
    assert.equal(series.origin, c.origin);
    assert.equal(series.baseline, c.baseline);
    assert.deepEqual(series.epochs, c.epochs);
    const points = series.targets[HELLO].capacity;
    assert.deepEqual(points.map((pt) => pt.paired), c.paired);
    points.forEach((pt, i) => {
      assert.ok(Math.abs(pt.change_pct - c.values[i]) < 1e-3, `${pt.change_pct} vs ${c.values[i]}`);
    });
  });
}

for (const c of PERCENT_CASES) {
  test("percent: " + c.name, () => {
    assert.equal(board.percent(c.value), c.expected);
  });
}

for (const c of CATEGORY_CASES) {
  test("targetCategory: " + c.name, () => {
    assert.equal(board.targetCategory(c.target), c.expected);
  });
}

for (const c of TARGET_META_CASES) {
  test("targetMeta: " + c.name, () => {
    assert.deepEqual(board.targetMeta(c.target), c.expected);
  });
}

for (const c of RANK_CASES) {
  test("rankResults: " + c.name, () => {
    const ranked = board.rankResults(c.rows, c.category, c.metric);
    assert.deepEqual(ranked.map((r) => r.name), c.order);
    ranked.forEach((row, i) => {
      assert.equal(row.rank, c.ranks[i]);
      assert.ok(Math.abs(row.barPct - c.barPcts[i]) < 1e-6, `${row.barPct} vs ${c.barPcts[i]}`);
      if (c.sharePcts[i] === null) {
        assert.equal(row.sharePct, null);
      } else {
        assert.ok(Math.abs(row.sharePct - c.sharePcts[i]) < 1e-6, `${row.sharePct} vs ${c.sharePcts[i]}`);
      }
    });
  });
}

for (const c of LATEST_SNAPSHOT_CASES) {
  test("latestSnapshot: " + c.name, () => {
    const snap = board.latestSnapshot(c.runs, board.targetSeries(c.runs));
    if (c.expected === null) {
      assert.equal(snap, null);
      return;
    }
    assert.equal(snap.label, c.expected.label);
    assert.equal(snap.link, c.expected.link);
    assert.equal(snap.base, c.expected.base);
    assert.equal(snap.runCount, c.expected.runCount);
    assert.deepEqual(snap.categories, c.expected.categories);
    assert.deepEqual(snap.rows.map((r) => r.name), c.expected.targets);
    for (const [name, expectedTone] of Object.entries(c.expected.capacityTone)) {
      const row = snap.rows.find((r) => r.name === name);
      assert.equal(row.capacity.tone, expectedTone);
      if (c.expected.capacityValue && name in c.expected.capacityValue) {
        assert.equal(row.capacity.value, c.expected.capacityValue[name]);
      }
    }
  });
}

test("formatInt and formatMeasure format table values consistently", () => {
  assert.equal(board.formatInt(460955.4), "460,955");
  assert.equal(board.formatMeasure("capacity", 104000), "104,000");
  assert.equal(board.formatMeasure("p99", 1050), "1.05 ms");
  assert.equal(board.formatMeasure("rss", 208896), "204.0 MiB");
  assert.equal(board.formatMeasure("capacity", null), "-");
});

test("theme definitions stay aligned across themes.css, theme.js, and index.html", () => {
  const boardDir = path.join(__dirname, "..", "board");
  const css = fs.readFileSync(path.join(boardDir, "themes.css"), "utf8");
  const html = fs.readFileSync(path.join(boardDir, "index.html"), "utf8");
  const { THEMES } = require("../board/theme.js");
  const blockRe = /\[data-theme="([^"]+)"\]\s*\{([^}]+)\}/g;
  const cssThemes = new Map();
  let match;
  while ((match = blockRe.exec(css)) !== null) {
    const vars = {};
    for (const line of match[2].matchAll(/(--[\w-]+):\s*([^;]+);/g)) {
      vars[line[1]] = line[2].trim();
    }
    const scheme = /color-scheme:\s*(light|dark);/.exec(match[2])[1];
    cssThemes.set(match[1], { scheme, vars });
  }
  const dMatch = /var\s+d\s*=\s*(\{[^}]+\})/.exec(html);
  const bMatch = /var\s+b\s*=\s*(\{[^}]+\})/.exec(html);
  assert.ok(dMatch, "missing scheme map var d in index.html");
  assert.ok(bMatch, "missing bg map var b in index.html");
  const htmlSchemes = JSON.parse(dMatch[1]);
  const htmlBgs = JSON.parse(bMatch[1]);

  const buttons = new Map();
  for (const btnMatch of html.matchAll(/<button\b[^>]*\bclass="theme-option"[^>]*>([\s\S]*?)<\/button>/g)) {
    const pickMatch = /\bdata-theme-pick="([^"]+)"/.exec(btnMatch[0]);
    assert.ok(pickMatch, `missing data-theme-pick on ${btnMatch[0]}`);
    const swatchMatch = /<span\s+class="theme-swatches"[^>]*>([\s\S]*?)<\/span>\s*<span\s+class="theme-name">/.exec(btnMatch[1]);
    assert.ok(swatchMatch, `missing swatches for ${pickMatch[1]}`);
    const colors = [...swatchMatch[1].matchAll(/background:(#[0-9a-f]{6})/gi)].map((m) => m[1].toLowerCase());
    assert.ok(!buttons.has(pickMatch[1]), `duplicate theme button for ${pickMatch[1]}`);
    buttons.set(pickMatch[1], colors);
  }

  const expectedKeys = [...cssThemes.keys()].sort();
  assert.equal(expectedKeys.length, 10);
  assert.deepEqual(Object.keys(THEMES).sort(), expectedKeys);
  assert.deepEqual(Object.keys(htmlSchemes).sort(), expectedKeys);
  assert.deepEqual(Object.keys(htmlBgs).sort(), expectedKeys);
  assert.deepEqual([...buttons.keys()].sort(), expectedKeys);

  for (const [id, { scheme, vars }] of cssThemes.entries()) {
    assert.deepEqual(THEMES[id], { scheme, bg: vars["--bg"] }, `theme.js mismatch for ${id}`);
    assert.equal(htmlSchemes[id], scheme, `index.html scheme mismatch for ${id}`);
    assert.equal(htmlBgs[id], vars["--bg"], `index.html bg mismatch for ${id}`);
    assert.deepEqual(
      buttons.get(id),
      [vars["--bg"], vars["--surface"], vars["--accent"], vars["--text"]].map((v) => v.toLowerCase()),
      `swatch mismatch for ${id}`,
    );
  }
});
