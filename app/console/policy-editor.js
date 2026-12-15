/* A textarea over a coloured copy of its own text, so typing, undo and screen readers stay native. */

import { h } from './dom.js';
import { scanPolicy } from './policy-xml.js';

/** Returns {el, value(), set(xml, {readOnly, label}), focus()}; onChange is told of each edit. */
export function policyEditor(onChange) {
  const gutter = h('pre');
  const copy = h('pre', { 'aria-hidden': 'true' });
  const problem = h('p', { id: 'policy-problem', class: 'policy-problem', role: 'status' });
  const input = h('textarea', {
    class: 'code-input', 'aria-describedby': 'policy-problem', wrap: 'off', spellcheck: 'false',
    autocapitalize: 'off', autocorrect: 'off',
  });

  function paint() {
    const value = input.value;
    const scan = scanPolicy(value);
    const lines = value.split('\n').length;
    copy.replaceChildren(...scan.tokens.map((token) => h('span', { class: `tok-${token.kind}` }, token.text)), '\n');
    gutter.replaceChildren(...Array.from({ length: lines }, (_, index) => h('span',
      { class: scan.problem?.line === index + 1 ? 'problem' : null }, `${index + 1}\n`)));
    input.rows = Math.min(30, Math.max(12, lines + 1));
    problem.textContent = value && scan.problem ? `Line ${scan.problem.line}: ${scan.problem.message}.` : '';
  }
  const follow = () => {
    copy.style.transform = `translate(${-input.scrollLeft}px, ${-input.scrollTop}px)`;
    gutter.style.transform = `translateY(${-input.scrollTop}px)`;
  };
  input.addEventListener('input', () => {
    paint();
    onChange(input.value);
  });
  input.addEventListener('scroll', follow);

  return {
    el: h('div', null,
      h('div', { class: 'code-editor' },
        h('div', { class: 'code-gutter', 'aria-hidden': 'true' }, gutter),
        h('div', { class: 'code-surface' }, copy, input)),
      problem),
    value: () => input.value,
    set(xml, { readOnly = false, label = 'Policy XML' } = {}) {
      input.value = xml;
      input.readOnly = readOnly;
      input.setAttribute('aria-label', label);
      paint();
      input.scrollTop = 0;
      input.scrollLeft = 0;
      follow();
    },
    focus: () => input.focus(),
  };
}
