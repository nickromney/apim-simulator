/* What the Settings and Versions tabs send to the gateway, and what they refuse to send.
 *
 * Pure: no DOM and no fetch, so `node --test` can load it as it is.
 */

export const METHODS = ['GET', 'POST', 'PUT', 'PATCH', 'DELETE', 'HEAD', 'OPTIONS'];

export const IMPORT_FORMATS = [
  ['openapi+json', 'OpenAPI JSON'],
  ['openapi', 'OpenAPI YAML or JSON'],
  ['swagger-json', 'Swagger 2 JSON'],
  ['openapi-link', 'OpenAPI link'],
  ['openapi+json-link', 'OpenAPI JSON link'],
  ['swagger-link-json', 'Swagger JSON link'],
];

export const newApiDraft = () => ({
  id: '', name: '', path: '', upstream_base_url: '', upstream_path_prefix: '', translate_required_query_parameters: 'template',
});

export function apiDraft(api) {
  return {
    id: api.id,
    name: api.name,
    path: api.path,
    upstream_base_url: api.upstream_base_url,
    upstream_path_prefix: api.upstream_path_prefix ?? '',
    translate_required_query_parameters: api.translate_required_query_parameters ?? 'template',
  };
}

export const newOperationDraft = () => ({ id: 'new-operation', name: 'New operation', method: 'GET', url_template: '/', description: '' });

export function operationDraft(operation) {
  return {
    id: operation.id,
    name: operation.name,
    method: operation.method,
    url_template: operation.url_template,
    description: operation.description ?? '',
  };
}

/** A save replaces the API, so it sends back what was read, and its policy, with the form's values over them. */
export function apiBody(draft, existing = {}, policyXml = '') {
  return {
    ...existing,
    name: draft.name || draft.id,
    path: draft.path,
    upstream_base_url: draft.upstream_base_url,
    upstream_path_prefix: draft.upstream_path_prefix,
    translate_required_query_parameters: draft.translate_required_query_parameters,
    policies_xml: policyXml,
  };
}

export function operationBody(draft, existing = {}, policyXml = '') {
  return {
    ...existing,
    name: draft.name || draft.id,
    method: draft.method,
    url_template: draft.url_template,
    description: draft.description || null,
    policies_xml: policyXml,
  };
}

/** The format a chosen specification file is imported as. */
export function importFormatFor(fileName) {
  return fileName.toLowerCase().endsWith('.json') ? 'openapi+json' : 'openapi';
}

export function importBody(draft, { format, value, upstream }) {
  return {
    name: draft.name || draft.id,
    path: draft.path,
    content_format: format,
    content_value: value.trim(),
    upstream_base_url: upstream.trim() || undefined,
    upstream_path_prefix: draft.upstream_path_prefix || undefined,
    translate_required_query_parameters: draft.translate_required_query_parameters,
  };
}

/** "3 operations", and anything the import had to say about the document. */
export function importSummary(result) {
  const notes = result.import.diagnostics;
  const count = result.import.operation_count;
  return `${count} ${count === 1 ? 'operation' : 'operations'}${notes.length ? ` · ${notes.join(' ')}` : ''}`;
}

// ---- Response examples and mocking ----

/** The examples mocking can answer with: the first non-null one for each status and content type. */
export function mockChoices(operation) {
  return (operation.responses ?? []).flatMap((response) => (typeof response.status_code !== 'number'
    ? []
    : (response.representations ?? []).flatMap((representation) => (representation.examples ?? [])
      .filter((example) => example.value != null)
      .slice(0, 1)
      .map((example) => ({
        status: Number(response.status_code),
        contentType: representation.content_type,
        name: example.name,
        value: example.value,
      })))));
}

export function formatMockBody(item) {
  return typeof item.value === 'string' && !item.contentType.toLowerCase().includes('json')
    ? item.value
    : JSON.stringify(item.value ?? null, null, 2);
}

