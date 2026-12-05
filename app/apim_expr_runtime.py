"""What a translated policy expression can reach when it runs.

Every name the translator may emit, and every .NET namespace an expression may
name, is declared once in the two tables at the end of this module. The
allowed-names check (`ALLOWED_FUNCTIONS`) and the evaluation environment
(`build_environment`) are both read from those tables, so a helper cannot be
callable without being allowed, or allowed without being callable.
"""

from __future__ import annotations

import base64
import datetime
import json
import math
import re
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, Protocol
from urllib.parse import quote, quote_plus, unquote

import jwt


class MissingKey(KeyError):
    """A dictionary lookup that failed, with the name .NET gives the dictionary in its message."""

    def __init__(self, key: str, dictionary: str):
        super().__init__(key)
        self.dictionary = dictionary


class ExpressionMap(dict[str, Any]):
    def __init__(self, data: dict[str, Any] | None = None, *, dictionary: str = ""):
        super().__init__()
        self.dictionary = dictionary
        for key, value in (data or {}).items():
            self[str(key)] = value

    def __getitem__(self, key: str) -> Any:
        if key in self.keys():
            return super().__getitem__(key)
        lowered = str(key).lower()
        for existing_key, value in self.items():
            if existing_key.lower() == lowered:
                return value
        raise MissingKey(key, self.dictionary)

    def get(self, key: object, default: Any = None) -> Any:
        # dict.get accepts any object as a key, so the override must too.
        try:
            return self[str(key)]
        except KeyError:
            return default

    def GetValueOrDefault(self, key: str, default: Any = "") -> Any:
        value = self.get(key, default)
        if isinstance(value, (list, tuple)):
            return ",".join(str(item) for item in value)
        return value

    def ContainsKey(self, key: str) -> bool:
        return self._find_key(key) is not None

    @property
    def Keys(self) -> list[str]:
        return list(self.keys())

    @property
    def Values(self) -> list[Any]:
        return list(self.values())

    def _find_key(self, key: str) -> str | None:
        lowered = str(key).lower()
        return next((existing for existing in self if existing.lower() == lowered), None)

    def __contains__(self, key: object) -> bool:
        return self._find_key(str(key)) is not None


class JwtValue:
    def __init__(self, claims: dict[str, Any], token: str):
        self.Raw = token
        self.Claims = ExpressionMap(
            {
                key: [str(item) for item in value] if isinstance(value, list) else [str(value)]
                for key, value in claims.items()
                if value is not None
            }
        )
        self.Subject = str(claims.get("sub", ""))
        self.Issuer = str(claims.get("iss", ""))
        audience = claims.get("aud")
        if isinstance(audience, list):
            self.Audiences = [str(item) for item in audience]
        elif audience is None:
            self.Audiences = []
        else:
            self.Audiences = [str(audience)]


def _as_jwt(value: str) -> JwtValue | None:
    """AsJwt is an inspection helper, not token authentication."""
    token = value.removeprefix("Bearer ").strip()
    try:
        claims = jwt.decode(token, options={"verify_signature": False, "verify_exp": False, "verify_aud": False})
    except jwt.InvalidTokenError:
        return None
    return JwtValue(claims, token)


def _nullable_jwt_subject(value: str) -> str | None:
    parsed = _as_jwt(value)
    return parsed.Subject if parsed is not None else None


class _DateTimeNamespace:
    @property
    def Now(self) -> datetime.datetime:
        return datetime.datetime.now().astimezone()

    @property
    def UtcNow(self) -> datetime.datetime:
        return datetime.datetime.now(datetime.UTC)


class _WebUtility:
    @staticmethod
    def UrlEncode(value: Any) -> str:
        return quote_plus(str(value), safe="")


class _RegexGroup:
    def __init__(self, value: str):
        self.Value = value


