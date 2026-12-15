/* The path and parameters the Test form offers for an operation.
 *
 * Pure: no DOM and no fetch, so `node --test` can load it as it is.
 */



export function operationTestPath(apiPath, urlTemplate) {
  return `/${[apiPath, urlTemplate.split("?", 1)[0]]
    .map((part) => part.replace(/^\/+|\/+$/g, ""))
    .filter(Boolean)
    .join("/")}`;
}

export function fillOperationTestPath(path, values) {
  return path.replace(/\{(\*?)([^{}]+)\}/g, (_, wildcard, name) => {
    const value = Object.hasOwn(values, name) ? values[name] : "value";
    return wildcard ? value.split("/").map(encodeURIComponent).join("/") : encodeURIComponent(value);
  });
}

export function operationTestParameters(operation) {
  const pathTemplate = operation.url_template.split("?", 1)[0];
  const metadata = new Map((operation.template_parameters ?? []).map((item) => [item.name.toLowerCase(), item]));
  const parameter = (name, item) =>
    item ? { ...item, name } : { name, type: "string", required: true };
  const pathNames = new Set(Array.from(pathTemplate.matchAll(/\{\*?([^{}]+)\}/g), ([, name]) => name));
  const path = Array.from(pathNames, (name) => parameter(name, metadata.get(name.toLowerCase())));
  for (const name of pathNames) metadata.delete(name.toLowerCase());

  const query = new Map((operation.request?.query_parameters ?? []).map((item) => [item.name.toLowerCase(), item]));
  const literalQuery = new Map();
  const queryTemplate = operation.url_template.slice(pathTemplate.length);
  for (const [name, value] of new URLSearchParams(queryTemplate)) {
    if (!name) continue;
    const key = name.toLowerCase();
    const placeholder = /^\{([^{}]+)\}$/.exec(value);
    if (placeholder) {
      const source = placeholder[1].toLowerCase();
      query.set(key, parameter(name, query.get(key) ?? metadata.get(source)));
      metadata.delete(source);
    } else {
      literalQuery.set(name, value);
      query.delete(key);
      metadata.delete(key);
    }
  }
  for (const [name, item] of metadata) if (!query.has(name)) query.set(name, item);

  return { path, query: Array.from(query.values()), literalQuery: Object.fromEntries(literalQuery) };
}

const prettyJson = (value) => JSON.stringify(value, null, 2);

function sampleNode(value, registry, seen) {
  if (!value || typeof value !== "object" || Array.isArray(value)) return {};
  if ("example" in value) return value.example;
  if ("default" in value) return value.default;
  if (Array.isArray(value.enum) && value.enum.length > 0) return value.enum[0];
  if (typeof value.$ref === "string") {
    const ref = value.$ref.split("/").at(-1) ?? "";
    if (seen.has(ref)) return {};
    return sampleNode(registry[ref], registry, new Set([...seen, ref]));
  }
  if (value.type === "object" || value.properties) {
    return Object.fromEntries(
      Object.entries(value.properties ?? {}).map(([key, child]) => [key, sampleNode(child, registry, seen)]),
    );
  }
  if (value.type === "array") return [];
  if (value.type === "integer" || value.type === "number") return 0;
  if (value.type === "boolean") return false;
  return "";
}

/** A body that fits one of the API's schemas: each example or default it gives, and a blank of the right type elsewhere. */
export function sampleSchema(schemaId, api) {
  const record = (api.schemas ?? []).find((item) => item.id === schemaId);
  if (!schemaId || !record) return {};
  let schema;
  try {
    schema = record.value ? JSON.parse(record.value) : undefined;
  } catch {
    schema = undefined;
  }
  if (!schema || typeof schema !== "object") schema = undefined;
  const registry = {
    ...(schema?.definitions ?? {}),
    ...(record.definitions ?? {}),
    ...(schema?.components?.schemas ?? {}),
    ...(record.components?.schemas ?? {}),
  };
  return sampleNode(registry[schemaId] ?? schema, registry, new Set([schemaId]));
}

/** What the Test form starts a parameter at. */
export function parameterValue(parameter) {
  if (parameter.default_value != null) return parameter.default_value;
  if (parameter.values?.length) return parameter.values[0];
  if (parameter.examples?.[0]?.value !== undefined) return String(parameter.examples[0].value);
  if (["integer", "number"].includes(parameter.type.toLowerCase())) return "1";
  if (parameter.type.toLowerCase() === "boolean") return "true";
  return "value";
}

