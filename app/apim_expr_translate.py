"""Translate C# policy expression text into something the run side can execute.

Nothing here reads a request. Translation rewrites C# text into Python text
with regexes, reshapes the parsed tree, refuses every node and name that is not
allowed, and compiles the result.
"""

from __future__ import annotations

import ast
import re
from collections.abc import Iterable, Iterator
from dataclasses import dataclass
from functools import lru_cache
from types import CodeType
from typing import Any

from app.apim_expr_runtime import ALLOWED_FUNCTIONS, BOUND_HELPER_NAMES, STATIC_RECEIVERS, names_loaded

ALLOWED_AST_NODES = (
    ast.Expression,
    ast.IfExp,
    ast.BoolOp,
    ast.BinOp,
    ast.UnaryOp,
    ast.Compare,
    ast.Call,
    ast.Name,
    ast.Load,
    ast.Attribute,
    ast.Subscript,
    ast.Constant,
    ast.List,
    ast.Tuple,
    ast.Dict,
    ast.And,
    ast.Or,
    ast.Not,
    ast.Invert,
    ast.Eq,
    ast.NotEq,
    ast.Gt,
    ast.GtE,
    ast.Lt,
    ast.LtE,
    ast.In,
    ast.NotIn,
    ast.Add,
    ast.Sub,
    ast.Mult,
    ast.Div,
    ast.Mod,
    ast.USub,
    ast.UAdd,
    ast.Lambda,
    ast.arguments,
    ast.arg,
)


def _strip_outer_expression(text: str) -> str:
    stripped = text.strip()
    if not stripped.startswith("@"):
        return stripped
    stripped = stripped[1:].strip()
    if stripped.startswith("(") and stripped.endswith(")"):
        return stripped[1:-1].strip()
    if stripped.startswith("{") and stripped.endswith("}"):
        return stripped[1:-1].strip()
    return stripped


def _advance_quoted(text: str, position: int, quote: str) -> tuple[int, str]:
    if text[position] == "\\":
        return position + 2, quote
    if text[position] == quote:
        return position + 1, ""
    return position + 1, quote


def _interpolation_end(text: str, start: int) -> int:
    depth = 1
    quote = ""
    i = start
    while i < len(text):
        char = text[i]
        if quote:
            i, quote = _advance_quoted(text, i, quote)
            continue
        elif char in {'"', "'"}:
            quote = char
        elif char == "{":
            depth += 1
        elif char == "}":
            depth -= 1
            if depth == 0:
                return i
        i += 1
    raise ValueError("Unclosed interpolation expression")


def _verbatim_end(text: str, start: int) -> int:
    """The closing quote of a C# verbatim string whose content starts at `start`; "" inside it is one quote."""
    position = start
    while position < len(text):
        if text[position] == '"':
            if text[position + 1 : position + 2] != '"':
                return position
            position += 1
        position += 1
    raise ValueError("Unclosed verbatim string")


def _string_end(text: str, start: int) -> int:
    """The closing quote of the literal opening at `start`, or the last character if it never closes."""
    position = start + 1
    while position < len(text):
        if text[position] == "\\":
            position += 1
        elif text[position] == text[start]:
            return position
        position += 1
    return len(text) - 1


def _rewrite_outside_strings(text: str, rewrite: Any) -> str:
    """Apply `rewrite` to the code between string literals; a verbatim @"..." becomes a Python literal."""
    pieces: list[str] = []
    code_start = 0
    position = 0
    while position < len(text):
        if text[position] not in {'"', "'"}:
            position += 1
            continue
        # Only an @ in code opens a verbatim string; one inside a literal is text.
        verbatim = text[position] == '"' and position > code_start and text[position - 1] == "@"
        code = text[code_start : position - verbatim]
        if code:
            pieces.append(rewrite(code))
        if verbatim:
            end = _verbatim_end(text, position + 1)
            pieces.append(repr(text[position + 1 : end].replace('""', '"')))
        else:
            end = _string_end(text, position)
            pieces.append(text[position : end + 1])
        position = code_start = end + 1
    if code_start < len(text):
        pieces.append(rewrite(text[code_start:]))
    return "".join(pieces)


def _replace_generic_call(match: re.Match[str]) -> str:
    method = match.group(1)
    type_name = match.group(2)
    if method == "As" and type_name == "JObject":
        return "AsJObject"
    if method == "As" and type_name == "string":
        return "AsString"
    if method == "As" and type_name == "byte[]":
        return "AsBytes"
    return method


def _mask_strings(text: str) -> str:
    """The text with every string and character literal's content blanked, so brackets can be counted."""
    out = list(text)
    position = 0
    while position < len(text):
        char = text[position]
        if char not in {'"', "'"}:
            position += 1
            continue
        verbatim = char == '"' and position > 0 and text[position - 1] == "@"
        end = _verbatim_end(text, position + 1) if verbatim else _string_end(text, position)
        for index in range(position + 1, end):
            out[index] = " "
        position = end + 1
    return "".join(out)


def _closing(masked: str, start: int, opening: str, closing: str) -> int:
    depth = 0
    for index in range(start, len(masked)):
        depth += (masked[index] == opening) - (masked[index] == closing)
        if depth == 0:
            return index
    raise SyntaxError(f"Unclosed '{opening}' in expression")


# new T[] {...}, new[] {...}, new List<T> {...}, new { a = 1 } and new T[n].
_ARRAY_INIT = re.compile(r"\bnew\s*(?:(?:System\.)?(?P<type>[A-Za-z_]\w*)\s*)?\[\s*\]\s*\{")
_COLLECTION_INIT = re.compile(
    r"\bnew\s+(?:System\.Collections\.Generic\.)?(?:List|HashSet)\s*<[^<>]*>\s*(?:\(\s*\))?\s*\{"
)
_ANONYMOUS_INIT = re.compile(r"\bnew\s*\{")
_SIZED_ARRAY = re.compile(r"\bnew\s+(?:System\.)?(?P<type>[A-Za-z_]\w*)\s*\[(?=\s*[^\s\]])")
_DICTIONARY_NEW = re.compile(r"\bnew\s+(?:System\.Collections\.Generic\.)?Dictionary\s*<[^<>]*>\s*\(\s*\)")