export const sameRepresentation = (item, status, contentType) => String(item.status) === String(status)
  && item.contentType.toLowerCase() === String(contentType ?? '').trim().toLowerCase();

/**
 * What a mock action sends, or why it cannot be sent: {problem} or {path, body}.
 * action is 'response', 'enable' or 'disable'; form is {status, contentType, body, dirty}; selected is
 * the example being edited, or null for a new one.
 */
export function mockRequest(action, form, selected) {
  const code = Number(form.status);
  const contentType = form.contentType.trim();
  let value = form.body;
  if (action !== 'disable') {
    if (!Number.isInteger(code) || code < 100 || code > 599 || !contentType)
      return { problem: 'Enter a status from 100 to 599 and a content type.' };
    if (action === 'response' && contentType.toLowerCase().includes('json')) {
      try {
        value = JSON.parse(form.body);
      } catch {
        return { problem: 'Enter a valid JSON response example.' };
      }
      if (value === null) return { problem: 'The mock policy skips null examples. Enter a non-null JSON value.' };
    }
  }
  if (action !== 'response' && form.dirty) return { problem: 'Save the response example before changing mocking.' };
  if (action === 'response' && selected && !sameRepresentation(selected, code, contentType))
    return { problem: 'To change status or content type, create a new response example instead.' };
  return action === 'response'
    ? { path: 'response-example', body: { status_code: code, content_type: contentType, example_name: selected?.name ?? null, value } }
    : { path: 'mock-response', body: { enabled: action === 'enable', status_code: code, content_type: contentType } };
}

// ---- Versions ----

/**
 * What creating a version sends, or why it cannot be sent: {problem} or {body}.
 * form is {versionId, label, setId, newSetId, scheme, selector}; setId is '' to create a version set.
 */
export function versionRequest(form, versionSets) {
  const creatingSet = !form.setId;
  const versionSetId = creatingSet ? form.newSetId.trim() : form.setId;
  const selector = form.selector.trim();
  if (!form.versionId.trim() || !form.label.trim() || !versionSetId || (creatingSet && form.scheme !== 'Path' && !selector))
    return { problem: 'Complete all required fields.' };
  if (creatingSet && versionSets.some((item) => item.id === versionSetId))
    return { problem: 'That version set already exists. Select it from the list to reuse it.' };
  return {
    body: {
      version_id: form.versionId.trim(),
      api_version: form.label.trim(),
      version_set_id: versionSetId,
      ...(creatingSet ? { versioning_scheme: form.scheme } : {}),
      ...(creatingSet && form.scheme === 'Header' ? { version_header_name: selector } : {}),
      ...(creatingSet && form.scheme === 'Query' ? { version_query_name: selector } : {}),
    },
  };
}

/** "Scheme: Header (Api-Version)" for an existing version set. */
export function versionSetText(set) {
  return `Scheme: ${set.versioning_scheme === 'Segment' ? 'Path' : set.versioning_scheme}${
    set.version_header_name ? ` (${set.version_header_name})` : ''}${set.version_query_name ? ` (${set.version_query_name})` : ''}`;
}

/** Why an ID cannot be given to a new resource, or '' when it is free. A save to a taken ID would replace what is there. */
export function takenProblem(kind, id, items) {
  const held = items.find((item) => item.id.toLowerCase() === id.trim().toLowerCase());
  return held ? `There is already ${kind} with the ID ${held.id}. Choose another ID.` : '';
}

/** A sentence from the gateway, ready for another to follow it. */
export function asSentence(text) {
  return /[.!?]$/.test(text.trim()) ? text.trim() : `${text.trim()}.`;
}

/** What the reader is asked before an API goes, naming what goes with it. */
export function deleteApiQuestion(api) {
  const count = api.operations?.length ?? 0;
  if (!count) return `Delete API ${api.id}?`;
  return `Delete API ${api.id} and its ${count === 1 ? 'operation' : `${count} operations`}?`;
}