def _python_regex(pattern: str, options: int = 0) -> re.Pattern[str]:
    """Compile a .NET pattern: (?<name>...) groups become Python's (?P<name>...)."""
    return re.compile(re.sub(r"\(\?<([A-Za-z_]\w*)>", r"(?P<\1>", pattern), options)


class _RegexOptionsNamespace:
    IgnoreCase = re.IGNORECASE
    Multiline = re.MULTILINE
    Singleline = re.DOTALL
    CultureInvariant = 0
    Compiled = 0


class _UriNamespace:
    @staticmethod
    def EscapeDataString(value: str) -> str:
        # .NET escapes everything outside the RFC 3986 unreserved set.
        return quote(str(value), safe="-_.~")

    @staticmethod
    def UnescapeDataString(value: str) -> str:
        return unquote(str(value))


class _RegexNamespace:
    @staticmethod
    def IsMatch(value: str, pattern: str, options: int = 0) -> bool:
        if value is None:
            raise ValueError("Regex.IsMatch input cannot be null.")
        return _python_regex(pattern, options).search(value) is not None

    @staticmethod
    def Replace(value: str, pattern: str, replacement: str) -> str:
        compiled = _python_regex(pattern)

        def replace_match(match):
            def substitute(token):
                key = token.group(1)
                special = {
                    "$": "$",
                    "&": match.group(0),
                    "`": value[: match.start()],
                    "'": value[match.end() :],
                    "_": value,
                    "+": (match.group(compiled.groups) or "") if compiled.groups else match.group(0),
                }
                if key in special:
                    return special[key]
                group = key[1:-1] if key.startswith("{") else key
                group = int(group) if group.isdigit() else group
                try:
                    return match.group(group) or ""
                except (IndexError, KeyError):
                    return token.group(0)

            return re.sub(r"\$(\d+|\{\w+\}|[$&`'_+])", substitute, replacement)

        return compiled.sub(replace_match, value)

    @staticmethod
    def Match(value: str, pattern: str) -> Any:
        compiled = _python_regex(pattern)
        match = compiled.search(value)
        groups = {name: _RegexGroup((match.group(name) if match else "") or "") for name in compiled.groupindex}
        return type("RegexMatch", (), {"Groups": groups})()


@dataclass(frozen=True)
class _JsonProperty:
    name: str
    value: Any


class _BoundProperty(dict):
    """JObject.Property(name): a JProperty whose Value reads and writes the owning object.

    It is a one-entry dict, {name: value}, because policy variables are written
    into the trace as JSON and a JProperty serialises as `"name": value`.
    """

    def __init__(self, owner: dict[str, Any], name: str):
        super().__init__({name: owner[name]})
        self._owner = owner
        self.Name = name

    @property
    def Value(self) -> Any:
        return self._owner[self.Name]

    @Value.setter
    def Value(self, value: Any) -> None:
        self._owner[self.Name] = value
        self[self.Name] = value


class _JObjectMembers:
    def Property(self: _JsonObject | _JObjectView, name: str) -> _BoundProperty | None:
        return _BoundProperty(self, name) if name in self else None


class _JsonObject(_JObjectMembers, dict):
    def __init__(self, *properties: _JsonProperty):
        super().__init__((property.name, property.value) for property in properties)


def _json_array(*items: Any) -> list[Any]:
    """new JArray(...): one list or array argument contributes its items, as JArray(IEnumerable) does."""
    if len(items) == 1 and isinstance(items[0], (list, tuple)):
        return list(items[0])
    return list(items)


def _new_list(*source: Any) -> list[Any]:
    """new List<T>() is empty; new List<T>(items) copies the items."""
    return list(source[0]) if source else []


class _JObjectView(_JObjectMembers, dict):
    """Parsed JSON object whose indexer returns null for an absent property, as Newtonsoft's JObject does."""

    def __missing__(self, key: Any) -> None:
        return None


