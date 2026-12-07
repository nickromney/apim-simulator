import { statusClass, statusMark } from "./trace-view";

/** A status code that reads the same without its colour: a symbol beside it, and its meaning on hover. */
export function StatusPill({ status, label }: { status: number; label?: string }) {
  const { symbol, meaning } = statusMark(status);
  return (
    <span className={`status-pill ${statusClass(status)}`} title={`${status}: ${meaning}`}>
      <span aria-hidden="true">{symbol}</span> {label ?? status}
      <span className="visually-hidden"> {meaning}</span>
    </span>
  );
}
