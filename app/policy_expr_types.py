"""The C# type an attribute's policy expression must return.

A live gateway compiles every expression and refuses a policy whose expression
returns the wrong type: `token-quota="@(100)"` is an int where a long is
needed, `<set-header><value>@(5)</value>` an int where a string is needed. The
rows below were each observed on a Developer-tier service on 2026-12-04.

It also refuses a member read straight off a context variable, which is an
`object` until it is cast: `context.Variables["token"].Claims` does not
compile where `((Jwt)context.Variables["token"]).Claims` does (2026-12-05).
Nor does the bare name `request`, which a Learn sample uses for context.Request.

This is not a C# compiler. `static_type` names a type only when the text
leaves no doubt (a literal, a cast, a `Convert` call, a typed lookup) and
answers None otherwise, and None is always accepted. A wrong policy can
therefore still load here; a right one is never refused.

This module imports only the policy catalogue from the gateway, so anything can import it.
"""

from __future__ import annotations

import re
from xml.etree.ElementTree import Element

from app.policy_catalogue import policy_element

# element -> attribute -> required type. "literal" takes no expression at all.
TYPED_ATTRIBUTES: dict[str, dict[str, str]] = {
    "llm-token-limit": {
        "token-quota": "long",
        "tokens-per-minute": "int",
        "counter-key": "string",
        "token-quota-period": "string",
        "estimate-prompt-tokens": "literal",
    },
    "rate-limit-by-key": {
        "calls": "int",
        "renewal-period": "int",
        "increment-count": "int",
        "increment-condition": "bool",
        "counter-key": "string",
    },
    "quota-by-key": {"calls": "literal", "bandwidth": "literal", "renewal-period": "literal"},
    "limit-concurrency": {"max-count": "literal"},
    "set-status": {"code": "int"},
    "when": {"condition": "bool"},
}
# element -> child element whose text must be a string expression.
TYPED_CHILD_TEXT: dict[str, dict[str, str]] = {"set-header": {"value": "string"}}
# The older spelling parses to the same node and compiles the same way.
TYPED_ATTRIBUTES["azure-openai-token-limit"] = TYPED_ATTRIBUTES["llm-token-limit"]

_CLR_NAMES = {"int": "System.Int32", "long": "System.Int64"}
_NUMERIC = ("int", "long", "double")
_CASTS = {"int", "long", "double", "string", "bool", "object"}
_GENERIC_TYPES = {
    "int": "int",
    "Int32": "int",
    "long": "long",
    "Int64": "long",
    "double": "double",
    "Double": "double",
    "string": "string",
    "String": "string",
    "bool": "bool",
    "Boolean": "bool",
    "object": "object",
}
_CONVERT = {
    "ToInt32": "int",
    "ToInt64": "long",
    "ToDouble": "double",
    "ToString": "string",
    "ToBoolean": "bool",
}
_PARSE = {"int": "int", "Int32": "int", "long": "long", "Int64": "long", "double": "double", "bool": "bool"}
_STRING_MEMBERS = {"ToString", "ToLower", "ToUpper", "ToLowerInvariant", "ToUpperInvariant", "Trim", "Substring"}
_BOOL_MEMBERS = {"Contains", "StartsWith", "EndsWith", "Equals", "ContainsKey", "Any", "All"}
_OPENERS = {"(": ")", "[": "]", "{": "}"}


def type_error(required: str, expression: str) -> str | None:
    """The compiler's objection to `expression` where `required` is needed, or None."""
    if not _is_expression(expression):
        return None
    if required == "literal":
        return f"The value '{expression}' is invalid"
    actual = static_type(expression)
    if actual is None or actual == required:
        return None
    if required == "long" and actual == "int":
        return f"Expression return type '{_CLR_NAMES[actual]}' is not allowed"
    message = f"Cannot implicitly convert type '{actual}' to '{required}'"
    if actual == "object" or (actual in _NUMERIC and required in _NUMERIC):
        message += ". An explicit conversion exists (are you missing a cast?)"
    return message