def _anonymous_members(body: str) -> str:
    members = []
    for member in _split_top_level(body):
        name, equals, value = member.partition("=")
        if not member.strip():
            continue
        if not equals or not re.fullmatch(r"\s*[A-Za-z_]\w*\s*", name):
            raise SyntaxError("Unsupported anonymous type member")
        members.append(f'("{name.strip()}", {value.strip()})')
    return ", ".join(members)


def _rewrite_one_initialiser(text: str) -> str | None:
    """Rewrite the last initialiser in `text`, or None when there is none left."""
    masked = _mask_strings(text)
    found: list[tuple[int, re.Match[str], str]] = []
    for kind, pattern in (("array", _ARRAY_INIT), ("list", _COLLECTION_INIT), ("anonymous", _ANONYMOUS_INIT)):
        found += [(match.start(), match, kind) for match in pattern.finditer(masked)]
    found += [(match.start(), match, "sized") for match in _SIZED_ARRAY.finditer(masked)]
    if not found:
        return None
    _, match, kind = max(found, key=lambda item: item[0])
    if kind == "sized":
        end = _closing(masked, match.end() - 1, "[", "]")
        size = text[match.end() : end]
        return f'{text[: match.start()]}_new_sized_array("{match.group("type")}", {size}){text[end + 1 :]}'
    end = _closing(masked, match.end() - 1, "{", "}")
    body = text[match.end() : end]
    if kind == "array":
        replacement = f'_new_array("{match.group("type") or ""}", [{body}])'
    elif kind == "list":
        replacement = f"_new_list([{body}])"
    else:
        replacement = f"_new_anonymous({_anonymous_members(body)})"
    return text[: match.start()] + replacement + text[end + 1 :]


def _rewrite_initialisers(text: str) -> str:
    text = _DICTIONARY_NEW.sub("_new_dict()", text) if "Dictionary" in text else text
    if "new" not in text:
        return text
    for _ in range(200):
        rewritten = _rewrite_one_initialiser(text)
        if rewritten is None:
            return text
        text = rewritten
    raise SyntaxError("Too many initialisers in one expression")


_NULL_CONDITIONAL_PREFIX = "NullConditional_"
_NULL_CONDITIONAL_INDEX = "NullConditionalIndex_"
_NULLABLE_STRING_MEMBER = re.compile(r"\bConvert\.ToString\((context\.(?:Api\.Version|User\.Note))\)")
_NON_NULL_CONTEXT_MEMBER = r"\bcontext\.(Request|Response|Deployment|Api|Operation|Variables)\?\."
# `out int n`, `out var n` and `out n` all hand the name n to the call.
_OUT_ARGUMENT = re.compile(r"\bout\s+(?:(?:var|[A-Za-z_][\w.]*(?:<[^<>]*>)?(?:\[\])?)\s+)?([A-Za-z_]\w*)")


_CHECKED_CAST = re.compile(
    r"(?<![\w.\]])\(\s*(string|object|bool|int|long|double|decimal|float|JObject|JArray)\s*\)(?=\s*[\w(\"'@!~-]|\s*$)"
)
_NEW_OBJECT = re.compile(
    r"\bnew\s+(?:System\.(?:Text\.(?:RegularExpressions\.)?)?)?"
    r"(DateTime|Random|Regex|Exception|StringBuilder|TimeSpan)\s*\("
)
# A numeric literal with a C# suffix: 1.50m is a decimal, 1d and 2f doubles.
_SUFFIXED_NUMBER = re.compile(r"(?<![\w.])(\d+(?:\.\d+)?(?:[eE][+-]?\d+)?)([mMdDfF])\b")
# A member read straight off a numeric literal: 255.ToString() needs parentheses in Python.
_NUMBER_MEMBER = re.compile(r"(?<![\w.])(\d+(?:\.\d+)?(?:[eE][+-]?\d+)?)\.(?=[A-Za-z_])")


def _translate_literals(translated: str) -> str:
    def suffixed(match: re.Match[str]) -> str:
        helper = "_decimal" if match.group(2) in "mM" else "_double"
        return f'{helper}("{match.group(1)}")'

    translated = _SUFFIXED_NUMBER.sub(suffixed, translated)
    return _NUMBER_MEMBER.sub(r"(\1).", translated)


_MEMBER_RENAMES: tuple[tuple[str, str], ...] = (
    ("context.Request.Body", "context.request.body"),
    ("context.Request.Headers.GetValueOrDefault", "context.request.headers_get"),
    ("context.Request.Headers", "context.request.headers"),
    ("request.Headers.GetValueOrDefault", "request.headers_get"),
    ("context.Request.Url.Query.GetValueOrDefault", "context.request.query_get"),
    ("context.Request.Url.Query", "context.request.query"),
    ("context.Request.MatchedParameters.GetValueOrDefault", "context.request.matched_parameters_get"),
    ("context.Request.MatchedParameters", "context.request.matched_parameters"),
    ("context.Request.OriginalUrl.Host", "context.request.original_host"),
    ("context.Request.OriginalUrl", "context.request.original_url"),
    ("context.Request.IpAddress", "context.request.ip_address"),
    ("context.Request.Url.Path", "context.request.path"),
    ("context.Request.Url", "context.request.url"),
    ("context.Request.Method", "context.request.method"),
    ("context.Response.Body", "context.response.body"),
    ("context.Response.Headers.GetValueOrDefault", "context.response.headers_get"),
    ("context.Response.Headers", "context.response.headers"),
    ("context.Response.StatusCode", "context.response.status_code"),
    ("context.Variables.GetValueOrDefault", "context.variables_get"),
    ("context.Variables", "context.variables"),
    (".Split(", ".split("),
    (".Last()", "[-1]"),
)
# Every .NET member is PascalCase, so a lower-case member is Python's (`pop`,
# `clear`), the simulator's own, or an anonymous object's, and the AST
# transformer reads it with `_csharp_member`. The lower-case members the
# renames write are marked with this prefix so they alone are read directly;
# compile_expression refuses an expression that writes the prefix itself.
_RENAMED = "__renamed_"
_MARKED_RENAMES: tuple[tuple[str, str], ...] = tuple(
    (source, re.sub(r"\.(?=[a-z])", f".{_RENAMED}", target)) for source, target in _MEMBER_RENAMES
)


