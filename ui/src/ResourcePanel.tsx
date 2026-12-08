import { type FormEvent, useEffect, useState } from "react";
import { cellText, type Draft, draftFor, type Resource, saveBody } from "./areas";
import type { ManagementRequest } from "./management";

type Item = Record<string, unknown> & { id: string };
type Props = {
  resource: Resource;
  request: ManagementRequest;
  /** Changes when the console has been refreshed, so the list is read again. */
  version: unknown;
  disabled: boolean;
  onChanged: () => Promise<void>;
  onDirtyChange: (dirty: boolean) => void;
};

const reason = (error: unknown) => (error instanceof Error ? error.message : "The gateway refused the request.");

/** One kind of resource: a list, and a form to add, change or delete one. */
export function ResourcePanel({ resource, request, version, disabled, onChanged, onDirtyChange }: Props) {
  const url = `/apim/management/${resource.path}`;
  const [items, setItems] = useState<Item[] | null>(null);
  // null: no form. An Item being edited, or "new".
  const [editing, setEditing] = useState<Item | "new" | null>(null);
  const [id, setId] = useState("");
  const [draft, setDraft] = useState<Draft>({});
  const [dirty, setDirty] = useState(false);
  const [busy, setBusy] = useState(false);
  const [message, setMessage] = useState("");
  const existing = editing === "new" || editing === null ? undefined : editing;

  // biome-ignore lint/correctness/useExhaustiveDependencies: version says when to read again; request is new on every render.
  useEffect(() => {
    let current = true;
    request<Item[]>(url)
      .then((loaded) => current && setItems(loaded))
      .catch((error) => current && setMessage(reason(error)));
    return () => {
      current = false;
    };
  }, [url, version]);

  const markDirty = (value: boolean) => {
    setDirty(value);
    onDirtyChange(value);
  };
  function open(target: Item | "new" | null) {
    if (dirty && !window.confirm("Discard unsaved changes?")) return;
    markDirty(false);
    setMessage("");
    setEditing(target);
    const item = target === "new" || target === null ? undefined : target;
    setId(item?.id ?? "");
    setDraft(draftFor(resource, item));
  }
  async function change(action: () => Promise<string>) {
    setBusy(true);
    try {
      const done = await action();
      markDirty(false);
      setEditing(null);
      setMessage(done);
      setItems(await request<Item[]>(url));
      await onChanged();
    } catch (error) {
      setMessage(reason(error));
    } finally {
      setBusy(false);
    }
  }
  function save(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const name = id.trim();
    if (!existing && items?.some((item) => item.id.toLowerCase() === name.toLowerCase()))
      return setMessage(
        `There is already a ${resource.singular} with the ID ${name}. Select it in the list to edit it.`,
      );
    const body = saveBody(resource, draft, existing);
    void change(async () => {
      await request(`${url}/${encodeURIComponent(name)}`, { method: "PUT", body: JSON.stringify(body) });
      return `Saved ${resource.singular} ${name}. ${resource.next(name, body)}`;
    });
  }
  function remove() {
    if (!existing || !window.confirm(`Delete ${resource.singular} ${existing.id}? This cannot be undone.`)) return;
    void change(async () => {
      await request(`${url}/${encodeURIComponent(existing.id)}`, { method: "DELETE" });
      return `Deleted ${resource.singular} ${existing.id}.`;
    });
  }

  return (
    <div className="resource-page">
      <div className="button-row">
        <button type="button" disabled={disabled || busy || items === null} onClick={() => open("new")}>
          Add {resource.singular}
        </button>
      </div>
      <p className="resource-message" role="status">
        {message}
      </p>
      {editing ? (
        <form className="compact-form" onSubmit={save}>
          <h3>{existing ? `Edit ${existing.id}` : `New ${resource.singular}`}</h3>
          <fieldset disabled={disabled || busy}>
            <label>
              <span className="field-label">ID</span>
              <input
                required
                value={id}
                disabled={!!existing}
                onChange={(event) => {
                  setId(event.target.value);
                  markDirty(true);
                }}
              />
            </label>
            {resource.fields.map((field) => {
              const value = draft[field.name];
              const set = (next: string | boolean) => {
                setDraft({ ...draft, [field.name]: next });
                markDirty(true);
              };
              if (field.kind === "checkbox")
                return (
                  <label key={field.name} className="checkbox-field">
                    <input type="checkbox" checked={value === true} onChange={(event) => set(event.target.checked)} />{" "}
                    {field.label}
                  </label>
                );
              const shared = {
                value: String(value ?? ""),
                required: field.required,
                onChange: (event: { target: { value: string } }) => set(event.target.value),
              };
              return (
                // biome-ignore lint/a11y/noLabelWithoutControl: the control is whichever of the three below is drawn.
                <label key={field.name}>
                  <span className="field-label">{field.label}</span>
                  {field.options ? (
                    <select {...shared}>
                      {[...new Set([...field.options, shared.value])].map((option) => (
                        <option key={option} value={option}>
                          {option || "Not set"}
                        </option>
                      ))}
                    </select>
                  ) : field.kind === "long" ? (
                    <textarea rows={12} spellCheck={false} {...shared} />
                  ) : (
                    <input
                      {...shared}
                      type={field.hiddenWhen && draft[field.hiddenWhen] ? "password" : "text"}
                      autoComplete="off"
                    />
                  )}
                </label>
              );
            })}
            <div className="button-row">
              <button type="submit" disabled={!dirty}>
                Save
              </button>
              <button type="button" className="secondary-button" onClick={() => open(null)}>
                Cancel
              </button>
              {existing ? (
                <button type="button" className="danger-button" onClick={remove}>
                  Delete
                </button>
              ) : null}
            </div>
          </fieldset>
        </form>
      ) : null}
      {items?.length ? (
        <div className="resource-table">
          <table>
            <thead>
              <tr>
                <th scope="col">ID</th>
                {resource.columns.map((column) => (
                  <th scope="col" key={column.name}>
                    {column.label}
                  </th>
                ))}
              </tr>
            </thead>
            <tbody>
              {items.map((item) => (
                <tr key={item.id}>
                  <td>
                    <button
                      type="button"
                      className="link-button"
                      aria-label={`Edit ${item.id}`}
                      disabled={disabled || busy}
                      onClick={() => open(item)}
                    >
                      {item.id}
                    </button>
                  </td>
                  {resource.columns.map((column) => (
                    <td key={column.name}>{cellText(item[column.name])}</td>
                  ))}
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      ) : items ? (
        <p className="empty">None yet. Choose Add {resource.singular} to create the first.</p>
      ) : null}
    </div>
  );
}
