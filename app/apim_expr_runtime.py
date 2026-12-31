"""What a translated policy expression can reach when it runs.

Every name the translator may emit, and every .NET namespace an expression may
name, is declared once in the two tables at the end of this module. The
allowed-names check (`ALLOWED_FUNCTIONS`) and the evaluation environment
(`build_environment`) are both read from those tables, so a helper cannot be
callable without being allowed, or allowed without being callable.
"""

from __future__ import annotations

import base64
import binascii
import datetime
import functools
import html
import json
import math
import random
import re
import sys
import time
import uuid
from collections.abc import Callable, Collection
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from types import CodeType
from typing import Any, Protocol
from urllib.parse import quote, quote_plus, unquote, unquote_plus

import jwt

from app.apim_expr_context import ProductStateNamespace
from app.apim_expr_dotnet import (
    NULL_REFERENCE,
    TIMESPAN_NAMESPACE,
    DateTime,
    DateTimeKind,
    DotNetError,
    RegexMatch,
    StringBuilder,
    TimeSpan,
    enumerate_items,
    json_text,
    new_datetime,
    parse_datetime,
    walk_path,
)
from app.apim_expr_format import composite_format, format_datetime, format_number, format_timespan


class MissingKey(KeyError):
    """A dictionary lookup that failed, with the name .NET gives the dictionary in its message."""

    def __init__(self, key: str, dictionary: str):
        super().__init__(key)
        self.dictionary = dictionary


class ExpressionMap(dict[str, Any]):
    def __init__(self, data: dict[str, Any] | None = None, *, dictionary: str = ""):
        super().__init__()
        self.dictionary = dictionary
        if not data:
            return
        # A plain dict whose keys are all exact strings copies as the loop below
        # would, in order, without a Python-level step per key: a context copies
        # every request variable for every evaluation. A subclass may override
        # items() (context.Variables lists only some), so it takes the loop.
        if type(data) is dict and set(map(type, data)) <= {str}:
            dict.update(self, data)
            return
        for key, value in data.items():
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

    def GetValueOrDefault(self, key: str, default: Any = None) -> Any:
        """A string[] collection answers with its values joined by commas, or as an array for an array default.

        With one argument a missing key is null (a live gateway, 2026-12-11).
        """
        value = self.get(key, default)
        if isinstance(value, (list, tuple)) and not isinstance(default, (list, tuple)):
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


def _claim_time(claims: dict[str, Any], name: str) -> DateTime | None:
    value = claims.get(name)
    if not isinstance(value, (int, float)) or isinstance(value, bool):
        return None
    return DateTime.of(datetime.datetime.fromtimestamp(value, datetime.UTC))


def claim_text(value: Any) -> str:
    """One claim value as .NET's JWT library gives it: a JSON `true` is the text "true", an object its JSON."""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, dict | list):
        return json.dumps(value, separators=(",", ":"), ensure_ascii=False)
    return str(value)


