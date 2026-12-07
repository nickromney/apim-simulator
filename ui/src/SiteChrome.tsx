import type { ReactNode } from "react";
import "./site-chrome.css";

export type Appearance = "system" | "light" | "dark";

/** The header the portal and its editor also show (app/site_chrome.py): same items, order and size. */
export function SiteHeader({
  gateway,
  appearance,
  onAppearance,
}: {
  gateway: string;
  appearance: Appearance;
  onAppearance: (appearance: Appearance) => void;
}) {
  // The portal is another origin and cannot read this page's storage, so the choice travels in the link.
  const query = `?appearance=${appearance}`;
  return (
    <header className="site-header">
      <strong>APIM Simulator</strong>
      <nav aria-label="Applications">
        <a
          href={window.location.pathname}
          aria-current="page"
          title="Manage APIs, products and subscriptions, and read request traces."
        >
          Console
        </a>
        <a
          href={`${gateway}/apim/portal${query}`}
          title="Browse published products, request a subscription, and try API calls against the local simulator."
        >
          Developer portal
        </a>
        <a
          href={`${gateway}/apim/portal/editor${query}`}
          title="Change how the developer portal looks: save a draft, preview it, then publish it."
        >
          Edit portal
        </a>
      </nav>
      <label className="site-appearance">
        Appearance{" "}
        <select value={appearance} onChange={(event) => onAppearance(event.target.value as Appearance)}>
          <option value="system">System</option>
          <option value="light">Light</option>
          <option value="dark">Dark</option>
        </select>
      </label>
    </header>
  );
}

export function SiteFooter({ children }: { children?: ReactNode }) {
  return (
    <footer className="site-footer">
      <p>
        Opinionated local simulator of Azure API Management for quick local feedback. Not affiliated with, endorsed by,
        or supported by Microsoft.
      </p>
      {children}
    </footer>
  );
}

/** The appearance carried by a link from the portal, else the saved one. */
export function initialAppearance(): Appearance {
  const known = (value: string | null): value is Appearance =>
    value === "system" || value === "light" || value === "dark";
  const url = new URL(window.location.href);
  const linked = url.searchParams.get("appearance");
  try {
    if (linked !== null) {
      url.searchParams.delete("appearance");
      window.history.replaceState(null, "", url);
    }
    if (known(linked)) {
      // Saved at once: the address no longer says so if this runs again.
      window.localStorage.setItem("apim-appearance", linked);
      return linked;
    }
    const saved = window.localStorage.getItem("apim-appearance");
    return known(saved) ? saved : "system";
  } catch {
    return known(linked) ? linked : "system";
  }
}
