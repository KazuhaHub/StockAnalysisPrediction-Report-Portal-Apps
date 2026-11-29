import { fireEvent, screen, waitFor } from "@testing-library/react";
import { expect, test, vi } from "vitest";
import { mount } from "./harness";
import { backend, summaries } from "./fixtures";
import {
  catRows,
  legacyTotals,
  presetRange,
  rangeTotals,
  snapRange,
  type CatFlows,
} from "../src/lib/etfWindows";

// Canvas is unavailable in jsdom: the stub exposes each series' name and values.
vi.mock("../src/components/EChart", () => ({
  EChart: ({
    label,
    option,
  }: {
    label: string;
    option: { series?: { name?: string; data?: unknown[] }[] };
  }) => (
    <div
      data-testid="chart"
      aria-label={label}
      data-option={JSON.stringify(
        (option.series ?? []).map((s) => ({
          name: s.name,
          data: (s.data ?? []).map((x) =>
            x && typeof x === "object" ? (x as { value: unknown }).value : x,
          ),
          labels: (s.data ?? []).map(
            (x) =>
              (x as { label?: { formatter?: string } } | null)?.label
                ?.formatter ?? null,
          ),
        })),
      )}
    />
  ),
}));

// Ten trading days. 510300 (Shanghai) has every share; 159919 (Shenzhen)
// was seen on days 0, 3 and 8; 159915 (Shenzhen) on days 0, 3 and 9.
const cal = [
  "2026-11-03",
  "2026-11-04",
  "2026-11-05",
  "2026-11-06",
  "2026-11-09",
  "2026-11-10",
  "2026-11-11",
  "2026-11-12",
  "2026-11-13",
  "2026-11-16",
];
function sample(): CatFlows {
  return {
    cal,
    single: {
      沪深300: [null, 10, 10, 10, 10, 10, 10, 10, 10, 10],
      创业板指: Array(10).fill(null),
    },
    merged: {
      沪深300: [
        [1, 3, 30],
        [4, 8, 50],
      ],
      创业板指: [
        [1, 3, 3],
        [4, 9, 60],
      ],
    },
    funds: [
      { cat: "沪深300", ex: "SH", first: 0, last: 9, gaps: [] },
      {
        cat: "沪深300",
        ex: "SZ",
        first: 0,
        last: 8,
        gaps: [
          [1, 3],
          [4, 8],
        ],
      },
      {
        cat: "创业板指",
        ex: "SZ",
        first: 0,
        last: 9,
        gaps: [
          [1, 3],
          [4, 9],
        ],
      },
    ],
  };
}
const cats = ["沪深300", "创业板指"];

test("one day: a merged value reaching back is no value, the uncovered fund is counted", () => {
  const t = rangeTotals(sample(), cats, 9, 9);
  expect(t.沪深300).toEqual({ value: 10, missing: 1, funds: 2 });
  expect(t.创业板指).toEqual({ value: null, missing: 1, funds: 1 });
});

test("a value reaching before the start is left out, one wholly inside counts", () => {
  expect(rangeTotals(sample(), cats, 8, 9).沪深300.value).toBe(20);
  const t = rangeTotals(sample(), cats, 3, 9);
  expect(t.沪深300).toEqual({ value: 120, missing: 1, funds: 2 });
  expect(t.创业板指).toEqual({ value: 60, missing: 1, funds: 1 });
});

test("a range observed at both ends misses nothing, even across a gap", () => {
  // 159919 has shares on days 3 and 8; its 4..8 value lies inside.
  const t = rangeTotals(sample(), cats, 4, 8);
  expect(t.沪深300).toEqual({ value: 100, missing: 0, funds: 2 });
});

test("a fund its exchange left behind is gone, but its flows still count", () => {
  const f = sample();
  f.funds[1] = { ...f.funds[1], last: 3, gaps: [[1, 3]] };
  f.merged.沪深300 = [[1, 3, 30]];
  expect(rangeTotals(f, cats, 9, 9, 2).沪深300).toEqual({
    value: 10,
    missing: 0,
    funds: 1,
  });
  expect(rangeTotals(f, cats, 1, 9, 2).沪深300.value).toBe(120);
});

test("a whole exchange behind is a gap, not gone funds", () => {
  const f = sample();
  f.funds[1] = { ...f.funds[1], last: 3, gaps: [[1, 3]] };
  f.funds[2] = { ...f.funds[2], last: 3, gaps: [[1, 3]] };
  const t = rangeTotals(f, cats, 9, 9, 2);
  expect(t.沪深300.missing).toBe(1);
  expect(t.创业板指.missing).toBe(1);
});

test("shares first seen after the start do not cover the range", () => {
  const f = sample();
  f.funds[2] = { cat: "创业板指", ex: "SZ", first: 6, last: 9, gaps: [] };
  f.single.创业板指 = [null, null, null, null, null, null, null, 1, 1, 1];
  f.merged.创业板指 = [];
  expect(rangeTotals(f, cats, 7, 9).创业板指).toEqual({
    value: 3,
    missing: 0,
    funds: 1,
  });
  expect(rangeTotals(f, cats, 3, 9).创业板指).toEqual({
    value: 3,
    missing: 1,
    funds: 1,
  });
  // A fund seen since before the data began covers all of it.
  f.funds[0] = { ...f.funds[0], first: -1 };
  expect(rangeTotals(f, cats, 0, 9).沪深300.missing).toBe(1); // 159919 still
  expect(
    rangeTotals({ ...f, funds: [f.funds[0]] }, cats, 0, 9).沪深300.missing,
  ).toBe(0);
});

