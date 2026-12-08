// How the Analytics, Metrics and Logs pages word and arrange what the gateway recorded.

export const timespans = [
  { seconds: 1800, label: "Last 30 minutes" },
  { seconds: 3600, label: "Last hour" },
  { seconds: 14400, label: "Last 4 hours" },
  { seconds: 86400, label: "Last 24 hours" },
] as const;

export type ReportRecord = {
  callCountTotal: number;
  callCountSuccess: number;
  callCountBlocked: number;
  callCountFailed: number;
  callCountOther: number;
  cacheHitCount: number;
  cacheMissCount: number;
  bandwidth: number;
  apiTimeAvg: number | null;
  serviceTimeAvg: number | null;
};
export type ReportGroup = ReportRecord & { id: string | null; name: string | null; api_name?: string | null };
export type ReportName = "apis" | "operations" | "products" | "subscriptions" | "users";
export type AnalyticsPayload = {
  totals: ReportRecord;
  timeline: (ReportRecord & { timestamp: string })[];
  truncated: boolean;
} & Record<ReportName, ReportGroup[]>;

export type Series = { name: string; summary: number | null; values: (number | null)[] };
export type MetricPayload = {
  metric: string;
  aggregation: string;
  unit: string;
  timestamps: string[];
  series: Series[];
  truncated: boolean;
};

export type LogRow = Record<string, string | number | boolean | null>;
export type LogsPayload = { items: LogRow[]; total: number; truncated: boolean };

/** What each report calls a group of calls that had none. */
export const reports: Record<ReportName, { label: string; column: string; none: string }> = {
  apis: { label: "APIs", column: "API", none: "No API matched" },
  operations: { label: "Operations", column: "Operation", none: "No operation matched" },
  products: { label: "Products", column: "Product", none: "No product" },
  subscriptions: { label: "Subscriptions", column: "Subscription", none: "No subscription" },
  users: { label: "Users", column: "User", none: "Not signed in" },
};

/** The outcomes Azure's reports count, in plain words for hover text. */
export const outcomes = [
  { key: "callCountSuccess", label: "Successful", meaning: "Answered with a status up to 301, or 304 or 307" },
  { key: "callCountBlocked", label: "Blocked", meaning: "Refused with 401, 403 or 429" },
  { key: "callCountFailed", label: "Failed", meaning: "Answered with 400, or 500 and over" },
  { key: "callCountOther", label: "Other", meaning: "Any other status, such as 404" },
] as const;

export const metrics = [
  {
    id: "Requests",
    label: "Requests",
    aggregations: ["Total"],
    dimensions: [
      "ApiId",
      "GatewayResponseCode",
      "GatewayResponseCodeCategory",
      "BackendResponseCode",
      "BackendResponseCodeCategory",
      "LastErrorReason",
      "Location",
      "Hostname",
    ],
  },
  {
    id: "Duration",
    label: "Overall Duration of Gateway Requests",
    aggregations: ["Average", "Maximum", "Minimum"],
    dimensions: ["ApiId", "Location", "Hostname"],
  },
  {
    id: "BackendDuration",
    label: "Duration of Backend Requests",
    aggregations: ["Average", "Maximum", "Minimum"],
    dimensions: ["ApiId", "Location", "Hostname"],
  },
] as const;

/** The columns a log row shows before it is opened; opened, it shows them all. */
export const logColumns = [
  "TimeGenerated",
  "Method",
  "Url",
  "ResponseCode",
  "ApiId",
  "OperationId",
  "TotalTime",
  "BackendTime",
  "LastErrorReason",
] as const;

/** A round number at or above the largest value, and the lines to draw below it. */
export function axisTicks(largest: number): number[] {
  const target = Math.max(largest, 1);
  const size = 10 ** Math.floor(Math.log10(target));
  const top = [1, 2, 4, 5, 8, 10].map((step) => step * size).find((value) => value >= target) ?? target;
  // Counts under four would otherwise be marked in fractions.
  const steps = top < 4 ? top : 4;
  return Array.from({ length: steps + 1 }, (_, index) => (top * index) / steps);
}

/** Each run of points with values: a line is broken where there were none. */
export function lineRuns(values: readonly (number | null)[]): { index: number; value: number }[][] {
  const runs: { index: number; value: number }[][] = [];
  let open = false;
  values.forEach((value, index) => {
    if (value === null) {
      open = false;
      return;
    }
    if (!open) runs.push([]);
    open = true;
    runs[runs.length - 1].push({ index, value });
  });
  return runs;
}

/** Keeps a series on the colour it had, so one arriving or leaving does not repaint the others. */
export function colourSlots(names: readonly string[], previous: ReadonlyMap<string, number>): Map<string, number> {
  const kept = new Map<string, number>();
  for (const name of names) {
    const slot = previous.get(name);
    if (slot !== undefined) kept.set(name, slot);
  }
  const taken = new Set(kept.values());
  for (const name of names) {
    if (kept.has(name)) continue;
    let slot = 0;
    while (taken.has(slot)) slot += 1;
    taken.add(slot);
    kept.set(name, slot);
  }
  return kept;
}

function termMatches(term: string, row: LogRow): boolean {
  const [, name, value] = /^(\w+):(.*)$/.exec(term) ?? [];
  const column = name && Object.keys(row).find((key) => key.toLowerCase() === name);
  if (!column) return Object.values(row).some((cell) => cell !== null && String(cell).toLowerCase().includes(term));
  if (/code$/.test(name) && /^[1-5]xx$/.test(value)) return Math.floor(Number(row[column]) / 100) === Number(value[0]);
  return String(row[column] ?? "")
    .toLowerCase()
    .startsWith(value);
}

/** Words match any column; `column:value` matches the start of that column. Every term must match. */
export function filterLogs(rows: LogRow[], filter: string): LogRow[] {
  const terms = filter.toLowerCase().split(/\s+/).filter(Boolean);
  return terms.length ? rows.filter((row) => terms.every((term) => termMatches(term, row))) : rows;
}

export function formatBytes(bytes: number): string {
  if (bytes < 1024) return `${bytes} B`;
  return bytes < 1024 ** 2 ? `${(bytes / 1024).toFixed(1)} KB` : `${(bytes / 1024 ** 2).toFixed(1)} MB`;
}

export function formatValue(value: number | null, unit: string): string {
  if (value === null) return "—";
  const text = value.toLocaleString(undefined, { maximumFractionDigits: value < 10 ? 2 : 0 });
  return unit === "MilliSeconds" ? `${text} ms` : text;
}

export function clockTime(iso: string, seconds = false): string {
  return new Date(iso).toLocaleTimeString(undefined, {
    hour: "2-digit",
    minute: "2-digit",
    hour12: false,
    ...(seconds ? { second: "2-digit" } : {}),
  });
}
