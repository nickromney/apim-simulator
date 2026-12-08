// How the console words a response, writes a request as curl, and compares two answers to one request.

export type ReplayRequest = {
  method: string;
  path: string;
  query?: Record<string, string>;
  headers?: Record<string, string>;
  body_text?: string | null;
  body_base64?: string | null;
};

export type ReplayResponse = {
  status_code: number;
  headers: Record<string, string>;
  body_text: string | null;
  body_base64: string | null;
};

const STATUS_TEXT: Record<number, string> = {
  200: "OK",
  201: "Created",
  202: "Accepted",
  204: "No Content",
  301: "Moved Permanently",
  302: "Found",
  304: "Not Modified",
  400: "Bad Request",
  401: "Unauthorized",
  403: "Forbidden",
  404: "Not Found",
  405: "Method Not Allowed",
  409: "Conflict",
  413: "Content Too Large",
  415: "Unsupported Media Type",
  429: "Too Many Requests",
  500: "Internal Server Error",
  502: "Bad Gateway",
  503: "Service Unavailable",
  504: "Gateway Timeout",
};

export function statusLine(status: number): string {
  return STATUS_TEXT[status] ? `${status} ${STATUS_TEXT[status]}` : String(status);
}

export function headerValue(headers: Record<string, string>, name: string): string {
  return Object.entries(headers).find(([key]) => key.toLowerCase() === name.toLowerCase())?.[1] ?? "";
}

export function bodySize(response: ReplayResponse): number {
  if (response.body_base64 != null) {
    const padding = /=*$/.exec(response.body_base64)?.[0].length ?? 0;
    return (response.body_base64.length / 4) * 3 - padding;
  }
  return new TextEncoder().encode(response.body_text ?? "").length;
}

export function formatBytes(bytes: number): string {
  if (bytes < 1024) return `${bytes} B`;
  if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(1)} KB`;
  return `${(bytes / 1024 / 1024).toFixed(1)} MB`;
}

/** Re-indent JSON without parsing it into numbers, so a long ID or 1.0 is shown exactly as it was sent. */
export function prettyJsonText(text: string): string | null {
  try {
    JSON.parse(text);
  } catch {
    return null;
  }
  let out = "";
  let depth = 0;
  const newline = () => `\n${"  ".repeat(depth)}`;
  const tokens = text.match(/"(?:[^"\\]|\\.)*"|[{}[\],:]|[^\s{}[\],:"]+/g) ?? [];
  tokens.forEach((token, index) => {
    const next = tokens[index + 1];
    if (token === "{" || token === "[") {
      depth += 1;
      out += next === "}" || next === "]" ? token : token + newline();
    } else if (token === "}" || token === "]") {
      depth -= 1;
      const previous = tokens[index - 1];
      out += previous === "{" || previous === "[" ? token : newline() + token;
    } else if (token === ",") out += token + newline();
    else if (token === ":") out += ": ";
    else out += token;
  });
  return out;
}

function shellQuote(value: string): string {
  return `'${value.replaceAll("'", "'\\''")}'`;
}

/** The same request as a curl command. The console's own trace header is kept, so the call shows up in traces. */
export function curlCommand(baseUrl: string, request: ReplayRequest): string {
  const query = new URLSearchParams(request.query ?? {}).toString();
  const separator = request.path.includes("?") ? "&" : "?";
  const path = request.path.startsWith("/") ? request.path : `/${request.path}`;
  const url = `${baseUrl.replace(/\/$/, "")}${path}${query ? separator + query : ""}`;
  const method = request.method.toUpperCase();
  const parts = [`curl -i${method === "HEAD" ? "I" : method === "GET" ? "" : ` -X ${method}`} ${shellQuote(url)}`];
  if (method === "GET" && request.body_text) parts[0] = `curl -i -X GET ${shellQuote(url)}`;
  for (const [name, value] of Object.entries(request.headers ?? {})) {
    if (name.toLowerCase() === "content-length") continue;
    // curl drops a header given as "Name:", and sends an empty one given as "Name;".
    parts.push(`-H ${shellQuote(value === "" ? `${name};` : `${name}: ${value}`)}`);
  }
  if (request.body_text) {
    // Without this curl would label the body as a form.
    if (!headerValue(request.headers ?? {}, "content-type")) parts.push("-H 'Content-Type:'");
    parts.push(`--data-raw ${shellQuote(request.body_text)}`);
  }
  return parts.join(" \\\n  ");
}

// Different on every call, so they say nothing about a policy edit.
const VOLATILE = new Set([
  "age",
  "apim-trace-id",
  "date",
  "request-id",
  "x-apim-trace",
  "x-apim-trace-id",
  "x-apim-trace-location",
  "x-correlation-id",
  "x-request-id",
]);

const shorten = (value: string) => (value.length > 80 ? `${value.slice(0, 79)}…` : value);

function comparable(headers: Record<string, string>): Map<string, string> {
  return new Map(
    Object.entries(headers)
      .map(([name, value]) => [name.toLowerCase(), value] as const)
      .filter(([name]) => !VOLATILE.has(name)),
  );
}

/** What changed between two answers, one line each; empty when nothing did. */
/** What to do about an answer that a newcomer is likely to meet, if anything. */
export function responseHint(response: ReplayResponse): string {
  const body = response.body_text ?? "";
  if (response.status_code !== 401) return "";
  if (body.includes("missing subscription key"))
    return "This API needs a subscription key. Choose a saved key in the Test form and send again. If there is none, subscribe to one of its products in the developer portal.";
  if (body.includes("invalid subscription key"))
    return "This key does not open this API. Choose a key for one of the API's products, and check on Subscriptions that it is active.";
  return "";
}

export function responseChanges(before: ReplayResponse, after: ReplayResponse): string[] {
  const changes: string[] = [];
  if (before.status_code !== after.status_code)
    changes.push(`Status changed from ${statusLine(before.status_code)} to ${statusLine(after.status_code)}`);
  const old = comparable(before.headers);
  const current = comparable(after.headers);
  for (const [name, value] of current) {
    const previous = old.get(name);
    if (previous === undefined) changes.push(`Header added: ${name}: ${shorten(value)}`);
    else if (previous !== value && name !== "content-length")
      changes.push(`Header changed: ${name}: ${shorten(previous)} → ${shorten(value)}`);
  }
  for (const name of old.keys()) if (!current.has(name)) changes.push(`Header removed: ${name}`);
  if (before.body_text !== after.body_text || before.body_base64 !== after.body_base64) changes.push("Body changed");
  return changes;
}

/** Whether two sends were the same request, so their answers can be compared. */
export function sameRequest(left: ReplayRequest, right: ReplayRequest): boolean {
  const key = (request: ReplayRequest) => {
    const sorted = (values?: Record<string, string>) => Object.entries(values ?? {}).sort();
    return JSON.stringify([
      request.method,
      request.path,
      sorted(request.query),
      sorted(request.headers),
      request.body_text ?? "",
      request.body_base64 ?? "",
    ]);
  };
  return key(left) === key(right);
}
