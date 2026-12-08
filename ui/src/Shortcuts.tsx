import { useEffect, useRef } from "react";
import "./shortcuts.css";

const SHORTCUTS: [string, string][] = [
  ["⌘ or Ctrl + Enter", "Send the request, or save the form you are in"],
  ["⌘ or Ctrl + S", "Save the form you are in"],
  ["/", "Search APIs and operations"],
  ["1 to 9", "Open that page in the menu, counting from Overview"],
  ["?", "Show or hide this list"],
];

// Forms that send something rather than save it; Save must not trigger them.
const SENDS = ".test-form, .replay-form, .connection-panel";

function currentForm(): HTMLFormElement | null {
  return (
    (document.activeElement?.closest("form") as HTMLFormElement | null) ??
    document.querySelector<HTMLFormElement>(".policy-form, .test-form")
  );
}

export function Shortcuts() {
  const dialog = useRef<HTMLDialogElement>(null);
  // A click outside the list closes it, so clicking Shortcuts again does too. That click lands on the
  // dialog itself, as one on its padding does, so look at where it was.
  useEffect(() => {
    const list = dialog.current;
    const onClick = (event: MouseEvent) => {
      if (!list || event.target !== list) return;
      const box = list.getBoundingClientRect();
      const inside =
        event.clientX >= box.left &&
        event.clientX <= box.right &&
        event.clientY >= box.top &&
        event.clientY <= box.bottom;
      if (!inside) list.close();
    };
    list?.addEventListener("click", onClick);
    return () => list?.removeEventListener("click", onClick);
  }, []);
  useEffect(() => {
    const onKey = (event: KeyboardEvent) => {
      if (event.isComposing || event.altKey) return;
      if (dialog.current?.open) {
        if (event.key === "?") dialog.current.close();
        return;
      }
      const command = event.metaKey || event.ctrlKey;
      if (command && (event.key === "Enter" || event.key.toLowerCase() === "s") && !event.shiftKey) {
        // Always ours on this page: the browser's own Save would save the HTML.
        event.preventDefault();
        const form = currentForm();
        if (!form?.checkVisibility() || (event.key !== "Enter" && form.matches(SENDS))) return;
        // Clicking keeps the button's own rules: a disabled one does nothing.
        form.querySelector<HTMLButtonElement>("button[type=submit]:not(:disabled)")?.click();
        return;
      }
      const target = event.target as HTMLElement;
      if (command || target.isContentEditable || target.closest("input, textarea, select")) return;
      if (event.key === "?") dialog.current?.showModal();
      else if (event.key === "/") {
        const search = document.querySelector<HTMLInputElement>(".search-field input");
        if (!search?.checkVisibility()) return;
        event.preventDefault();
        search.focus();
      } else if (/^[1-9]$/.test(event.key))
        document.querySelectorAll<HTMLButtonElement>(".side-menu button")[Number(event.key) - 1]?.click();
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, []);
  return (
    <>
      <button type="button" className="shortcuts-button" onClick={() => dialog.current?.showModal()}>
        Shortcuts
      </button>
      <dialog ref={dialog} className="shortcuts-dialog" aria-labelledby="shortcuts-title">
        <header>
          <h2 id="shortcuts-title">Keyboard shortcuts</h2>
          <button type="button" aria-label="Close" title="Close" onClick={() => dialog.current?.close()}>
            ✕
          </button>
        </header>
        <dl>
          {SHORTCUTS.map(([keys, action]) => (
            <div key={keys}>
              <dt>{keys}</dt>
              <dd>{action}</dd>
            </div>
          ))}
        </dl>
      </dialog>
    </>
  );
}