def element_type_error(el: Element) -> str | None:
    """The first typed attribute or child of `el` that a live gateway would refuse.

    `return-response` and `choose` hold typed elements that are not parsed as
    nodes of their own, so those are read here with their parent.
    """
    inner = [*el.iter("set-status"), *el.iter("set-header")] if el.tag == "return-response" else el.findall("when")
    for candidate in (el, *inner):
        problem = _own_type_error(candidate)
        if problem:
            return f"Error in element '{candidate.tag}': {problem}"
    for value in _own_values(el):
        problem = _value_error(value)
        if problem:
            return f"Error in element '{el.tag}': {problem}"
    for body in el.iter("set-body") if el.tag == "return-response" else ():
        problem = _value_error(body.text or "") or set_body_type_error((body.text or "").strip())
        if problem:
            return f"Error in element 'set-body': {problem}"
    return None


def _value_error(value: str) -> str | None:
    return object_member_error(value) or unknown_name_error(value) or unsupported_usage_error(value)


# What a set-body expression may not return (a live gateway, 2026-12-11).


# Values whose type the text settles; the names are the gateway's.
_BODY_VALUES = (
    (re.compile(r"-?\d+"), "System.Int32"),
    (re.compile(r"true|false"), "System.Boolean"),
    (re.compile(r"DateTime\.(?:UtcNow|Now|Today)"), "System.DateTime"),
    (re.compile(r"new\s+JObject\s*(?P<args>\(.*\))", re.DOTALL), "Newtonsoft.Json.Linq.JObject"),
    (re.compile(r"new\s+XElement\s*(?P<args>\(.*\))", re.DOTALL), "System.Xml.Linq.XElement, System.Xml.Linq"),
    (re.compile(r"context\.Request\.Headers\s*\[[^\]]*\]"), "System.String[]"),
)


def _one_group(text: str) -> bool:
    """True when the opening parenthesis closes only at the end: `(a)(b)` and `(a).B()` are not one group."""
    depth = 0
    for index, char in enumerate(_blank_strings(text)):
        depth += (char == "(") - (char == ")")
        if depth == 0:
            return index == len(text) - 1
    return False


# Context members a set-body may not return, in either form of expression (a live gateway, 2026-12-17).
_CONTEXT_BODY_VALUES = (
    (re.compile(r"context\.(Api|Deployment|Operation|Product|Subscription|User)"), r"\1"),
    (re.compile(r"context\.Product\.(?:ApprovalRequired|SubscriptionRequired)"), "System.Boolean"),
    (re.compile(r"context\.Subscription\.(?:CreatedDate|StartDate|EndDate)"), "System.DateTime"),
    (re.compile(r"context\.Product\.SubscriptionsLimit"), "System.Int32"),
    (
        re.compile(r"context\.(?:User|Product)\.Groups\.Select\((\w+)\s*=>\s*\1\.(?:Id|Name)\)"),
        "System.Collections.Generic.IEnumerable`1[System.String]",
    ),
)


def _context_body_error(expression: str) -> str | None:
    value = re.sub(r"^@\(\s*(.*?)\s*\)$|^@\{\s*return\s+(.*?)\s*;\s*\}$", r"\1\2", expression, flags=re.DOTALL)
    for pattern, name in _CONTEXT_BODY_VALUES:
        match = pattern.fullmatch(value)
        if match:
            return f"Expression return type '{match.expand(name)}' is not allowed"
    return None


def set_body_type_error(expression: str) -> str | None:
    """set-body takes a string or byte[]; a returned value whose type the text settles is refused, naming it."""
    if context_error := _context_body_error(expression):
        return context_error
    returned = re.fullmatch(r"@\{\s*return\s+(.*?)\s*;\s*\}", expression, re.DOTALL)
    if returned is None:
        return None
    value = returned.group(1)
    for pattern, name in _BODY_VALUES:
        match = pattern.fullmatch(value)
        if match and ("args" not in pattern.groupindex or _one_group(match.group("args"))):
            return f"Expression return type '{name}' is not allowed"
    return None


