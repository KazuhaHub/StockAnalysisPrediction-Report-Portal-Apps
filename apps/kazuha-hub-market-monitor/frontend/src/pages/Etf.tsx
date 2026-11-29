import { useMemo, useState } from "react";
import {
  Card,
  DatePicker,
  Descriptions,
  Empty,
  Select,
  Space,
  Tag,
} from "antd";
import dayjs, { type Dayjs } from "dayjs";
// The picker names weekdays and months through dayjs, in the panel language.
import "dayjs/locale/zh-cn";
import "dayjs/locale/zh-tw";
import { useNarrow } from "../lib/useNarrow";
import type { TableColumnsType } from "antd";
import { FoldSegmented } from "../components/FoldSegmented";
import { CardTable } from "../components/CardTable";
import { ByteSearch } from "../components/ByteSearch";
import { Panel, Panels } from "../components/Panels";
import { Dashboard } from "../components/Dashboard";
import { EChart } from "../components/EChart";
import { KpiRow, type KpiItem } from "../components/Kpi";
import { RowTable } from "../components/RowTable";
import { Signed } from "../components/Signed";
import { shown } from "../lib/status";
import { useVisual } from "../components/useVisual";
import { useCopy, type Copy } from "../lib/copy";
import { useRowValues } from "../lib/hooks";
import { escapeHtml } from "../lib/html";
import { arr, fill, fmt, isNum, signed, DASH, type Num } from "../lib/format";
import {
  catRows as catRowsOf,
  legacyTotals,
  presetRange,
  rangeTotals,
  snapRange,
  YTD,
  type Broad,
} from "../lib/etfWindows";

/** Windows of the category chart, in trading days; "custom" picks dates. */
const CAT_PRESETS = ["1", "2", "3", "5", "7", "20"];
const CUSTOM = "custom";
const DAY = "YYYY-MM-DD";

const DATA_DATE_KEYS = ["share", "nav", "amount", "index", "margin"] as const;

/** Names the source behind each "latest data date" key; unknown keys as is. */
function dataDateLabel(copy: Copy, key: string): string {
  return (DATA_DATE_KEYS as readonly string[]).includes(key)
    ? copy[`etf_date_${key}` as keyof Copy]
    : key;
}

type EtfSummary = {
  scope?: { universe?: string; n_codes?: Num; note?: string };
  current?: {
    last_date?: string;
    last_nf?: Num;
    /** Trading days the latest value spans; above 1 it is a merged value. */
    last_span?: Num;
    last_merged?: Num;
    last5?: Num;
    last20?: Num;
    ytd?: Num;
    idx_20d?: Num;
  };
  health?: {
    light?: string;
    label?: string;
    items?: { k: string; v?: string; note?: string; s?: Num }[];
  };
  runs_top?: { start: string; end: string; days?: Num; sum?: Num }[];
  series?: {
    dates?: string[];
    nf?: Num[];
    /** Trading days each value spans: above 1 the day has no share data of
     * its own and carries the whole change since the last observation. */
    nf_span?: Num[];
    nf_ma20?: Num[];
    idx?: Num[];
  };
  broad?: Broad;
  data_health?: Record<string, string | null>;
};
export type EtfRow = {
  code: string;
  name?: string;
  cat?: string;
  cum_ytd?: Num;
  cum20?: Num;
};

export function EtfPage() {
  const { copy } = useCopy();
  return (
    <Dashboard<EtfSummary> module="etf" title={copy.etfTitle}>
      {(ctx) => <EtfBody {...ctx} />}
    </Dashboard>
  );
}

