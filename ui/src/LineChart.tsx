import { type KeyboardEvent, type PointerEvent, useEffect, useRef, useState } from "react";
import { axisTicks, clockTime, colourSlots, formatValue, lineRuns, type Series } from "./monitoring-view";

const HEIGHT = 220;
const MARGIN = { top: 12, right: 12, bottom: 26, left: 58 };
// With the colour, so that a line can be told from its neighbours without it.
const DASHES = ["", "7 4", "2 4", "10 3 2 3", "4 2", "12 5"];

type Props = { title: string; unit: string; timestamps: string[]; series: Series[]; hints?: Record<string, string> };

/** Lines over time on one scale, with a legend, the values under the pointer, and a table of them all. */
export function LineChart({ title, unit, timestamps, series, hints = {} }: Props) {
  const frame = useRef<HTMLDivElement>(null);
  const [width, setWidth] = useState(720);
  const [at, setAt] = useState<number | null>(null);
  const slots = useRef(new Map<string, number>());
  slots.current = colourSlots(
    series.map((item) => item.name),
    slots.current,
  );
  const slot = (name: string) => (slots.current.get(name) ?? 0) % DASHES.length;

  useEffect(() => {
    if (!frame.current) return;
    const observer = new ResizeObserver(([entry]) => setWidth(Math.max(280, entry.contentRect.width)));
    observer.observe(frame.current);
    return () => observer.disconnect();
  }, []);

  const last = timestamps.length - 1;
  const plotWidth = width - MARGIN.left - MARGIN.right;
  const plotHeight = HEIGHT - MARGIN.top - MARGIN.bottom;
  const ticks = axisTicks(Math.max(0, ...series.flatMap((item) => item.values.map((value) => value ?? 0))));
  const x = (index: number) => MARGIN.left + (last > 0 ? (index / last) * plotWidth : plotWidth / 2);
  const y = (value: number) => MARGIN.top + plotHeight * (1 - value / ticks[ticks.length - 1]);
  const labels = [...new Set([0, 0.25, 0.5, 0.75, 1].map((part) => Math.round(part * last)))];
  const shown = at === null ? null : Math.min(at, last);

  function point(event: PointerEvent<SVGSVGElement>) {
    const left = event.clientX - event.currentTarget.getBoundingClientRect().left - MARGIN.left;
    setAt(Math.max(0, Math.min(last, Math.round((left / plotWidth) * last))));
  }
  function step(event: KeyboardEvent<SVGSVGElement>) {
    const by = { ArrowLeft: -1, ArrowRight: 1 }[event.key];
    if (!by) return;
    event.preventDefault();
    setAt((current) => Math.max(0, Math.min(last, (current ?? last) + by)));
  }
  const key = (name: string) => (
    <svg className={`chart-key chart-series-${slot(name)}`} width="26" height="8" aria-hidden="true">
      <line x1="0" x2="26" y1="4" y2="4" strokeDasharray={DASHES[slot(name)]} />
    </svg>
  );

  return (
    <figure className="chart">
      <figcaption>{title}</figcaption>
      {series.length > 1 ? (
        <ul className="chart-legend">
          {series.map((item) => (
            <li key={item.name} title={hints[item.name]}>
              {key(item.name)} {item.name} <strong>{formatValue(item.summary, unit)}</strong>
            </li>
          ))}
        </ul>
      ) : null}
      <div className="chart-frame" ref={frame}>
        {/* biome-ignore lint/a11y/noNoninteractiveElementInteractions: the arrow keys read out what the pointer shows. */}
        <svg
          width={width}
          height={HEIGHT}
          role="img"
          aria-label={`${title}. Use the left and right arrow keys to read values.`}
          // biome-ignore lint/a11y/noNoninteractiveTabindex: the arrow keys need focus.
          tabIndex={0}
          onPointerMove={point}
          onPointerLeave={() => setAt(null)}
          onKeyDown={step}
          onBlur={() => setAt(null)}
        >
          {ticks.map((tick) => (
            <g key={tick}>
              <line className="chart-grid" x1={MARGIN.left} x2={width - MARGIN.right} y1={y(tick)} y2={y(tick)} />
              <text x={MARGIN.left - 8} y={y(tick) + 4} textAnchor="end">
                {formatValue(tick, unit)}
              </text>
            </g>
          ))}
          {labels.map((index) => (
            <text
              key={index}
              x={x(index)}
              y={HEIGHT - 8}
              textAnchor={index === 0 ? "start" : index === last ? "end" : "middle"}
            >
              {clockTime(timestamps[index])}
            </text>
          ))}
          {shown === null ? null : (
            <line
              className="chart-crosshair"
              x1={x(shown)}
              x2={x(shown)}
              y1={MARGIN.top}
              y2={MARGIN.top + plotHeight}
            />
          )}
          {series.map((item) => (
            <g key={item.name} className={`chart-series-${slot(item.name)}`}>
              {lineRuns(item.values).map((run) =>
                run.length === 1 ? (
                  <circle key={run[0].index} cx={x(run[0].index)} cy={y(run[0].value)} r={4} />
                ) : (
                  <polyline
                    key={run[0].index}
                    points={run.map(({ index, value }) => `${x(index)},${y(value)}`).join(" ")}
                    strokeDasharray={DASHES[slot(item.name)]}
                  />
                ),
              )}
              {shown !== null && item.values[shown] != null ? (
                <circle cx={x(shown)} cy={y(item.values[shown])} r={4} />
              ) : null}
            </g>
          ))}
        </svg>
        {shown === null ? null : (
          <div
            className="chart-tooltip"
            role="status"
            style={x(shown) > width / 2 ? { right: width - x(shown) + 12 } : { left: x(shown) + 12 }}
          >
            <strong>{clockTime(timestamps[shown])}</strong>
            {series.map((item) => (
              <span key={item.name}>
                {key(item.name)} {item.name}: {formatValue(item.values[shown], unit)}
              </span>
            ))}
          </div>
        )}
      </div>
      <details>
        <summary>Show as a table</summary>
        <div className="resource-table chart-table">
          <table>
            <thead>
              <tr>
                <th scope="col">Time</th>
                {series.map((item) => (
                  <th scope="col" key={item.name}>
                    {item.name}
                  </th>
                ))}
              </tr>
            </thead>
            <tbody>
              {timestamps.map((time, index) => (
                <tr key={time}>
                  <td>{clockTime(time)}</td>
                  {series.map((item) => (
                    <td key={item.name}>{formatValue(item.values[index], unit)}</td>
                  ))}
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      </details>
    </figure>
  );
}