_NOT_SUPPORTED = "Usage of {0} is not supported within expressions"
# The first of these in the text decides the message, as the compiler reports the first error.
# Each was refused at save by a live gateway on 2026-12-11.
_UNSUPPORTED_USAGE: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"\b(?:System\.IO\.)File\s*\."), _NOT_SUPPORTED.format("type 'System.IO.File'")),
    (re.compile(r"\bSystem\.IO\.Path\s*\."), _NOT_SUPPORTED.format("type 'System.IO.Path'")),
    (re.compile(r"\b(?:System\.)?Environment\s*\."), _NOT_SUPPORTED.format("type 'System.Environment'")),
    (
        re.compile(r"\b(?:System\.Diagnostics\.)?Process\s*\."),
        _NOT_SUPPORTED.format("type 'System.Diagnostics.Process'"),
    ),
    (
        re.compile(r"\b(?:System\.Diagnostics\.)?Stopwatch\b"),
        _NOT_SUPPORTED.format("type 'System.Diagnostics.Stopwatch'"),
    ),
    (re.compile(r"\b(?:System\.Threading\.)?Thread\s*\."), _NOT_SUPPORTED.format("type 'System.Threading.Thread'")),
    (
        re.compile(r"\b(?:System\.Threading\.Tasks\.)?Task\s*\."),
        _NOT_SUPPORTED.format("type 'System.Threading.Tasks.Task'"),
    ),
    (
        re.compile(r"\b(?:System\.Globalization\.)?CultureInfo\b"),
        _NOT_SUPPORTED.format("type 'System.Globalization.CultureInfo'"),
    ),
    (re.compile(r"\b(?:System\.)?UriBuilder\b"), _NOT_SUPPORTED.format("type 'System.UriBuilder'")),
    (re.compile(r"\bFunc\s*<"), _NOT_SUPPORTED.format("type 'System.Func'")),
    (re.compile(r"\bBase64FormattingOptions\b"), _NOT_SUPPORTED.format("type 'System.Base64FormattingOptions'")),
    (
        re.compile(r"\bRegex\.Matches\s*\("),
        _NOT_SUPPORTED.format("type 'System.Text.RegularExpressions.MatchCollection'"),
    ),
    (
        re.compile(r"\bRegex\.Escape\s*\("),
        _NOT_SUPPORTED.format("member 'Escape(System.String)' of type 'System.Text.RegularExpressions.Regex'"),
    ),
    (
        re.compile(r"(?:\bDateTime\.(?:UtcNow|Now|Today)|\bcontext\.Timestamp|\bDateTime\.Parse\([^()]*\))\.Kind\b"),
        _NOT_SUPPORTED.format("member 'Kind' of type 'System.DateTime'"),
    ),
    (
        re.compile(r"\btypeof\s*\([^()]*\)\s*\.\s*Assembly\b"),
        _NOT_SUPPORTED.format("type 'System.Reflection.Assembly'"),
    ),
    (
        re.compile(r"\.GetType\(\)\s*\.\s*Name\b|\btypeof\s*\(|\bType\.GetType\s*\("),
        _NOT_SUPPORTED.format("type 'System.Reflection.MemberInfo'"),
    ),
    (re.compile(r"\.GetType\(\)"), _NOT_SUPPORTED.format("type 'System.Type'")),
    (
        re.compile(r"\bSystem\.Net\.Http\b"),
        "The type or namespace name 'Http' does not exist in the namespace 'System.Net' (are you missing an assembly reference?)",
    ),
    (
        re.compile(r"\bSystem\.Web\.HttpUtility\b"),
        "The type or namespace name 'HttpUtility' does not exist in the namespace 'System.Web' "
        "(are you missing an assembly reference?)",
    ),
    (re.compile(r"\bConvert\.ToHexString\b"), "'Convert' does not contain a definition for 'ToHexString'"),
    (re.compile(r"\bBasicAuth\s*\."), "The name 'BasicAuth' does not exist in the current context"),
    (
        re.compile(r"\.TryParseJwt\(\s*\)"),
        "There is no argument given that corresponds to the required formal parameter 'token' of "
        "'ExpressionSyntaxExtensions.TryParseJwt(string, out Jwt)'",
    ),
    (
        re.compile(r"\bcontext\.Trace\s*[=!]=\s*null\b"),
        "Operator '==' cannot be applied to operands of type 'method group' and '<null>'",
    ),
    (
        re.compile(r"\bcontext\.Variables\s*\[[^\]]*\]\s*=(?!=)"),
        "Property or indexer 'IReadOnlyDictionary<string, object>.this[string]' cannot be assigned to -- it is read only",
    ),
    (
        re.compile(r"\bcontext\.Request\.Method\s*=(?!=)"),
        "Property or indexer 'IRequest.Method' cannot be assigned to -- it is read only",
    ),
)
_NO_DEFINITION = (
    "'{0}' does not contain a definition for '{1}' and no extension method '{1}' accepting a first argument "
    "of type '{0}' could be found (are you missing a using directive or an assembly reference?)"
)
_OBJECT_MEMBERS = ("Equals", "GetHashCode", "ToString")
# Members of the context objects; anything else read off them does not compile.
_CONTEXT_MEMBERS = {
    "context": (
        "IProxyRequestContext",
        {
            "Api",
            "Deployment",
            "Elapsed",
            "GraphQL",
            "LastError",
            "Operation",
            "Product",
            "Request",
            "RequestId",
            "Response",
            "Subscription",
            "Timestamp",
            "Trace",
            "Tracing",
            "User",
            "Variables",
            "Workspace",
            "Equals",
            "GetHashCode",
            "GetType",
            "ToString",
        },
    ),
    "context.Api": (
        "IApi",
        {
            "Id",
            "Name",
            "Path",
            "Protocols",
            "ServiceUrl",
            "SubscriptionKeyParameterNames",
            "Version",
            "Revision",
            "IsCurrentRevision",
            "Workspace",
            "Equals",
            "GetHashCode",
            "ToString",
        },
    ),
    "context.Subscription": (
        "ISubscription",
        {"Id", "Name", "Key", "PrimaryKey", "SecondaryKey", "CreatedDate", "StartDate", "EndDate", *_OBJECT_MEMBERS},
    ),
    "context.Product": (
        "IProduct",
        {
            "Id",
            "Name",
            "State",
            "ApprovalRequired",
            "SubscriptionRequired",
            "SubscriptionsLimit",
            "Apis",
            "Groups",
            "Workspace",
            *_OBJECT_MEMBERS,
        },
    ),
    "context.User": (
        "IUser",
        {
            "Id",
            "Email",
            "FirstName",
            "LastName",
            "Note",
            "RegistrationDate",
            "Groups",
            "Identities",
            *_OBJECT_MEMBERS,
        },
    ),
    "context.Operation": ("IOperation", {"Id", "Name", "Method", "UrlTemplate", *_OBJECT_MEMBERS}),
    "context.Deployment.Gateway": ("IGateway", {"Id", "InstanceId", "IsManaged", "Equals", "GetHashCode", "ToString"}),
}