function EtfBody({
  summary: e,
  date,
  asOf,
  revision,
}: {
  summary: EtfSummary;
  date: string;
  asOf: string;
  revision: number;
}) {
  const { copy } = useCopy();
  const v = useVisual();
  const c = e.current ?? {};
  const s = e.series ?? {};
  const [range, setRange] = useState(120);
  const [search, setSearch] = useState("");
  const [cat, setCat] = useState<string>();
  const filters = useMemo(() => ({ cat }), [cat]);
  // The summary's category list misses some real values (for example
  // 国证2000), so the filter also offers the categories found in the rows.
  const rowCats = useRowValues("etf", date, "cat");
  const catOptions = useMemo(() => {
    const known = arr(e.broad?.cats);
    const extra = rowCats.filter((x) => !known.includes(x)).sort();
    return [...known, ...extra].map((x) => ({ value: x, label: x }));
  }, [e.broad?.cats, rowCats]);
  const lightColor = v.status[e.health?.light ?? ""];

  const flowOption = useMemo(() => {
    const dates = arr(s.dates);
    const a = Math.max(0, dates.length - range);
    const spans = arr(s.nf_span).slice(a);
    const merged = (i: number) => {
      const n = spans[i];
      return isNum(n) && n > 1 ? n : 0;
    };
    return {
      tooltip: {
        trigger: "axis",
        formatter: (
          params: {
            dataIndex: number;
            seriesIndex: number;
            axisValueLabel: string;
            marker: string;
            seriesName: string;
            value: unknown;
          }[],
        ) => {
          const list = Array.isArray(params) ? params : [params];
          if (!list.length) return "";
          const lines = list.map((p) => {
            const raw =
              p.value && typeof p.value === "object"
                ? (p.value as { value?: unknown }).value
                : p.value;
            const text = isNum(raw as Num)
              ? fmt(raw as Num, p.seriesIndex === 2 ? 2 : 1)
              : DASH;
            const n = p.seriesIndex === 0 ? merged(p.dataIndex) : 0;
            return `${p.marker}${escapeHtml(p.seriesName)}: ${text}${
              n ? ` (${escapeHtml(fill(copy.etf_merged, { n }))})` : ""
            }`;
          });
          return [escapeHtml(list[0].axisValueLabel), ...lines].join("<br/>");
        },
      },
      legend: { top: 0 },
      grid: { left: 50, right: 56, top: 36, bottom: 30 },
      xAxis: { type: "category", data: dates.slice(a) },
      yAxis: [
        { type: "value", name: copy.etf_flowAxis },
        {
          type: "value",
          name: copy.etf_indexAxis,
          scale: true,
          splitLine: { show: false },
        },
      ],
      series: [
        {
          name: copy.etf_flow,
          type: "bar",
          data: arr(s.nf)
            .slice(a)
            .map((x, i) => {
              const color = isNum(x) && x < 0 ? v.down : v.up;
              // A merged value is outlined, not filled: it is not one day's flow.
              return merged(i)
                ? {
                    value: x,
                    itemStyle: {
                      color: "transparent",
                      borderColor: color,
                      borderWidth: 1.5,
                      borderType: "dashed",
                    },
                  }
                : { value: x, itemStyle: { color } };
            }),
          // Bars are red or green by sign; the legend swatch is neutral.
          itemStyle: { color: v.series[4] },
        },
        {
          name: copy.etf_ma20,
          type: "line",
          showSymbol: false,
          data: arr(s.nf_ma20).slice(a),
          lineStyle: { width: 1, color: v.ma[20] },
          itemStyle: { color: v.ma[20] },
        },
        {
          name: copy.etf_index,
          type: "line",
          yAxisIndex: 1,
          showSymbol: false,
          // The index is the reference line: gray, on the right axis.
          data: arr(s.idx).slice(a),
          lineStyle: { width: 1.5, color: v.series[4] },
          itemStyle: { color: v.series[4] },
        },
      ],
    };
  }, [s, range, v, copy]);

  // Category totals over the chosen range, summed on the page from the
  // pipeline's per-fund flows: only values lying wholly inside count, and
  // funds without shares at either end are named. A summary written before
  // the pipeline gave them only has 20 days and year to date.
  // A summary with an empty calendar is treated like one without flows.
  const flows = arr(e.broad?.flows?.cal).length ? e.broad?.flows : undefined;
  const cal = useMemo(() => arr(flows?.cal), [flows]);
  const calDays = useMemo(() => new Set(cal), [cal]);
  const [catWindow, setCatWindow] = useState("20");
  const [custom, setCustom] = useState<[string, string] | null>(null);
  const shownWindow = flows ? catWindow : "20";
  const catRange = useMemo((): [number, number] | null => {
    if (!flows) return null;
    if (shownWindow !== CUSTOM) return presetRange(cal, shownWindow);
    return custom
      ? snapRange(cal, custom[0], custom[1])
      : presetRange(cal, "20");
  }, [flows, cal, shownWindow, custom]);
  const lastN = (n: string) =>
    n === "1" ? copy.etf_lastDay : fill(copy.etf_lastN, { n });
  const rangeName =
    shownWindow !== CUSTOM
      ? lastN(shownWindow)
      : catRange
        ? fill(copy.etf_catRange, {
            start: cal[catRange[0]],
            end: cal[catRange[1]],
          })
        : copy.etf_catCustom;
  const catRows = useMemo(() => {
    const cats = arr(e.broad?.cats);
    if (!flows)
      return catRowsOf(
        cats,
        legacyTotals(e.broad, "20", asOf),
        legacyTotals(e.broad, YTD, asOf),
      );
    const [ys, ye] = presetRange(cal, YTD);
    return catRowsOf(
      cats,
      catRange ? rangeTotals(flows, cats, catRange[0], catRange[1]) : {},
      rangeTotals(flows, cats, ys, ye),
    );
  }, [e.broad, flows, cal, catRange, asOf]);
  const catGaps = catRows.some((r) => r.missing > 0 || r.ytdMissing > 0);
  const catOption = useMemo(() => {
    const rows = [...catRows].reverse();
    // On a panel whose bars all point left, a label goes left of zero.
    const allLeft = [
      rows.every((r) => r.value === null || r.value <= 0),
      rows.every((r) => r.ytd === null || r.ytd <= 0),
    ];
    const bar = (x: number | null, missing: number, light: boolean) => {
      // No value is not a zero flow: a zero-width bar carries a label saying
      // so, on whichever side of zero the axis has room.
      if (x === null)
        return {
          value: 0,
          label: {
            show: true,
            position: allLeft[light ? 1 : 0] ? "left" : "right",
            formatter: copy.etf_catNoValue,
            color: v.textMuted,
            fontSize: 11,
          },
        };
      const color = x < 0 ? v.down : v.up;
      return {
        value: x,
        // A window some funds do not cover is outlined, not filled: it
        // holds only what was observed.
        itemStyle: missing
          ? {
              color: "transparent",
              borderColor: color,
              borderWidth: 1.5,
              borderType: "dashed",
            }
          : light
            ? { color, opacity: 0.35, borderColor: color, borderWidth: 1 }
            : { color },
      };
    };
    const line = (
      marker: string,
      name: string,
      x: number | null,
      missing: number,
      funds: number,
    ) =>
      `${marker}${escapeHtml(name)}: ${x === null ? DASH : signed(x, 1)}${
        missing
          ? ` (${escapeHtml(fill(copy.etf_catMissing, { missing, funds }))})`
          : ""
      }`;
    const names = rows.map((x) => x.name);
    // Two panels sharing the category axis, each on its own scale: a short
    // window would be invisible next to the year-to-date totals.
    return {
      tooltip: {
        trigger: "axis",
        formatter: (
          params: { dataIndex: number; seriesIndex: number; marker: string }[],
        ) => {
          const list = Array.isArray(params) ? params : [params];
          const r = rows[list[0]?.dataIndex ?? -1];
          if (!r) return "";
          const marker = (i: number) =>
            list.find((p) => p.seriesIndex === i)?.marker ?? "";
          return [
            escapeHtml(r.name),
            line(marker(0), rangeName, r.value, r.missing, r.funds),
            line(marker(1), copy.etf_ytd, r.ytd, r.ytdMissing, r.ytdFunds),
          ].join("<br/>");
        },
      },
      axisPointer: { link: [{ yAxisIndex: "all" }] },
      legend: { top: 0 },
      grid: [
        // The chosen window gets the wider panel; the gap keeps one panel's
        // tick labels clear of the other's.
        { left: 84, right: "45%", top: 30, bottom: 20 },
        { left: "60%", right: 20, top: 30, bottom: 20 },
      ],
      xAxis: [
        // One unit name, on the right, for both panels.
        // The panels' outer tick labels face each other across the gap;
        // align them inward so the two never touch at any width.
        { type: "value", gridIndex: 0, axisLabel: { alignMaxLabel: "right" } },
        {
          type: "value",
          name: copy.unit_yi,
          gridIndex: 1,
          axisLabel: { alignMinLabel: "left" },
        },
      ],
      yAxis: [
        { type: "category", data: names, gridIndex: 0 },
        {
          type: "category",
          data: names,
          gridIndex: 1,
          axisLabel: { show: false },
        },
      ],
      series: [
        // Both are net flows: each bar is red for inflow, green for outflow.
        // The chosen window is solid, year to date (the reference) a lighter
        // fill with an outline; the legend shows the fill, in gray.
        {
          name: rangeName,
          type: "bar",
          data: rows.map((x) => bar(x.value, x.missing, false)),
          itemStyle: { color: v.series[4] },
        },
        {
          name: copy.etf_ytd,
          type: "bar",
          xAxisIndex: 1,
          yAxisIndex: 1,
          data: rows.map((x) => bar(x.ytd, x.ytdMissing, true)),
          itemStyle: { color: v.series[4], opacity: 0.35 },
        },
      ],
    };
  }, [catRows, rangeName, v, copy]);

  const kpis: KpiItem[] = [
    {
      key: "nf",
      title: fill(copy.etf_latest, { date: c.last_date ?? DASH }),
      ...(isNum(c.last_merged) && isNum(c.last_span) && c.last_span > 1
        ? {
            // Not one day's flow: say how many trading days it covers.
            value: `${signed(c.last_merged, 1)} ${copy.unit_yi}`,
            color: v.sign(shown(c.last_merged, 1)),
            note: fill(copy.etf_merged, { n: c.last_span }),
          }
        : {
            value: isNum(c.last_nf)
              ? `${signed(c.last_nf, 1)} ${copy.unit_yi}`
              : DASH,
            color: v.sign(shown(c.last_nf, 1)),
          }),
    },
    {
      key: "5",
      title: copy.etf_last5,
      value: isNum(c.last5) ? `${signed(c.last5, 0)} ${copy.unit_yi}` : DASH,
      color: v.sign(shown(c.last5, 0)),
    },
    {
      key: "20",
      title: copy.etf_last20,
      value: isNum(c.last20) ? `${signed(c.last20, 0)} ${copy.unit_yi}` : DASH,
      color: v.sign(shown(c.last20, 0)),
    },
    {
      key: "y",
      title: copy.etf_ytd,
      value: isNum(c.ytd) ? `${signed(c.ytd, 0)} ${copy.unit_yi}` : DASH,
      color: v.sign(shown(c.ytd, 0)),
    },
    {
      key: "i",
      title: copy.etf_idx20,
      value: isNum(c.idx_20d) ? `${signed(c.idx_20d, 2)}%` : DASH,
      color: v.sign(shown(c.idx_20d, 2)),
    },
    {
      key: "h",
      title: copy.etf_signal,
      value: e.health?.label ?? DASH,
      color: lightColor,
    },
  ];

  const sorted = (
    title: string,
    field: string,
    render: (x: Num) => React.ReactNode,
    width: number,
  ) => ({
    title,
    dataIndex: field,
    align: "right" as const,
    width,
    sorter: true,
    render,
  });
  const columns: TableColumnsType<EtfRow> = [
    { title: copy.col_code, dataIndex: "code", width: 84 },
    { title: copy.col_name, dataIndex: "name", width: 180 },
    {
      title: copy.etf_cat,
      dataIndex: "cat",
      width: 100,
      render: (x: string) => (x ? <Tag>{x}</Tag> : DASH),
    },
    sorted(
      `${copy.etf_last20} (${copy.unit_yi})`,
      "cum20",
      (x) => <Signed value={x} digits={1} />,
      130,
    ),
    sorted(
      `${copy.etf_ytd} (${copy.unit_yi})`,
      "cum_ytd",
      (x) => <Signed value={x} digits={1} />,
      130,
    ),
  ];
  const dh = e.data_health ?? {};

  return (
    <Space orientation="vertical" size="middle" style={{ width: "100%" }}>
      <KpiRow items={kpis} />
      <Card
        size="small"
        title={copy.etf_flowTitle}
        extra={
          <FoldSegmented
            label={copy.chart_range}
            value={range}
            onChange={setRange}
            options={[
              { label: copy.range60, value: 60 },
              { label: copy.range120, value: 120 },
              { label: copy.rangeYear, value: 250 },
            ]}
          />
        }
      >
        {arr(s.dates).length ? (
          <>
            <EChart
              label={copy.etf_flowTitle}
              option={flowOption}
              height={340}
            />
            <div className="mm-muted">{copy.etf_flowNote}</div>
          </>
        ) : (
          <Empty description={copy.noData} />
        )}
      </Card>
      <Panels>
        <Panel
          kind="wide"
          title={copy.etf_catTitle}
          extra={
            flows ? (
              // Spaced and wrapping: the two controls never touch.
              <Space size={8} wrap>
                <FoldSegmented
                  label={copy.etf_catWindow}
                  value={shownWindow}
                  onChange={setCatWindow}
                  options={[
                    ...CAT_PRESETS.map((n) => ({
                      label: fill(copy.etf_nDays, { n }),
                      value: n,
                    })),
                    { label: copy.etf_catCustom, value: CUSTOM },
                  ]}
                />
                {shownWindow === CUSTOM && (
                  <CatRangePicker
                    cal={cal}
                    calDays={calDays}
                    range={catRange}
                    label={copy.etf_catCustom}
                    onChange={setCustom}
                  />
                )}
              </Space>
            ) : undefined
          }
        >
          {catRows.length ? (
            <>
              <EChart
                label={copy.etf_catTitle}
                option={catOption}
                height={330}
              />
              {catGaps && <div className="mm-muted">{copy.etf_catNote}</div>}
            </>
          ) : (
            <Empty description={copy.noData} />
          )}
        </Panel>
        <Panel title={copy.etf_health}>
          {arr(e.health?.items).length === 0 && (
            <Empty description={copy.noData} />
          )}
          {arr(e.health?.items).map((item) => (
            <div key={item.k} className="mm-health">
              <div>
                <span>
                  {item.k}: <b>{item.v}</b>
                </span>
                <div className="mm-muted">{item.note}</div>
              </div>
              <Tag
                color={
                  // A signed reading: positive red, negative green.
                  isNum(item.s) && item.s < 0
                    ? "success"
                    : isNum(item.s) && item.s > 0
                      ? "error"
                      : "default"
                }
              >
                {isNum(item.s) && item.s < 0
                  ? copy.etf_negative
                  : isNum(item.s) && item.s > 0
                    ? copy.etf_positive
                    : copy.etf_neutral}
              </Tag>
            </div>
          ))}
        </Panel>
        <Panel title={copy.etf_runs}>
          <CardTable
            size="small"
            pagination={false}
            rowKey="start"
            dataSource={arr(e.runs_top).slice(0, 6)}
            columns={[
              { title: copy.etf_start, dataIndex: "start" },
              { title: copy.etf_end, dataIndex: "end" },
              { title: copy.etf_days, dataIndex: "days", align: "right" },
              {
                title: `${copy.etf_sum} (${copy.unit_yi})`,
                dataIndex: "sum",
                align: "right",
                render: (x: Num) => fmt(x, 0),
              },
            ]}
          />
          {e.scope && (
            <div className="mm-muted" style={{ marginTop: 8 }}>
              {fill(copy.etf_scope, {
                universe: e.scope.universe ?? DASH,
                n: e.scope.n_codes ?? DASH,
                note: e.scope.note ?? "",
              })}
            </div>
          )}
          {Object.keys(dh).length > 0 && (
            <Descriptions
              size="small"
              column={2}
              style={{ marginTop: 8 }}
              items={Object.entries(dh).map(([key, value]) => ({
                key,
                label: dataDateLabel(copy, key.replace(/_last$/, "")),
                children: value ?? DASH,
              }))}
            />
          )}
        </Panel>
        <Panel kind="detail" title={copy.etf_funds}>
          <Space wrap style={{ marginBottom: 12 }}>
            <ByteSearch
              placeholder={copy.searchPlaceholder}
              width={200}
              onSearch={setSearch}
            />
            <Select
              allowClear
              placeholder={copy.etf_cat}
              value={cat}
              onChange={setCat}
              style={{ width: 140 }}
              options={catOptions}
            />
          </Space>
          <RowTable<EtfRow>
            module="etf"
            date={date}
            revision={revision}
            columns={columns}
            defaultSort="cum20"
            q={search}
            filters={filters}
            scrollX={620}
          />
        </Panel>
      </Panels>
    </Space>
  );
}

