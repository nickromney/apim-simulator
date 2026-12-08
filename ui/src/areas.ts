/** The console's pages, grouped and ordered as in the Azure portal's menu. */

export type Field = {
  name: string;
  label: string;
  kind?: "long" | "checkbox";
  options?: readonly string[];
  required?: boolean;
  initial?: string | boolean;
  /** Masked while this checkbox is ticked. */
  hiddenWhen?: string;
};

export type Resource = {
  singular: string;
  path: string;
  columns: readonly { name: string; label: string }[];
  fields: readonly Field[];
  /** Fields a GET returns that a PUT does not take. */
  readOnly?: readonly string[];
  /** What to do with it once it is saved. */
  next: (id: string, values: Record<string, unknown>) => string;
};

const displayName: Field = { name: "display_name", label: "Display name", required: true };
const description: Field = { name: "description", label: "Description" };
const xml: Field = {
  name: "xml",
  label: "Policy XML",
  kind: "long",
  required: true,
  initial: "<fragment>\n</fragment>",
};

export const resources = {
  workspaces: {
    singular: "workspace",
    path: "workspaces",
    columns: [
      { name: "display_name", label: "Display name" },
      { name: "gateways", label: "Gateways" },
    ],
    fields: [displayName, description],
    next: () => "Create an API in it through the management API.",
  },
  "named-values": {
    singular: "named value",
    path: "named-values",
    columns: [
      { name: "display_name", label: "Display name" },
      { name: "value", label: "Value" },
      { name: "secret", label: "Secret" },
    ],
    fields: [
      displayName,
      { name: "value", label: "Value", hiddenWhen: "secret" },
      { name: "secret", label: "Secret", kind: "checkbox" },
    ],
    next: (_id, values) => `Use it in a policy as {{${String(values.display_name)}}}.`,
  },
  backends: {
    singular: "backend",
    path: "backends",
    columns: [
      { name: "url", label: "URL" },
      { name: "type", label: "Type" },
      { name: "description", label: "Description" },
    ],
    fields: [{ name: "url", label: "Runtime URL" }, description],
    next: (id) => `Send calls to it with <set-backend-service backend-id="${id}" /> in an inbound policy.`,
  },
  "policy-fragments": {
    singular: "policy fragment",
    path: "policy-fragments",
    columns: [],
    fields: [xml],
    readOnly: ["workspace"],
    next: (id) => `Reuse it in a policy with <include-fragment fragment-id="${id}" />.`,
  },
  tags: {
    singular: "tag",
    path: "tags",
    columns: [{ name: "display_name", label: "Display name" }],
    fields: [displayName],
    next: () => "Assign it to an API through the management API.",
  },
  schemas: {
    singular: "schema",
    path: "schemas",
    columns: [
      { name: "type", label: "Type" },
      { name: "description", label: "Description" },
    ],
    fields: [
      { name: "type", label: "Type", options: ["json", "xml"], initial: "json" },
      description,
      { name: "value", label: "Schema", kind: "long", required: true },
    ],
    next: (id) => `Check bodies against it with schema-id="${id}" in a validate-content policy.`,
  },
  users: {
    singular: "user",
    path: "users",
    columns: [
      { name: "name", label: "Name" },
      { name: "email", label: "Email" },
      { name: "state", label: "State" },
      { name: "groups", label: "Groups" },
    ],
    fields: [
      { name: "first_name", label: "First name", required: true },
      { name: "last_name", label: "Last name", required: true },
      { name: "email", label: "Email", required: true },
      { name: "state", label: "State", options: ["active", "blocked"], initial: "active" },
      { name: "note", label: "Note" },
    ],
    next: () => "Choose the user in the developer portal to see what they can subscribe to.",
  },
  groups: {
    singular: "group",
    path: "groups",
    columns: [
      { name: "name", label: "Name" },
      { name: "users", label: "Members" },
      { name: "products", label: "Products" },
    ],
    fields: [{ name: "name", label: "Name", required: true }, description],
    next: () => "Add members and link it to a product through the management API.",
  },
} satisfies Record<string, Resource>;

export type ResourceArea = keyof typeof resources;
export type ManagementArea =
  | "overview"
  | "apis"
  | "products"
  | "subscriptions"
  | "analytics"
  | "metrics"
  | "logs"
  | "traces"
  | ResourceArea;

type MenuItem = { area: ManagementArea; label: string; summary: string };

