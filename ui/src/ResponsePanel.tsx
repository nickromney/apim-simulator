import { useState } from "react";
import "./response-panel.css";
import {
  bodySize,
  curlCommand,
  formatBytes,
  headerValue,
  prettyJsonText,
  type ReplayRequest,
  type ReplayResponse,
  responseChanges,
  responseHint,
  statusLine,
} from "./response-view";
import { StatusPill } from "./StatusPill";
import { TraceTimeline } from "./TracePanels";
import { formatMs, type TraceEntry } from "./trace-view";

export type ReplayResult<Trace extends { trace_entries?: TraceEntry[] } = { trace_entries?: TraceEntry[] }> = {
  request: ReplayRequest;
  response: ReplayResponse;
  elapsed_ms?: number;
  trace_id: string | null;
  trace: Trace | null;
};

function CopyButton({ text, label }: { text: string; label: string }) {
  const [outcome, setOutcome] = useState("");
  return (
    <button
      type="button"
      className="secondary-button"
      onClick={() => {
        // The clipboard is missing on a plain-HTTP page that is not localhost.
        (navigator.clipboard?.writeText(text) ?? Promise.reject())
          .then(() => setOutcome("Copied"))
          .catch(() => setOutcome("Copy failed"))
          .finally(() => window.setTimeout(() => setOutcome(""), 2000));
      }}
    >
      <span aria-live="polite">{outcome || label}</span>
    </button>
  );
}

/** One answer from the gateway: what came back, what changed since the last send, and how it got there. */
export function ResponsePanel({
  result,
  previous,
  baseUrl,
  onTrace,
}: {
  result: ReplayResult | null;
  previous: ReplayResponse | null;
  baseUrl: string;
  onTrace: (traceId: string) => void;
}) {
  const [raw, setRaw] = useState(false);
  if (!result)
    return (
      <section className="response-panel">
        <h3>Response</h3>
        <p className="empty">Send a request to see its response and each step it took through the gateway.</p>
      </section>
    );
  const { request, response } = result;
  const text = response.body_text ?? "";
  const pretty = text ? prettyJsonText(text) : null;
  const shown = response.body_base64
    ? `Binary body, shown as base64:\n${response.body_base64}`
    : (!raw && pretty) || text;
  const changes = previous ? responseChanges(previous, response) : null;
  const hint = responseHint(response);
  const facts = [
    result.elapsed_ms == null ? "" : formatMs(result.elapsed_ms),
    formatBytes(bodySize(response)),
    headerValue(response.headers, "content-type"),
  ].filter(Boolean);
  return (
    <section className="response-panel" aria-label="Response">
      <div className="response-strip">
        <StatusPill status={response.status_code} label={statusLine(response.status_code)} />
        <span>{facts.join(" · ")}</span>
        <code title={`${request.method} ${request.path}`}>
          {request.method} {request.path}
        </code>
      </div>
      {hint ? <p className="resource-message">{hint}</p> : null}
      {changes ? (
        <div className="response-changes">
          <strong>{changes.length ? "Changed since the last send" : "Same answer as the last send"}</strong>
          {changes.length ? (
            <ul>
              {changes.map((change) => (
                <li key={change}>{change}</li>
              ))}
            </ul>
          ) : null}
        </div>
      ) : null}
      <div className="response-tools">
        {pretty ? (
          <button type="button" className="secondary-button" aria-pressed={raw} onClick={() => setRaw(!raw)}>
            Raw
          </button>
        ) : null}
        {text ? <CopyButton text={text} label="Copy body" /> : null}
        {request.body_base64 ? null : <CopyButton text={curlCommand(baseUrl, request)} label="Copy as curl" />}
        {result.trace_id ? (
          <button type="button" className="secondary-button" onClick={() => onTrace(result.trace_id as string)}>
            Open full trace
          </button>
        ) : null}
      </div>
      <pre className="response-body">{shown || "(empty body)"}</pre>
      <details className="response-headers">
        <summary>Headers ({Object.keys(response.headers).length})</summary>
        <table>
          <tbody>
            {Object.entries(response.headers).map(([name, value]) => (
              <tr key={name}>
                <th scope="row">{name}</th>
                <td>{value}</td>
              </tr>
            ))}
          </tbody>
        </table>
      </details>
      {result.trace ? (
        <TraceTimeline entries={result.trace.trace_entries ?? []} />
      ) : (
        <p className="empty">The gateway recorded no trace for this call.</p>
      )}
    </section>
  );
}