def _translate_code_fragment(fragment: str) -> str:
    # A cast to a value type or string is checked when it runs; other casts only satisfy the compiler.
    # `**` binds as a C# cast does: tighter than any binary operator, looser than member access.
    translated = _CHECKED_CAST.sub(lambda match: f'_cast_to("{match.group(1)}") ** ', fragment)
    translated = re.sub(
        r"\((?:IResponse|Jwt|JToken|JProperty|JValue|List<[\w.]+>|string\[\]|byte\[\])\)",
        "",
        translated,
    )
    translated = re.sub(r"\s*\n\s*", " ", translated)
    translated = re.sub(
        r"\b(?:System\.Text\.RegularExpressions\.|System\.Text\.|System\.Net\.|Newtonsoft\.Json\.Linq\.|Newtonsoft\.Json\.)",
        "",
        translated,
    )
    translated = re.sub(r"\bFormatting\.(None|Indented)\b", r'"Formatting.\1"', translated)
    translated = re.sub(r"\bnew\s+List<[\w.]+>\(", "_new_list(", translated)
    translated = _NEW_OBJECT.sub(r"_new_\1(", translated)
    translated = _translate_literals(translated)
    translated = re.sub(r"\.Value<(int|long|double|decimal|float|string|bool)>\(\s*", r'.ValueAs("\1", ', translated)
    # Convert.ToString(string) keeps null where Convert.ToString(object) gives "".
    translated = _NULLABLE_STRING_MEMBER.sub(r"(\1)", translated)
    translated = translated.replace(".AsJwt()?.Subject", ".NullableJwtSubject()")
    # These context members are never null locally, so ?. on them is plain
    # access and the member renames below still apply.
    translated = re.sub(_NON_NULL_CONTEXT_MEMBER, r"context.\1.", translated)
    # Any other a?.b is null-safe: the AST transformer turns the marked member
    # into a helper call that yields null for a null receiver, and a?[k] into a
    # marked subscript that does the same.
    translated = re.sub(r"\?\.([A-Za-z]\w*)", rf".{_NULL_CONDITIONAL_PREFIX}\1", translated)
    translated = translated.replace("?[", f".{_NULL_CONDITIONAL_INDEX}[")
    # Static string.Equals(a, b[, comparison]) compares like the instance form.
    translated = re.sub(r"\b(?:System\.)?[Ss]tring\.Equals\(", "_csharp_equals(", translated)
    translated = re.sub(r"\bnew\s+(?=JObject\b|JProperty\b|JArray\b)", "", translated)
    translated = re.sub(r"(?<![\w.)])(-?\d+)\.ToString\(\)", r"str(\1)", translated)
    # The written type decides whether a stored value of another type is refused.
    translated = re.sub(
        r"\bcontext\.Variables\.GetValueOrDefault<(?:System\.)?([A-Za-z]\w*)>\(\s*",
        rf'context.{_RENAMED}variables_get_as("\1", ',
        translated,
    )
    translated = re.sub(
        r"\b(GetValueOrDefault|As)<([A-Za-z][\w.]*(?:\[\])?)>",
        _replace_generic_call,
        translated,
    )
    translated = re.sub(
        r"\b(AsString|AsJObject|AsBytes)\(\s*preserveContent\s*:\s*(true|false)\b",
        r"\1(\2",
        translated,
        flags=re.IGNORECASE,
    )
    translated = re.sub(r"\btrue\b", "True", translated, flags=re.IGNORECASE)
    translated = re.sub(r"\bfalse\b", "False", translated, flags=re.IGNORECASE)
    translated = re.sub(r"\bnull\b", "None", translated)
    translated = _OUT_ARGUMENT.sub(r'"\1"', translated)
    translated = re.sub(r"\b(?:System\.)?(?:Int64|long)\.TryParse\(", "_try_parse_int64(", translated)
    translated = re.sub(r"\b(?:System\.)?(?:Int32|int)\.TryParse\(", "_try_parse_int32(", translated)
    translated = re.sub(r"\b(?:System\.)?(?:Int64|long)\.Parse\(", "_parse_long(", translated)
    # 100L is a long; an int and a long are different types to a typed lookup.
    translated = re.sub(r"(?<![\w.])(\d+)[lL]\b", r"_long(\1)", translated)
    translated = translated.replace("int.Parse(", "_parse_int(")
    translated = translated.replace("System.Net.WebUtility.", "WebUtility.")
    translated = translated.replace("System.Text.RegularExpressions.", "")
    translated = re.sub(r"\bSystem\.Uri\.", "Uri.", translated)
    # C# lambdas: (x) => body and x => body. A Python lambda body also extends
    # to the end of its argument, matching C#'s lowest-precedence =>.
    translated = re.sub(r"\(\s*([A-Za-z_]\w*)\s*,\s*([A-Za-z_]\w*)\s*\)\s*=>", r"lambda \1, \2:", translated)
    translated = re.sub(r"\(\s*([A-Za-z_]\w*)\s*\)\s*=>", r"lambda \1:", translated)
    translated = re.sub(r"\b([A-Za-z_]\w*)\s*=>", r"lambda \1:", translated)
    translated = translated.replace("&&", " and ").replace("||", " or ")
    translated = translated.replace("!=", " != ")
    # C# ! binds tighter than any binary operator and Python's `not` looser than
    # a comparison, so `a == !b` has no spelling with `not`. Python's ~ binds as
    # ! does; the AST transformer turns it into a negation.
    translated = re.sub(r"!(?!=)", "~", translated)
    for source, target in _MARKED_RENAMES:
        # Whole member names only: context.Request.Url.Query must not rewrite Url.QueryString.
        translated = re.sub(re.escape(source) + (r"(?!\w)" if source[-1].isalnum() else ""), target, translated)
    return translated.strip()