class _JTokenTypeNamespace:
    """JTokenType members, named as _jtoken_type reports them."""

    Object = "Object"
    Array = "Array"
    String = "String"
    Integer = "Integer"
    Float = "Float"
    Boolean = "Boolean"
    Null = "Null"


def _jtoken_type(value: Any) -> str:
    """JToken.Type for a parsed JSON value; an absent property reads as null here, as it does in Newtonsoft."""
    if value is None:
        return "Null"
    if isinstance(value, bool):
        return "Boolean"
    for python_type, name in ((str, "String"), (int, "Integer"), (float, "Float"), (list, "Array"), (dict, "Object")):
        if isinstance(value, python_type):
            return name
    raise ValueError(f"Type is not defined for {type(value).__name__}.")


def _collection_add(target: Any, *items: Any) -> None:
    """List<T>.Add and JArray.Add append; JObject.Add(name, value) sets a property."""
    if isinstance(target, list):
        target.extend(items)
    elif isinstance(target, dict) and len(items) == 2:
        target[items[0]] = items[1]
    else:
        raise ValueError("Add is only supported on lists, arrays and JObject.")


class Long(int):
    """A C# long. Python has one integer type, and a live gateway tells int from long.

    Arithmetic with a long gives a long, as in C#; everything else treats it
    as the int it is.
    """

    __slots__ = ()

    def __add__(self, other: Any) -> Any:
        return _long_result(int.__add__(self, other))

    def __radd__(self, other: Any) -> Any:
        return _long_result(int.__radd__(self, other))

    def __sub__(self, other: Any) -> Any:
        return _long_result(int.__sub__(self, other))

    def __rsub__(self, other: Any) -> Any:
        return _long_result(int.__rsub__(self, other))

    def __mul__(self, other: Any) -> Any:
        return _long_result(int.__mul__(self, other))

    def __rmul__(self, other: Any) -> Any:
        return _long_result(int.__rmul__(self, other))

    def __neg__(self) -> Long:
        return Long(int.__neg__(self))


def _long_result(value: Any) -> Any:
    # NotImplemented and float results pass through untouched.
    return Long(value) if type(value) is int else value


def _parse_long(value: str) -> Long:
    return Long(int(value))


class _ConvertNamespace:
    @staticmethod
    def FromBase64String(value: str) -> bytes:
        return base64.b64decode("".join(value.split()), validate=True)

    @staticmethod
    def ToInt32(value: Any) -> int:
        return _csharp_to_int(value)

    @staticmethod
    def ToInt64(value: Any) -> Long:
        return Long(_csharp_to_int(value))

    @staticmethod
    def ToDouble(value: Any) -> float:
        return 0.0 if value is None else float(value)

    @staticmethod
    def ToBoolean(value: Any) -> bool:
        if isinstance(value, str):
            lowered = value.strip().lower()
            if lowered not in {"true", "false"}:
                raise ValueError("String was not recognized as a valid Boolean.")
            return lowered == "true"
        return bool(value)

    @staticmethod
    def ToString(value: Any) -> str:
        return "" if value is None else _csharp_tostring(value)


def _csharp_to_int(value: Any) -> int:
    """Convert.ToInt32 semantics: null is 0, doubles round to even, strings must be integral."""
    if value is None:
        return 0
    if isinstance(value, bool):
        return int(value)
    if isinstance(value, float):
        return round(value)
    if isinstance(value, str):
        return int(value.strip())
    return int(value)


class _MathNamespace:
    @staticmethod
    def Max(left: Any, right: Any) -> Any:
        return max(left, right)

    @staticmethod
    def Min(left: Any, right: Any) -> Any:
        return min(left, right)

    @staticmethod
    def Abs(value: Any) -> Any:
        return abs(value)

    @staticmethod
    def Ceiling(value: Any) -> int:
        return math.ceil(value)

    @staticmethod
    def Floor(value: Any) -> int:
        return math.floor(value)


