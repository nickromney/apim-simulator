import { useMemo, useRef } from "react";
import "./policy-editor.css";
import { scanPolicy } from "./policy-xml";

/** A textarea over a coloured copy of its own text, so typing, undo and screen readers stay native. */
export function PolicyEditor({
  value,
  readOnly,
  label,
  onChange,
}: {
  value: string;
  readOnly: boolean;
  label: string;
  onChange: (value: string) => void;
}) {
  const { tokens, problem } = useMemo(() => scanPolicy(value), [value]);
  const lines = value.split("\n").length;
  const copy = useRef<HTMLPreElement>(null);
  const gutter = useRef<HTMLPreElement>(null);
  return (
    <div>
      <div className="code-editor">
        <div className="code-gutter" aria-hidden="true">
          <pre ref={gutter}>
            {Array.from({ length: lines }, (_, index) => (
              // biome-ignore lint/suspicious/noArrayIndexKey: a line number is its position.
              <span key={index} className={problem?.line === index + 1 ? "problem" : undefined}>
                {`${index + 1}\n`}
              </span>
            ))}
          </pre>
        </div>
        <div className="code-surface">
          <pre ref={copy} aria-hidden="true">
            {tokens.map((token, index) => (
              // biome-ignore lint/suspicious/noArrayIndexKey: tokens are redrawn whole and hold no state.
              <span key={index} className={`tok-${token.kind}`}>
                {token.text}
              </span>
            ))}
            {"\n"}
          </pre>
          <textarea
            className="code-input"
            aria-label={label}
            aria-describedby="policy-problem"
            value={value}
            readOnly={readOnly}
            rows={Math.min(30, Math.max(12, lines + 1))}
            wrap="off"
            spellCheck={false}
            autoCapitalize="off"
            autoCorrect="off"
            onChange={(event) => onChange(event.target.value)}
            onScroll={({ currentTarget: { scrollLeft, scrollTop } }) => {
              if (copy.current) copy.current.style.transform = `translate(${-scrollLeft}px, ${-scrollTop}px)`;
              if (gutter.current) gutter.current.style.transform = `translateY(${-scrollTop}px)`;
            }}
          />
        </div>
      </div>
      <p id="policy-problem" className="policy-problem" role="status">
        {value && problem ? `Line ${problem.line}: ${problem.message}.` : ""}
      </p>
    </div>
  );
}