def _translate_expression(expr: str) -> str:
    translated = _rewrite_outside_strings(_rewrite_initialisers(expr), _translate_code_fragment)
    return _translate_ternary(translated).strip()


def _update_levels(char: str, levels: dict[str, int]) -> bool:
    closing = {")": "(", "]": "[", "}": "{"}
    if char in levels:
        levels[char] += 1
        return True
    if char in closing:
        levels[closing[char]] -= 1
        return True
    return False


def _top_level_tokens(text: str, start: int = 0) -> Iterator[tuple[int, str]]:
    """Yield (position, token) for code outside quotes and brackets; ?? is one token."""
    levels = {"(": 0, "[": 0, "{": 0}
    quote = ""
    position = start
    while position < len(text):
        char = text[position]
        if quote:
            position, quote = _advance_quoted(text, position, quote)
            continue
        if char in {'"', "'"}:
            quote = char
        elif not _update_levels(char, levels) and not any(levels.values()):
            token = "??" if text.startswith("??", position) else char
            yield position, token
            position += len(token)
            continue
        position += 1


def _find_top_level_question(expression: str) -> int:
    return next((position for position, token in _top_level_tokens(expression) if token == "?"), -1)


def _find_ternary_colon(expression: str, question: int) -> int:
    nested = 0
    for position, token in _top_level_tokens(expression, question + 1):
        if token == "?":
            nested += 1
        elif token == ":":
            if nested == 0:
                return position
            nested -= 1
    return -1


def _find_ternary_parts(expression: str) -> tuple[str, str, str] | None:
    question = _find_top_level_question(expression)
    if question < 0:
        return None
    colon = _find_ternary_colon(expression, question)
    if colon < 0:
        raise SyntaxError("Conditional operator is missing ':'")
    return expression[:question], expression[question + 1 : colon], expression[colon + 1 :]


def _translate_ternary(expression: str) -> str:
    """Rewrite C# ?: and ?? operators, including those nested in calls and indexers.

    ?: has the lowest precedence and ?? binds tighter, so the top-level
    conditional splits first and its parts are searched for null coalescing.
    """
    lambda_head = re.match(r"\s*lambda\s+[A-Za-z_]\w*(?:\s*,\s*[A-Za-z_]\w*)?\s*:", expression)
    if lambda_head:
        # The lambda's own colon is not a conditional operator; translate its body.
        return f"{lambda_head.group(0)} {_translate_ternary(expression[lambda_head.end() :])}"
    expression = _translate_nested_groups(expression)
    parts = _find_ternary_parts(expression)
    if parts is not None:
        condition, consequent, alternative = parts
        return (
            f"({_translate_ternary(consequent)} if {_translate_ternary(condition)} "
            f"else {_translate_ternary(alternative)})"
        )
    coalesce = _find_top_level_coalesce(expression)
    if coalesce < 0:
        return expression
    left, right = expression[:coalesce], expression[coalesce + 2 :]
    return f"_csharp_coalesce({_translate_ternary(left)}, {_translate_ternary(right)})"


def _translate_nested_groups(expression: str) -> str:
    """Apply operator rewriting inside each top-level (...) or [...] group, argument by argument."""
    if "?" not in expression:
        return expression
    out: list[str] = []
    quote = ""
    position = 0
    while position < len(expression):
        char = expression[position]
        if quote:
            next_position, quote = _advance_quoted(expression, position, quote)
            out.append(expression[position:next_position])
            position = next_position
            continue
        if char in {'"', "'"}:
            quote = char
        elif char in {"(", "["}:
            end = _balanced_end(expression, position, char, ")" if char == "(" else "]")
            pieces = _split_top_level(expression[position + 1 : end])
            out.append(char + ", ".join(_translate_ternary(piece).strip() for piece in pieces) + expression[end])
            position = end + 1
            continue
        out.append(char)
        position += 1
    return "".join(out)


def _split_top_level(text: str, separator: str = ",") -> list[str]:
    pieces: list[str] = []
    start = 0
    for position, token in _top_level_tokens(text):
        if token == separator:
            pieces.append(text[start:position])
            start = position + 1
    pieces.append(text[start:])
    return pieces


def _find_top_level_coalesce(expression: str) -> int:
    return next((position for position, token in _top_level_tokens(expression) if token == "??"), -1)


