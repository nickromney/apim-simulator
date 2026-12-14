/* The console's pages, grouped and ordered as in the Azure portal's menu.
 *
 * Pure: no DOM and no fetch, so `node --test` can load it as it is.
 *
 * A resource is {singular, path, columns: [{name, label}], fields, readOnly?, next(id, values)}.
 * A field is {name, label, kind?: 'long'|'checkbox'|'number', rows?, options?, required?, initial?,
 * hiddenWhen?, needs?}: an option is a value or {value, label}; hiddenWhen names a checkbox that
 * masks the field while it is ticked; needs names a checkbox the field is off without. readOnly
 * lists what a GET returns that a PUT does not take. A column may give text(value) for its cells.
 * intro is {paragraphs, details: {summary, points}, links} shown above the list, and members is
 * {label, singular, path, list} for the resources of another kind that one of these holds.
 */

const displayName = { name: 'display_name', label: 'Display name', required: true };
const description = { name: 'description', label: 'Description' };
const xml = { name: 'xml', label: 'Policy XML', kind: 'long', required: true, initial: '<fragment>\n</fragment>' };

export const resources = {
  workspaces: {
    singular: 'workspace',
    path: 'workspaces',
    columns: [
      { name: 'display_name', label: 'Display name' },
      { name: 'gateways', label: 'Gateways' },
    ],
    fields: [displayName, description],
    next: () => 'Create an API in it through the management API.',
    intro: {
      paragraphs: [
        'A workspace lets one team run its own part of a shared service. It owns APIs, products, subscriptions, named values, backends and policy fragments, and nothing outside it can use them. Most simulators do not need one: if you are on your own, leave this list empty.',
        'Workspace gateways are simplified. On Azure, one is separate infrastructure with its own network and scaling. Here it is a host name on this simulator, such as orders-gw.gateway.localhost: it decides which APIs answer, but adds no capacity or network isolation.',
      ],
      details: {
        summary: 'How workspaces work here, and how Azure differs',
        points: [
          'Policies: a workspace policy runs after the global policy and before product, API and operation policies.',
          "Isolation: the gateway refuses a save that uses another workspace's resources. Users and groups stay shared.",
          'Adding resources: this page creates the workspace. To put an API or product in it, include "workspace": "<workspace ID>" when you save it through the management API.',
          'Deleting: a workspace that still owns resources is not deleted. The Azure portal deletes them with it.',
        ],
      },
      links: [
        { label: 'Try the two-team example', href: 'https://github.com/nickromney/apim-simulator/blob/main/docs/WORKSPACES.md' },
        { label: 'Workspaces on Microsoft Learn', href: 'https://learn.microsoft.com/en-us/azure/api-management/workspaces-overview' },
      ],
    },
  },
  products: {
    singular: 'product',
    path: 'products',
    columns: [
      { name: 'name', label: 'Name' },
      { name: 'state', label: 'Publication', text: (value) => (value === 'published' ? 'Published' : 'Unpublished') },
      { name: 'require_subscription', label: 'Requires subscription' },
      { name: 'subscription_count', label: 'Subscriptions' },
    ],
    fields: [
      { name: 'name', label: 'Name', required: true },
      { name: 'description', label: 'Description', kind: 'long', rows: 3 },
      {
        name: 'state',
        label: 'Publication',
        options: [{ value: 'not_published', label: 'Unpublished' }, { value: 'published', label: 'Published' }],
        initial: 'not_published',
      },
      { name: 'require_subscription', label: 'Require subscription', kind: 'checkbox', initial: true },
      { name: 'approval_required', label: 'Require approval', kind: 'checkbox', needs: 'require_subscription' },
      { name: 'subscriptions_limit', label: 'Subscription limit', kind: 'number' },
      { name: 'terms', label: 'Terms', kind: 'long', rows: 4 },
    ],
    members: { label: 'APIs in this product', singular: 'API', path: 'apis', list: 'products' },
    next: () => 'Select it in the list to choose its APIs.',
  },
  'named-values': {
    singular: 'named value',
    path: 'named-values',
    columns: [
      { name: 'display_name', label: 'Display name' },
      { name: 'value', label: 'Value' },
      { name: 'secret', label: 'Secret' },
    ],
    fields: [
      displayName,
      { name: 'value', label: 'Value', hiddenWhen: 'secret' },
      { name: 'secret', label: 'Secret', kind: 'checkbox' },
    ],
    next: (_id, values) => `Use it in a policy as {{${String(values.display_name)}}}.`,
  },
  backends: {
    singular: 'backend',
    path: 'backends',
    columns: [
      { name: 'url', label: 'URL' },
      { name: 'type', label: 'Type' },
      { name: 'description', label: 'Description' },
    ],
    fields: [{ name: 'url', label: 'Runtime URL' }, description],
    next: (id) => `Send calls to it with <set-backend-service backend-id="${id}" /> in an inbound policy.`,
  },
  'policy-fragments': {
    singular: 'policy fragment',
    path: 'policy-fragments',
    columns: [],
    fields: [xml],
    readOnly: ['workspace'],
    next: (id) => `Reuse it in a policy with <include-fragment fragment-id="${id}" />.`,
  },
  tags: {
    singular: 'tag',
    path: 'tags',
    columns: [{ name: 'display_name', label: 'Display name' }],
    fields: [displayName],
    next: () => 'Assign it to an API through the management API.',
  },
  schemas: {
    singular: 'schema',
    path: 'schemas',
    columns: [
      { name: 'type', label: 'Type' },
      { name: 'description', label: 'Description' },
    ],
    fields: [
      { name: 'type', label: 'Type', options: ['json', 'xml'], initial: 'json' },
      description,
      { name: 'value', label: 'Schema', kind: 'long', required: true },
    ],
    next: (id) => `Check bodies against it with schema-id="${id}" in a validate-content policy.`,
  },
  users: {
    singular: 'user',
    path: 'users',
    columns: [
      { name: 'name', label: 'Name' },
      { name: 'email', label: 'Email' },
      { name: 'state', label: 'State' },
      { name: 'groups', label: 'Groups' },
    ],
    fields: [
      { name: 'first_name', label: 'First name', required: true },
      { name: 'last_name', label: 'Last name', required: true },
      { name: 'email', label: 'Email', required: true },
      { name: 'state', label: 'State', options: ['active', 'blocked'], initial: 'active' },
      { name: 'note', label: 'Note' },
    ],
    next: () => 'Choose the user in the developer portal to see what they can subscribe to.',
  },
  groups: {
    singular: 'group',
    path: 'groups',
    columns: [
      { name: 'name', label: 'Name' },
      { name: 'users', label: 'Members' },
      { name: 'products', label: 'Products' },
    ],
    fields: [{ name: 'name', label: 'Name', required: true }, description],
    next: () => 'Add members and link it to a product through the management API.',
  },
};

