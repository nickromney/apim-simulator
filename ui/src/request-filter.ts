import type { RequestItem } from "./trace-view";

// The request list's filter box: words match the path, method, route and reason; `status:`, `method:`,
// `api:` and `slow:` narrow further, and every term must match.

function statusMatches(value: string, status: number): boolean {
  if (/^[1-5]xx$/.test(value)) return Math.floor(status / 100) === Number(value[0]);
  if (value === "error") return status >= 400;
  return String(status).startsWith(value);
}

function termMatches(term: string, item: RequestItem): boolean {
  const [, field, value] = /^(status|method|api|slow):(.*)$/.exec(term) ?? [];
  if (field && !value) return true; // Still being typed.
  if (field === "status") return statusMatches(value, item.status_code);
  if (field === "method") return item.method.toLowerCase() === value;
  if (field === "api") return (item.api_id ?? "").toLowerCase().includes(value);
  if (field === "slow") {
    const threshold = Number.parseFloat(value.replace(/^>/, ""));
    return Number.isNaN(threshold) || item.duration_ms >= threshold;
  }
  return `${item.method} ${item.path} ${item.route ?? ""} ${item.reason ?? ""} ${item.status_code}`
    .toLowerCase()
    .includes(term);
}

export function filterRequests(items: RequestItem[], filter: string): RequestItem[] {
  const terms = filter.toLowerCase().split(/\s+/).filter(Boolean);
  return terms.length ? items.filter((item) => terms.every((term) => termMatches(term, item))) : items;
}