class _CSharpAstTransformer(ast.NodeTransformer):
    _methods = {
        "Contains": "_csharp_contains",
        "Equals": "_csharp_equals",
        "ToString": "_to_string_method",
        "ContainsKey": "_dict_contains_key",
        "AsJwt": "_as_jwt",
        "NullableJwtSubject": "_nullable_jwt_subject",
        "TryGetValue": "_try_get_value",
        "ValueAs": "_jtoken_value",
        "Substring": "_csharp_substring",
        "Any": "_linq_any",
        "All": "_linq_all",
        "Add": "_collection_add",
        "AsBasic": "_as_basic",
        "TryParseJwt": "_try_parse_jwt",
        "CompareTo": "_csharp_compare_to",
        "IndexOf": "_csharp_index_of",
        "Remove": "_csharp_remove",
        "SelectToken": "_jtoken_select",
        "Properties": "_jobject_properties",
        "Select": "_linq_select",
        "Where": "_linq_where",
        "OrderBy": "_linq_order_by",
        "OrderByDescending": "_linq_order_by_descending",
        "Aggregate": "_linq_aggregate",
        "Sum": "_linq_sum",
        "Max": "_linq_max",
        "Min": "_linq_min",
        "Average": "_linq_average",
        "Count": "_linq_count",
        "First": "_linq_first",
        "FirstOrDefault": "_linq_first_or_default",
        "LastOrDefault": "_linq_last_or_default",
        "ToList": "_linq_to_list",
        "ToArray": "_linq_to_list",
        "Distinct": "_linq_distinct",
        "Skip": "_linq_skip",
        "Take": "_linq_take",
        "Reverse": "_linq_reverse",
    }
    _aliases = {
        "StartsWith": "startswith",
        "EndsWith": "endswith",
        "ToUpper": "upper",
        "ToLower": "lower",
        "Trim": "strip",
        "Replace": "replace",
        "PadLeft": "rjust",
        "PadRight": "ljust",
        "LastIndexOf": "rfind",
        "ToUpperInvariant": "upper",
        "ToLowerInvariant": "lower",
        "TrimStart": "lstrip",
        "TrimEnd": "rstrip",
    }

    def visit_Attribute(self, node: ast.Attribute) -> ast.AST:
        self.generic_visit(node)  # NodeTransformer.generic_visit mutates and returns the same node
        if node.attr.startswith(_NULL_CONDITIONAL_PREFIX):
            member = node.attr.removeprefix(_NULL_CONDITIONAL_PREFIX)
            return ast.copy_location(
                ast.Call(
                    func=ast.Name(id="_csharp_null_attr", ctx=ast.Load()),
                    args=[node.value, ast.Constant(member)],
                    keywords=[],
                ),
                node,
            )
        if node.attr.startswith(_RENAMED):
            node.attr = node.attr.removeprefix(_RENAMED)
            return node
        if node.attr[:1].islower():
            # Written by the expression, not by a rename: no .NET type has it.
            return ast.copy_location(
                ast.Call(
                    func=ast.Name(id="_csharp_member", ctx=ast.Load()),
                    args=[node.value, ast.Constant(node.attr)],
                    keywords=[],
                ),
                node,
            )
        if node.attr == "Type":
            return ast.copy_location(
                ast.Call(func=ast.Name(id="_jtoken_type", ctx=ast.Load()), args=[node.value], keywords=[]), node
            )
        helper = {"Length": "_csharp_length", "Count": "_csharp_length", "HasValue": "_csharp_has_value"}.get(node.attr)
        if helper is None:
            return node
        return ast.copy_location(
            ast.Call(func=ast.Name(id=helper, ctx=ast.Load()), args=[node.value], keywords=[]),
            node,
        )

    def visit_Subscript(self, node: ast.Subscript) -> ast.AST:
        self.generic_visit(node)  # NodeTransformer.generic_visit mutates and returns the same node
        receiver = node.value
        if isinstance(receiver, ast.Attribute) and receiver.attr == _NULL_CONDITIONAL_INDEX:
            return ast.copy_location(
                ast.Call(
                    func=ast.Name(id="_csharp_null_index", ctx=ast.Load()),
                    args=[receiver.value, node.slice],
                    keywords=[],
                ),
                node,
            )
        return node

    def visit_Call(self, node: ast.Call) -> ast.AST:
        func = node.func
        if (
            isinstance(func, ast.Attribute)
            and func.attr in self._methods
            and not (isinstance(func.value, ast.Name) and func.value.id in STATIC_RECEIVERS)
        ):
            # value.Method(args) becomes helper(value, args); visiting the member on its own
            # would first turn `.Count` into a length.
            return ast.copy_location(
                ast.Call(
                    func=ast.Name(id=self._methods[func.attr], ctx=ast.Load()),
                    args=[self.visit(func.value), *[self.visit(arg) for arg in node.args]],
                    keywords=[],
                ),
                node,
            )
        if isinstance(func, ast.Attribute) and func.attr.startswith(_NULL_CONDITIONAL_PREFIX):
            # a?.Method(args): null when a is null, else the translated call.
            member = func.attr.removeprefix(_NULL_CONDITIONAL_PREFIX)
            return ast.copy_location(
                ast.Call(
                    func=ast.Name(id="_csharp_null_call", ctx=ast.Load()),
                    args=[self.visit(func.value), ast.Constant(member), *[self.visit(arg) for arg in node.args]],
                    keywords=[],
                ),
                node,
            )
        self.generic_visit(node)  # NodeTransformer.generic_visit mutates and returns the same node
        if not isinstance(node.func, ast.Attribute):
            return node
        # Static members such as Convert.ToString(x) are real methods on the
        # namespace object, not instance calls on a value.
        if isinstance(node.func.value, ast.Name) and node.func.value.id in STATIC_RECEIVERS:
            return node
        alias = self._aliases.get(node.func.attr)
        if alias is not None:
            node.func.attr = alias
        return node

    def visit_UnaryOp(self, node: ast.UnaryOp) -> ast.AST:
        self.generic_visit(node)  # NodeTransformer.generic_visit mutates and returns the same node
        if isinstance(node.op, ast.Invert):
            node.op = ast.Not()
        return node

    def visit_BinOp(self, node: ast.BinOp) -> ast.AST:
        self.generic_visit(node)  # NodeTransformer.generic_visit mutates and returns the same node
        cast = node.left
        if (
            isinstance(node.op, ast.Pow)
            and isinstance(cast, ast.Call)
            and isinstance(cast.func, ast.Name)
            and cast.func.id == "_cast_to"
        ):
            # (T)value, written as _cast_to("T") ** value by the text rewrite.
            return ast.copy_location(
                ast.Call(func=ast.Name(id="_csharp_cast", ctx=ast.Load()), args=[*cast.args, node.right], keywords=[]),
                node,
            )
        helper = {ast.Div: "_csharp_divide", ast.Mod: "_csharp_remainder", ast.Add: "_csharp_add"}.get(type(node.op))
        if helper is None:
            return node
        return ast.copy_location(
            ast.Call(func=ast.Name(id=helper, ctx=ast.Load()), args=[node.left, node.right], keywords=[]),
            node,
        )