/** What the Test form starts the body at: the operation's example, or a sample of its schema. */
export function initialTestBody(operation, api) {
  const representation = operation.request?.representations?.[0];
  const example = representation?.examples?.find((item) => item.value !== undefined)?.value;
  if (example !== undefined) return typeof example === "string" ? example : prettyJson(example);
  if (representation?.schema_id) return prettyJson(sampleSchema(representation.schema_id, api));
  return "";
}

/** The Test form as first shown for an operation: {pathParams, query, headers, body}. */
export function initialTestForm(operation, api) {
  const parameters = operationTestParameters(operation);
  const values = (list) => Object.fromEntries(list.map((parameter) => [parameter.name, parameterValue(parameter)]));
  return {
    pathParams: values(parameters.path),
    query: values(parameters.query),
    headers: { "x-apim-trace": "true", ...values(operation.request?.headers ?? []) },
    body: initialTestBody(operation, api),
  };
}

const firstNames = (...lists) => lists.find((list) => list?.length) ?? [];

/**
 * The request the Test form sends: the filled path, the key under the names this operation reads it
 * from, and the version where the API's version set looks for it.
 * form is {pathParams, query, headers, body, subscriptionKey}; summary is the gateway's summary.
 */
export function operationTestRequest(api, operation, summary, form) {
  const parameters = operationTestParameters(operation);
  let path = fillOperationTestPath(operationTestPath(api.path, operation.url_template), form.pathParams);
  const headers = { ...form.headers };
  const query = { ...form.query, ...parameters.literalQuery };
  if (form.subscriptionKey) {
    const names = summary?.subscription_key_names;
    const headerNames = firstNames(
      operation.subscription_header_names,
      api.subscription_header_names,
      names?.header_names ?? ["Ocp-Apim-Subscription-Key"],
    );
    const queryNames = firstNames(
      operation.subscription_query_param_names,
      api.subscription_query_param_names,
      names?.query_param_names,
    );
    for (const name of headerNames) headers[name] = form.subscriptionKey;
    for (const name of queryNames) query[name] = form.subscriptionKey;
  }
  const versionSetId = operation.api_version_set ?? api.api_version_set;
  const versionSet = summary?.api_version_sets?.find((item) => item.id === versionSetId);
  const version = operation.api_version ?? api.api_version;
  if (versionSet && version) {
    if (versionSet.versioning_scheme === "Header" && versionSet.version_header_name)
      headers[versionSet.version_header_name] = version;
    if (versionSet.versioning_scheme === "Query" && versionSet.version_query_name)
      query[versionSet.version_query_name] = version;
    if (versionSet.versioning_scheme === "Segment") {
      const apiPrefix = `/${api.path.replace(/^\/+|\/+$/g, "")}`;
      if (path === apiPrefix || path.startsWith(`${apiPrefix}/`))
        path = `${apiPrefix}/${encodeURIComponent(version)}${path.slice(apiPrefix.length)}`;
    }
  }
  const contentType = operation.request?.representations?.[0]?.content_type;
  if (form.body && contentType && !Object.keys(headers).some((name) => name.toLowerCase() === "content-type"))
    headers["Content-Type"] = contentType;
  return { method: operation.method, path, query, headers, body_text: form.body || undefined };
}

const operationWords = (operation) => `${operation.id} ${operation.name} ${operation.method} ${operation.url_template}`;

/** Whether the explorer's search finds this API, by its own words or those of one of its operations. */
export function apiMatches(api, search) {
  const query = search.trim().toLowerCase();
  return !query || `${api.id} ${api.name} ${api.path} ${api.operations.map(operationWords).join(" ")}`.toLowerCase().includes(query);
}

export function operationMatches(api, operation, search) {
  const query = search.trim().toLowerCase();
  return !query || `${api.id} ${api.name} ${operationWords(operation)}`.toLowerCase().includes(query);
}

/** The call most likely to work for someone new: one that needs no key, and a GET if there is one. */
export function firstCall(apis, products) {
  const open = new Set(products.filter((product) => !product.require_subscription).map((product) => product.id));
  const callable = apis.filter((api) => api.operations.length > 0);
  const api = callable.find((item) => item.products.some((id) => open.has(id))) ?? callable[0];
  return api ? { api, operation: api.operations.find((item) => item.method === "GET") ?? api.operations[0] } : null;
}