class _StringComparisonNamespace:
    Ordinal = "Ordinal"
    OrdinalIgnoreCase = "OrdinalIgnoreCase"
    CurrentCulture = "CurrentCulture"
    CurrentCultureIgnoreCase = "CurrentCultureIgnoreCase"
    InvariantCulture = "InvariantCulture"
    InvariantCultureIgnoreCase = "InvariantCultureIgnoreCase"


class _EncodingUTF8:
    @staticmethod
    def GetString(value: bytes) -> str:
        return value.decode("utf-8", errors="replace")


class _EncodingNamespace:
    UTF8 = _EncodingUTF8()


def split_last(value: Any, separator: str) -> str:
    text = str(value)
    parts = text.split(separator)
    return parts[-1]


def _csharp_coalesce(value: Any, fallback: Any) -> Any:
    return fallback if value is None else value


def _jtoken_value(value: Any, type_name: str) -> Any:
    if value is None:
        return None
    if type_name in {"int", "long"}:
        return _csharp_to_int(value)
    if type_name in {"double", "decimal", "float"}:
        return float(value)
    if type_name == "bool":
        return _ConvertNamespace.ToBoolean(value)
    return _csharp_tostring(value)


def _csharp_null_attr(value: Any, member: str) -> Any:
    """C# value?.Member: null for a null receiver."""
    if value is None:
        return None
    if member in {"Length", "Count"}:
        return _csharp_length(value)
    return getattr(value, member)


_NULL_CONDITIONAL_ALIASES = {
    "StartsWith": "startswith",
    "EndsWith": "endswith",
    "ToUpper": "upper",
    "ToLower": "lower",
    "Trim": "strip",
    "Split": "split",
}


def _csharp_null_call(value: Any, member: str, *args: Any) -> Any:
    """C# value?.Method(args): null for a null receiver, else the translated call.

    Unlike C#, the arguments are evaluated even when the receiver is null, and
    only this member is null-safe: a?.b.c still fails on .c when a is null.
    """
    if value is None:
        return None
    helper = {
        "Contains": _csharp_contains,
        "Equals": _csharp_equals,
        "ToString": _csharp_tostring,
        "ContainsKey": _dict_contains_key,
        "AsJwt": _as_jwt,
        "ValueAs": _jtoken_value,
    }.get(member)
    if helper is not None:
        return helper(value, *args)
    return getattr(value, _NULL_CONDITIONAL_ALIASES.get(member, member))(*args)


def _csharp_contains(value: Any, needle: Any) -> bool:
    return needle in value


def _csharp_null_index(value: Any, key: Any) -> Any:
    """C# value?[key]: null for a null receiver, else the indexer."""
    if value is None:
        return None
    return value[key]


def _csharp_equals(value: Any, other: Any, comparison: str | None = None) -> bool:
    if comparison and comparison.endswith("IgnoreCase") and isinstance(value, str) and isinstance(other, str):
        return value.casefold() == other.casefold()
    return value == other


def _csharp_length(value: Any) -> int:
    return len(value)


def _csharp_tostring(value: Any, format_string: str | None = None) -> str:
    if isinstance(value, datetime.datetime) and format_string is not None:
        return _format_csharp_datetime(value, format_string)
    if isinstance(value, (_JsonObject, _JObjectView)):
        # Newtonsoft's JObject.ToString() is indented, with CRLF line ends.
        return json.dumps(value, ensure_ascii=False, indent=2).replace("\n", "\r\n")
    if isinstance(value, float) and value.is_integer() and abs(value) < 1e15:
        # C# prints a whole double without a fraction: 1.0 is "1".
        return str(int(value))
    return str(value)


_CSHARP_DATETIME_TOKENS = re.compile(r"yyyy|yy|MM|dd|HH|mm|ss|fff|'[^']*'|.", re.DOTALL)


