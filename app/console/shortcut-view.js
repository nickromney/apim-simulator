/* Which key does what in the console.
 *
 * Pure: no DOM, so `node --test` can load it as it is.
 */

export const SHORTCUTS = [
  ['⌘ or Ctrl + Enter', 'Send the request, or save the form you are in'],
  ['⌘ or Ctrl + S', 'Save the form you are in'],
  ['/', 'Search the page you are on'],
  ['1 to 9', 'Open that page in the menu, counting from Overview'],
  ['?', 'Show or hide this list'],
];

/**
 * What a key press asks for, or null to leave it to the browser.
 * press is {key, command, alt, shift, composing}: command is ⌘ or Ctrl. where is {typing, listOpen}: typing
 * when the key went to a field, listOpen when the list of shortcuts is showing.
 * Answers 'send', 'save', 'help', 'search' or {page: n}, n counting from 0.
 */
export function shortcutFor(press, where) {
  if (press.composing || press.alt) return null;
  if (where.listOpen) return press.key === '?' ? 'help' : null;
  if (press.command) {
    if (press.shift) return null;
    if (press.key === 'Enter') return 'send';
    return press.key.toLowerCase() === 's' ? 'save' : null;
  }
  if (where.typing) return null;
  if (press.key === '?') return 'help';
  if (press.key === '/') return 'search';
  return /^[1-9]$/.test(press.key) ? { page: Number(press.key) - 1 } : null;
}
