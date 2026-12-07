// How the console words and orders what the gateway recorded about a request.

export type RequestItem = {
  time: string;
  method: string;
  path: string;
  status_code: number;
  duration_ms: number;
  api_id: string | null;
  correlation_id: string | null;
  route: string | null;
  reason: string | null;
  trace_id: string | null;
};

export type TraceEntry = {
  section: string;
  source: string;
  elapsed?: string;
  data?: unknown;
};

export type TimelineStep = {
  source: string;
  message: string;
  elapsedMs: number | null;
  data: unknown;
};

export type TimelineSection = { section: string; label: string; steps: TimelineStep[] };

export type StatusClass = "ok" | "redirect" | "client-error" | "server-error";

export function statusClass(status: number): StatusClass {
  if (status >= 500) return "server-error";
  if (status >= 400) return "client-error";
  if (status >= 300) return "redirect";
  return "ok";
}

const STATUS_MARKS: Record<StatusClass, { symbol: string; meaning: string }> = {
  ok: { symbol: "✓", meaning: "Success" },
  redirect: { symbol: "→", meaning: "Redirect or not modified" },
  "client-error": { symbol: "!", meaning: "Error: the gateway or backend refused the request" },
  "server-error": { symbol: "✕", meaning: "Error: the gateway or backend failed" },
};

/** What a status means without its colour: a symbol to show and a sentence for hover and screen readers. */
export function statusMark(status: number): { symbol: string; meaning: string } {
  return STATUS_MARKS[statusClass(status)];
}

const REASONS: Record<string, string> = {
  missing_subscription: "No subscription key was sent",
  subscription_not_authorized: "The subscription key does not cover this API",
  no_route: "No API or operation matches this path",
  upstream_response: "Forwarded to the backend",
  cache_hit: "Answered from the response cache",
  backend_response_failure: "The backend answered with an error",
  policy_on_error_override: "An on-error policy replaced the response",
  request_body_too_large: "The request body is over the size limit",
  missing_required_claim: "The token lacks a required claim",
};

/** Why the gateway answered as it did, in plain words; an unknown reason is shown as recorded. */
export function reasonText(reason: string | null): string {
  if (!reason) return "";
  return REASONS[reason] ?? reason.replaceAll("_", " ");
}

export function relativeTime(iso: string, now: number): string {
  const seconds = Math.max(0, Math.round((now - Date.parse(iso)) / 1000));
  if (Number.isNaN(seconds)) return iso;
  if (seconds < 5) return "just now";
  if (seconds < 60) return `${seconds}s ago`;
  if (seconds < 3600) return `${Math.floor(seconds / 60)}m ago`;
  return `${Math.floor(seconds / 3600)}h ago`;
}

/** Milliseconds in an `hh:mm:ss.fffffff` span, the form APIM traces use for elapsed time. */
export function elapsedMs(span: string | undefined): number | null {
  const match = /^(\d+):(\d{2}):(\d{2}(?:\.\d+)?)$/.exec(span ?? "");
  if (!match) return null;
  return (Number(match[1]) * 3600 + Number(match[2]) * 60 + Number(match[3])) * 1000;
}

export function formatMs(value: number): string {
  if (value >= 100) return `${Math.round(value)} ms`;
  return `${value.toFixed(value >= 10 ? 1 : 2)} ms`;
}

function record(value: unknown): Record<string, unknown> | null {
  return value !== null && typeof value === "object" && !Array.isArray(value)
    ? (value as Record<string, unknown>)
    : null;
}

/** One line for a trace entry: its own message when it has one, otherwise what its data holds. */
export function stepMessage(source: string, data: unknown): string {
  if (typeof data === "string") return data;
  const fields = record(data);
  if (!fields) return "";
  if (typeof fields.message === "string") {
    const header = record(fields.header);
    if (header) return `${fields.message.replace(/ \(see below\)\.?$/, "")}: ${header.name} = ${header.value}`;
    if (typeof fields.name === "string")
      return `${fields.message.replace(/\.$/, "")}: ${fields.name} = ${String(fields.value)}`;
    if (typeof fields.expression === "string") return `${fields.message.replace(/\.$/, "")}: ${String(fields.value)}`;
    return fields.message;
  }
  const request = record(fields.request);
  if (request) return `Request received: ${request.method} ${request.url}`;
  const configuration = record(fields.configuration);
  if (configuration) {
    const api = record(configuration.api);
    return api ? `Matched the API published at ${api.from}` : "Matched an API and operation";
  }
  const status = record(record(fields.response)?.status);
  if (status) return `Backend answered ${status.code} ${status.reason ?? ""}`.trim();
  return source;
}

const SECTIONS: [string, string][] = [
  ["inbound", "Inbound"],
  ["backend", "Backend"],
  ["outbound", "Outbound"],
  ["on-error", "On error"],
];

/** Trace entries grouped under the four policy sections, in the order a request passes through them. */
export function timelineSections(entries: TraceEntry[]): TimelineSection[] {
  return SECTIONS.map(([section, label]) => ({
    section,
    label,
    steps: entries
      .filter((entry) => entry.section === section)
      .map((entry) => ({
        source: entry.source,
        message: stepMessage(entry.source, entry.data),
        elapsedMs: elapsedMs(entry.elapsed),
        data: entry.data,
      })),
  })).filter((group) => group.steps.length > 0);
}

/** The latest elapsed time in a trace, which the timeline's bars are drawn against. */
export function timelineSpan(sections: TimelineSection[]): number {
  return Math.max(0, ...sections.flatMap((group) => group.steps.map((step) => step.elapsedMs ?? 0)));
}

// Set by the client that sends the call again, or describing a connection that is gone.
const NOT_RESENT =
  /^(host|connection|content-length|transfer-encoding|accept-encoding|x-forwarded-.*|x-apim-trace|apim-debug-authorization)$/i;

/** A listed call as a request to send again. Only a traced call recorded its query and headers. */
export function resendRequest(
  item: RequestItem,
  entries: TraceEntry[],
): { request: { method: string; path: string; headers: Record<string, string> }; complete: boolean } {
  const headers: Record<string, string> = {};
  const received = entries
    .filter((entry) => entry.section === "inbound")
    .map((entry) => record(record(entry.data)?.request))
    .find((request) => typeof request?.url === "string" && Array.isArray(request.headers));
  if (!received) return { request: { method: item.method, path: item.path, headers }, complete: false };
  for (const header of received.headers as { name?: unknown; value?: unknown }[])
    if (typeof header?.name === "string" && !NOT_RESENT.test(header.name)) headers[header.name] = String(header.value);
  let path = item.path;
  try {
    path += new URL(received.url as string).search;
  } catch {
    // A URL that cannot be read still has a path from the list.
  }
  return { request: { method: item.method, path, headers }, complete: true };
}