class JwtValue:
    def __init__(self, claims: dict[str, Any], token: str, header: dict[str, Any] | None = None):
        header = header or {}
        self.Raw = token
        self.Id = None if claims.get("jti") is None else str(claims["jti"])
        self.ExpirationTime = _claim_time(claims, "exp")
        self.NotBefore = _claim_time(claims, "nbf")
        self.IssuedAt = _claim_time(claims, "iat")
        self.Type = None if header.get("typ") is None else str(header["typ"])
        self.Algorithm = None if header.get("alg") is None else str(header["alg"])
        self.Claims = ExpressionMap(
            {
                key: [claim_text(item) for item in value] if isinstance(value, list) else [claim_text(value)]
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
        claims = jwt.decode(token, options={"verify_signature": False})
        header = jwt.get_unverified_header(token)
    except jwt.InvalidTokenError:
        return None
    return JwtValue(claims, token, header)


class _BasicCredentials:
    def __init__(self, user_id: str, password: str):
        self.UserId = user_id
        self.Password = password


def _as_basic(value: str | None) -> _BasicCredentials | None:
    """AsBasic(): the user is everything before the last colon (a live gateway split `us:p:w` as `us:p` and `w`)."""
    if not value:
        return None
    scheme, _, encoded = str(value).strip().partition(" ")
    if scheme.lower() != "basic" or not encoded:
        return None
    try:
        decoded = base64.b64decode(encoded.strip(), validate=True).decode()
    except (binascii.Error, UnicodeDecodeError):
        return None
    user_id, colon, password = decoded.rpartition(":")
    return _BasicCredentials(user_id, password) if colon else None


class _DateTimeNamespace:
    MinValue = DateTime(1, 1, 1)
    MaxValue = DateTime(9999, 12, 31, 23, 59, 59, 999999)

    @property
    def Now(self) -> datetime.datetime:
        return DateTime.of(datetime.datetime.fromtimestamp(time.time()).astimezone())

    @property
    def UtcNow(self) -> datetime.datetime:
        return DateTime.of(datetime.datetime.fromtimestamp(time.time(), datetime.UTC))

    @property
    def Today(self) -> datetime.datetime:
        return DateTime.of(
            datetime.datetime.fromtimestamp(time.time()).replace(hour=0, minute=0, second=0, microsecond=0)
        )

    @staticmethod
    def Parse(value: str) -> DateTime:
        return parse_datetime(value)


class _WebUtility:
    @staticmethod
    def UrlEncode(value: Any) -> str | None:
        # WebUtility leaves - _ . ! * ( ) alone and escapes ~ (a live gateway, 2026-12-11).
        return None if value is None else quote_plus(str(value), safe="!*()").replace("~", "%7E")

    @staticmethod
    def UrlDecode(value: Any) -> str | None:
        return None if value is None else unquote_plus(str(value))

    @staticmethod
    def HtmlEncode(value: Any) -> str | None:
        if value is None:
            return None
        escaped = html.escape(str(value)).replace("&#x27;", "&#39;")
        return "".join(f"&#{ord(char)};" if 160 <= ord(char) <= 255 else char for char in escaped)

    @staticmethod
    def HtmlDecode(value: Any) -> str | None:
        return None if value is None else html.unescape(str(value))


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
    def EscapeUriString(value: str) -> str:
        # Reserved characters stay as they are; only what cannot appear in a URI is escaped.
        return quote(str(value), safe="-_.~!*'();:@&=+$,/?#[]")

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
    def split(value: str, pattern: str, options: int = 0) -> list[str]:
        return _python_regex(pattern, options).split(value)

    @staticmethod
    def Replace(value: str, pattern: str, replacement: str, options: int = 0) -> str:
        compiled = _python_regex(pattern, options)

        def replace_match(match):
            def substitute(token):
                key = token.group(1)
                special = {
                    "$": "$",
                    "&": match.group(0),
                    "`": value[: match.start()],
                    "'": value[match.end() :],
                    "_": value,
                    "+": match.group(compiled.groups) or "",  # the last group, or the whole match without one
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
    def Match(value: str, pattern: str, options: int = 0) -> RegexMatch:
        if value is None:
            raise ValueError("Value cannot be null. (Parameter 'input')")
        return RegexMatch(_python_regex(pattern, options).search(value))


class _RegexInstance:
    """new Regex(pattern[, options])."""

    def __init__(self, pattern: str, options: int = 0):
        self._pattern = pattern
        self._options = options

    def Match(self, value: str) -> RegexMatch:
        return _RegexNamespace.Match(value, self._pattern, self._options)

    def IsMatch(self, value: str) -> bool:
        return _RegexNamespace.IsMatch(value, self._pattern, self._options)

    def replace(self, value: str, replacement: str) -> str:
        return _RegexNamespace.Replace(value, self._pattern, replacement, self._options)

    def split(self, value: str) -> list[str]:
        return _RegexNamespace.split(value, self._pattern, self._options)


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

    @staticmethod
    def Parse(text: str) -> _JObjectView:
        parsed = _parse_json(text)
        if not isinstance(parsed, dict):
            raise DotNetError("Error reading JObject from JsonReader. Current JsonReader item is not an object.")
        return parsed


class _NullToken:
    """A JSON null that is still a JToken, as GraphQL arguments hold it: its ToString() is empty, and it is not null."""

    def __str__(self) -> str:
        return ""


NULL_TOKEN = _NullToken()


def _parse_json(text: str) -> Any:
    if text is None:
        raise DotNetError("Value cannot be null. (Parameter 'json')")
    try:
        return json.loads(str(text), object_hook=_JObjectView)
    except json.JSONDecodeError as exc:
        # Newtonsoft's own wording is not reproduced; the position is Python's.
        raise DotNetError(f"{exc.msg}. Path '', line {exc.lineno}, position {exc.colno}.") from None


class _JsonArray(list):
    """new JArray(...): one list or array argument contributes its items, as JArray(IEnumerable) does."""

    def __init__(self, *items: Any):
        super().__init__(items[0] if len(items) == 1 and isinstance(items[0], (list, tuple)) else items)

    @staticmethod
    def Parse(text: str) -> list[Any]:
        parsed = _parse_json(text)
        if not isinstance(parsed, list):
            raise DotNetError("Error reading JArray from JsonReader. Current JsonReader item is not an array.")
        return parsed


_json_array = _JsonArray


class _JTokenNamespace:
    @staticmethod
    def Parse(text: str) -> Any:
        return _parse_json(text)

    @staticmethod
    def FromObject(value: Any) -> Any:
        return value


class _JsonConvertNamespace:
    @staticmethod
    def SerializeObject(value: Any, formatting: str = "Formatting.None") -> str:
        return json_text(value, indented=formatting == "Formatting.Indented")

    @staticmethod
    def DeserializeObject(text: str) -> Any:
        return _parse_json(text)


class _AnonymousObject(dict):
    """new { a = 1, b = "x" }: its members by name, serialised in the order written."""

    def __getattr__(self, name: str) -> Any:
        try:
            return self[name]
        except KeyError:
            raise AttributeError(name) from None

    def __str__(self) -> str:
        return "{ " + ", ".join(f"{key} = {_csharp_tostring(value)}" for key, value in self.items()) + " }"


def _new_anonymous(*members: tuple[str, Any]) -> _AnonymousObject:
    return _AnonymousObject(members)


def _csharp_member(value: Any, member: str) -> Any:
    """value.member for a lower-case member, which only an anonymous object can have.

    Every .NET member is PascalCase. Any other lower-case member is Python's
    (`pop`, `clear`, `update` on a dict or list) or the simulator's own, which a
    live gateway would refuse to compile, so it is refused rather than run.
    """
    if isinstance(value, _AnonymousObject) and member in value:
        return value[member]
    raise ValueError(f"Unsupported expression member: {member}")


def _jtoken_select(value: Any, path: str) -> Any:
    return walk_path(value, path)


def _jobject_properties(value: dict[str, Any]) -> list[_BoundProperty]:
    return [_BoundProperty(value, name) for name in value]


def _new_list(*source: Any) -> list[Any]:
    """new List<T>() is empty; new List<T>(items) copies the items."""
    return list(source[0]) if source else []


def _new_array(type_name: str, items: list[Any]) -> list[Any] | bytes:
    """new T[] { ... }: a byte[] is bytes, anything else a list."""
    return bytes(items) if type_name in {"byte", "Byte"} else list(items)


_ARRAY_DEFAULTS: dict[str, Any] = {"int": 0, "long": 0, "double": 0.0, "float": 0.0, "bool": False, "char": "\0"}


def _new_sized_array(type_name: str, size: int) -> list[Any] | bytes:
    """new T[n]: n default values."""
    if type_name in {"byte", "Byte"}:
        return bytes(size)
    return [_ARRAY_DEFAULTS.get(type_name)] * size


class _CSharpDictionary(dict):
    """new Dictionary<K, V>(): the indexer refuses a missing key, as .NET's does."""

    def __missing__(self, key: Any) -> Any:
        raise MissingKey(key, "")

    @property
    def Keys(self) -> list[Any]:
        return list(self.keys())

    @property
    def Values(self) -> list[Any]:
        return list(self.values())

    def ContainsKey(self, key: Any) -> bool:
        return key in self

    def ContainsValue(self, value: Any) -> bool:
        return value in self.values()

    def GetValueOrDefault(self, key: Any, default: Any = None) -> Any:
        return self.get(key, default)


def _new_dict(*source: Any) -> _CSharpDictionary:
    return _CSharpDictionary(source[0]) if source and isinstance(source[0], dict) else _CSharpDictionary()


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
    if not isinstance(value, (str, int, float, list, dict)) and hasattr(value, "Type"):
        # Not a JSON token: a Jwt's Type, for one.
        return value.Type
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


_INT_PARSE_TRACE = (
    "\r\n   at System.Number.ThrowFormatException[TChar](ReadOnlySpan`1 value)\r\n   at System.{0}.Parse(String s)"
)
_OVERFLOW_TRACE = "\r\n   at System.Number.ThrowOverflowException[TInteger]()\r\n   at System.{0}.Parse(String s)"


def _parse_integer(value: Any, clr_name: str, bounds: tuple[int, int]) -> int:
    """Int32.Parse and Int64.Parse, failing with the message and first stack frames a live gateway reported."""
    if value is None:
        raise DotNetError(f"Value cannot be null. (Parameter 's')\r\n   at System.{clr_name}.Parse(String s)")
    text = str(value)
    if not re.fullmatch(r"\s*[+-]?[0-9]+\s*", text):
        raise DotNetError(f"The input string '{text}' was not in a correct format.{_INT_PARSE_TRACE.format(clr_name)}")
    number = int(text)
    if not bounds[0] <= number <= bounds[1]:
        raise DotNetError(
            f"Value was either too large or too small for an {clr_name}.{_OVERFLOW_TRACE.format(clr_name)}"
        )
    return number


def _parse_int(value: Any) -> int:
    return _parse_integer(value, "Int32", _INT32_RANGE)


def _parse_long(value: Any) -> Long:
    return Long(_parse_integer(value, "Int64", _INT64_RANGE))


def _parse_double(value: Any) -> float:
    if value is None:
        raise DotNetError("Value cannot be null. (Parameter 's')")
    try:
        return float(str(value).strip().replace(",", ""))
    except ValueError:
        raise DotNetError(f"The input string '{value}' was not in a correct format.") from None


def _parse_decimal(value: Any) -> Decimal:
    if value is None:
        raise DotNetError("Value cannot be null. (Parameter 's')")
    try:
        return Decimal(str(value).strip().replace(",", ""))
    except InvalidOperation:
        raise DotNetError(f"The input string '{value}' was not in a correct format.") from None


def _decimal(text: str) -> Decimal:
    """A decimal literal such as 1.50m keeps its written scale."""
    return Decimal(text)


def _double(text: str) -> float:
    return float(text)


class _Int32Namespace:
    MaxValue = 2**31 - 1
    MinValue = -(2**31)

    @staticmethod
    def Parse(value: Any) -> int:
        return _parse_int(value)


class _Int64Namespace:
    MaxValue = Long(2**63 - 1)
    MinValue = Long(-(2**63))

    @staticmethod
    def Parse(value: Any) -> Long:
        return _parse_long(value)


class _DoubleNamespace:
    MaxValue = sys.float_info.max
    MinValue = -sys.float_info.max
    Epsilon = 5e-324
    NaN = math.nan
    PositiveInfinity = math.inf
    NegativeInfinity = -math.inf

    @staticmethod
    def Parse(value: Any) -> float:
        return _parse_double(value)

    @staticmethod
    def IsNaN(value: float) -> bool:
        return math.isnan(value)

    @staticmethod
    def IsInfinity(value: float) -> bool:
        return math.isinf(value)


class _DecimalNamespace:
    MaxValue = Decimal("79228162514264337593543950335")
    MinValue = -Decimal("79228162514264337593543950335")
    Zero = Decimal(0)
    One = Decimal(1)

    @staticmethod
    def Parse(value: Any) -> Decimal:
        return _parse_decimal(value)


class _BooleanNamespace:
    TrueString = "True"
    FalseString = "False"

    @staticmethod
    def Parse(value: Any) -> bool:
        return _ConvertNamespace.ToBoolean(value)


class _ConvertNamespace:
    @staticmethod
    def FromBase64String(value: str) -> bytes:
        return base64.b64decode("".join(value.split()), validate=True)

    @staticmethod
    def ToBase64String(value: bytes) -> str:
        return base64.b64encode(bytes(value)).decode()

    @staticmethod
    def ToDateTime(value: Any) -> DateTime:
        return value if isinstance(value, DateTime) else parse_datetime(value)

    @staticmethod
    def ToDecimal(value: Any) -> Decimal:
        return Decimal(0) if value is None else Decimal(str(value).strip())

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
    def ToString(value: Any, base: int | None = None) -> str:
        if base is not None and isinstance(value, int):
            return {2: format(value, "b"), 8: format(value, "o"), 10: str(value), 16: format(value, "x")}[base]
        return _csharp_tostring(value)


class _BitConverterNamespace:
    @staticmethod
    def ToString(value: bytes) -> str:
        return "-".join(f"{byte:02X}" for byte in bytes(value))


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

    PI = math.pi
    E = math.e

    @staticmethod
    def Ceiling(value: Any) -> Any:
        return Decimal(math.ceil(value)) if isinstance(value, Decimal) else float(math.ceil(value))

    @staticmethod
    def Floor(value: Any) -> Any:
        return Decimal(math.floor(value)) if isinstance(value, Decimal) else float(math.floor(value))

    @staticmethod
    def Round(value: Any, digits: int = 0) -> Any:
        # Both round half to even, as Math.Round does by default.
        return round(value, digits) if isinstance(value, Decimal) else float(round(value, digits))

    @staticmethod
    def Truncate(value: Any) -> Any:
        return Decimal(math.trunc(value)) if isinstance(value, Decimal) else float(math.trunc(value))

    @staticmethod
    def Pow(value: float, power: float) -> float:
        """Where Python raises, .NET answers NaN or an infinity."""
        try:
            return math.pow(value, power)
        except ValueError:  # a root of a negative number, or zero to a negative power
            if value:
                return math.nan
        except OverflowError:
            pass
        return math.copysign(math.inf, value) if power % 2 == 1 else math.inf

    @staticmethod
    def Sqrt(value: float) -> float:
        return math.sqrt(value) if value >= 0 else math.nan

    @staticmethod
    def Sign(value: Any) -> int:
        return (value > 0) - (value < 0)

    @staticmethod
    def Log(value: float, base: float | None = None) -> float:
        return math.log(value) if base is None else math.log(value, base)

    @staticmethod
    def Log10(value: float) -> float:
        return math.log10(value)

    @staticmethod
    def Exp(value: float) -> float:
        return math.exp(value)


class _RandomInstance:
    def __init__(self, seed: int | None = None):
        self._random = random.Random(seed)

    def Next(self, *bounds: int) -> int:
        low, high = (0, bounds[0]) if len(bounds) == 1 else bounds if bounds else (0, 2**31 - 1)
        return self._random.randrange(low, high) if high > low else low

    def NextDouble(self) -> float:
        return self._random.random()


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
        return bytes(value).decode(errors="replace")

    @staticmethod
    def GetBytes(value: str) -> bytes:
        return str(value).encode()


class _EncodingASCII:
    @staticmethod
    def GetString(value: bytes) -> str:
        return bytes(value).decode("ascii", errors="replace").replace("\ufffd", "?")

    @staticmethod
    def GetBytes(value: str) -> bytes:
        return str(value).encode("ascii", errors="replace")


class _EncodingNamespace:
    UTF8 = _EncodingUTF8()
    ASCII = _EncodingASCII()


def split_last(value: Any, separator: str) -> str:
    text = str(value)
    parts = text.split(separator)
    return parts[-1]


def _csharp_coalesce(value: Any, fallback: Any) -> Any:
    return fallback if value is None else value


def _jtoken_value(value: Any, type_name: str, *key: Any) -> Any:
    """JToken.Value<T>() converts the token; JObject.Value<T>(key) converts one property."""
    if key:
        value = value[key[0]]
    if value is None:
        return None
    if type_name in {"int", "long"}:
        return _csharp_to_int(value)
    if type_name in {"double", "decimal", "float"}:
        return float(value)
    if type_name == "bool":
        return _ConvertNamespace.ToBoolean(value)
    return _csharp_tostring(value)


def _public_member(member: Any) -> str:
    """The member name a null-conditional was written with, refusing a private one.

    The name arrives as a value, so the compile-time refusal of `._x` never sees it.
    """
    if not isinstance(member, str) or member.startswith("_"):
        raise ValueError("Private expression members are not accessible")
    return member


def _csharp_null_attr(value: Any, member: str) -> Any:
    """C# value?.Member: null for a null receiver."""
    member = _public_member(member)
    if value is None:
        return None
    if member in {"Length", "Count"}:
        return _csharp_length(value)
    if member[:1].islower():
        return _csharp_member(value, member)
    return getattr(value, member)


def _csharp_has_value(value: Any) -> bool:
    """Nullable<T>.HasValue, which a null one answers rather than failing."""
    return value is not None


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
    member = _public_member(member)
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
    if member[:1].islower():
        return _csharp_member(value, member)(*args)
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
    if value is None or hasattr(value, "__len__"):
        return len(value)
    return value.Count if hasattr(value, "Count") else value.Length


_GUID_FORMATS: dict[str, Callable[[uuid.UUID], str]] = {
    "D": str,
    "N": lambda value: value.hex,
    "B": lambda value: "{" + str(value) + "}",
    "P": lambda value: "(" + str(value) + ")",
}


def _format_guid(value: uuid.UUID, format_string: str | None) -> str:
    formatter = _GUID_FORMATS.get((format_string or "D").upper())
    if formatter is None:
        raise DotNetError('Format string can be only "D", "d", "N", "n", "P", "p", "B", "b", "X" or "x".')
    return formatter(value)


_JSON_TYPES = (_JsonObject, _JObjectView, _JsonArray, _AnonymousObject)


def _json_tostring(value: Any, format_string: str | None) -> str:
    if isinstance(value, _AnonymousObject) and format_string is None:
        return str(value)
    # Newtonsoft's ToString() is indented, with CRLF line ends; Formatting.None is compact.
    return json_text(value, indented=format_string != "Formatting.None")


# How .NET formats each kind of value; the first matching row applies. bool is listed before int.
_TOSTRING_ROWS: tuple[tuple[type | tuple[type, ...], Callable[[Any, str | None], str]], ...] = (
    (bool, lambda value, _: "True" if value else "False"),
    (datetime.datetime, format_datetime),
    (datetime.timedelta, lambda value, _: format_timespan(value)),
    ((int, float, Decimal), format_number),
    (uuid.UUID, _format_guid),
    (_JSON_TYPES, _json_tostring),
    ((bytes, bytearray), lambda value, _: "System.Byte[]"),
)


def _csharp_tostring(value: Any, format_string: str | None = None) -> str:
    """How .NET turns a value into text, for ToString(), concatenation and string.Format."""
    if value is None:
        return ""
    if type(value) is list:
        return _json_tostring(value, format_string)
    for kinds, render in _TOSTRING_ROWS:
        if isinstance(value, kinds):
            return render(value, format_string)
    return str(value)


def _to_string_method(value: Any, *arguments: Any) -> str:
    """value.ToString(...): a null receiver is a NullReferenceException."""
    if value is None:
        raise DotNetError(NULL_REFERENCE)
    return _csharp_tostring(value, *arguments)


def _csharp_add(left: Any, right: Any) -> Any:
    """C# + concatenates when either side is a string; null concatenates as empty."""
    if isinstance(left, str) or isinstance(right, str):
        return _csharp_tostring(left) + _csharp_tostring(right)
    return left + right


def _is_integer(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _truncated_quotient(left: int, right: int) -> int:
    """Integer division as C# does it: towards zero, where Python's // rounds down."""
    quotient = abs(left) // abs(right)
    return quotient if (left < 0) == (right < 0) else -quotient


_DIVIDE_BY_ZERO = "Attempted to divide by zero."


def _csharp_divide(left: Any, right: Any) -> Any:
    if _is_integer(left) and _is_integer(right):
        if right == 0:
            raise DotNetError(_DIVIDE_BY_ZERO)
        quotient = _truncated_quotient(left, right)
        return _long_result(quotient) if isinstance(left, Long) or isinstance(right, Long) else quotient
    if isinstance(left, Decimal) or isinstance(right, Decimal):
        if right == 0:
            raise DotNetError(_DIVIDE_BY_ZERO)
        return Decimal(left) / Decimal(right)
    if right == 0:
        # A double divided by zero is infinity, or NaN for 0/0.
        return math.nan if left == 0 or math.isnan(left) else math.copysign(math.inf, left) * math.copysign(1, right)
    return left / right


def _csharp_remainder(left: Any, right: Any) -> Any:
    """C# % takes the sign of the dividend; Python's takes the sign of the divisor."""
    if _is_integer(left) and _is_integer(right):
        if right == 0:
            raise DotNetError(_DIVIDE_BY_ZERO)
        return left - right * _truncated_quotient(left, right)
    if isinstance(left, Decimal) or isinstance(right, Decimal):
        if right == 0:
            raise DotNetError(_DIVIDE_BY_ZERO)
        return left % right
    return math.fmod(left, right) if right else math.nan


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


class _StringNamespace:
    """string.Join, Format, Concat and the null checks."""

    Empty = ""

    @staticmethod
    def Join(separator: Any, *values: Any) -> str:
        items = values[0] if len(values) == 1 and not isinstance(values[0], (str, bytes)) else values
        return _csharp_tostring(separator).join(_csharp_tostring(item) for item in enumerate_items(items))

    @staticmethod
    def Concat(*values: Any) -> str:
        items = values[0] if len(values) == 1 and not isinstance(values[0], (str, bytes)) else values
        return "".join(_csharp_tostring(item) for item in enumerate_items(items))

    @staticmethod
    def Format(pattern: str, *arguments: Any) -> str:
        return composite_format(pattern, arguments, _csharp_tostring)

    @staticmethod
    def IsNullOrEmpty(value: str | None) -> bool:
        return not value

    @staticmethod
    def IsNullOrWhiteSpace(value: str | None) -> bool:
        return value is None or not str(value).strip()

    @staticmethod
    def Compare(left: str | None, right: str | None, ignore_case: Any = False) -> int:
        if ignore_case is True or (isinstance(ignore_case, str) and ignore_case.endswith("IgnoreCase")):
            left, right = (None if left is None else left.casefold()), (None if right is None else right.casefold())
        return _csharp_compare_to(left, right)


def _csharp_compare_to(value: Any, other: Any) -> int:
    """String.CompareTo under a culture comparer: letters first by case-insensitive order, then lower before upper."""
    if other is None:
        return 0 if value is None else 1
    if value is None:
        return -1
    if isinstance(value, str) and isinstance(other, str):
        left, right = (value.casefold(), value.swapcase()), (other.casefold(), other.swapcase())
    else:
        left, right = value, other
    return (left > right) - (left < right)


def _csharp_index_of(value: Any, needle: Any, *rest: Any) -> int:
    if isinstance(value, str):
        start = rest[0] if rest and isinstance(rest[0], int) else 0
        return value.find(needle, start)
    items = list(value)
    return items.index(needle) if needle in items else -1


def _csharp_remove(value: Any, *arguments: Any) -> Any:
    """string.Remove(start[, count]), JObject.Remove(name) and List.Remove(item)."""
    if isinstance(value, str):
        start = arguments[0]
        end = len(value) if len(arguments) == 1 else start + arguments[1]
        return value[:start] + value[end:]
    if isinstance(value, dict):
        return value.pop(arguments[0], None) is not None
    if arguments[0] in value:
        value.remove(arguments[0])
        return True
    return False


# LINQ over arrays, lists, dictionaries (as key/value pairs) and strings (as characters).
def _linq_select(values: Any, selector: Callable[[Any], Any]) -> list[Any]:
    return [selector(item) for item in enumerate_items(values)]


def _linq_where(values: Any, predicate: Callable[[Any], bool]) -> list[Any]:
    return [item for item in enumerate_items(values) if predicate(item)]


def _linq_order_by(values: Any, key: Callable[[Any], Any] | None = None) -> list[Any]:
    return sorted(enumerate_items(values), key=key)


def _linq_order_by_descending(values: Any, key: Callable[[Any], Any] | None = None) -> list[Any]:
    return sorted(enumerate_items(values), key=key, reverse=True)


def _linq_aggregate(values: Any, *arguments: Any) -> Any:
    items = list(enumerate_items(values))
    if len(arguments) == 1:
        if not items:
            raise DotNetError("Sequence contains no elements")
        return functools.reduce(arguments[0], items)
    return functools.reduce(arguments[1], items, arguments[0])


def _selected(values: Any, selector: Callable[[Any], Any] | None) -> list[Any]:
    items = list(enumerate_items(values))
    return [selector(item) for item in items] if selector is not None else items


def _linq_sum(values: Any, selector: Callable[[Any], Any] | None = None) -> Any:
    return sum(_selected(values, selector))


def _non_empty(items: list[Any]) -> list[Any]:
    if not items:
        raise DotNetError("Sequence contains no elements")
    return items


def _linq_max(values: Any, selector: Callable[[Any], Any] | None = None) -> Any:
    return max(_non_empty(_selected(values, selector)))


def _linq_min(values: Any, selector: Callable[[Any], Any] | None = None) -> Any:
    return min(_non_empty(_selected(values, selector)))


def _linq_average(values: Any, selector: Callable[[Any], Any] | None = None) -> float:
    items = _non_empty(_selected(values, selector))
    return sum(items) / len(items)


def _linq_count(values: Any, predicate: Callable[[Any], bool] | None = None) -> int:
    return len(_linq_where(values, predicate) if predicate is not None else list(enumerate_items(values)))


def _linq_first(values: Any, predicate: Callable[[Any], bool] | None = None) -> Any:
    items = _linq_where(values, predicate) if predicate is not None else list(enumerate_items(values))
    return _non_empty(items)[0]


def _linq_first_or_default(values: Any, predicate: Callable[[Any], bool] | None = None) -> Any:
    items = _linq_where(values, predicate) if predicate is not None else list(enumerate_items(values))
    return items[0] if items else None


def _linq_last_or_default(values: Any, predicate: Callable[[Any], bool] | None = None) -> Any:
    items = _linq_where(values, predicate) if predicate is not None else list(enumerate_items(values))
    return items[-1] if items else None


def _linq_to_list(values: Any) -> list[Any]:
    return list(enumerate_items(values))


def _linq_distinct(values: Any) -> list[Any]:
    return list(dict.fromkeys(enumerate_items(values)))


def _linq_skip(values: Any, count: int) -> list[Any]:
    return list(enumerate_items(values))[max(count, 0) :]


def _linq_take(values: Any, count: int) -> list[Any]:
    return list(enumerate_items(values))[: max(count, 0)]


def _linq_reverse(values: Any) -> list[Any]:
    return list(enumerate_items(values))[::-1]


_CLR_VALUE_NAMES: tuple[tuple[type, str], ...] = (
    (bool, "System.Boolean"),
    (Long, "System.Int64"),
    (int, "System.Int32"),
    (float, "System.Double"),
    (Decimal, "System.Decimal"),
    (str, "System.String"),
    (datetime.datetime, "System.DateTime"),
)
_CAST_NAMES = {
    "string": "System.String",
    "int": "System.Int32",
    "long": "System.Int64",
    "double": "System.Double",
    "float": "System.Single",
    "decimal": "System.Decimal",
    "bool": "System.Boolean",
    "JObject": "Newtonsoft.Json.Linq.JObject",
    "JArray": "Newtonsoft.Json.Linq.JArray",
}
# The casts that only check the value, and what it must be in Python.
_CHECKED_TYPES: dict[str, type] = {"string": str, "bool": bool, "JObject": dict, "JArray": list}


def _clr_name(value: Any) -> str:
    return next((name for python_type, name in _CLR_VALUE_NAMES if isinstance(value, python_type)), "System.Object")


def _cast_refused(type_name: str, value: Any) -> DotNetError:
    return DotNetError(f"Unable to cast object of type '{_clr_name(value)}' to type '{_CAST_NAMES[type_name]}'.")


def _csharp_cast(type_name: str, value: Any) -> Any:
    """(T)value: a numeric conversion between numbers, otherwise the value must already be a T."""
    if type_name == "object":
        return value
    if value is None or (value is NULL_TOKEN and type_name == "string"):
        if type_name in {"string", "JObject", "JArray"}:
            return None
        raise DotNetError(NULL_REFERENCE)
    if type_name in _CHECKED_TYPES:
        if isinstance(value, _CHECKED_TYPES[type_name]):
            return value
        raise _cast_refused(type_name, value)
    return _numeric_cast(type_name, value)


def _numeric_cast(type_name: str, value: Any) -> Any:
    if isinstance(value, (str, bool)) or not isinstance(value, (int, float, Decimal)):
        raise _cast_refused(type_name, value)
    if type_name in {"int", "long"}:
        number = math.trunc(value)
        return Long(number) if type_name == "long" else number
    return Decimal(str(value)) if type_name == "decimal" else float(value)


class _ExpressionException(Exception):
    def __init__(self, message: str = "Exception of type 'System.Exception' was thrown."):
        super().__init__(message)
        self.Message = message


def _throw(exception: Any) -> None:
    """throw new Exception(message): the expression fails with that message."""
    raise DotNetError(exception.Message if isinstance(exception, _ExpressionException) else NULL_REFERENCE)


def _new_timespan(*parts: int) -> TimeSpan:
    """new TimeSpan(ticks), (h, m, s), (d, h, m, s) or (d, h, m, s, ms)."""
    if len(parts) == 1:
        return TimeSpan(microseconds=parts[0] / 10)
    days, hours, minutes, seconds, milliseconds = ([0, *parts, 0] if len(parts) == 3 else [*parts, 0])[:5]
    return TimeSpan(days=days, hours=hours, minutes=minutes, seconds=seconds, milliseconds=milliseconds)


class _GuidNamespace:
    Empty = uuid.UUID(int=0)

    @staticmethod
    def Parse(value: str) -> uuid.UUID:
        return uuid.UUID(str(value))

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


def _bind_try_parse_jwt(context: _Context, set_out: _SetOut) -> Callable[[object, str], bool]:
    def try_parse_jwt(value: object, target: str) -> bool:
        parsed = _as_jwt(str(value)) if value is not None else None
        set_out(target, parsed)
        return parsed is not None

    return try_parse_jwt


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
    "_parse_int": _parse_int,
    "_parse_long": _parse_long,
    "_decimal": _decimal,
    "_double": _double,
    "_to_string_method": _to_string_method,
    "_csharp_cast": _csharp_cast,
    "_csharp_compare_to": _csharp_compare_to,
    "_csharp_index_of": _csharp_index_of,
    "_csharp_remove": _csharp_remove,
    "_as_basic": _as_basic,
    "_new_array": _new_array,
    "_new_sized_array": _new_sized_array,
    "_new_dict": _new_dict,
    "_new_anonymous": _new_anonymous,
    "_new_DateTime": new_datetime,
    "_new_TimeSpan": _new_timespan,
    "_new_Random": _RandomInstance,
    "_new_Regex": _RegexInstance,
    "_new_Exception": _ExpressionException,
    "_new_StringBuilder": StringBuilder,
    "_throw": _throw,
    "_jtoken_select": _jtoken_select,
    "_jobject_properties": _jobject_properties,
    "_linq_select": _linq_select,
    "_linq_where": _linq_where,
    "_linq_order_by": _linq_order_by,
    "_linq_order_by_descending": _linq_order_by_descending,
    "_linq_aggregate": _linq_aggregate,
    "_linq_sum": _linq_sum,
    "_linq_max": _linq_max,
    "_linq_min": _linq_min,
    "_linq_average": _linq_average,
    "_linq_count": _linq_count,
    "_linq_first": _linq_first,
    "_linq_first_or_default": _linq_first_or_default,
    "_linq_last_or_default": _linq_last_or_default,
    "_linq_to_list": _linq_to_list,
    "_linq_distinct": _linq_distinct,
    "_linq_skip": _linq_skip,
    "_linq_take": _linq_take,
    "_linq_reverse": _linq_reverse,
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
    "_csharp_member": _csharp_member,
    "_csharp_has_value": _csharp_has_value,
    "_csharp_null_call": _csharp_null_call,
    "_csharp_substring": _csharp_substring,
    "_dict_contains_key": _dict_contains_key,
    "_as_jwt": _as_jwt,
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
    "JToken": _JTokenNamespace(),
    "JsonConvert": _JsonConvertNamespace(),
    "DateTimeKind": DateTimeKind(),
    "ProductState": ProductStateNamespace(),
    "TimeSpan": TIMESPAN_NAMESPACE,
    "BitConverter": _BitConverterNamespace(),
    "string": _StringNamespace(),
    "String": _StringNamespace(),
    "int": _Int32Namespace(),
    "Int32": _Int32Namespace(),
    "long": _Int64Namespace(),
    "Int64": _Int64Namespace(),
    "double": _DoubleNamespace(),
    "Double": _DoubleNamespace(),
    "decimal": _DecimalNamespace(),
    "Decimal": _DecimalNamespace(),
    "bool": _BooleanNamespace(),
    "Boolean": _BooleanNamespace(),
}

# Names whose members are static: a call on one is not an instance method of a value,
# so the translator leaves `string.Join(...)` or `Math.Max(...)` as written.
STATIC_RECEIVERS: frozenset[str] = frozenset(
    name
    for name, value in _SHARED_HELPERS.items()
    if (name[0] != "_" and not callable(value)) or name in {"JObject", "JArray"}
)

_BOUND_HELPERS: dict[str, Callable[[_Context, _SetOut], object]] = {
    "_try_get_value": _bind_try_get_value,
    "_try_parse_jwt": _bind_try_parse_jwt,
    "_try_parse_int32": _bind_try_parse(_INT32_RANGE),
    "_try_parse_int64": _bind_try_parse(_INT64_RANGE),
}

ALLOWED_FUNCTIONS: frozenset[str] = frozenset(_SHARED_HELPERS) | frozenset(_BOUND_HELPERS)
BOUND_HELPER_NAMES: frozenset[str] = frozenset(_BOUND_HELPERS)

# Every evaluation starts from a copy of this; nothing writes to it.
_BASE_ENVIRONMENT: dict[str, object] = {"context": None, **_SHARED_HELPERS}


def names_loaded(code: CodeType) -> frozenset[str]:
    """Every name the code, or a lambda inside it, can load: a superset of the globals it reads."""
    names: set[str] = set()
    pending = [code]
    while pending:
        current = pending.pop()
        names.update(current.co_names)
        pending.extend(constant for constant in current.co_consts if isinstance(constant, CodeType))
    return frozenset(names)


def build_environment(
    context: _Context, scope: dict[str, Any], bound: Collection[str] | None = None
) -> dict[str, object]:
    """The globals one evaluation runs against: `context`, every declared helper, then the locals in `scope`.

    Names live in globals so translated lambda bodies, which are nested scopes,
    resolve the same helpers and locals as the outer expression.

    `bound` names the per-evaluation helpers to build, by default all of them.
    A caller that knows which names its code loads can leave out the rest: an
    expression cannot reach a global it does not name.
    """
    environment = _BASE_ENVIRONMENT.copy()
    environment["context"] = context
    wanted: Collection[str] = _BOUND_HELPERS.keys() if bound is None else bound
    if wanted:

        def set_out(target: str, value: object) -> None:
            # The statement's locals and this evaluation's names both see an out
            # value, so `TryParse(s, out n) && n > 0` reads it in the same expression.
            if target.startswith("_"):
                raise ValueError("out variables cannot start with an underscore")
            scope[target] = value
            environment[target] = value

        for name, bind in _BOUND_HELPERS.items():
            if name in wanted:
                environment[name] = bind(context, set_out)
    environment.update(scope)
    environment["__builtins__"] = {}
    return environment