def _lambda_parameter_names(tree: ast.AST) -> set[str]:
    """Translated C# lambdas take one or two plain parameters; anything else is refused."""
    names: set[str] = set()
    for node in ast.walk(tree):
        if not isinstance(node, ast.Lambda):
            continue
        arguments = node.args
        if (
            len(arguments.args) not in {1, 2}
            or arguments.posonlyargs
            or arguments.kwonlyargs
            or arguments.vararg
            or arguments.kwarg
            or arguments.defaults
        ):
            raise ValueError("Unsupported lambda: use a single parameter, as in x => x.Length > 0")
        for argument in arguments.args:
            if argument.arg.startswith("_"):
                raise ValueError("Lambda parameters cannot start with an underscore")
            names.add(argument.arg)
    return names


def _validate_ast(expression: str, allowed_names: set[str] | None = None) -> ast.Expression:
    tree = _CSharpAstTransformer().visit(ast.parse(expression, mode="eval"))
    ast.fix_missing_locations(tree)
    allowed_names = (allowed_names or set()) | _lambda_parameter_names(tree)
    for node in ast.walk(tree):
        if not isinstance(node, ALLOWED_AST_NODES):
            raise ValueError(f"Unsupported expression syntax: {type(node).__name__}")
        if isinstance(node, ast.Attribute) and node.attr.startswith("_"):
            raise ValueError("Private expression members are not accessible")
        if isinstance(node, ast.Name):
            # "True" and "False" parse as ast.Constant, never as ast.Name, so
            # they do not need naming here.
            names = ALLOWED_FUNCTIONS | (allowed_names or set())
            if node.id != "context" and node.id not in names:
                raise ValueError(f"Unsupported expression name: {node.id}")
    return tree


@dataclass(frozen=True)
class Return:
    """`return value;`. The value is expression text, empty for a bare `return;`."""

    value: str


@dataclass(frozen=True)
class Declare:
    """`var name = value;` or `Type name;`. The value is expression text, or None when there is none."""

    name: str
    value: str | None


@dataclass(frozen=True)
class Update:
    """`name++`, `name--` or `name op= value`, as the expression that computes the new value."""

    name: str
    expression: str


@dataclass(frozen=True)
class LocalTarget:
    name: str


@dataclass(frozen=True)
class IndexTarget:
    """`owner[key]`, both as expression text."""

    owner: str
    key: str


@dataclass(frozen=True)
class MemberTarget:
    """`owner.member`, the owner as expression text."""

    owner: str
    member: str


@dataclass(frozen=True)
class UnsupportedTarget:
    text: str


Target = LocalTarget | IndexTarget | MemberTarget | UnsupportedTarget


@dataclass(frozen=True)
class Assignment:
    target: Target
    value: str


@dataclass(frozen=True)
class Effect:
    """A statement run for its effect.

    Which reading applies is settled when it runs, because it depends on the
    locals then in scope: `update` applies only when its name is a local, then
    `assignment`, then a call evaluated for its side effect.
    """

    text: str
    update: Update | None
    assignment: Assignment | None
    is_call: bool


@dataclass(frozen=True)
class Block:
    statements: tuple[Statement, ...]


@dataclass(frozen=True)
class If:
    condition: str
    when_true: Block
    when_false: Block | None


@dataclass(frozen=True)
class Foreach:
    variable: str
    iterable: str
    body: Block


@dataclass(frozen=True)
class For:
    initializer: Simple | None
    condition: str
    update: Simple | None
    body: Block


Simple = Return | Declare | Effect
Statement = Return | Declare | Effect | Block | If | Foreach | For


@dataclass(frozen=True)
class Program:
    """A translated policy expression: what `translate` returns and the run side executes.

    Exactly one field is set. `expression` is the text of a single expression;
    `statements` is the body of an `@{...}` block. Expression text inside either
    is compiled when it runs, by `compile_expression`, because the local names
    it may use are only known then.
    """

    expression: str | None = None
    statements: tuple[Statement, ...] = ()


def _skip_space(text: str, position: int) -> int:
    while position < len(text) and text[position].isspace():
        position += 1
    return position


def _balanced_end(text: str, start: int, opening: str, closing: str) -> int:
    depth = 1
    quote = ""
    position = start + 1
    while position < len(text):
        char = text[position]
        if quote:
            position, quote = _advance_quoted(text, position, quote)
            continue
        elif char in {'"', "'"}:
            quote = char
        elif char == opening:
            depth += 1
        elif char == closing:
            depth -= 1
            if depth == 0:
                return position
        position += 1
    raise SyntaxError(f"Unclosed '{opening}' in multi-statement expression")


def _keyword_at(text: str, position: int, keyword: str) -> bool:
    """A statement keyword is a whole word: `returned`, `if_x` and `elsewhere` are names."""
    end = position + len(keyword)
    return text.startswith(keyword, position) and (end == len(text) or not (text[end].isalnum() or text[end] == "_"))


_FOREACH_HEADER = re.compile(r"^\s*(?:var|[A-Za-z_][\w<>\[\],.]*)\s+([A-Za-z_]\w*)\s+in\s+(.*)$", re.DOTALL)


