import "./trace-panels.css";
import {
  formatMs,
  type RequestItem,
  reasonText,
  relativeTime,
  statusClass,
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
}: {
  items: RequestItem[];
  now: number;
  selectedTraceId: string;
  onOpenTrace: (traceId: string) => void;
}) {
  if (items.length === 0)
    return <p className="empty">No requests yet. Call the gateway and each request appears here within seconds.</p>;
  return (
    <ol className="request-list">
      {items.map((item) => {
        const reason = reasonText(item.reason);
        return (
          <li
            key={`${item.correlation_id}-${item.time}`}
            className={item.trace_id && item.trace_id === selectedTraceId ? "request-row active" : "request-row"}
          >
            <span className={`status-pill ${statusClass(item.status_code)}`}>{item.status_code}</span>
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
              <span className="request-untraced" title="Send the x-apim-trace: true header to record a trace">
                not traced
              </span>
            )}
          </li>
        );
      })}
    </ol>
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
