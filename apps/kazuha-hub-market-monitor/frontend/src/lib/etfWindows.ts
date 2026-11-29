import { arr, isNum, type Num } from "./format";

/** One window of per-category net flow (亿), as the pipeline writes it. */
export type CatWindow = {
  /** Trading days back from the latest data date, or "ytd". */
  key: string;
  days?: Num;
  start?: string;
  end?: string;
  /** null: no flow of the category lies wholly inside the window. */
  values?: Record<string, Num>;
  /** Funds whose shares do not cover the window (Shenzhen snapshot gaps). */
  missing?: Record<string, Num>;
  funds?: Record<string, Num>;
};

export type Broad = {
  dates?: string[];
  cats?: string[];
  series?: Record<string, Num[]>;
  windows?: CatWindow[];
};

export const YTD = "ytd";

/**
 * The category windows of a summary. A summary written before the pipeline
 * computed windows only gets 20 days and year to date, summed from the daily
 * category series as the page always did: its short windows would hide
 * Shenzhen snapshot gaps, so they are not offered.
 */
export function catWindows(
  broad: Broad | undefined,
  asOf: string,
): CatWindow[] {
  const given = arr(broad?.windows);
  if (given.length) return given;
  const dates = arr(broad?.dates);
  const year = asOf.slice(0, 4);
  const firstYtd = dates.findIndex((d) => d.startsWith(year));
  const sums = (from: (n: number) => number) =>
    Object.fromEntries(
      arr(broad?.cats).map((name) => {
        const s = arr(broad?.series?.[name]);
        const total = s
          .slice(from(s.length))
          .reduce<number>((t, x) => t + (isNum(x) ? x : 0), 0);
        return [name, Math.round(total)];
      }),
    );
  return [
    { key: "20", days: 20, values: sums((n) => Math.max(0, n - 20)) },
    {
      key: YTD,
      values: sums((n) => (firstYtd < 0 ? n : firstYtd)),
    },
  ];
}

export type CatRow = {
  name: string;
  value: number | null;
  missing: number;
  funds: number;
  ytd: number | null;
  ytdMissing: number;
  ytdFunds: number;
};

const count = (x: Num | undefined) => (isNum(x) ? x : 0);
const value = (x: Num | undefined) => (isNum(x) ? x : null);

/** Rows for the chosen window beside year to date, largest inflow first;
 * categories without a value in the window go last. */
export function catRows(
  cats: string[],
  windows: CatWindow[],
  key: string,
): CatRow[] {
  const w = windows.find((x) => x.key === key);
  const y = windows.find((x) => x.key === YTD);
  return cats
    .map((name) => ({
      name,
      value: value(w?.values?.[name]),
      missing: count(w?.missing?.[name]),
      funds: count(w?.funds?.[name]),
      ytd: value(y?.values?.[name]),
      ytdMissing: count(y?.missing?.[name]),
      ytdFunds: count(y?.funds?.[name]),
    }))
    .sort((a, b) =>
      a.value === null
        ? b.value === null
          ? 0
          : 1
        : b.value === null
          ? -1
          : b.value - a.value,
    );
}
