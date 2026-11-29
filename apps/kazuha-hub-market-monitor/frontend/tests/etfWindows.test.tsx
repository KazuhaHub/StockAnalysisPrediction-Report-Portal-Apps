import { fireEvent, screen, waitFor } from "@testing-library/react";
import { expect, test, vi } from "vitest";
import { mount } from "./harness";
import { backend, summaries } from "./fixtures";
import { catRows, catWindows } from "../src/lib/etfWindows";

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

const windows = [
  {
    key: "1",
    days: 1,
    start: "2026-11-16",
    end: "2026-11-16",
    values: { 沪深300: 12.5, 科创50: -3, 创业板指: null },
    missing: { 沪深300: 1, 科创50: 0, 创业板指: 2 },
    funds: { 沪深300: 5, 科创50: 3, 创业板指: 2 },
  },
  {
    key: "20",
    days: 20,
    start: "2026-10-20",
    end: "2026-11-16",
    values: { 沪深300: 100, 科创50: 300, 创业板指: 50 },
    missing: { 沪深300: 0, 科创50: 0, 创业板指: 0 },
    funds: { 沪深300: 5, 科创50: 3, 创业板指: 2 },
  },
  {
    key: "ytd",
    days: 214,
    start: "2026-01-05",
    end: "2026-11-16",
    values: { 沪深300: -4000, 科创50: 700, 创业板指: 250 },
    missing: { 沪深300: 0, 科创50: 0, 创业板指: 1 },
    funds: { 沪深300: 5, 科创50: 3, 创业板指: 2 },
  },
];
const cats = ["沪深300", "科创50", "创业板指"];

test("windows come from the summary when the pipeline computed them", () => {
  const got = catWindows({ cats, windows }, "2026-11-16");
  expect(got.map((w) => w.key)).toEqual(["1", "20", "ytd"]);
});

test("an older summary still gives 20 days and year to date from the daily series", () => {
  const got = catWindows(
    {
      cats: ["a"],
      dates: ["2025-12-31", "2026-01-02", "2026-01-05"],
      series: { a: [5, 1, 2] },
    },
    "2026-01-05",
  );
  expect(got.map((w) => [w.key, w.values?.a])).toEqual([
    ["20", 8],
    ["ytd", 3],
  ]);
});

test("rows follow the chosen window, largest first, categories without a value last", () => {
  const rows = catRows(cats, catWindows({ cats, windows }, ""), "1");
  expect(rows.map((r) => [r.name, r.value, r.ytd])).toEqual([
    ["沪深300", 12.5, -4000],
    ["科创50", -3, 700],
    ["创业板指", null, 250],
  ]);
  expect(rows[0]).toMatchObject({ missing: 1, funds: 5 });
  expect(rows[2]).toMatchObject({ ytdMissing: 1, ytdFunds: 2 });
  expect(catRows(cats, windows, "20").map((r) => r.name)).toEqual([
    "科创50",
    "沪深300",
    "创业板指",
  ]);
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

test("the category chart switches window; year to date stays as the reference", async () => {
  const saved = etf.broad;
  etf.broad = { ...saved, cats, windows };
  try {
    await mount(backend(), { path: "/etf" });
    await screen.findByText("Latest day 2026-11-16");
    // Defaults to 20 days, as before.
    await waitFor(() =>
      expect(chartSeries().map((s) => s.name)).toEqual([
        "Last 20 days",
        "Year to date",
      ]),
    );
    fireEvent.click(screen.getByText("1D"));
    await waitFor(() => expect(chartSeries()[0].name).toBe("Last 1 day"));
    // The y axis lists the last row first: values reversed.
    // A category without a value is labelled, not drawn as a zero flow.
    expect(chartSeries()[0].data).toEqual([0, -3, 12.5]);
    expect(chartSeries()[0].labels).toEqual(["no data", null, null]);
    expect(chartSeries()[1].data).toEqual([250, 700, -4000]);
    expect(
      screen.getByText(/some funds lack shares/i),
    ).toBeTruthy();
  } finally {
    etf.broad = saved;
  }
});