def unsupported_usage_error(value: str) -> str | None:
    """The gateway's objection to a type or member expressions may not use, or None."""
    text = value.strip()
    if not _is_expression(text):
        return None
    blanked = _blank_strings(text)
    if text.startswith("@(") and _code_block_in_parentheses(blanked[2:-1]):
        return "Code block expression must be enclosed in curly brackets."
    found = [(match.start(), message) for pattern, message in _UNSUPPORTED_USAGE if (match := pattern.search(blanked))]
    found += _unknown_context_members(blanked)
    return min(found)[1] if found else None


def _code_block_in_parentheses(body: str) -> bool:
    stripped = body.strip()
    if stripped.startswith("{") or re.match(r"return\b", stripped):
        return True
    depth = 0
    for char in stripped:
        depth += (char in "([{") - (char in ")]}")
        if char == ";" and depth == 0:
            return True
    return False


def _unknown_context_members(blanked: str) -> list[tuple[int, str]]:
    found = []
    for owner, (interface, members) in _CONTEXT_MEMBERS.items():
        for match in re.finditer(rf"\b{re.escape(owner)}\s*\??\.\s*([A-Za-z_]\w*)", blanked):
            if match.group(1) not in members:
                found.append((match.start(), _NO_DEFINITION.format(interface, match.group(1))))
    return found


def _own_values(el: Element) -> list[str]:
    """The attribute values and text of a policy element and of its parts that are not policies themselves."""
    values = [*el.attrib.values(), el.text or ""]
    for child in el:
        if policy_element(str(child.tag)) is None:
            values += _own_values(child)
    return values


