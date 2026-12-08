# XML and JSON transforms — adapted subset

`xml-to-json` and `json-to-xml` convert the message in the section where they
run: the request body in inbound, the response body in outbound and on-error.
They are not allowed in backend. After a conversion the message's
`Content-Type` becomes `application/json` or `application/xml`.

```xml
<outbound>
  <base />
  <xml-to-json kind="direct" apply="always" consider-accept-header="false" />
</outbound>
```

This is the hands-on lab's calculator step: an XML backend answers in JSON.

## When a conversion happens

| Attribute | Behaviour |
| --- | --- |
| `apply="always"` | Convert whatever the message's content type |
| `apply="content-type-xml"` / `"content-type-json"` | Convert only when the message's `Content-Type` contains `xml` / `json` |
| `consider-accept-header` (default `true`) | Convert only when the client's `Accept` header contains `json` (for `xml-to-json`) or `xml` (for `json-to-xml`). A missing or `*/*` Accept header does not count. `false` skips this check |

Both checks must pass. A message that does not parse is left unchanged, and the
trace records why a conversion was skipped.

## xml-to-json mapping

`direct` keeps the XML document's structure. `javascript-friendly` avoids
names that need quoting in JavaScript, and makes every element an object:

| XML | `direct` | `javascript-friendly` |
| --- | --- | --- |
| `<order id="7">…</order>` (root) | `{"order": {"@id": "7", …}}` | `{"order": {"id": "7", …}}` |
| `<note>gift</note>` | `"note": "gift"` | `"note": {"$t": "gift"}` |
| `<line sku="a">2</line>` | `"line": {"@sku": "a", "#text": "2"}` | `"line": {"sku": "a", "$t": "2"}` |
| `<![CDATA[x]]>` | `"$cdata_section": "x"` | `"cdata_section": "x"` |
| two `<line>` siblings | `"line": [ … , … ]` | `"line": [ … , … ]` |
| `<empty />` | `"empty": null` | `"empty": null` |
| `xmlns:s="urn:s"` and `<s:Body>` | `"@xmlns$s": "urn:s"`, `"s$Body"` | `"xmlns$s": "urn:s"`, `"s$Body"` |

Values stay strings. `always-array-child-elements="true"` makes every element
an array, including the root. The XML declaration is dropped.

## json-to-xml mapping

The document starts with a byte order mark, and its root is `<Document>`.

| JSON | XML |
| --- | --- |
| `{"a": 1}` | `<Document><a>1</a></Document>` |
| `[1, 2]` | `<Document><Array>1</Array><Array>2</Array></Document>` |
| `"b": [1, 2]`, `"b": []` | `<b>1</b><b>2</b>`, `<b />` |
| `"t": true` | `<t>True</t>` |
| `"n": null` | `<n xsi:nil="true" xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance" />` |
| `"d": "2026-01-02T03:04:05+02:00"` | `<d>1/2/2026 1:04:05 AM</d>` (UTC), or as written with `parse-date="false"` |
| `"@id": "x"`, `"#text": "x"`, `"c d": "x"` | `<_id>x</_id>`, `<_text>x</_text>`, `<c_d>x</c_d>`: a character an XML name cannot hold becomes `_` |
| Properties inside `attribute-block-name` | Attributes |
| Properties named `namespace-prefix` or starting `namespace-prefix:` | Namespace declarations |

`namespace-separator` (default `_`) becomes `:` only after a prefix declared
with `namespace-prefix`, so ordinary `snake_case` names are kept.

## What has not been compared with Azure

The mappings match a live API Management service, recorded on 2026-12-08, except for:

- `namespace-prefix`, `namespace-separator` and `attribute-block-name`. These
  follow Microsoft's example, whose root is its one property instead of
  `<Document>`. That example's output omits the `v1:QueryItem` element that its
  input contains; the simulator keeps it.
- Dates with no offset, or with fractions of a second.

References: [xml-to-json](https://learn.microsoft.com/en-us/azure/api-management/xml-to-json-policy),
[json-to-xml](https://learn.microsoft.com/en-us/azure/api-management/json-to-xml-policy).
Evidence: `tests/test_live_apim_gateway.py` and `tests/test_policy_xml_json.py` (`POLICY-XML-JSON`).