def _as_block(statement: Statement) -> Block:
    return statement if isinstance(statement, Block) else Block((statement,))


def _parse_loop(text: str, position: int) -> tuple[Statement, int]:
    """foreach (var x in items) statement, or for (init; condition; update) statement."""
    is_foreach = _keyword_at(text, position, "foreach")
    header_start = _skip_space(text, position + (7 if is_foreach else 3))
    if header_start >= len(text) or text[header_start] != "(":
        raise SyntaxError("loop requires a header in parentheses")
    header_end = _balanced_end(text, header_start, "(", ")")
    header = text[header_start + 1 : header_end]
    body, position = _parse_statement(text, header_end + 1)
    if is_foreach:
        match = _FOREACH_HEADER.match(header)
        if match is None:
            raise SyntaxError(f"Unsupported foreach header: {header.strip()}")
        return Foreach(match.group(1), match.group(2).strip(), _as_block(body)), position
    parts = _split_top_level(header, ";")
    if len(parts) != 3:
        raise SyntaxError("for loop requires an initializer, a condition and an update")
    initializer, condition, update = (part.strip() for part in parts)
    return (
        For(
            _simple(initializer) if initializer else None,
            condition or "true",
            _simple(update) if update else None,
            _as_block(body),
        ),
        position,
    )


def _parse_statement(text: str, position: int) -> tuple[Statement, int]:
    position = _skip_space(text, position)
    if _keyword_at(text, position, "foreach") or _keyword_at(text, position, "for"):
        return _parse_loop(text, position)
    if _keyword_at(text, position, "if"):
        condition_start = _skip_space(text, position + 2)
        if condition_start >= len(text) or text[condition_start] != "(":
            raise SyntaxError("if statement requires a condition")
        condition_end = _balanced_end(text, condition_start, "(", ")")
        branch, position = _parse_statement(text, condition_end + 1)
        position = _skip_space(text, position)
        otherwise: Block | None = None
        if _keyword_at(text, position, "else"):
            alternate, position = _parse_statement(text, position + 4)
            otherwise = _as_block(alternate)
        return If(text[condition_start + 1 : condition_end], _as_block(branch), otherwise), position
    if position < len(text) and text[position] == "{":
        statements, position = _parse_sequence(text, position + 1, "}")
        return Block(tuple(statements)), position
    end = _simple_statement_end(text, position)
    return _simple(text[position:end].strip()), end + (end < len(text) and text[end] == ";")


def _simple_statement_end(text: str, start: int) -> int:
    levels = {"(": 0, "[": 0, "{": 0}
    quote = ""
    position = start
    while position < len(text):
        char = text[position]
        if quote:
            position, quote = _advance_quoted(text, position, quote)
            continue
        elif char in {'"', "'"}:
            quote = char
        elif char == "}" and not any(levels.values()):
            break
        elif _update_levels(char, levels):
            pass
        elif char == ";" and not any(levels.values()):
            break
        position += 1
    return position


def _parse_sequence(text: str, position: int, stop: str | None) -> tuple[list[Statement], int]:
    statements: list[Statement] = []
    while True:
        position = _skip_space(text, position)
        if position >= len(text):
            if stop is not None:
                raise SyntaxError(f"Unclosed '{stop}' in multi-statement expression")
            return statements, position
        if stop is not None and text[position] == stop:
            return statements, position + 1
        if stop is None and text[position] == "}":
            # Nothing is open at the top level. A statement never consumes a
            # closing brace, so without this the loop would not advance.
            raise SyntaxError("Unexpected '}' in multi-statement expression")
        statement, position = _parse_statement(text, position)
        statements.append(statement)


_DECLARATION = re.compile(
    r"^(?:var|[A-Za-z_]\w*(?:\s*<[^>]+>)?(?:\[\])?)\s+([A-Za-z_]\w*)\s*(?:=\s*(.*))?$",
    re.DOTALL,
)
_STEP = re.compile(r"^([A-Za-z_]\w*)\s*(\+\+|--)$")
_COMPOUND = re.compile(r"^([A-Za-z_]\w*)\s*([-+*])=\s*(.*)$", re.DOTALL)
_MEMBER = re.compile(r"^(.+)\.([A-Za-z]\w*)$", re.DOTALL)


def _simple(text: str) -> Simple:
    """Classify one statement that is not a block, a branch or a loop."""
    if _keyword_at(text, 0, "return"):
        return Return(text[6:].strip())
    if _keyword_at(text, 0, "throw"):
        return Effect(f"_throw({text[5:].strip()})", None, None, True)
    declaration = _DECLARATION.match(text)
    if declaration:
        return Declare(declaration.group(1), declaration.group(2) or None)
    return Effect(text, _update(text), _assignment(text), text.endswith(")"))


def _update(text: str) -> Update | None:
    step = _STEP.match(text)
    if step:
        return Update(step.group(1), f"{step.group(1)} {step.group(2)[0]} 1")
    compound = _COMPOUND.match(text)
    if compound:
        name, operator, rhs = compound.groups()
        return Update(name, f"{name} {operator} ({rhs})")
    return None


def _assignment(text: str) -> Assignment | None:
    split = _assignment_split(text)
    if split is None:
        return None
    return Assignment(_target(split[0]), split[1])


def _target(target: str) -> Target:
    """A local, an indexer (`a[k]`), a member (`a.b`), or something assignment does not support."""
    if re.fullmatch(r"[A-Za-z_]\w*", target):
        return LocalTarget(target)
    if target.endswith("]"):
        start = _last_index_start(target)
        return IndexTarget(target[:start], target[start + 1 : -1])
    member = _MEMBER.match(target)
    if member is None:
        return UnsupportedTarget(target)
    return MemberTarget(member.group(1), member.group(2))