# A context variable read by index, or by GetValueOrDefault as an object, then a member.
_OBJECT_MEMBER = re.compile(
    r"""context\.Variables(?:\[\s*"[^"]*"\s*\]|\.GetValueOrDefault(?:\(\s*"[^"]*"\s*\)|<object>\(\s*"[^"]*"\s*(?:,\s*"[^"]*"\s*)?\)))\s*\??\.\s*(\w+)"""
)
# System.Object's own members compile, and are then refused by the gateway's allow-list.
_OBJECT_OWN_MEMBERS = {"ToString", "Equals"}


# Learn's throttling sample reads `request.Headers`; the request is only reachable as context.Request.
_BARE_REQUEST = re.compile(r"(?<![\w.\"])request\s*\.")


def unknown_name_error(value: str) -> str | None:
    """The compiler's objection to a name that is not in scope, or None."""
    text = value.strip()
    if _is_expression(text) and _BARE_REQUEST.search(_blank_strings(text)):
        return "The name 'request' does not exist in the current context"
    return None


def object_member_error(value: str) -> str | None:
    """The compiler's objection to a member read off an uncast context variable, or None."""
    text = value.strip()
    if not _is_expression(text):
        return None
    match = _OBJECT_MEMBER.search(_blank_strings(text))
    if match is None:
        return None
    member = match.group(1)
    if member in _OBJECT_OWN_MEMBERS:
        return "Usage of member '' of type 'System.Object' is not supported within expressions"
    if member in {"GetType", "GetHashCode"}:
        # Not observed on their own.
        return None
    return (
        f"'object' does not contain a definition for '{member}' and no extension method '{member}' accepting "
        "a first argument of type 'object' could be found (are you missing a using directive or an assembly reference?)"
    )


def _own_type_error(el: Element) -> str | None:
    values: list[tuple[str | None, str, str | None]] = [
        (name, required, el.attrib.get(name)) for name, required in TYPED_ATTRIBUTES.get(el.tag, {}).items()
    ]
    values += [
        (None, required, child.text or "")
        for child_tag, required in TYPED_CHILD_TEXT.get(el.tag, {}).items()
        for child in el.findall(child_tag)
    ]
    for name, required, value in values:
        problem = type_error(required, value.strip()) if value is not None else None
        if problem and required == "literal":
            return f"The '{name}' attribute is invalid - {problem}"
        if problem:
            return problem
    return None


def static_type(expression: str) -> str | None:
    """The C# type of a policy expression when its text settles it, else None."""
    text = expression.strip()
    if text.startswith("@(") and text.endswith(")"):
        return _expression_type(text[2:-1])
    if text.startswith("@{") and text.endswith("}"):
        return _block_type(text[2:-1])
    return None


def _is_expression(value: str) -> bool:
    return (value.startswith("@(") and value.endswith(")")) or (value.startswith("@{") and value.endswith("}"))


def _block_type(body: str) -> str | None:
    """A statement block has the type its return statements agree on."""
    if re.search(r"\b(?:var|int|long|string|bool|double|object|foreach|for|while)\b\s+\w", _blank_strings(body)):
        # Locals: their types are not tracked.
        return None
    found: str | None = None
    returns = 0
    for match in re.finditer(r"\breturn\b", _blank_strings(body)):
        end = _top_level_index(body, match.end(), ";")
        if end is None:
            return None
        returned = _expression_type(body[match.end() : end])
        if returned is None:
            return None
        found = returned if returns == 0 else _unify(found, returned)
        returns += 1
    return found


def _expression_type(source: str) -> str | None:
    text = _strip_parens(source.strip())
    if not text or "{{" in _blank_strings(text):
        return None
    spans = _top_level_spans(text)
    if spans is None:
        return None
    for resolve in (_lambda, _ternary, _coalesce, _comparison, _arithmetic):
        handled, found = resolve(text, spans)
        if handled:
            return found
    return _primary_type(text)


# Each resolver answers (handled, type) for one shape of expression, loosest binding first.
def _lambda(text: str, spans: list[bool]) -> tuple[bool, str | None]:
    return _find_token(text, spans, "=>") is not None, None


def _ternary(text: str, spans: list[bool]) -> tuple[bool, str | None]:
    question = _find_operator(text, spans, "?")
    if question is None:
        return False, None
    colon = _find_operator(text, spans, ":", start=question + 1)
    if colon is None:
        return True, None
    return True, _unify(_expression_type(text[question + 1 : colon]), _expression_type(text[colon + 1 :]))