test("a fund listed inside the range is not missing before it existed", () => {
  // A fund whose whole history the store holds (listed) did not exist before
  // its first share. Without the mark (a Shenzhen fund, whose first share may
  // only be when snapshots began, or a Shanghai fund still being seeded) the
  // same start still counts as missing.
  const f = sample();
  f.funds.push({
    cat: "创业板指",
    ex: "SH",
    first: 6,
    last: 9,
    gaps: [],
    listed: true,
  });
  expect(rangeTotals(f, cats, 3, 9).创业板指.missing).toBe(1); // 159915 only
  f.funds[3] = { ...f.funds[3], listed: undefined };
  expect(rangeTotals(f, cats, 3, 9).创业板指.missing).toBe(2);
});

test("a range from the first day of the data needs shares from that day on", () => {
  // Every fund here was first seen on day 0: nothing precedes it.
  const t = rangeTotals(sample(), cats, 0, 4);
  expect(t.沪深300).toEqual({ value: 70, missing: 1, funds: 2 }); // 159919: no day-4 share
  expect(rangeTotals(sample(), cats, 0, 3).沪深300.missing).toBe(0);
});

test("a range ending in the past asks for shares on its own last day", () => {
  // Day 5 lies inside 159919's 4..8 gap: it has no share that day.
  expect(rangeTotals(sample(), cats, 5, 5).沪深300).toEqual({
    value: 10,
    missing: 1,
    funds: 2,
  });
});

test("presets count trading days back from the latest day; ytd starts the year", () => {
  expect(presetRange(cal, "1")).toEqual([9, 9]);
  expect(presetRange(cal, "5")).toEqual([5, 9]);
  expect(presetRange(cal, "20")).toEqual([0, 9]);
  expect(
    presetRange(["2025-12-30", "2025-12-31", "2026-01-02"], "ytd"),
  ).toEqual([2, 2]);
});

test("a free range snaps inward to trading days", () => {
  expect(snapRange(cal, "2026-11-07", "2026-11-14")).toEqual([4, 8]);
  expect(snapRange(cal, "2026-11-07", "2026-11-08")).toBeNull();
});

test("an older summary still gives 20 days and year to date from the daily series", () => {
  const broad = {
    cats: ["a"],
    dates: ["2025-12-31", "2026-01-02", "2026-01-05"],
    series: { a: [5, 1, 2] },
  };
  expect(legacyTotals(broad, "20", "2026-01-05").a.value).toBe(8);
  expect(legacyTotals(broad, "ytd", "2026-01-05").a.value).toBe(3);
});

test("rows follow the chosen range, largest first, categories without a value last", () => {
  const rows = catRows(
    ["x", "y", "z"],
    {
      x: { value: 12.5, missing: 1, funds: 5 },
      y: { value: -3, missing: 0, funds: 3 },
      z: { value: null, missing: 2, funds: 2 },
    },
    {
      x: { value: -4000, missing: 0, funds: 5 },
      y: { value: 700, missing: 0, funds: 3 },
      z: { value: 250, missing: 1, funds: 2 },
    },
  );
  expect(rows.map((r) => [r.name, r.value, r.ytd])).toEqual([
    ["x", 12.5, -4000],
    ["y", -3, 700],
    ["z", null, 250],
  ]);
  expect(rows[0]).toMatchObject({ missing: 1, funds: 5 });
  expect(rows[2]).toMatchObject({ ytdMissing: 1, ytdFunds: 2 });
});

const etf = summaries.etf as { broad: Record<string, unknown> };

function chartSeries() {
  const chart = screen
    .getAllByTestId("chart")
    .find(
      (c) =>
        c.getAttribute("aria-label") === "By category: where the money goes",
    )!;
  return JSON.parse(chart.getAttribute("data-option")!) as {
    name: string;
    data: unknown[];
    labels: (string | null)[];
  }[];
}

async function withFlows(run: () => Promise<void>) {
  const saved = etf.broad;
  etf.broad = { ...saved, cats, flows: sample() };
  try {
    await mount(backend(), { path: "/etf" });
    await screen.findByText("Latest day 2026-11-16");
    await run();
  } finally {
    etf.broad = saved;
  }
}

test("the category chart switches window; year to date stays as the reference", () =>
  withFlows(async () => {
    // Defaults to 20 days, as before.
    await waitFor(() =>
      expect(chartSeries().map((s) => s.name)).toEqual([
        "Last 20 days",
        "Year to date",
      ]),
    );
    fireEvent.click(screen.getByText("1D"));
    await waitFor(() => expect(chartSeries()[0].name).toBe("Last 1 day"));
    // The y axis lists the last row first; no value is labelled, not zero.
    expect(chartSeries()[0].data).toEqual([0, 10]);
    expect(chartSeries()[0].labels).toEqual(["no data", null]);
    expect(screen.getByText(/some funds lack shares/i)).toBeTruthy();
  }));

test("a custom range opens a date range picker, starting from the last 20 days", () =>
  withFlows(async () => {
    expect(screen.queryByPlaceholderText("Start date")).toBeNull();
    fireEvent.click(screen.getByText("Custom"));
    await waitFor(() =>
      expect(chartSeries()[0].name).toBe("2026-11-03 ~ 2026-11-16"),
    );
    expect(screen.getByDisplayValue("2026-11-03")).toBeTruthy();
    expect(screen.getByDisplayValue("2026-11-16")).toBeTruthy();
  }));
