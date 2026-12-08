import { Fragment, useEffect, useRef, useState } from "react";
import { LineChart } from "./LineChart";
import type { ManagementRequest } from "./management";
import "./monitoring.css";
import {
  type AnalyticsPayload,
  clockTime,
  filterLogs,
  formatBytes,
  formatValue,
  type LogRow,
  type LogsPayload,
  logColumns,
  type MetricPayload,
  metrics,
  outcomes,
  type ReportName,
  reports,
  timespans,
} from "./monitoring-view";
import { StatusPill } from "./StatusPill";

type Props = { request: ManagementRequest };

const BASE = "/apim/management/monitoring";
const REFRESH_MS = 5000;
const LOG_LIMIT = 500;

/** Read again every few seconds while the page is open, so a call shows up without Refresh. */
function useLive<T>(request: ManagementRequest, path: string): { data: T | null; error: string } {
  const [state, setState] = useState<{ path: string; data: T | null; error: string }>({ path, data: null, error: "" });
  // The console makes a new request function on every render; the timer uses the latest.
  const latest = useRef(request);
  latest.current = request;
  useEffect(() => {
    let current = true;
    const load = () =>
      latest
        .current<T>(path)
        .then((data) => current && setState({ path, data, error: "" }))
        .catch((error) => {
          if (!current) return;
          const message = error instanceof Error ? error.message : "The gateway did not answer.";
          setState((before) => ({ path, data: before.path === path ? before.data : null, error: message }));
        });
    void load();
    const timer = window.setInterval(load, REFRESH_MS);
    return () => {
      current = false;
      window.clearInterval(timer);
    };
  }, [path]);
  return state;
}

function TimeRange({ value, onChange }: { value: number; onChange: (seconds: number) => void }) {
  return (
    <label>
      <span className="field-label">Time range</span>
      <select value={value} onChange={(event) => onChange(Number(event.target.value))}>
        {timespans.map(({ seconds, label }) => (
          <option key={seconds} value={seconds}>
            {label}
          </option>
        ))}
      </select>
    </label>
  );
}

function Notes({ error, truncated }: { error: string; truncated?: boolean }) {
  return (
    <>
      <p className="resource-message" role="status">
        {error ? `Could not read from the gateway: ${error}` : ""}
      </p>
      <p className="monitoring-note">
        The gateway keeps its latest 5,000 calls, and forgets them when it restarts.
        {truncated ? " Older calls in this time range have been dropped, so these figures are too low." : ""}
      </p>
    </>
  );
}

const NO_CALLS = "No calls in this time range. Call the gateway and they appear here within seconds.";

export function AnalyticsPanel({ request }: Props) {
  const [timespan, setTimespan] = useState(3600);
  const [tab, setTab] = useState<"timeline" | ReportName>("timeline");
  const { data, error } = useLive<AnalyticsPayload>(request, `${BASE}/analytics?timespan=${timespan}`);
  const timestamps = data?.timeline.map((point) => point.timestamp) ?? [];
  const tabs = [["timeline", "Timeline"], ...Object.entries(reports).map(([name, { label }]) => [name, label])] as [
    typeof tab,
    string,
  ][];
  return (
    <section className="panel monitoring">
      <div className="monitoring-controls">
        <TimeRange value={timespan} onChange={setTimespan} />
      </div>
      {data ? (
        <>
          <dl className="monitoring-tiles">
            <div>
              <dt>Requests</dt>
              <dd>{data.totals.callCountTotal.toLocaleString()}</dd>
            </div>
            {outcomes.map(({ key, label, meaning }) => (
              <div key={key} title={meaning}>
                <dt>{label}</dt>
                <dd>{data.totals[key].toLocaleString()}</dd>
              </div>
            ))}
            <div>
              <dt>Average response time</dt>
              <dd>{formatValue(data.totals.apiTimeAvg, "MilliSeconds")}</dd>
            </div>
          </dl>
          <div className="button-row monitoring-tabs">
            {tabs.map(([name, label]) => (
              <button
                key={name}
                type="button"
                className="secondary-button"
                aria-pressed={tab === name}
                onClick={() => setTab(name)}
              >
                {label}
              </button>
            ))}
          </div>
          {data.totals.callCountTotal === 0 ? (
            <p className="empty">{NO_CALLS}</p>
          ) : tab === "timeline" ? (
            <>
              <LineChart
                title="Requests"
                unit="Count"
                timestamps={timestamps}
                hints={Object.fromEntries(outcomes.map(({ label, meaning }) => [label, meaning]))}
                series={outcomes.map(({ key, label }) => ({
                  name: label,
                  summary: data.totals[key],
                  values: data.timeline.map((point) => point[key]),
                }))}
              />
              <LineChart
                title="Average response time"
                unit="MilliSeconds"
                timestamps={timestamps}
                series={[
                  {
                    name: "Overall",
                    summary: data.totals.apiTimeAvg,
                    values: data.timeline.map((point) => point.apiTimeAvg),
                  },
                  {
                    // Refused and cached calls never reach a backend, so this can be the larger of the two.
                    name: "Backend, when called",
                    summary: data.totals.serviceTimeAvg,
                    values: data.timeline.map((point) => point.serviceTimeAvg),
                  },
                ]}
              />
            </>
          ) : (
            <ReportTable name={tab} groups={data[tab]} />
          )}
        </>
      ) : null}
      <Notes error={error} truncated={data?.truncated} />
    </section>
  );
}