export const menu: readonly { group: string; items: readonly MenuItem[]; portal?: boolean }[] = [
  {
    group: "",
    items: [{ area: "overview", label: "Overview", summary: "What this gateway holds, and what to try next." }],
  },
  {
    group: "APIs",
    items: [
      { area: "workspaces", label: "Workspaces", summary: "Give a team its own APIs, products and policies." },
      { area: "apis", label: "APIs", summary: "Edit APIs, operations and policies, and send test calls." },
      {
        area: "products",
        label: "Products",
        summary:
          "Group APIs so that callers can subscribe to them. A published product that requires a subscription appears in the developer portal.",
      },
      {
        area: "subscriptions",
        label: "Subscriptions",
        summary: "Find the keys that callers send, approve or reject requests for them, and rotate them.",
      },
      {
        area: "named-values",
        label: "Named values",
        summary: "Keep settings and secrets in one place, and use them in any policy as {{name}}.",
      },
      {
        area: "backends",
        label: "Backends",
        summary: "Name the services behind your APIs, for policies to send calls to.",
      },
      {
        area: "policy-fragments",
        label: "Policy fragments",
        summary: "Write a piece of policy once and include it in many.",
      },
      { area: "tags", label: "API tags", summary: "Label APIs and operations." },
      {
        area: "schemas",
        label: "Schemas",
        summary: "Store JSON and XML schemas for policies that check requests and responses.",
      },
    ],
  },
  {
    group: "Developer portal",
    portal: true,
    items: [
      { area: "users", label: "Users", summary: "The developers who sign in to the portal and own subscriptions." },
      { area: "groups", label: "Groups", summary: "Decide which developers can see which products." },
    ],
  },
  {
    group: "Monitoring",
    items: [
      {
        area: "analytics",
        label: "Analytics",
        summary:
          "See how many calls succeed and how long they take, by API, operation, product, subscription and user.",
      },
      { area: "metrics", label: "Metrics", summary: "Chart requests and response times, split the way you need." },
      {
        area: "logs",
        label: "Logs",
        summary: "Search every call the gateway answered, under the column names Azure gives its gateway logs.",
      },
      {
        area: "traces",
        label: "Request traces",
        summary: "Follow calls as they arrive, and step through the traced ones.",
      },
    ],
  },
];

export const menuItems = menu.flatMap((group) => group.items);

/** The page an address such as /#products opens. */
export function areaFromHash(hash: string): ManagementArea {
  return menuItems.find((item) => `#${item.area}` === hash)?.area ?? "overview";
}

export function isResourceArea(area: ManagementArea): area is ResourceArea {
  return Object.hasOwn(resources, area);
}

type CallableApi = { products: string[]; operations: { method: string }[] };

/** The call most likely to work for someone new: one that needs no key, and a GET if there is one. */
export function firstCall<Api extends CallableApi>(
  apis: readonly Api[],
  products: readonly { id: string; require_subscription: boolean }[],
): { api: Api; operation: Api["operations"][number] } | null {
  const open = new Set(products.filter((product) => !product.require_subscription).map((product) => product.id));
  const callable = apis.filter((api) => api.operations.length > 0);
  const api = callable.find((item) => item.products.some((id) => open.has(id))) ?? callable[0];
  return api ? { api, operation: api.operations.find((item) => item.method === "GET") ?? api.operations[0] } : null;
}

export type Draft = Record<string, string | boolean>;

/** The form for a new resource, or for one read from the gateway. */
export function draftFor(resource: Resource, item?: Record<string, unknown>): Draft {
  return Object.fromEntries(
    resource.fields.map((field) => {
      const value = item ? item[field.name] : field.initial;
      return [field.name, field.kind === "checkbox" ? value === true : String(value ?? "")];
    }),
  );
}

/** A save replaces the resource, so it sends back what was read with the form's values over it. */
export function saveBody(resource: Resource, draft: Draft, item?: Record<string, unknown>): Record<string, unknown> {
  const body: Record<string, unknown> = { ...item };
  for (const name of resource.readOnly ?? []) delete body[name];
  for (const field of resource.fields) {
    const value = draft[field.name];
    // Left blank, a field that held nothing still holds nothing.
    body[field.name] = value === "" ? (item && item[field.name] === "" ? "" : null) : value;
  }
  return body;
}

export function cellText(value: unknown): string {
  if (Array.isArray(value)) return value.join(", ") || "None";
  if (typeof value === "boolean") return value ? "Yes" : "No";
  return value === null || value === undefined || value === "" ? "—" : String(value);
}
