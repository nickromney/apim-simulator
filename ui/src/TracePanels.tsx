import { useState } from "react";
import { filterRequests } from "./request-filter";
import { StatusPill } from "./StatusPill";
import "./trace-panels.css";
import {
  formatMs,
  type RequestItem,
  reasonText,
  relativeTime,
  type TraceEntry,
  timelineSections,
  timelineSpan,
} from "./trace-view";

/** Every call the gateway answered, newest first, traced or not. */
export function RequestList({
  items,
  now,
  selectedTraceId,
  onOpenTrace,
  onResend,
}: {
  items: RequestItem[];
  now: number;
  selectedTraceId: string;
  onOpenTrace: (traceId: string) => void;
  onResend: (item: RequestItem) => void;
}) {
  const [filter, setFilter] = useState("");
  const [errorsOnly, setErrorsOnly] = useState(false);
  if (items.length === 0)
    return <p className="empty">No requests yet. Call the gateway and each request appears here within seconds.</p>;
  const shown = filterRequests(items, errorsOnly ? `${filter} status:error` : filter);
  return (
    <>
      <div className="request-filter">
        <input
          type="search"
          aria-label="Filter requests"
          placeholder="Filter: echo status:4xx method:post api:demo slow:>200"
          value={filter}
          onChange={(event) => setFilter(event.target.value)}
        />
        <label>
          <input type="checkbox" checked={errorsOnly} onChange={(event) => setErrorsOnly(event.target.checked)} />
          Errors only
        </label>
        <span role="status">
          {shown.length} of {items.length}
        </span>
      </div>
      {shown.length === 0 ? <p className="empty">No request matches this filter.</p> : null}
      <ol className="request-list" hidden={shown.length === 0}>
        {shown.map((item) => {
          const reason = reasonText(item.reason);
          return (
            <li
              key={`${item.correlation_id}-${item.time}`}
              className={item.trace_id && item.trace_id === selectedTraceId ? "request-row active" : "request-row"}
            >
              <StatusPill status={item.status_code} />
              <span className="request-method">{item.method}</span>
              <span className="request-path" title={item.path}>
                {item.path}
              </span>
              <span className="request-note">{reason || item.route || ""}</span>
              <span className="request-duration">{formatMs(item.duration_ms)}</span>
              <time dateTime={item.time}>{relativeTime(item.time, now)}</time>
              {item.trace_id ? (
                <button type="button" className="text-button" onClick={() => onOpenTrace(item.trace_id as string)}>
                  Open trace
                </button>
              ) : (
                <span
                  className="request-untraced"
                  title="Send a debug token in the Apim-Debug-Authorization header, or use the Test tab, to record a trace"
                >
                  not traced
                </span>
              )}
              <button type="button" className="text-button request-resend" onClick={() => onResend(item)}>
                Edit and resend
              </button>
            </li>
          );
        })}
      </ol>
    </>
  );
}

/** A trace as the request met it: inbound, backend, outbound and on-error, each step placed in time. */
export function TraceTimeline({ entries }: { entries: TraceEntry[] }) {
  const sections = timelineSections(entries);
  if (sections.length === 0) return null;
  const span = timelineSpan(sections);
  return (
    <section className="trace-timeline" aria-label="Request timeline">
      <h3>Timeline</h3>
      {sections.map((group) => (
        <div key={group.section} className={`timeline-section ${group.section}`}>
          <h4>
            {group.label} <span>{group.steps.length}</span>
          </h4>
          <ol>
            {group.steps.map((step, index) => (
              // biome-ignore lint/suspicious/noArrayIndexKey: a trace is immutable and its steps have no identity but their order.
              <li key={index}>
                <details>
                  <summary>
                    <strong>{step.source}</strong>
                    <span className="timeline-message">{step.message}</span>
                    <span className="timeline-elapsed">
                      {step.elapsedMs == null ? "" : `+${formatMs(step.elapsedMs)}`}
                    </span>
                    <span className="timeline-track" aria-hidden="true">
                      <span
                        style={{ left: `${span > 0 && step.elapsedMs != null ? (step.elapsedMs / span) * 100 : 0}%` }}
                      />
                    </span>
                  </summary>
                  <pre>{typeof step.data === "string" ? step.data : JSON.stringify(step.data, null, 2)}</pre>
                </details>
              </li>
            ))}
          </ol>
        </div>
      ))}
    </section>
  );
}