export const menu = [
  {
    group: '',
    items: [{ area: 'overview', label: 'Overview', summary: 'What this gateway holds, and what to try next.' }],
  },
  {
    group: 'APIs',
    items: [
      { area: 'workspaces', label: 'Workspaces', summary: 'Give a team its own APIs, products and policies.' },
      { area: 'apis', label: 'APIs', summary: 'Edit APIs, operations and policies, and send test calls.' },
      {
        area: 'products',
        label: 'Products',
        summary:
          'Group APIs so that callers can subscribe to them. A published product that requires a subscription appears in the developer portal.',
      },
      {
        area: 'subscriptions',
        label: 'Subscriptions',
        summary: 'Find the keys that callers send, approve or reject requests for them, and rotate them.',
      },
      {
        area: 'named-values',
        label: 'Named values',
        summary: 'Keep settings and secrets in one place, and use them in any policy as {{name}}.',
      },
      {
        area: 'backends',
        label: 'Backends',
        summary: 'Name the services behind your APIs, for policies to send calls to.',
      },
      {
        area: 'policy-fragments',
        label: 'Policy fragments',
        summary: 'Write a piece of policy once and include it in many.',
      },
      { area: 'tags', label: 'API tags', summary: 'Label APIs and operations.' },
      {
        area: 'schemas',
        label: 'Schemas',
        summary: 'Store JSON and XML schemas for policies that check requests and responses.',
      },
    ],
  },
  {
    group: 'Developer portal',
    items: [
      { area: 'users', label: 'Users', summary: 'The developers who sign in to the portal and own subscriptions.' },
      { area: 'groups', label: 'Groups', summary: 'Decide which developers can see which products.' },
    ],
  },
  {
    group: 'Monitoring',
    items: [
      {
        area: 'analytics',
        label: 'Analytics',
        summary:
          'See how many calls succeed and how long they take, by API, operation, product, subscription and user.',
      },
      { area: 'metrics', label: 'Metrics', summary: 'Chart requests and response times, split the way you need.' },
      {
        area: 'logs',
        label: 'Logs',
        summary: 'Search every call the gateway answered, under the column names Azure gives its gateway logs.',
      },
      {
        area: 'traces',
        label: 'Request traces',
        summary: 'Follow calls as they arrive, and step through the traced ones.',
      },
    ],
  },
];

export const menuItems = menu.flatMap((group) => group.items);

/** The page an address such as /#products opens. */
export function areaFromHash(hash) {
  return menuItems.find((item) => `#${item.area}` === hash)?.area ?? 'overview';
}

export function isResourceArea(area) {
  return Object.hasOwn(resources, area);
}

/** The form for a new resource, or for one read from the gateway. */
export function draftFor(resource, item) {
  return Object.fromEntries(
    resource.fields.map((field) => {
      const value = item ? item[field.name] : field.initial;
      return [field.name, field.kind === 'checkbox' ? value === true : String(value ?? '')];
    }),
  );
}

/** A save replaces the resource, so it sends back what was read with the form's values over it. */
export function saveBody(resource, draft, item) {
  const body = { ...item };
  for (const name of resource.readOnly ?? []) delete body[name];
  for (const field of resource.fields) {
    const value = draft[field.name];
    // Left blank, a field that held nothing still holds nothing.
    if (field.needs && !draft[field.needs]) body[field.name] = false;
    else if (field.kind === 'number') body[field.name] = value === '' ? null : Number(value);
    else body[field.name] = value === '' ? (item && item[field.name] === '' ? '' : null) : value;
  }
  return body;
}

/** Why the form cannot be saved as it stands, or '' when it can. */
export function draftProblem(resource, draft) {
  for (const field of resource.fields) {
    const value = draft[field.name];
    if (field.kind === 'number' && value !== '' && !(/^[1-9]\d*$/.test(value) && Number.isSafeInteger(Number(value))))
      return `${field.label} must be a positive whole number.`;
  }
  return '';
}

/** A field's choices as {value, label}, with the stored value added when it is not among them. */
export function optionsFor(field, value) {
  const options = field.options.map((option) => (typeof option === 'string' ? { value: option, label: option } : option));
  if (!options.some((option) => option.value === value)) options.push({ value, label: value });
  return options;
}

export function cellText(value) {
  if (Array.isArray(value)) return value.join(', ') || 'None';
  if (typeof value === 'boolean') return value ? 'Yes' : 'No';
  return value === null || value === undefined || value === '' ? '—' : String(value);
}
