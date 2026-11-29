import { arr, isNum, type Num } from "./format";

/**
 * What the pipeline gives for totalling categories over any range of
 * trading days (metrics.category_flows). Single-day flows and merged values
 * (a share change spanning several days without shares between) are apart,
 * and each fund says which days it has shares, so a range can count only
 * values lying wholly inside it and name the funds it does not cover.
 */
export type CatFlows = {
  /** Trading days; every index below is a position in it. */
  cal: string[];
  /** Per day, the category's single-day flows (亿); null when none. */
  single: Record<string, Num[]>;
  /** [from, to, flow]: a merged value spanning days from..to. */
  merged: Record<string, [number, number, Num][]>;
  /** A fund: shares on `first` (-1: before the data began) and on every
   * day up to `last` except from..to-1 of each gap [from, to]. listed: the
   * store holds its shares since listing, so it did not exist before `first`. */
  funds: {
    cat: string;
    ex: string;
    first: number;
    last: number;
    gaps: [number, number][];
    listed?: boolean;
  }[];
};

export type Broad = {
  dates?: string[];
  cats?: string[];
  series?: Record<string, Num[]>;
  flows?: CatFlows;
};

/** A category's total over a range. value null: nothing observed while
 * funds are missing. missing: expected funds without shares on the day
 * before the range or on its last day. */
export type Total = { value: number | null; missing: number; funds: number };

export const YTD = "ytd";
/** A fund this many trading days behind the latest share of its exchange is
 * no longer expected (liquidated, delisted); its flows still count. */
export const STALE_DAYS = 5;

type Fund = CatFlows["funds"][number];

function observed(f: Fund, i: number): boolean {
  if (i === f.first) return true;
  if (i < f.first || i > f.last) return false;
  return !f.gaps.some(([a, b]) => i >= a && i < b);
}

/** The fund's last day with shares on or before day e; null before its first. */
function latest(f: Fund, e: number): number | null {
  if (e < f.first) return null;
  if (e >= f.last) return f.last;
  const gap = f.gaps.find(([a, b]) => e >= a && e < b);
  return gap ? gap[0] - 1 : e;
}

const round1 = (x: number) => Math.round(x * 10) / 10;

/** Category totals over trading days s..e (positions in flows.cal). */
export function rangeTotals(
  flows: CatFlows,
  cats: string[],
  s: number,
  e: number,
  stale = STALE_DAYS,
): Record<string, Total> {
  const exLast = new Map<string, number>();
  for (const f of flows.funds) {
    const l = latest(f, e);
    if (l !== null) exLast.set(f.ex, Math.max(exLast.get(f.ex) ?? l, l));
  }
  const expected = flows.funds.filter((f) => {
    const l = latest(f, e);
    return l !== null && l >= (exLast.get(f.ex) ?? l) - stale;
  });
  return Object.fromEntries(
    cats.map((c) => {
      let sum = 0;
      let seen = 0;
      arr(flows.single[c])
        .slice(s, e + 1)
        .forEach((x) => {
          if (isNum(x)) {
            sum += x;
            seen += 1;
          }
        });
      for (const [a, b, x] of arr(flows.merged[c]))
        if (a >= s && b <= e && isNum(x)) {
          sum += x;
          seen += 1;
        }
      const mine = expected.filter((f) => f.cat === c);
      // Nothing precedes the first day of the data: a range starting there
      // only needs the fund's shares from that day on. A listed fund (its
      // shares held since listing) first seen inside the range did not exist
      // before it; any other fund's first share may only be when the store
      // began holding it (Shenzhen snapshots, a Shanghai fund being seeded).
      const atStart = (f: Fund) =>
        (f.listed === true && f.first >= s - 1) ||
        (s === 0 ? f.first <= 0 : observed(f, s - 1));
      const missing = mine.filter(
        (f) => !(atStart(f) && observed(f, e)),
      ).length;
      const has = seen > 0 || (mine.length > 0 && missing === 0);
      return [
        c,
        { value: has ? round1(sum) : null, missing, funds: mine.length },
      ];
    }),
  );
}

/** A preset window: the last n trading days, or the latest year. */
export function presetRange(cal: string[], key: string): [number, number] {
  const e = cal.length - 1;
  if (key === YTD) {
    const year = cal[e]?.slice(0, 4) ?? "";
    return [
      Math.max(
        0,
        cal.findIndex((d) => d.startsWith(year)),
      ),
      e,
    ];
  }
  return [Math.max(0, e - Number(key) + 1), e];
}

/** A free range of calendar dates, narrowed to the trading days inside it. */
export function snapRange(
  cal: string[],
  start: string,
  end: string,
): [number, number] | null {
  const s = cal.findIndex((d) => d >= start);
  let e = -1;
  cal.forEach((d, i) => {
    if (d <= end) e = i;
  });
  return s < 0 || e < s ? null : [s, e];
}

/**
 * 20 days or year to date of a summary written before the pipeline gave
 * `flows`, summed from the daily category series as the page always did.
 * Its short windows would hide Shenzhen snapshot gaps, so none is offered.
 */
export function legacyTotals(
  broad: Broad | undefined,
  key: "20" | typeof YTD,
  asOf: string,
): Record<string, Total> {
  const dates = arr(broad?.dates);
  const firstYtd = dates.findIndex((d) => d.startsWith(asOf.slice(0, 4)));
  return Object.fromEntries(
    arr(broad?.cats).map((name) => {
      const s = arr(broad?.series?.[name]);
      const from =
        key === YTD
          ? firstYtd < 0
            ? s.length
            : firstYtd
          : Math.max(0, s.length - 20);
      const total = s
        .slice(from)
        .reduce<number>((t, x) => t + (isNum(x) ? x : 0), 0);
      return [name, { value: Math.round(total), missing: 0, funds: 0 }];
    }),
  );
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

/** Rows for the chosen range beside year to date, largest inflow first;
 * categories without a value in the range go last. */
export function catRows(
  cats: string[],
  range: Record<string, Total>,
  ytd: Record<string, Total>,
): CatRow[] {
  return cats
    .map((name) => ({
      name,
      value: range[name]?.value ?? null,
      missing: range[name]?.missing ?? 0,
      funds: range[name]?.funds ?? 0,
      ytd: ytd[name]?.value ?? null,
      ytdMissing: ytd[name]?.missing ?? 0,
      ytdFunds: ytd[name]?.funds ?? 0,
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