def _format_csharp_datetime(value: datetime.datetime, format_string: str) -> str:
    """Format a timestamp with the C# custom format specifiers fragments use for counter buckets."""
    if format_string == "o":
        return value.isoformat()
    parts = {
        "yyyy": f"{value.year:04d}",
        "yy": f"{value.year % 100:02d}",
        "MM": f"{value.month:02d}",
        "dd": f"{value.day:02d}",
        "HH": f"{value.hour:02d}",
        "mm": f"{value.minute:02d}",
        "ss": f"{value.second:02d}",
        "fff": f"{value.microsecond // 1000:03d}",
    }
    out: list[str] = []
    for token in _CSHARP_DATETIME_TOKENS.findall(format_string):
        if token in parts:
            out.append(parts[token])
        elif token.startswith("'") and token.endswith("'") and len(token) > 1:
            out.append(token[1:-1])
        else:
            out.append(token)
    return "".join(out)


def _csharp_add(left: Any, right: Any) -> Any:
    """C# + concatenates when either side is a string; null concatenates as empty."""
    if isinstance(left, str) or isinstance(right, str):
        return ("" if left is None else _csharp_tostring(left)) + ("" if right is None else _csharp_tostring(right))
    return left + right


def _is_integer(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _truncated_quotient(left: int, right: int) -> int:
    """Integer division as C# does it: towards zero, where Python's // rounds down."""
    if right == 0:
        raise ZeroDivisionError("division by zero")
    quotient = abs(left) // abs(right)
    return quotient if (left < 0) == (right < 0) else -quotient


def _csharp_divide(left: Any, right: Any) -> Any:
    if _is_integer(left) and _is_integer(right):
        return _truncated_quotient(left, right)
    return left / right


def _csharp_remainder(left: Any, right: Any) -> Any:
    """C# % takes the sign of the dividend; Python's takes the sign of the divisor."""
    if _is_integer(left) and _is_integer(right):
        return left - right * _truncated_quotient(left, right)
    if isinstance(left, (int, float)) and isinstance(right, (int, float)):
        return math.fmod(left, right) if right else math.nan
    return left % right


def _dict_contains_key(value: Any, key: Any) -> bool:
    return key in value


def _csharp_substring(value: str, start: int, length: int | None = None) -> str:
    end = len(value) if length is None else start + length
    if start < 0 or start > len(value) or end < start or end > len(value):
        raise ValueError("Substring index and length must refer to a location within the string.")
    return value[start:end]


def _linq_any(values: Any, predicate: Any = None) -> bool:
    return any(True for _ in values) if predicate is None else any(predicate(item) for item in values)


def _linq_all(values: Any, predicate: Any) -> bool:
    return all(predicate(item) for item in values)


_INT32_RANGE = (-(2**31), 2**31 - 1)
_INT64_RANGE = (-(2**63), 2**63 - 1)


def _csharp_try_parse(value: Any, bounds: tuple[int, int]) -> tuple[bool, int]:
    """NumberStyles.Integer: optional surrounding whitespace and a leading sign, ASCII digits only."""
    text = "" if value is None else str(value)
    if not re.fullmatch(r"\s*[+-]?[0-9]+\s*", text):
        return False, 0
    number = int(text)
    if not bounds[0] <= number <= bounds[1]:
        return False, 0
    return True, number


class _GuidNamespace:
    @staticmethod
    def NewGuid() -> uuid.UUID:
        # Looked up on each call, so a patched or frozen uuid4 is honoured.
        return uuid.uuid4()


class _Context(Protocol):
    """The part of the expression context a per-evaluation helper needs."""

    @property
    def request(self) -> object: ...


_SetOut = Callable[[str, object], None]


def _bind_try_get_value(context: _Context, set_out: _SetOut) -> Callable[[ExpressionMap, str, str], bool]:
    def try_get_value(mapping: ExpressionMap, key: str, target: str) -> bool:
        exists = mapping.ContainsKey(key)
        set_out(target, mapping[key] if exists else None)
        return exists

    return try_get_value


def _bind_try_parse(bounds: tuple[int, int]) -> Callable[[_Context, _SetOut], Callable[[object, str], bool]]:
    def bind(context: _Context, set_out: _SetOut) -> Callable[[object, str], bool]:
        def parse(value: object, target: str) -> bool:
            parsed, number = _csharp_try_parse(value, bounds)
            set_out(target, number)
            return parsed

        return parse

    return bind


# The declaration. To add a helper, write it above and add one row here: a
# value every evaluation can share goes in _SHARED_HELPERS, and one that reads
# the request or writes an `out` variable goes in _BOUND_HELPERS, which holds a
# function that builds it for one evaluation.
_SHARED_HELPERS: dict[str, object] = {
    "split_last": split_last,
    "str": str,
    "len": len,
    "_parse_int": int,
    "_parse_long": _parse_long,
    "_long": Long,
    "_csharp_contains": _csharp_contains,
    "_csharp_equals": _csharp_equals,
    "_csharp_null_index": _csharp_null_index,
    "_csharp_length": _csharp_length,
    "_csharp_tostring": _csharp_tostring,
    "_csharp_divide": _csharp_divide,
    "_csharp_remainder": _csharp_remainder,
    "_csharp_add": _csharp_add,
    "_csharp_coalesce": _csharp_coalesce,
    "_csharp_null_attr": _csharp_null_attr,
    "_csharp_null_call": _csharp_null_call,
    "_csharp_substring": _csharp_substring,
    "_dict_contains_key": _dict_contains_key,
    "_as_jwt": _as_jwt,
    "_nullable_jwt_subject": _nullable_jwt_subject,
    "_jtoken_value": _jtoken_value,
    "_jtoken_type": _jtoken_type,
    "_linq_any": _linq_any,
    "_linq_all": _linq_all,
    "_new_list": _new_list,
    "_collection_add": _collection_add,
    "DateTime": _DateTimeNamespace(),
    "Math": _MathNamespace(),
    "StringComparison": _StringComparisonNamespace(),
    "WebUtility": _WebUtility(),
    "Regex": _RegexNamespace(),
    "RegexOptions": _RegexOptionsNamespace(),
    "Uri": _UriNamespace(),
    "Convert": _ConvertNamespace(),
    "Encoding": _EncodingNamespace(),
    "Guid": _GuidNamespace(),
    "JTokenType": _JTokenTypeNamespace(),
    "JObject": _JsonObject,
    "JProperty": _JsonProperty,
    "JArray": _json_array,
}

_BOUND_HELPERS: dict[str, Callable[[_Context, _SetOut], object]] = {
    "_try_get_value": _bind_try_get_value,
    "_try_parse_int32": _bind_try_parse(_INT32_RANGE),
    "_try_parse_int64": _bind_try_parse(_INT64_RANGE),
}

ALLOWED_FUNCTIONS: frozenset[str] = frozenset(_SHARED_HELPERS) | frozenset(_BOUND_HELPERS)


def build_environment(context: _Context, scope: dict[str, Any]) -> dict[str, object]:
    """The globals one evaluation runs against: `context`, every declared helper, then the locals in `scope`.

    Names live in globals so translated lambda bodies, which are nested scopes,
    resolve the same helpers and locals as the outer expression.
    """
    environment: dict[str, object] = {"context": context, **_SHARED_HELPERS}

    def set_out(target: str, value: object) -> None:
        # The statement's locals and this evaluation's names both see an out
        # value, so `TryParse(s, out n) && n > 0` reads it in the same expression.
        if target.startswith("_"):
            raise ValueError("out variables cannot start with an underscore")
        scope[target] = value
        environment[target] = value

    for name, bind in _BOUND_HELPERS.items():
        environment[name] = bind(context, set_out)
    environment.update(scope)
    environment["__builtins__"] = {}
    return environment
