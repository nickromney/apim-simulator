/* How the page uses its width: the menu can be hidden, and side-by-side panels stacked.
 *
 * Both are classes on the root element, so they last from page to page until a reload. Panels
 * also stack by themselves where there is no room for them side by side; see console.css.
 */

import { h } from './dom.js';

const root = document.documentElement;

/** Wires the button that hides and shows the menu. */
export function installLayout(menuButton) {
  menuButton.addEventListener('click', () => {
    const hidden = root.classList.toggle('menu-hidden');
    menuButton.setAttribute('aria-expanded', String(!hidden));
  });
}

/** The button that stacks a page's panels at full width, for pages that have panels side by side. */
export function stackToggle() {
  const button = h('button', {
    type: 'button',
    class: 'stack-toggle',
    'aria-pressed': String(root.classList.contains('stacked')),
    title: 'Put the panels under one another, each at full width',
  }, 'Stack panels');
  button.addEventListener('click', () => {
    button.setAttribute('aria-pressed', String(root.classList.toggle('stacked')));
  });
  return button;
}