def _coalesce(text: str, spans: list[bool]) -> tuple[bool, str | None]:
    index = _find_token(text, spans, "??")
    if index is None:
        return False, None
    left, right = _expression_type(text[:index]), _expression_type(text[index + 2 :])
    return True, right if left in (None, right) else None


def _comparison(text: str, spans: list[bool]) -> tuple[bool, str | None]:
    tokens = any(_find_token(text, spans, token) is not None for token in ("&&", "||", "==", "!=", "<=", ">="))
    angles = any(_find_operator(text, spans, angle) is not None for angle in "<>")
    return tokens or angles, "bool"


def _arithmetic(text: str, spans: list[bool]) -> tuple[bool, str | None]:
    operands = _split_arithmetic(text, spans)
    if operands is None:
        return True, None
    if len(operands) == 1:
        return False, None
    types = [_expression_type(operand) for operand, _ in operands]
    if "string" in types and all(operator in ("", "+") for _, operator in operands):
        return True, "string"
    if any(found not in _NUMERIC for found in types):
        return True, None
    return True, next(kind for kind in ("double", "long", "int") if kind in types)


_LITERALS = (
    (re.compile(r"-?\d+"), "int"),
    (re.compile(r"-?\d+[lL]"), "long"),
    (re.compile(r"-?\d+\.\d+[dD]?"), "double"),
    (re.compile(r"true|false"), "bool"),
    (re.compile(r'\$?@?"(?:[^"\\]|\\.)*"'), "string"),
    (re.compile(r'context\.Variables\[\s*"[^"]*"\s*\]'), "object"),
    (re.compile(r"context\.Response\.StatusCode"), "int"),
)


def _primary_type(text: str) -> str | None:
    if text.startswith("!"):
        return "bool"
    cast = re.match(r"\(\s*(\w+)\s*\)\s*(?=\S)", text)
    if cast and cast.group(1) in _CASTS and _is_single_primary(text[cast.end() :]):
        return cast.group(1)
    for pattern, found in _LITERALS:
        if pattern.fullmatch(text):
            return found
    segments = _split_members(text)
    if segments is None or len(segments) < 2:
        return None
    return _member_type(segments)


def _member_type(segments: list[str]) -> str | None:
    last = segments[-1]
    name = re.match(r"\w+", last)
    if name is None:
        return None
    member = name.group(0)
    rest = last[name.end() :].strip()
    receiver = ".".join(segments[:-1]).removeprefix("System.")
    if not rest.startswith(("(", "<")):
        return "int" if member == "Length" else None
    if member == "GetValueOrDefault":
        return _lookup_type(receiver, rest)
    if receiver == "Convert":
        return _CONVERT.get(member)
    if member == "Parse":
        return _PARSE.get(receiver)
    return "string" if member in _STRING_MEMBERS else "bool" if member in _BOOL_MEMBERS else None


def _lookup_type(receiver: str, rest: str) -> str | None:
    generic = re.match(r"<\s*(?:System\.)?(\w+)\s*>\s*\(", rest)
    if generic:
        return _GENERIC_TYPES.get(generic.group(1))
    if receiver.endswith((".Headers", ".Query", ".MatchedParameters")):
        return "string"
    arguments = _split_arguments(rest[1:-1]) if rest.startswith("(") and rest.endswith(")") else None
    if receiver == "context.Variables" and arguments and len(arguments) == 2:
        # T is inferred from the default; one argument does not compile without T.
        return _expression_type(arguments[1])
    return None


def _unify(left: str | None, right: str | None) -> str | None:
    if left is None or right is None:
        return None
    if left == right:
        return left
    if left in _NUMERIC and right in _NUMERIC:
        return next(kind for kind in ("double", "long", "int") if kind in (left, right))
    return None


def _blank_strings(text: str) -> str:
    """The text with every string literal's content replaced by spaces."""
    return re.sub(r'"(?:[^"\\]|\\.)*"', lambda match: '"' + " " * (len(match.group(0)) - 2) + '"', text)