function ReportTable({ name, groups }: { name: ReportName; groups: AnalyticsPayload[ReportName] }) {
  const { column, none } = reports[name];
  return (
    <div className="resource-table monitoring-table">
      <table>
        <thead>
          <tr>
            <th scope="col">{column}</th>
            {name === "operations" ? <th scope="col">API</th> : null}
            <th scope="col">Requests</th>
            {outcomes.map(({ key, label, meaning }) => (
              <th scope="col" key={key} title={meaning}>
                {label}
              </th>
            ))}
            <th scope="col">Average time</th>
            <th scope="col">Backend time</th>
            <th scope="col" title="Calls a cache-lookup policy or the gateway cache answered, of those that looked">
              Cache hits
            </th>
            <th scope="col" title="Request and response bodies whose length was declared">
              Bandwidth
            </th>
          </tr>
        </thead>
        <tbody>
          {groups.map((group) => (
            <tr key={`${group.api_name}/${group.id}`}>
              <td title={group.id ?? undefined}>{group.name ?? none}</td>
              {name === "operations" ? <td>{group.api_name ?? "—"}</td> : null}
              <td>{group.callCountTotal.toLocaleString()}</td>
              {outcomes.map(({ key }) => (
                <td key={key}>{group[key].toLocaleString()}</td>
              ))}
              <td>{formatValue(group.apiTimeAvg, "MilliSeconds")}</td>
              <td>{formatValue(group.serviceTimeAvg, "MilliSeconds")}</td>
              <td>
                {group.cacheHitCount + group.cacheMissCount
                  ? `${group.cacheHitCount} of ${group.cacheHitCount + group.cacheMissCount}`
                  : "—"}
              </td>
              <td>{formatBytes(group.bandwidth)}</td>
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  );
}

export function MetricsPanel({ request }: Props) {
  const [timespan, setTimespan] = useState(3600);
  const [metricId, setMetricId] = useState<string>("Requests");
  const [wanted, setWanted] = useState("Average");
  const [split, setSplit] = useState("");
  const metric = metrics.find((item) => item.id === metricId) ?? metrics[0];
  // What was chosen for another metric may not be offered for this one.
  const aggregation = metric.aggregations.find((item) => item === wanted) ?? metric.aggregations[0];
  const dimension = metric.dimensions.find((item) => item === split) ?? "";
  const query = new URLSearchParams({ metric: metric.id, aggregation, timespan: String(timespan) });
  if (dimension) query.set("split_by", dimension);
  const { data, error } = useLive<MetricPayload>(request, `${BASE}/metric-series?${query}`);
  // Until the next answer arrives, the chart shows the last one under its own name.
  const label = metrics.find((item) => item.id === data?.metric)?.label;
  return (
    <section className="panel monitoring">
      <div className="monitoring-controls">
        <label>
          <span className="field-label">Metric</span>
          <select value={metric.id} onChange={(event) => setMetricId(event.target.value)}>
            {metrics.map((item) => (
              <option key={item.id} value={item.id}>
                {item.label}
              </option>
            ))}
          </select>
        </label>
        <label>
          <span className="field-label">Aggregation</span>
          <select value={aggregation} onChange={(event) => setWanted(event.target.value)}>
            {metric.aggregations.map((item) => (
              <option key={item}>{item}</option>
            ))}
          </select>
        </label>
        <label>
          <span className="field-label">Split by</span>
          <select value={dimension} onChange={(event) => setSplit(event.target.value)}>
            <option value="">Nothing</option>
            {metric.dimensions.map((item) => (
              <option key={item}>{item}</option>
            ))}
          </select>
        </label>
        <TimeRange value={timespan} onChange={setTimespan} />
      </div>
      {data?.series.some((item) => item.summary) ? (
        <LineChart
          title={`${label}, ${data.aggregation.toLowerCase()}${data.series.length === 1 ? `: ${formatValue(data.series[0].summary, data.unit)}` : ""}${data.series.length === 1 && data.series[0].name !== data.metric ? ` (${data.series[0].name})` : ""}`}
          unit={data.unit}
          timestamps={data.timestamps}
          series={data.series}
        />
      ) : data ? (
        <p className="empty">{NO_CALLS}</p>
      ) : null}
      <Notes error={error} truncated={data?.truncated} />
    </section>
  );
}

function logCell(column: string, value: LogRow[string]) {
  if (value === null || value === "") return "—";
  if (column === "TimeGenerated") return clockTime(String(value), true);
  if (column === "ResponseCode") return <StatusPill status={Number(value)} />;
  if (column === "TotalTime" || column === "BackendTime") return formatValue(Number(value), "MilliSeconds");
  return String(value);
}

export function LogsPanel({ request }: Props) {
  const [timespan, setTimespan] = useState(3600);
  const [filter, setFilter] = useState("");
  const [failedOnly, setFailedOnly] = useState(false);
  const [open, setOpen] = useState("");
  const { data, error } = useLive<LogsPayload>(request, `${BASE}/gateway-logs?timespan=${timespan}&limit=${LOG_LIMIT}`);
  const loaded = data?.items ?? [];
  const shown = filterLogs(failedOnly ? loaded.filter((row) => row.IsRequestSuccess === false) : loaded, filter);
  return (
    <section className="panel monitoring">
      <div className="monitoring-controls">
        <label className="monitoring-filter">
          <span className="field-label">Filter ApiManagementGatewayLogs</span>
          <input
            type="search"
            placeholder="ApiId:shop ResponseCode:4xx LastErrorReason:Rate"
            value={filter}
            onChange={(event) => setFilter(event.target.value)}
          />
        </label>
        <TimeRange value={timespan} onChange={setTimespan} />
        <label className="monitoring-check">
          <input type="checkbox" checked={failedOnly} onChange={(event) => setFailedOnly(event.target.checked)} />{" "}
          Errors only
        </label>
      </div>
      {data && loaded.length === 0 ? <p className="empty">{NO_CALLS}</p> : null}
      {loaded.length > 0 ? (
        <>
          <p className="monitoring-note" role="status">
            {shown.length} of {loaded.length} shown
            {data && data.total > loaded.length ? `. These are the latest of ${data.total} calls in this range` : ""}.
            Choose a time to see every column.
          </p>
          {shown.length === 0 ? <p className="empty">No call matches this filter.</p> : null}
          <div className="resource-table monitoring-table monitoring-logs" hidden={shown.length === 0}>
            <table>
              <thead>
                <tr>
                  {logColumns.map((column) => (
                    <th scope="col" key={column}>
                      {column}
                    </th>
                  ))}
                </tr>
              </thead>
              <tbody>
                {shown.map((row) => {
                  const id = `${row.TimeGenerated} ${row.CorrelationId}`;
                  return (
                    <Fragment key={id}>
                      <tr>
                        {logColumns.map((column) => (
                          <td key={column} title={column === "Url" ? String(row.Url) : undefined}>
                            {column === "TimeGenerated" ? (
                              <button
                                type="button"
                                className="link-button"
                                aria-expanded={open === id}
                                onClick={() => setOpen(open === id ? "" : id)}
                              >
                                {logCell(column, row[column])}
                              </button>
                            ) : (
                              logCell(column, row[column])
                            )}
                          </td>
                        ))}
                      </tr>
                      {open === id ? (
                        <tr>
                          <td colSpan={logColumns.length}>
                            <dl className="monitoring-details">
                              {Object.entries(row).map(([column, value]) => (
                                <div key={column}>
                                  <dt>{column}</dt>
                                  <dd>{value === null ? "—" : String(value)}</dd>
                                </div>
                              ))}
                            </dl>
                          </td>
                        </tr>
                      ) : null}
                    </Fragment>
                  );
                })}
              </tbody>
            </table>
          </div>
        </>
      ) : null}
      <Notes error={error} truncated={data?.truncated} />
    </section>
  );
}