/**
 * A free range of trading days. Only days in the calendar can be picked;
 * month and year cells stay open (they are disabled only when the whole
 * month or year is), and a phone gets two single-month pickers instead of
 * the two-month range panel, which is wider than its screen.
 */
function CatRangePicker({
  cal,
  calDays,
  range,
  label,
  onChange,
}: {
  cal: string[];
  calDays: Set<string>;
  range: [number, number] | null;
  label: string;
  onChange: (range: [string, string]) => void;
}) {
  const narrow = useNarrow();
  const start = range ? dayjs(cal[range[0]]) : null;
  const end = range ? dayjs(cal[range[1]]) : null;
  const bounds = {
    size: "small" as const,
    allowClear: false,
    minDate: dayjs(cal[0]),
    maxDate: dayjs(cal[cal.length - 1]),
    disabledDate: (d: Dayjs, info?: { type?: string }) =>
      (info?.type ?? "date") === "date" && !calDays.has(d.format(DAY)),
  };
  if (!narrow)
    return (
      <DatePicker.RangePicker
        {...bounds}
        aria-label={label}
        value={[start, end]}
        onChange={(dates) => {
          const [a, b] = dates ?? [];
          if (a && b) onChange([a.format(DAY), b.format(DAY)]);
        }}
      />
    );
  const pick = (a: Dayjs | null, b: Dayjs | null) => {
    if (!a || !b) return;
    onChange(
      a.isAfter(b)
        ? [b.format(DAY), a.format(DAY)]
        : [a.format(DAY), b.format(DAY)],
    );
  };
  return (
    <Space size={8} wrap>
      <DatePicker
        {...bounds}
        aria-label={label}
        value={start}
        onChange={(d) => pick(d, end)}
      />
      <DatePicker
        {...bounds}
        aria-label={label}
        value={end}
        onChange={(d) => pick(start, d)}
      />
    </Space>
  );
}