def _top_level_spans(text: str) -> list[bool] | None:
    """For each character, whether it sits outside every bracket and string. None if unbalanced."""
    blanked = _blank_strings(text)
    flags: list[bool] = []
    stack: list[str] = []
    in_string = False
    for index, char in enumerate(blanked):
        in_string = in_string != (char == '"')
        if in_string or char == '"':
            flags.append(False)
            continue
        if closer := _closer_of(char, blanked, index):
            stack.append(closer)
            flags.append(False)
            continue
        if stack and char == stack[-1]:
            stack.pop()
            flags.append(False)
            continue
        if char in ")]}":
            return None
        flags.append(not stack)
    return None if stack or in_string else flags


def _closer_of(char: str, text: str, index: int) -> str | None:
    """The bracket that closes the one opening at `index`, if it opens one."""
    if char == "<" and _generic_end(text, index) is not None:
        return ">"
    return _OPENERS.get(char)


def _generic_end(text: str, index: int) -> int | None:
    match = re.match(r"<\s*[A-Za-z_][\w.]*(?:\s*,\s*[A-Za-z_][\w.]*)*\s*>\s*\(", text[index:])
    return (
        index + match.end() if match and index > 0 and (text[index - 1].isalnum() or text[index - 1] == "_") else None
    )


def _find_token(text: str, spans: list[bool], token: str) -> int | None:
    start = 0
    while (index := text.find(token, start)) != -1:
        if all(spans[index : index + len(token)]):
            return index
        start = index + 1
    return None


def _find_operator(text: str, spans: list[bool], operator: str, start: int = 0) -> int | None:
    """A top-level single-character operator that is not part of a longer one."""
    for index in range(start, len(text)):
        if text[index] != operator or not spans[index]:
            continue
        before = text[index - 1] if index else ""
        after = text[index + 1] if index + 1 < len(text) else ""
        if operator == "?" and (after in "?.[" or before == "?"):
            continue
        if operator in "<>" and (after == "=" or before in "=<>" or after in "<>"):
            continue
        return index
    return None


def _split_arithmetic(text: str, spans: list[bool]) -> list[tuple[str, str]] | None:
    """Top-level operands, each with the operator before it ("" for the first)."""
    operands: list[tuple[str, str]] = []
    start = 0
    operator = ""
    for index, char in enumerate(text):
        if char not in "+-*/%" or not spans[index]:
            continue
        before = text[start:index].strip()
        if not before:
            # A sign, not an operator.
            continue
        operands.append((before, operator))
        operator = char
        start = index + 1
    tail = text[start:].strip()
    if not tail:
        return None
    operands.append((tail, operator))
    return operands


def _split_members(text: str) -> list[str] | None:
    spans = _top_level_spans(text)
    if spans is None:
        return None
    segments: list[str] = []
    start = 0
    for index, char in enumerate(text):
        if char == "." and spans[index] and not (index and text[index - 1] == "?"):
            segments.append(text[start:index])
            start = index + 1
        elif char == "?" and spans[index]:
            # A null-conditional member can make the whole chain null.
            return None
    segments.append(text[start:])
    return segments if all(segment.strip() for segment in segments) else None


def _split_arguments(text: str) -> list[str] | None:
    spans = _top_level_spans(text)
    if spans is None:
        return None
    arguments: list[str] = []
    start = 0
    for index, char in enumerate(text):
        if char == "," and spans[index]:
            arguments.append(text[start:index].strip())
            start = index + 1
    arguments.append(text[start:].strip())
    return arguments


def _is_single_primary(text: str) -> bool:
    """Whether a cast applies to all of `text` rather than to its first operand."""
    spans = _top_level_spans(text)
    if spans is None:
        return False
    operands = _split_arithmetic(text, spans)
    return (
        operands is not None
        and len(operands) == 1
        and not any(_find_token(text, spans, token) is not None for token in ("?", "&&", "||", "==", "!=", "<", ">"))
    )


def _strip_parens(text: str) -> str:
    while text.startswith("(") and text.endswith(")"):
        inner = text[1:-1]
        if _top_level_spans(inner) is None:
            return text
        text = inner.strip()
    return text


def _top_level_index(text: str, start: int, char: str) -> int | None:
    index = _blank_strings(text).find(char, start)
    return index if index != -1 else None