def _assignment_split(text: str) -> tuple[str, str] | None:
    """Split `target = value` at the first top-level single `=` (not ==, !=, <=, >= or =>)."""
    levels = {"(": 0, "[": 0, "{": 0}
    quote = ""
    position = 0
    while position < len(text):
        char = text[position]
        if quote:
            position, quote = _advance_quoted(text, position, quote)
            continue
        if char in {'"', "'"}:
            quote = char
        elif not _update_levels(char, levels) and char == "=" and not any(levels.values()):
            before = text[position - 1] if position else ""
            after = text[position + 1] if position + 1 < len(text) else ""
            if before not in "=!<>" and after not in "=>":
                return text[:position].strip(), text[position + 1 :].strip()
        position += 1
    return None


def _last_index_start(target: str) -> int:
    """Position of the final top-level `[` of an indexer chain such as a["x"][0], or -1."""
    levels = {"(": 0, "[": 0, "{": 0}
    quote = ""
    last = -1
    position = 0
    while position < len(target):
        char = target[position]
        if quote:
            position, quote = _advance_quoted(target, position, quote)
            continue
        if char in {'"', "'"}:
            quote = char
        elif char == "[" and not any(levels.values()):
            last = position
        _update_levels(char, levels)
        position += 1
    return last


def _guarantees_return(statement: Statement) -> bool:
    if isinstance(statement, Return):
        return True
    if isinstance(statement, Block):
        return any(_guarantees_return(item) for item in statement.statements)
    if isinstance(statement, If):
        return (
            statement.when_false is not None
            and _guarantees_return(statement.when_true)
            and _guarantees_return(statement.when_false)
        )
    return False


_STATEMENT_START = re.compile(r"\s*(?:if|return|(?:var|[A-Za-z_]\w*)\s+[A-Za-z_]\w*)\b")


@lru_cache(maxsize=1024)
def translate(source: str) -> Program:
    """Translate the text of a policy expression, with or without its `@(...)` or `@{...}` envelope.

    Pure, and keyed by the text alone: a Program holds statement structure and
    expression text, and nothing in it has been checked against local names.
    That check belongs to `compile_expression`, whose key includes them.
    """
    original = source.strip()
    body = _strip_outer_expression(source)
    if not (original.startswith("@{") and original.endswith("}")):
        return Program(expression=body)
    if ";" not in body and not _STATEMENT_START.match(body):
        return Program(expression=body)
    statements, position = _parse_sequence(body, 0, None)
    if _skip_space(body, position) != len(body):
        raise SyntaxError("Unexpected text after multi-statement expression")
    if not any(_guarantees_return(statement) for statement in statements):
        raise ValueError("Multi-statement expression must return on all code paths.")
    return Program(statements=tuple(statements))


def interpolation_parts(expression: str) -> Iterable[tuple[str, bool]] | None:
    """The pieces of a `$"..."` string as (text, is_expression) pairs, or None for any other expression.

    Lazy on purpose where it matters: the holes before an unclosed one are
    handed over, and so evaluated, before the error is raised. A text that
    splits whole is split once and reused.
    """
    if not (expression.startswith('$"') and expression.endswith('"')):
        return None
    split = _split_interpolation(expression)
    # A text that does not split whole is handed over lazily, so the holes
    # before its fault still run before the error, as they always have.
    return split if split is not None else _interpolation_parts(expression[2:-1])


@lru_cache(maxsize=1024)
def _split_interpolation(expression: str) -> tuple[tuple[str, bool], ...] | None:
    """Every piece of a `$"..."` text, adjacent literal text joined, or None if splitting it fails.

    Pure and keyed by the text. Joining literals changes nothing a caller sees:
    the pieces are concatenated, and the holes keep their order.
    """
    pieces: list[tuple[str, bool]] = []
    try:
        for text, is_expression in _interpolation_parts(expression[2:-1]):
            if not is_expression and pieces and not pieces[-1][1]:
                pieces[-1] = (pieces[-1][0] + text, False)
            else:
                pieces.append((text, is_expression))
    except Exception:  # noqa: BLE001 - any failure is raised again, in order, by the lazy split
        return None
    return tuple(pieces)


def _interpolation_parts(text: str) -> Iterator[tuple[str, bool]]:
    i = 0
    while i < len(text):
        if text.startswith("{{", i):
            yield "{", False
            i += 2
        elif text.startswith("}}", i):
            yield "}", False
            i += 2
        elif text[i] == "{":
            end = _interpolation_end(text, i + 1)
            yield text[i + 1 : end], True
            i = end + 1
        else:
            yield text[i], False
            i += 1


@lru_cache(maxsize=1024)
def compile_expression(expression: str, allowed_names: frozenset[str]) -> CodeType:
    """Reuse pure compilation, retaining local-name validation across scopes.

    Request data and local values never enter the cache: each evaluation still
    builds its own environment and performs all runtime effects.
    """
    if _RENAMED in _mask_strings(expression):
        # Only a rename may write the marker; a written one is a private member.
        raise ValueError("Private expression members are not accessible")
    translated = _translate_expression(expression)
    # `out int n` declares n for the rest of the expression.
    declared = {match.group(1) for match in _OUT_ARGUMENT.finditer(_mask_strings(expression))}
    tree = _validate_ast(translated, set(allowed_names) | declared)
    return compile(tree, "<apim-expression>", "eval")


@lru_cache(maxsize=1024)
def bound_helpers_used(expression: str, allowed_names: frozenset[str]) -> frozenset[str]:
    """The per-evaluation helpers (`TryGetValue` and the TryParse family) the compiled expression names.

    Keyed as `compile_expression` is, and a pure function of the code it
    returns, so an evaluation builds only these closures.
    """
    return names_loaded(compile_expression(expression, allowed_names)) & BOUND_HELPER_NAMES
